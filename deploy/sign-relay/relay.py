#!/usr/bin/env python3
"""Sign mail relay: hands ONE already-composed signer message to the Gmail API as ONE AmForge mailbox.

Runs on h-af beside the Workspace domain-wide delegation (owner decision 2026-12-02: no Postmark; Google Workspace sends).
Dealroom (Send) composes and gates the message; this relay re-validates and sends it, and reports bounces.
It imports ONLY `access_token` and `_audit` from the delegation module; `dwd.py` itself is untouched (it has no send path).

Safety (each enforced here and tested in test_relay.py):
- Pull of nothing: it only answers authenticated POST /send and GET /status. Bearer compared in constant time.
- Reviewed approval file beside this script (`approved.json`): the ONE mailbox, display-name suffix and message-id domain.
  A request can never choose a mailbox.
- A runtime mode file (`--mode-file`, outside the repo): off | pilot (+ list) | open. Missing or unreadable means off.
  This is the OUTER switch; Send's own switch (epoch-stamped, in its DB) is the inner one. Both must allow a send.
- The message must be exactly one recipient (To), no Cc/Bcc/Resent*, From exactly the mailbox, Message-ID equal to the
  declared id on the approved domain, printable-ASCII header block, only allowlisted header names. Bytes are sent as received.
- Every message id is marked `attempting` and audited BEFORE the Gmail call, and is never sent twice: a repeat returns the
  recorded id; an unresolved attempt answers 409 (Send holds it `delivery_uncertain`).
- Daily cap. Dry run is the default; `--live` is required to send.
- Delivery evidence: after a send the relay reads the sent message's Message-ID; /status polls the mailbox for delivery
  failure notices (DSNs, GET only) and matches them by Message-ID. There is no "delivered" state: Gmail gives none.
- The audit log (the delegation module's) gets metadata only: ids, recipient, subject (truncated). Never bodies or tokens.
"""
import argparse
import base64
import datetime as dt
import email
import fcntl
import hmac
import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from email.policy import default as policy
from http.server import BaseHTTPRequestHandler, HTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
APPROVAL_FILE = os.path.join(HERE, "approved.json")
SEND_URL = "https://gmail.googleapis.com/gmail/v1/users/me/messages/send"
API = "https://gmail.googleapis.com/gmail/v1/users/me"
FULL_SCOPE = "https://mail.google.com/"
MAX_BODY = 24 * 1024 * 1024
KEEP_HEADERS = {"from", "to", "subject", "date", "message-id", "mime-version", "content-type",
                "content-transfer-encoding", "reply-to"}
STRICT = policy.clone(raise_on_defect=True)
ADDR = re.compile(r"^[A-Za-z0-9._%+'-]+@[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)+$")
DSN_QUERY = "from:(mailer-daemon OR postmaster) newer_than:4d"


class Refused(Exception):
    def __init__(self, code, status=422):
        self.code, self.status = code, status
        super().__init__(code)


# ---------------- validation ----------------
def raw_headers(raw: bytes):
    m = re.search(rb"\r?\n\r?\n", raw)
    if not m:
        raise Refused("no_header_body_separator")
    out = []
    for line in re.split(rb"\r?\n", raw[:m.start()]):
        if re.search(rb"[^\x20-\x7e\t]", line):
            raise Refused("header_not_ascii")
        if line[:1] in (b" ", b"\t"):
            if not out:
                raise Refused("continuation_before_header")
            out[-1][1] += b" " + line.strip()
            continue
        if b":" not in line:
            raise Refused("malformed_header")
        name, value = line.split(b":", 1)
        if not re.fullmatch(rb"[!-9;-~]+", name):
            raise Refused("malformed_header_name")
        out.append([name, value.strip()])
    return [(n.decode().lower(), v.decode()) for n, v in out]


def validate(raw: bytes, *, mailbox, recipient, message_id, domain):
    """Raise Refused unless this is exactly one clean message from `mailbox` to `recipient` with `message_id`."""
    if not ADDR.match(recipient or ""):
        raise Refused("recipient_invalid")
    headers = raw_headers(raw)
    names = [n for n, _ in headers]
    if any(n not in KEEP_HEADERS for n in names):
        raise Refused("header_not_allowed")
    for single in ("from", "to", "message-id", "subject"):
        if names.count(single) != 1:
            raise Refused("header_count_" + single)
    values = dict(headers)
    if "=?" in values["to"]:
        raise Refused("encoded_word_in_to")
    try:
        msg = email.message_from_bytes(raw, policy=STRICT)
        froms = msg.get_all("from")[0].addresses
        tos = msg.get_all("to")[0].addresses
        if [a.addr_spec.lower() for a in froms] != [mailbox.lower()]:
            raise Refused("from_not_mailbox")
        if [a.addr_spec.lower() for a in tos] != [recipient.lower()] or values["to"].count("@") != 1:
            raise Refused("to_not_exactly_recipient")
        for a in msg.get_all("reply-to", []):
            if any(not ADDR.match(x.addr_spec) for x in a.addresses):
                raise Refused("reply_to_invalid")
    except Refused:
        raise
    except Exception as exc:
        raise Refused("strict_parse_" + type(exc).__name__)
    mid = values["message-id"].strip()
    if mid != message_id or not re.fullmatch(r"<[A-Za-z0-9._-]+@" + re.escape(domain) + r">", mid):
        raise Refused("message_id_mismatch")


# ---------------- mode ----------------
def read_mode(path):
    try:
        with open(path) as f:
            data = json.load(f)
        mode = data.get("mode")
        pilot = {a.strip().lower() for a in data.get("pilot", [])}
    except (OSError, ValueError, AttributeError):
        return "off", set()
    return (mode if mode in ("pilot", "open") else "off"), pilot


def check_mode(mode_file, recipient):
    mode, pilot = read_mode(mode_file)
    if mode == "off":
        raise Refused("relay_mode_off", 403)
    if mode == "pilot" and recipient.lower() not in pilot:
        raise Refused("recipient_not_allowlisted", 403)


# ---------------- state ----------------
class State:
    """JSON state under a process-lifetime flock (one relay per state file)."""
    def __init__(self, path):
        self.path = path
        self.lock = open(path + ".lock", "a")
        try:
            fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit("another relay holds this state file")
        try:
            with open(path) as f:
                self.d = json.load(f)
        except FileNotFoundError:
            self.d = {}
        self.d.setdefault("messages", {})
        self.d.setdefault("days", {})
        self.d.setdefault("dsn_seen", [])

    def save(self):
        tmp = self.path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(self.d, f, indent=1)
        os.replace(tmp, self.path)


# ---------------- core ----------------
class Relay:
    def __init__(self, *, approval, mode_file, state, audit, access_token, live, max_per_day=100, http=None, now=None):
        self.ap, self.mode_file, self.st, self.audit = approval, mode_file, state, audit
        self.access_token, self.live, self.max_per_day = access_token, live, max_per_day
        self.http = http or self._http
        self.now = now or (lambda: dt.datetime.now(dt.timezone.utc))
        self.last_dsn = 0.0
        self.mutex = threading.Lock()

    @staticmethod
    def _http(method, url, token, body=None):
        req = urllib.request.Request(url, method=method, data=json.dumps(body).encode() if body is not None else None,
                                     headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.loads(r.read())

    # --- send ---
    def send(self, payload):
        with self.mutex:
            return self._send(payload)

    def _send(self, p):
        mailbox, domain = self.ap["mailbox"], self.ap["message_domain"]
        try:
            raw = base64.b64decode(p["raw"].encode(), altchars=b"-_", validate=True)
            message_id, to = p["message_id"], p["to"]
            if not isinstance(to, list) or len(to) != 1 or not isinstance(message_id, str):
                raise ValueError
        except Exception:
            raise Refused("bad_request", 400)
        recipient = to[0]
        subj = ""
        existing = self.st.d["messages"].get(message_id)
        if existing:
            if existing.get("gmail_id"):
                return {"gmail_id": existing["gmail_id"], "duplicate": True}
            raise Refused("earlier_attempt_unresolved", 409)
        check_mode(self.mode_file, recipient)
        validate(raw, mailbox=mailbox, recipient=recipient, message_id=message_id, domain=domain)
        try:
            subj = str(email.message_from_bytes(raw, policy=policy).get("subject", ""))[:150]
        except Exception:
            pass
        day = self.now().strftime("%Y-%m-%d")
        if self.st.d["days"].get(day, 0) >= self.max_per_day:
            self.audit("relay.cap", sender=mailbox, cap=self.max_per_day)
            raise Refused("daily_cap", 429)
        if not self.live:
            self.audit("relay.dry_run", sender=mailbox, message_id=message_id, to=[recipient], subj=subj)
            return {"gmail_id": "dry-run:" + message_id[1:13], "dry_run": True}
        self.st.d["messages"][message_id] = {"state": "attempting", "to": recipient, "at": self.now().isoformat()}
        self.st.d["days"][day] = self.st.d["days"].get(day, 0) + 1
        self.st.save()
        self.audit("gmail.send.attempt", sender=mailbox, message_id=message_id, to=[recipient], subj=subj)
        try:
            token = self.access_token(mailbox, [self.ap.get("scope", FULL_SCOPE)])
            out = self.http("POST", SEND_URL, token, {"raw": base64.urlsafe_b64encode(raw).decode()})
        except urllib.error.HTTPError as exc:
            self.audit("gmail.send.error", sender=mailbox, message_id=message_id, error="HTTP" + str(exc.code))
            raise Refused("gmail_" + str(exc.code), 502)
        except Exception as exc:
            self.audit("gmail.send.error", sender=mailbox, message_id=message_id, error=type(exc).__name__)
            raise Refused("gmail_unresolved", 502)         # state stays `attempting`: never resent
        gid = out.get("id", "")
        rec = self.st.d["messages"][message_id]
        rec.update(state="sent", gmail_id=gid, sent_at=self.now().isoformat())
        try:
            meta = self.http("GET", f"{API}/messages/{gid}?format=metadata&metadataHeaders=Message-ID", token)
            for h in meta.get("payload", {}).get("headers", []):
                if h.get("name", "").lower() == "message-id":
                    rec["rfc_id"] = h.get("value", "")
        except Exception:
            pass
        self.st.save()
        self.audit("gmail.send.invite", sender=mailbox, message_id=message_id, gmail_id=gid, to=[recipient], subj=subj)
        return {"gmail_id": gid}

    # --- status ---
    def status(self, message_id):
        with self.mutex:
            rec = self.st.d["messages"].get(message_id)
            if not rec or not rec.get("gmail_id"):
                return {"state": "unknown"}
            if time.time() - self.last_dsn > 60 and self.live:
                self.last_dsn = time.time()
                try:
                    self.poll_dsn()
                except Exception as exc:
                    self.audit("gmail.dsn.error", error=type(exc).__name__)
            if rec.get("bounce"):
                return {"state": "bounced", "detail": rec["bounce"]}
            return {"state": "accepted"}

    def poll_dsn(self):
        """GET only. Matches delivery-failure notices to sent messages by the original Message-ID."""
        mailbox = self.ap["mailbox"]
        token = self.access_token(mailbox, [self.ap.get("scope", FULL_SCOPE)])
        listing = self.http("GET", f"{API}/messages?maxResults=50&q=" + urllib.parse.quote(DSN_QUERY), token)
        by_id = {}
        for mid, rec in self.st.d["messages"].items():
            by_id[mid] = mid
            if rec.get("rfc_id"):
                by_id[rec["rfc_id"]] = mid
        for item in listing.get("messages", []):
            gid = item["id"]
            if gid in self.st.d["dsn_seen"]:
                continue
            raw = self.http("GET", f"{API}/messages/{gid}?format=raw", token).get("raw", "")
            hit = parse_dsn(base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)))
            self.st.d["dsn_seen"] = (self.st.d["dsn_seen"] + [gid])[-500:]
            if hit and hit["original_id"] in by_id:
                rec = self.st.d["messages"][by_id[hit["original_id"]]]
                rec["bounce"] = hit["detail"]
                self.audit("gmail.dsn.bounce", message_id=by_id[hit["original_id"]], detail=hit["detail"])
        self.st.save()


def parse_dsn(raw: bytes):
    """-> {'original_id', 'detail'} for a failed-delivery report, else None."""
    try:
        msg = email.message_from_bytes(raw, policy=policy)
    except Exception:
        return None
    if msg.get_content_type() != "multipart/report" or msg.get_param("report-type") != "delivery-status":
        return None
    status = action = original = diag = ""
    for part in msg.walk():
        kind = part.get_content_type()
        if kind == "message/delivery-status":
            for block in part.get_payload():
                action = action or str(block.get("Action", "")).strip().lower()
                status = status or str(block.get("Status", "")).strip()
                diag = str(block.get("Diagnostic-Code", ""))
        elif kind in ("message/rfc822", "text/rfc822-headers"):
            body = part.get_payload()
            inner = body[0] if isinstance(body, list) and body else None
            text = str(inner) if inner is not None else str(body)
            m = re.search(r"(?im)^message-id:\s*(<[^>\r\n]+>)", text)
            original = original or (m.group(1) if m else "")
    if action != "failed" or not original:
        return None
    return {"original_id": original, "detail": re.sub(r"[^\x20-\x7e]", "", (status + " " + diag))[:180].strip()}


# ---------------- HTTP ----------------
def make_handler(relay, token):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _reply(self, code, obj):
            body = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _auth(self):
            got = self.headers.get("Authorization", "")
            if not hmac.compare_digest(got.encode(), ("Bearer " + token).encode()):
                self._reply(401, {"error": "unauthorized"})
                return False
            return True

        def do_POST(self):
            if not self._auth():
                return
            if urllib.parse.urlsplit(self.path).path != "/send":
                return self._reply(404, {"error": "not_found"})
            try:
                n = int(self.headers.get("Content-Length", "-1"))
                if not 0 < n <= MAX_BODY:
                    raise ValueError
                payload = json.loads(self.rfile.read(n))
                if not isinstance(payload, dict):
                    raise ValueError
            except ValueError:
                return self._reply(400, {"error": "bad_request"})
            try:
                self._reply(200, relay.send(payload))
            except Refused as exc:
                self._reply(exc.status, {"error": exc.code})

        def do_GET(self):
            if not self._auth():
                return
            parts = urllib.parse.urlsplit(self.path)
            if parts.path != "/status":
                return self._reply(404, {"error": "not_found"})
            mid = urllib.parse.parse_qs(parts.query).get("message_id", [""])[0]
            self._reply(200, relay.status(mid))
    return H


def main(argv=None):
    p = argparse.ArgumentParser(description="Sign mail relay (Send -> Gmail API as the approved mailbox).")
    p.add_argument("--bind", required=True, help="host:port (a tailnet or loopback address, never 0.0.0.0)")
    p.add_argument("--dwd-dir", required=True)
    p.add_argument("--mode-file", required=True)
    p.add_argument("--state", required=True)
    p.add_argument("--token-file", required=True)
    p.add_argument("--max-per-day", type=int, default=100)
    p.add_argument("--live", action="store_true", help="actually send (default is dry run)")
    a = p.parse_args(argv)
    host, port = a.bind.rsplit(":", 1)
    if host in ("0.0.0.0", "::", ""):
        raise SystemExit("refusing a wildcard bind")
    with open(APPROVAL_FILE) as f:
        approval = json.load(f)
    with open(a.token_file) as f:
        token = f.read().strip()
    if len(token) < 32:
        raise SystemExit("bearer token too short")
    sys.path.insert(0, a.dwd_dir)
    import dwd
    relay = Relay(approval=approval, mode_file=a.mode_file, state=State(a.state), audit=dwd._audit,
                  access_token=dwd.access_token, live=a.live, max_per_day=a.max_per_day)
    dwd._audit("relay.start", sender=approval["mailbox"], live=a.live, bind=a.bind)
    print("sign-relay", "LIVE" if a.live else "dry-run", "as", approval["mailbox"], "on", a.bind, flush=True)
    HTTPServer((host, int(port)), make_handler(relay, token)).serve_forever()


if __name__ == "__main__":
    main()
