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
import hashlib
import hmac
import http.client
import io
import json
import os
import re
import socket
import sys
import threading
import uuid
import time
import urllib.error
import urllib.parse
import urllib.request
from email.policy import default as policy
from http.server import BaseHTTPRequestHandler, HTTPServer
from socketserver import ThreadingMixIn

HERE = os.path.dirname(os.path.abspath(__file__))
APPROVAL_FILE = os.path.join(HERE, "approved.json")
SEND_URL = "https://gmail.googleapis.com/gmail/v1/users/me/messages/send"
API = "https://gmail.googleapis.com/gmail/v1/users/me"
FULL_SCOPE = "https://mail.google.com/"
MAX_BODY = 24 * 1024 * 1024
ADMIN_MAX_BODY = 64 * 1024
KEEP_HEADERS = {"from", "to", "subject", "date", "message-id", "mime-version", "content-type",
                "content-transfer-encoding", "reply-to"}
STRICT = policy.clone(raise_on_defect=True)
ADDR = re.compile(r"^[A-Za-z0-9._%+'-]+@[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)+$")
DSN_QUERY = "from:(mailer-daemon OR postmaster) newer_than:4d"
DSN_MAX_PAGES = 50                      # per scan; the page token is persisted so the next scan resumes
DSN_SEEN_DAYS = 6                       # seen report ids are kept slightly longer than the search window
DSN_RESUME_SECONDS = 600                # a Gmail page token is only trusted this long
DSN_UNMATCHED_GRACE = 600               # a failure report we cannot match yet is re-read for this long, then dropped
DSN_SENDERS = ("mailer-daemon@googlemail.com",)     # who may report a failure (approved.json `dsn_senders` overrides)
HTTP_TOTAL_SECONDS = 45                 # end-to-end budget for one Gmail call (Send's own deadline is 60 s)


def bounded_fetch(method, url, headers, data, total=HTTP_TOTAL_SECONDS, max_bytes=MAX_BODY):
    """One HTTP exchange with an END-TO-END deadline (connect, send, every read, teardown): a watchdog shuts the socket down
    when the budget is spent, so a stalled or trickling peer cannot hold the call (urllib's timeout is per operation only).
    No redirect is followed, no environment proxy is used. -> parsed JSON; HTTP >= 300 raises urllib.error.HTTPError;
    an exhausted budget raises TimeoutError."""
    parts = urllib.parse.urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError("bad url")
    conn_class = http.client.HTTPSConnection if parts.scheme == "https" else http.client.HTTPConnection
    conn = conn_class(parts.hostname, parts.port, timeout=min(total, 10))
    fired = threading.Event()

    held = {}                                       # our OWN reference: http.client drops conn.sock after the headers of a close-framed reply

    def stop():
        fired.set()
        sock = held.get("sock") or conn.sock
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    timer = threading.Timer(total, stop)
    timer.daemon = True
    timer.start()
    try:
        conn.connect()
        held["sock"] = conn.sock
        conn.sock.settimeout(total)
        conn.request(method, (parts.path or "/") + ("?" + parts.query if parts.query else ""), body=data, headers=headers)
        response = conn.getresponse()
        payload = response.read(max_bytes + 1)
        if fired.is_set():
            raise TimeoutError("deadline exceeded")
        if len(payload) > max_bytes:
            raise ValueError("response too large")
        if response.status >= 300:
            raise urllib.error.HTTPError(url, response.status, response.reason, response.headers, io.BytesIO(payload))
        return json.loads(payload or b"{}")
    except (urllib.error.HTTPError, ValueError):
        raise
    except Exception as exc:
        if fired.is_set():
            raise TimeoutError("deadline exceeded") from exc
        raise
    finally:
        timer.cancel()
        try:
            conn.close()
        except Exception:
            pass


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


PART_HEADERS = {"content-type", "content-transfer-encoding", "content-disposition", "content-id", "mime-version"}
IMAGE_OK = {"image/png", "image/jpeg", "image/gif"}
IMAGE_MAGIC = {"image/png": b"\x89PNG\r\n\x1a\n", "image/jpeg": b"\xff\xd8\xff", "image/gif": b"GIF8"}
TEXT_CTE = {"7bit", "8bit", "quoted-printable", "base64"}
CONTENT_ID = re.compile(r"<[A-Za-z0-9._-]+@[A-Za-z0-9.-]+>")


def _param_names(raw):
    """Parameter names exactly as written, so a repeated name (which the parsed mapping would silently collapse) is visible."""
    if raw.count('"') % 2:
        raise Refused("part_header_defect")
    return [n.lower() for n in re.findall(r";\s*([^\s=;]+)\s*=", re.sub(r'"[^"]*"', '""', raw))]


def _header(part, name, params_allowed=(), required_params=()):
    """-> (value, params) for a part header read as written: ASCII only, no encoded words, no parser defect, every parameter
    name unique and from the allowed set."""
    raw = [str(v) for k, v in part.raw_items() if k.lower() == name]
    if not raw:
        return None, {}
    raw = raw[0]
    if re.search(r"[^\x20-\x7e\t\r\n]", raw) or "=?" in raw:
        raise Refused("part_header_value_invalid")
    names = _param_names(raw)
    parsed = part[name]
    base = {re.sub(r"\*\d*\*?$", "", n) for n in names}                  # RFC 2231 `filename*=utf-8''...` is the same parameter
    if getattr(parsed, "defects", None) or len(names) != len(set(names)) or not base <= set(params_allowed) \
            or not set(required_params) <= base:
        raise Refused("part_header_defect")
    return str(parsed).split(";", 1)[0].strip().lower(), {k.lower(): v for k, v in getattr(parsed, "params", {}).items()}


def _part_ok(part, root=False, *, kind=None, **_):
    """Every part: explicit Content-Type, each part header once and allowlisted, no parser defects, and header VALUES
    pinned for the part's type. (The root's own header block was already validated name by name in `validate`.)"""
    names = [k.lower() for k, _ in part.items()]
    if "content-type" not in names:
        raise Refused("part_content_type_missing")
    if not root and (any(n not in PART_HEADERS for n in names) or len(names) != len(set(names))):
        raise Refused("part_header_not_allowed")
    if part.defects:
        raise Refused("mime_defect")
    ctype = part.get_content_type()
    if root:
        extra = {"content-disposition", "content-id", "content-transfer-encoding"} & set(names)
        if extra:
            raise Refused("part_header_not_allowed")
    if ctype.startswith("multipart/"):
        allowed = ("boundary", "type") if ctype == "multipart/related" else ("boundary",)
        _, params = _header(part, "content-type", allowed, ("boundary",))
        if ctype == "multipart/related" and params.get("type", "text/html").lower() != "text/html":
            raise Refused("part_header_defect")
        if {"content-disposition", "content-id", "content-transfer-encoding"} & set(names):
            raise Refused("part_header_not_allowed")
    elif ctype in ("text/plain", "text/html"):
        _, params = _header(part, "content-type", ("charset",), ("charset",))
        if params["charset"].lower() not in ("utf-8", "us-ascii"):
            raise Refused("part_charset_not_allowed")
        cte, _ = _header(part, "content-transfer-encoding")
        if cte is not None and cte not in TEXT_CTE:
            raise Refused("part_encoding_not_allowed")
        if {"content-disposition", "content-id"} & set(names):
            raise Refused("part_header_not_allowed")
    elif ctype == "application/pdf":
        _header(part, "content-type", ("name",))
        cte, _ = _header(part, "content-transfer-encoding")
        disposition, dparams = _header(part, "content-disposition", ("filename",), ("filename",))
        if cte != "base64" or disposition != "attachment" or "content-id" in names:
            raise Refused("part_attachment_invalid")
    elif ctype in IMAGE_OK:
        _header(part, "content-type")
        cte, _ = _header(part, "content-transfer-encoding")
        disposition, _ = _header(part, "content-disposition")
        cid = [str(v).strip() for k, v in part.raw_items() if k.lower() == "content-id"]
        if cte != "base64" or disposition != "inline" or len(cid) != 1 or not CONTENT_ID.fullmatch(cid[0]):
            raise Refused("part_image_invalid")
    else:
        raise Refused("mime_type_not_allowed")
    mv, _ = _header(part, "mime-version")
    if mv is not None and mv != "1.0":
        raise Refused("part_header_defect")


def _leaf_ok(part):
    kind = part.get_content_type()
    _part_ok(part)
    if kind in ("text/plain", "text/html"):
        try:
            part.get_content()                              # decodes the transfer encoding and charset or raises
        except Exception:
            raise Refused("part_payload_undecodable")
    elif kind == "application/pdf":
        data = part.get_payload(decode=True) or b""
        if not data.startswith(b"%PDF-"):
            raise Refused("pdf_payload_invalid")
    elif kind in IMAGE_OK:
        data = part.get_payload(decode=True) or b""
        if not data.startswith(IMAGE_MAGIC[kind]):
            raise Refused("image_payload_invalid")
    else:
        raise Refused("mime_type_not_allowed")


def _kids(part, kinds):
    if not part.is_multipart() or [p.get_content_type() for p in part.iter_parts()] != kinds:
        raise Refused("mime_shape")
    return list(part.iter_parts())


def check_tree(msg):
    """The whole MIME tree must be EXACTLY one of the structures Send produces (counterparty_mail.compose):
         alternative(text/plain, text/html)                       invitation, link-only copy
         alternative(text/plain, related(text/html, image/*))     the same with the inline brand logo
         mixed(<one of the above>, application/pdf, ...)          fully-signed copy with attachments
    Nothing else: no nested messages, no extra parts, no reordering."""
    _part_ok(msg, root=True)
    kind = msg.get_content_type()
    if kind == "multipart/mixed":
        kids = list(msg.iter_parts())
        if len(kids) < 2 or not all(k.get_content_type() == "application/pdf" for k in kids[1:]):
            raise Refused("mime_shape")
        for pdf in kids[1:]:
            _leaf_ok(pdf)
        return check_alternative(kids[0])
    return check_alternative(msg, root=True)


def check_alternative(part, root=False):
    _part_ok(part, root=root)
    if part.get_content_type() != "multipart/alternative":
        raise Refused("mime_shape")
    kinds = [p.get_content_type() for p in part.iter_parts()]
    kids = list(part.iter_parts())
    if kinds == ["text/plain", "text/html"]:
        for k in kids:
            _leaf_ok(k)
    elif kinds == ["text/plain", "multipart/related"]:
        _leaf_ok(kids[0])
        _part_ok(kids[1])
        inner = list(kids[1].iter_parts())
        if len(inner) != 2 or inner[0].get_content_type() != "text/html" or inner[1].get_content_type() not in IMAGE_OK:
            raise Refused("mime_shape")
        for k in inner:
            _leaf_ok(k)
    else:
        raise Refused("mime_shape")


def validate(raw: bytes, *, mailbox, recipient, message_id, domain):
    """Raise Refused unless this is exactly one clean message from `mailbox` to `recipient` with `message_id`."""
    if not ADDR.match(recipient or ""):
        raise Refused("recipient_invalid")
    headers = raw_headers(raw)
    names = [n for n, _ in headers]
    if any(n not in KEEP_HEADERS for n in names):
        raise Refused("header_not_allowed")
    for name in set(names):
        if names.count(name) != 1:
            raise Refused("header_duplicate_" + name)           # every top-level header exactly once
    for required in ("from", "to", "message-id", "subject", "mime-version", "content-type"):
        if required not in names:
            raise Refused("header_missing_" + required)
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
            if len(a.addresses) != 1 or not ADDR.match(a.addresses[0].addr_spec) or values["reply-to"].count("@") != 1:
                raise Refused("reply_to_invalid")
        check_tree(msg)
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
        self.d.setdefault("dsn_seen", {})
        self.d.setdefault("dsn_unmatched", {})
        if isinstance(self.d["dsn_seen"], list):          # older state files kept a bare list
            self.d["dsn_seen"] = {i: time.time() for i in self.d["dsn_seen"]}
        self.d.setdefault("gate", {"quiesced": False, "min_epoch": 0, "transition": ""})

    def save(self):
        """Crash-durable: write, fsync the file, rename, fsync the directory."""
        tmp = self.path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(self.d, f, indent=1)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.path)
        fd = os.open(os.path.dirname(os.path.abspath(self.path)), os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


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
        if not url.startswith("https://gmail.googleapis.com/"):
            raise RuntimeError("refusing a non-Gmail URL")
        return bounded_fetch(method, url, {"Authorization": "Bearer " + token, "Content-Type": "application/json"},
                             json.dumps(body).encode() if body is not None else None)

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
        digest = hashlib.sha256(raw).hexdigest()
        existing = self.st.d["messages"].get(message_id)
        if existing:
            if existing.get("sha256") != digest or existing.get("to", "").lower() != recipient.lower():
                raise Refused("message_id_reused", 409)
            if existing.get("gmail_id"):
                return {"gmail_id": existing["gmail_id"], "duplicate": True}
            raise Refused("earlier_attempt_unresolved", 409)
        gate = self.st.d["gate"]
        if gate["quiesced"]:
            raise Refused("relay_quiesced", 423)          # a restriction is in progress: nothing is sent
        epoch = p.get("mode_epoch")
        if type(epoch) is not int or epoch < gate["min_epoch"]:
            raise Refused("epoch_stale", 423)             # a dispatcher that read the mode before the last restriction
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
            return {"dry_run": True}                       # no gmail_id: Send must not record this as an acceptance
        self.st.d["messages"][message_id] = {"state": "attempting", "to": recipient, "sha256": digest, "at": self.now().isoformat()}
        self.st.d["days"][day] = self.st.d["days"].get(day, 0) + 1
        self.st.save()
        self.audit("gmail.send.attempt", sender=mailbox, message_id=message_id, to=[recipient], subj=subj)
        try:
            token = self.access_token(mailbox, [self.ap.get("scope", FULL_SCOPE)])
        except Exception as exc:
            self.audit("gmail.send.error", sender=mailbox, message_id=message_id, error=type(exc).__name__)
            raise Refused("gmail_unresolved", 502)         # state stays `attempting`: never resent
        try:
            check_mode(self.mode_file, recipient)          # FINAL outer-mode read, after every slow step, right before Gmail
        except Refused as exc:
            del self.st.d["messages"][message_id]          # nothing was submitted: the id stays retryable
            self.st.d["days"][day] = max(0, self.st.d["days"].get(day, 1) - 1)
            self.st.save()
            self.audit("relay.refused_before_submission", sender=mailbox, message_id=message_id, reason=exc.code)
            raise
        try:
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
        self.st.save()                                     # the id is durable BEFORE any further Gmail call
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

    # --- restriction gate (called by the host tool with the ADMIN bearer, never by Send) ---
    @staticmethod
    def _intent(intent):
        """Normalised compare-and-set the host tool will perform, or None when malformed."""
        if not (isinstance(intent, dict) and type(intent.get("expect_epoch")) is int and intent.get("mode") in ("off", "pilot", "open")):
            return None
        allow = intent.get("allow", [])
        if not isinstance(allow, list) or not all(isinstance(a, str) for a in allow):
            return None
        return {"mode": intent["mode"], "expect_epoch": intent["expect_epoch"],
                "allow": sorted({a.strip().lower() for a in allow if a.strip()}) if intent["mode"] == "pilot" else []}

    def quiesce(self, intent=None):
        """`intent` = {"mode", "expect_epoch", "allow"}: the exact compare-and-set this restriction will perform. It is stored
        with the transition so a later `recover` can verify THAT write committed before it reopens the relay. An identical
        re-run keeps the transition id; a DIFFERENT intent gets a new id, so a delayed resume from the earlier operation is
        refused (transition_mismatch)."""
        with self.mutex:                                   # waits for an in-flight submission to finish
            gate = self.st.d["gate"]
            norm = self._intent(intent)
            if intent is not None and norm is None:
                raise Refused("bad_intent", 400)           # malformed: never touch the gate on a request we cannot honour exactly
            if not gate["quiesced"] or (norm is not None and norm != gate.get("intent")):
                gate["quiesced"], gate["transition"] = True, uuid.uuid4().hex
            if norm is not None:
                gate["intent"] = norm
            self.st.save()
            out = {"quiesced": True, "transition": gate["transition"]}
        self.audit("relay.quiesce", sender=self.ap["mailbox"], transition=out["transition"])
        return out

    def resume(self, epoch, transition):
        """Idempotent: resuming an already-resumed gate is a no-op 200; a stale or foreign transition id is refused, and so is
        an epoch other than the recorded target (expect_epoch + 1)."""
        if type(epoch) is not int or epoch < 0 or not isinstance(transition, str):
            raise Refused("bad_request", 400)
        with self.mutex:
            gate = self.st.d["gate"]
            if not gate["quiesced"]:
                return {"quiesced": False, "min_epoch": gate["min_epoch"]}
            if not hmac.compare_digest(gate["transition"], transition):
                raise Refused("transition_mismatch", 409)
            intent = gate.get("intent")
            if intent and epoch != intent["expect_epoch"] + 1:
                raise Refused("epoch_mismatch", 409)
            gate["min_epoch"] = max(gate["min_epoch"], epoch)
            gate["quiesced"], gate["transition"] = False, ""
            gate.pop("intent", None)
            self.st.save()
        self.audit("relay.resume", sender=self.ap["mailbox"], min_epoch=epoch)
        return {"quiesced": False, "min_epoch": epoch}

    def gate_status(self):
        with self.mutex:
            g = self.st.d["gate"]
            return {"quiesced": g["quiesced"], "min_epoch": g["min_epoch"], "transition": g["transition"], "intent": g.get("intent")}

    # --- status ---
    def status(self, message_id):
        """Reads recorded state only. The mailbox scan runs on its own thread (`dsn_loop`), never on a request."""
        with self.mutex:
            rec = self.st.d["messages"].get(message_id)
            if not rec or not rec.get("gmail_id"):
                return {"state": "unknown"}
            if rec.get("bounce"):
                return {"state": "bounced", "detail": rec["bounce"], "gmail_id": rec["gmail_id"]}
            return {"state": "accepted", "gmail_id": rec["gmail_id"]}

    def dsn_senders(self):
        return tuple(x.lower() for x in self.ap.get("dsn_senders", DSN_SENDERS))

    def poll_dsn(self):
        """GET only. Scans every page of the search window (no early stop at a page that was seen before), at most
        DSN_MAX_PAGES per call: the page token is persisted so the next call resumes. Seen report ids are pruned by age.
        No lock is held while Gmail is being read. A bounce is recorded only when the report has provenance (see
        `dsn_provenance`), a FAILED block names exactly the recorded recipient, and the original Message-ID is unambiguous."""
        mailbox = self.ap["mailbox"]
        token = self.access_token(mailbox, [self.ap.get("scope", FULL_SCOPE)])
        now = time.time()
        with self.mutex:
            seen = {k: v for k, v in self.st.d["dsn_seen"].items() if now - v < DSN_SEEN_DAYS * 86400}
            unmatched = dict(self.st.d.get("dsn_unmatched", {}))
            resume = self.st.d.get("dsn_resume") or {}
        page_token = resume.get("token", "") if now - resume.get("at", 0) < DSN_RESUME_SECONDS else ""
        fresh = []
        for _ in range(DSN_MAX_PAGES):
            url = f"{API}/messages?maxResults=100&q=" + urllib.parse.quote(DSN_QUERY) + ("&pageToken=" + urllib.parse.quote(page_token) if page_token else "")
            listing = self.http("GET", url, token)
            fresh += [g["id"] for g in listing.get("messages", []) if g["id"] not in seen and g["id"] not in fresh]
            page_token = listing.get("nextPageToken", "")
            if not page_token:
                break
        hits = {}
        for gid in fresh:
            raw = self.http("GET", f"{API}/messages/{gid}?format=raw", token).get("raw", "")
            hit = parse_dsn(base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)))
            hits[gid] = hit
        with self.mutex:
            by_id = {}                                    # CURRENT state, under the lock: a message sent during the scan is matched
            for mid, rec in self.st.d["messages"].items():
                by_id[mid] = mid
                if rec.get("rfc_id"):
                    by_id[rec["rfc_id"]] = mid
            unmatched_now = {}
            for gid, hit in hits.items():
                key = by_id.get(hit["original_id"]) if hit else None
                if key is None:
                    # Not a report we can match YET (Gmail's own Message-ID may not be recorded) -> retry for a grace period, then drop.
                    first = unmatched.get(gid, now)
                    if hit and now - first < DSN_UNMATCHED_GRACE:
                        unmatched_now[gid] = first
                        continue
                    seen[gid] = now
                    continue
                seen[gid] = now
                rec = self.st.d["messages"][key]
                if rec.get("bounce") or not self.dsn_provenance(hit, rec):
                    continue
                to = rec.get("to", "").lower()
                if to in hit["failed"]:
                    rec["bounce"] = hit["failed"][to]
                    self.audit("gmail.dsn.bounce", message_id=key, detail=rec["bounce"])
            self.st.d["dsn_seen"] = seen
            self.st.d["dsn_unmatched"] = unmatched_now
            self.st.d["dsn_resume"] = {"token": page_token, "at": now} if page_token else {}
            self.st.save()

    def dsn_provenance(self, hit, rec):
        """The report must come from the provider's own bounce sender, and the returned message must be the one we sent:
        From exactly the approved mailbox, To exactly the recorded recipient."""
        if hit.get("sender") not in self.dsn_senders():
            return False
        return hit.get("orig_from") == [self.ap["mailbox"].lower()] and hit.get("orig_to") == [rec.get("to", "").lower()]


def dsn_loop(relay, every=60):
    """Background scan: off the request path, so a slow mailbox read can never delay /quiesce or /status."""
    while True:
        time.sleep(every)
        if relay.live:
            try:
                relay.poll_dsn()
            except Exception as exc:
                relay.audit("gmail.dsn.error", error=type(exc).__name__)


REASONS = {"5.1.1": "recipient address rejected", "5.1.2": "recipient domain not found", "5.1.3": "recipient address invalid",
           "5.2.1": "recipient mailbox disabled", "5.2.2": "recipient mailbox full", "5.4.1": "recipient refused",
           "5.4.4": "no route to recipient domain", "5.7.1": "rejected by recipient policy"}


def _one(block, name):
    """The single value of a report field, or None when it is absent or repeated (ambiguous)."""
    values = block.get_all(name, [])
    return str(values[0]).strip() if len(values) == 1 else None


def _addresses(msg, name):
    values = msg.get_all(name, [])
    if len(values) != 1:
        return None
    try:
        return [a.addr_spec.lower() for a in values[0].addresses]
    except Exception:
        return None


def parse_dsn(raw: bytes):
    """-> {'original_id', 'failed': {recipient: '5.x.x reason'}, 'sender', 'orig_from', 'orig_to'} for a failed-delivery
    report, else None. Only the report's DIRECT children are read (the delivery-status section and the returned-headers
    section), blocks are never merged, a repeated field (Action, Status, Final-Recipient) in a failed block or a recipient
    reported twice with different statuses makes the whole report ambiguous, and the original id must be ONE real
    Message-ID header of the returned message. `sender`, `orig_from` and `orig_to` feed the provenance check."""
    try:
        msg = email.message_from_bytes(raw, policy=policy)
    except Exception:
        return None
    if msg.get_content_type() != "multipart/report" or msg.get_param("report-type") != "delivery-status":
        return None
    kids = list(msg.iter_parts())
    status_parts = [k for k in kids if k.get_content_type() == "message/delivery-status"]
    returned = [k for k in kids if k.get_content_type() in ("message/rfc822", "text/rfc822-headers")]
    if len(status_parts) != 1 or len(returned) != 1:
        return None
    failed, outcomes = {}, {}
    for block in status_parts[0].get_payload():
        recipients = block.get_all("Final-Recipient", [])
        if not recipients:
            continue                                              # the per-message block carries no recipient
        action, recipient, status = _one(block, "Action"), _one(block, "Final-Recipient"), _one(block, "Status")
        if None in (action, recipient, status):
            return None                                           # repeated or missing field in a recipient block
        addr = recipient.split(";", 1)[-1].strip().lower()
        outcomes.setdefault(addr, set()).add((action.lower(), status))
        if len(outcomes[addr]) > 1:
            return None                                           # the same recipient reported twice with different outcomes
        if action.lower() != "failed":
            continue
        if not (ADDR.match(addr) and re.fullmatch(r"5\.\d{1,3}\.\d{1,3}", status)):
            continue
        failed[addr] = status + " " + REASONS.get(status, "delivery failed")
    body = returned[0].get_payload()
    inner = body[0] if isinstance(body, list) and body else None
    try:
        if inner is None:
            inner = email.message_from_string(str(body) + "\n\n", policy=policy)
        ids = inner.get_all("message-id", [])
        orig_from, orig_to = _addresses(inner, "from"), _addresses(inner, "to")
        sender = _addresses(msg, "from")
    except Exception:
        return None
    ids = [str(i).strip() for i in ids]
    if not failed or len(ids) != 1 or not re.fullmatch(r"<[^>\s]+>", ids[0]):
        return None
    return {"original_id": ids[0], "failed": failed, "orig_from": orig_from, "orig_to": orig_to,
            "sender": sender[0] if sender and len(sender) == 1 else None}


# ---------------- HTTP ----------------
def make_handler(relay, token, admin_token=None):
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

        def _auth(self, secret=None):
            got = self.headers.get("Authorization", "")
            if not secret or not hmac.compare_digest(got.encode(), ("Bearer " + secret).encode()):
                self._reply(401, {"error": "unauthorized"})
                return False
            return True

        def do_POST(self):
            path = urllib.parse.urlsplit(self.path).path
            if path in ("/quiesce", "/resume"):               # the host tool only: the ADMIN bearer, never Send's
                if not self._auth(admin_token):
                    return
                try:
                    n = int(self.headers.get("Content-Length", "0"))
                    if not 0 <= n <= ADMIN_MAX_BODY:
                        raise Refused("too_large", 413)   # never substituted by an empty request: the gate is not touched
                    data = json.loads(self.rfile.read(n) or b"{}")
                    if not isinstance(data, dict):
                        raise ValueError
                    return self._reply(200, relay.quiesce(data.get("intent")) if path == "/quiesce" else relay.resume(data.get("epoch"), data.get("transition")))
                except Refused as exc:
                    return self._reply(exc.status, {"error": exc.code})
                except ValueError:
                    return self._reply(400, {"error": "bad_request"})
            if not self._auth(token):
                return
            if path != "/send":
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
                out = relay.send(payload)
                self._reply(202 if out.get("dry_run") else 200, out)
            except Refused as exc:
                self._reply(exc.status, {"error": exc.code})

        def do_GET(self):
            parts = urllib.parse.urlsplit(self.path)
            if parts.path == "/gate":                         # the host tool only (ADMIN bearer)
                if not self._auth(admin_token):
                    return
                return self._reply(200, relay.gate_status())
            if not self._auth(token):
                return
            if parts.path != "/status":
                return self._reply(404, {"error": "not_found"})
            mid = urllib.parse.parse_qs(parts.query).get("message_id", [""])[0]
            self._reply(200, relay.status(mid))
    return H


class _Server(ThreadingMixIn, HTTPServer):
    daemon_threads = True                 # a slow request never queues the restriction endpoint behind it


def make_server(host, port, handler):
    return _Server((host, port), handler)


def main(argv=None):
    p = argparse.ArgumentParser(description="Sign mail relay (Send -> Gmail API as the approved mailbox).")
    p.add_argument("--bind", required=True, help="host:port (a tailnet or loopback address, never 0.0.0.0)")
    p.add_argument("--dwd-dir", required=True)
    p.add_argument("--mode-file", required=True)
    p.add_argument("--state", required=True)
    p.add_argument("--token-file", required=True)
    p.add_argument("--admin-token-file", required=True, help="a DIFFERENT secret, held by the host tool only")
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
    with open(a.admin_token_file) as f:
        admin = f.read().strip()
    if len(admin) < 32 or hmac.compare_digest(admin.encode(), token.encode()):
        raise SystemExit("admin token must be 32+ chars and differ from the send token")
    sys.path.insert(0, a.dwd_dir)
    import dwd
    relay = Relay(approval=approval, mode_file=a.mode_file, state=State(a.state), audit=dwd._audit,
                  access_token=dwd.access_token, live=a.live, max_per_day=a.max_per_day)
    dwd._audit("relay.start", sender=approval["mailbox"], live=a.live, bind=a.bind)
    print("sign-relay", "LIVE" if a.live else "dry-run", "as", approval["mailbox"], "on", a.bind, flush=True)
    threading.Thread(target=dsn_loop, args=(relay,), daemon=True).start()
    make_server(host, int(port), make_handler(relay, token, admin)).serve_forever()


if __name__ == "__main__":
    main()
