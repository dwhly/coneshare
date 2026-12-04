"""Relay tests: fakes only (no Google, no network). Run: python3 -m pytest deploy/sign-relay/test_relay.py"""
import base64
import json
import os
import sys
import threading
import urllib.request
from email.message import EmailMessage
from http.server import HTTPServer

import pytest

sys.path.insert(0, os.path.dirname(__file__))
import relay as R  # noqa: E402

MAILBOX, DOMAIN, MID = "dwhaley@amforge.com", "amforge.com", "<abc123@amforge.com>"
AP = {"mailbox": MAILBOX, "message_domain": DOMAIN, "scope": R.FULL_SCOPE}


def message(to="signer@example.test", mid=MID, frm=MAILBOX, extra=None):
    m = EmailMessage()
    m["From"], m["To"], m["Subject"], m["Message-ID"] = "Req via AmForge Sign <%s>" % frm, to, "Hello", mid
    for k, v in (extra or {}).items():
        m[k] = v
    m.set_content("hi")
    m.add_alternative("<p>hi</p>", subtype="html")
    return m.as_bytes()


def nested():
    m = EmailMessage()
    m["From"], m["To"], m["Subject"], m["Message-ID"] = "R <%s>" % MAILBOX, "signer@example.test", "Hello", MID
    m.set_content("hi")
    m.add_alternative("<p>hi</p>", subtype="html")
    inner = EmailMessage()
    inner["Subject"] = "inner"
    inner.set_content("x")
    m.add_attachment(inner)
    return m.as_bytes()


def body(raw=None, to="signer@example.test", mid=MID):
    raw = raw if raw is not None else message()
    return {"raw": base64.urlsafe_b64encode(raw).decode(), "message_id": mid, "to": [to], "mode_epoch": 1}


class Fake:
    def __init__(self):
        self.calls, self.fail = [], None

    def __call__(self, method, url, token, body=None):
        self.calls.append((method, url))
        if self.fail:
            raise self.fail
        if url.endswith("/messages/send"):
            return {"id": "gid-1"}
        if "format=metadata" in url:
            return {"payload": {"headers": [{"name": "Message-ID", "value": "<rfc-gid-1@mail.gmail.com>"}]}}
        return {}


@pytest.fixture
def env(tmp_path):
    mode = tmp_path / "mode.json"
    audit, tokens = [], []
    fake = Fake()
    def make(live=True, state="s.json", **kw):
        return R.Relay(approval=AP, mode_file=str(mode), state=R.State(str(tmp_path / state)),
                       audit=lambda ev, **k: audit.append((ev, k)), access_token=lambda s, sc: tokens.append((s, sc)) or "tok",
                       live=live, http=fake, **kw)
    class E: pass
    e = E()
    e.mode, e.audit, e.tokens, e.fake, e.make, e.tmp = mode, audit, tokens, fake, make, tmp_path
    return e


def setmode(env, mode, pilot=()):
    env.mode.write_text(json.dumps({"mode": mode, "pilot": list(pilot)}))


def refused(relay, payload, code):
    with pytest.raises(R.Refused) as e:
        relay.send(payload)
    assert e.value.code == code
    return e.value


def test_missing_or_garbage_mode_is_off(env):
    r = env.make()
    refused(r, body(), "relay_mode_off")
    env.mode.write_text("{not json")
    refused(r, body(), "relay_mode_off")
    setmode(env, "weird")
    refused(r, body(), "relay_mode_off")
    assert not env.fake.calls


def test_pilot_allowlist_and_open(env):
    r = env.make()
    setmode(env, "pilot", ["other@example.test"])
    refused(r, body(), "recipient_not_allowlisted")
    setmode(env, "pilot", ["SIGNER@example.test"])
    assert r.send(body())["gmail_id"] == "gid-1"
    setmode(env, "open")
    assert r.send(body(message(mid="<b@amforge.com>", to="x@y.test"), "x@y.test", "<b@amforge.com>"))["gmail_id"] == "gid-1"


def test_send_audited_before_the_call_and_scope_and_subject_only(env):
    setmode(env, "open")
    r = env.make()
    r.send(body())
    events = [e for e, _ in env.audit]
    assert events == ["gmail.send.attempt", "gmail.send.invite"]
    assert env.tokens == [(MAILBOX, [R.FULL_SCOPE])]
    assert all("hi" not in json.dumps(k) for _, k in env.audit)       # no body in the audit
    assert env.audit[1][1]["gmail_id"] == "gid-1"


def test_idempotent_and_uncertain_never_resend(env):
    setmode(env, "open")
    r = env.make()
    first = body()
    assert r.send(first)["gmail_id"] == "gid-1"
    again = r.send(first)
    assert again == {"gmail_id": "gid-1", "duplicate": True}
    assert sum(1 for m, u in env.fake.calls if u.endswith("/send")) == 1
    env.fake.fail = TimeoutError()
    other = "<other@amforge.com>"
    payload = body(message(mid=other), mid=other)                     # Send's boundaries are deterministic: a replay is byte-identical
    refused(r, payload, "gmail_unresolved")
    env.fake.fail = None
    assert refused(r, payload, "earlier_attempt_unresolved").status == 409
    assert sum(1 for m, u in env.fake.calls if u.endswith("/send")) == 2


@pytest.mark.parametrize("raw,code", [
    (message(frm="someone@amforge.com"), "from_not_mailbox"),
    (message(extra={"Bcc": "x@y.test"}), "header_not_allowed"),
    (message(extra={"Cc": "x@y.test"}), "header_not_allowed"),
    (message(extra={"Resent-To": "x@y.test"}), "header_not_allowed"),
    (message(extra={"X-Whatever": "1"}), "header_not_allowed"),
    (message(to="signer@example.test, b@example.test"), "to_not_exactly_recipient"),
    (message().replace(b"To: signer@example.test", b"To: =?utf-8?q?x?= <signer@example.test>"), "encoded_word_in_to"),
    (message(mid="<abc123@evil.test>"), "message_id_mismatch"),
    (message().replace(b"Hello", "Héllo".encode()), "header_not_ascii"),
    (message().replace(b"To:", b"To :"), "malformed_header_name"),
    (b"no separator at all", "no_header_body_separator"),
    (message().replace(b"Subject: Hello", b"Subject: Hello\r\nSubject: Again"), "header_duplicate_subject"),
    (message(extra={"Reply-To": "a@x.test, b@x.test"}), "reply_to_invalid"),
    (nested(), "mime_shape"),
    (message().replace(b"Content-Type: text/html", b"Content-Type: application/zip"), "mime_shape"),
    (message().replace(b"Content-Type: multipart/alternative", b"Content-Type: multipart/mixed"), "mime_shape"),
    (message().replace(b"Content-Type: text/plain; charset=\"utf-8\"", b"X-Evil: 1\r\nContent-Type: text/plain; charset=\"utf-8\""), "part_header_not_allowed"),
])
def test_validation_refuses(env, raw, code):
    setmode(env, "open")
    r = env.make()
    refused(r, body(raw), code)
    assert not env.fake.calls and not env.audit


def test_declared_recipient_must_match_header_and_be_single(env):
    setmode(env, "open")
    r = env.make()
    refused(r, body(to="elsewhere@example.test"), "to_not_exactly_recipient")
    p = body()
    p["to"] = ["a@b.test", "c@d.test"]
    refused(r, p, "bad_request")
    refused(r, {"raw": "!!!", "message_id": MID, "to": ["a@b.test"]}, "bad_request")


def test_daily_cap_and_dry_run(env):
    setmode(env, "open")
    r = env.make(max_per_day=1)
    r.send(body())
    refused(r, body(message(mid="<z@amforge.com>"), mid="<z@amforge.com>"), "daily_cap")
    dry = env.make(live=False, state='dry.json')
    out = dry.send(body(message(mid="<dry@amforge.com>"), mid="<dry@amforge.com>"))
    assert out == {"dry_run": True} and not any(u.endswith("/send") for m, u in env.fake.calls[1:])


def dsn_bytes(original, action="failed", status="5.1.1"):
    return ("From: Mail Delivery Subsystem <mailer-daemon@googlemail.com>\r\nTo: %s\r\nSubject: Delivery Status Notification (Failure)\r\n"
            "MIME-Version: 1.0\r\nContent-Type: multipart/report; report-type=delivery-status; boundary=\"B\"\r\n\r\n"
            "--B\r\nContent-Type: text/plain\r\n\r\nfailed\r\n"
            "--B\r\nContent-Type: message/delivery-status\r\n\r\nReporting-MTA: dns; googlemail.com\r\n\r\n"
            "Final-Recipient: rfc822; signer@example.test\r\nAction: %s\r\nStatus: %s\r\nDiagnostic-Code: smtp; 550 5.1.1 user unknown\r\n\r\n"
            "--B\r\nContent-Type: message/rfc822\r\n\r\nMessage-ID: %s\r\nFrom: R <%s>\r\nTo: signer@example.test\r\n\r\n\r\n--B--\r\n" % (MAILBOX, action, status, original, MAILBOX)).encode()


class Mailbox(Fake):
    def __init__(self, dsns):
        super().__init__()
        self.dsns = dsns

    def __call__(self, method, url, token, body=None):
        if method == "GET" and "/messages?maxResults" in url:
            self.calls.append((method, url))
            return {"messages": [{"id": "d%d" % i} for i in range(len(self.dsns))]}
        if method == "GET" and "format=raw" in url:
            i = int(url.split("/messages/d")[1].split("?")[0])
            return {"raw": base64.urlsafe_b64encode(self.dsns[i]).decode()}
        return super().__call__(method, url, token, body)


def test_status_accepted_then_bounced_by_original_or_gmail_message_id(env):
    setmode(env, "open")
    box = Mailbox([])
    r = R.Relay(approval=AP, mode_file=str(env.mode), state=R.State(str(env.tmp / "b.json")), audit=lambda e, **k: env.audit.append((e, k)),
                access_token=lambda s, sc: "t", live=True, http=box)
    r.send(body())
    assert r.status(MID) == {"state": "accepted", "gmail_id": "gid-1"}
    assert r.status("<never@amforge.com>") == {"state": "unknown"}
    box.dsns[:] = [dsn_bytes("<rfc-gid-1@mail.gmail.com>")]          # Gmail's own Message-ID in the report
    r.poll_dsn()
    out = r.status(MID)
    assert out["state"] == "bounced" and out["detail"].startswith("5.1.1")
    assert any(e == "gmail.dsn.bounce" for e, _ in env.audit)


def test_dsn_parser_ignores_delays_and_other_mail():
    assert R.parse_dsn(dsn_bytes(MID, action="delayed")) is None
    assert R.parse_dsn(b"From: a@b.test\r\nSubject: hi\r\n\r\nbody") is None
    assert R.parse_dsn(dsn_bytes(MID))["original_id"] == MID


def test_http_auth_routes_and_no_wildcard_bind(env):
    setmode(env, "open")
    relay = env.make()
    server = HTTPServer(("127.0.0.1", 0), R.make_handler(relay, "t" * 40, "a" * 40))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = "http://127.0.0.1:%d" % server.server_port
    def call(path, data=None, token="t" * 40):
        req = urllib.request.Request(base + path, data=json.dumps(data).encode() if data is not None else None,
                                     headers={"Authorization": "Bearer " + token} if token else {})
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())
    assert call("/send", body(), token="wrong")[0] == 401
    assert call("/send", body(), token="")[0] == 401
    assert call("/other", {})[0] == 404
    assert call("/send", body())[:2] == (200, {"gmail_id": "gid-1"})
    assert call("/status?message_id=" + MID)[1]["state"] == "accepted"
    assert call("/quiesce", {}, token="t" * 40)[0] == 401                  # Send's bearer cannot quiesce or resume
    assert call("/resume", {"epoch": 3}, token="t" * 40)[0] == 401
    assert call("/gate", token="t" * 40)[0] == 401
    q = call("/quiesce", {}, token="a" * 40)[1]
    assert q["quiesced"] is True and q["transition"]
    assert call("/gate", token="a" * 40)[1]["quiesced"] is True
    assert call("/send", body(message(mid="<q@amforge.com>"), mid="<q@amforge.com>"))[0] == 423
    assert call("/resume", {"epoch": 3, "transition": q["transition"]}, token="a" * 40)[1]["quiesced"] is False
    assert call("/resume", {"epoch": 3, "transition": "anything"}, token="a" * 40)[0] == 200      # idempotent once open
    server.shutdown()
    with pytest.raises(SystemExit):
        R.main(["--bind", "0.0.0.0:1", "--dwd-dir", "/x", "--mode-file", "m", "--state", "s", "--token-file", "t", "--admin-token-file", "a"])


def test_no_send_path_in_dwd_and_only_two_imports():
    src = open(os.path.join(os.path.dirname(__file__), "relay.py")).read()
    import re
    assert set(re.findall(r"dwd\.(\w+)", src)) - {"py"} == {"_audit", "access_token"}


def test_reused_message_id_with_different_payload_or_recipient_is_refused(env):
    setmode(env, "open")
    r = env.make()
    r.send(body())
    other = message(to="other@example.test")
    refused(r, body(other, "other@example.test"), "message_id_reused")
    changed = message().replace(b"Hello", b"Hullo")
    refused(r, body(changed), "message_id_reused")
    assert sum(1 for m, u in env.fake.calls if u.endswith("/send")) == 1


def test_quiesce_blocks_every_send_until_resume_and_stale_epochs_are_refused(env):
    setmode(env, "open")
    r = env.make()
    first = r.quiesce()
    assert r.quiesce()["transition"] == first["transition"]            # a tool re-run keeps the same transition id
    assert refused(r, body(), "relay_quiesced").status == 423
    with pytest.raises(R.Refused) as e:
        r.resume(5, "not-the-transition")
    assert e.value.code == "transition_mismatch" and r.gate_status()["quiesced"]
    q = r.quiesce()
    r.resume(5, q['transition'])
    assert refused(r, body(), "epoch_stale").status == 423          # a dispatcher that read the mode at epoch 1
    p = body()
    p["mode_epoch"] = 5
    assert r.send(p)["gmail_id"] == "gid-1"
    bad = body(message(mid="<n@amforge.com>"), mid="<n@amforge.com>")
    bad["mode_epoch"] = "5"
    assert refused(r, bad, "epoch_stale")


def test_quiesce_waits_for_an_in_flight_submission(env):
    import threading
    setmode(env, "open")
    r = env.make()
    entered, release, order = threading.Event(), threading.Event(), []
    real = env.fake.__call__
    def slow(method, url, token, body=None):
        if url.endswith("/send"):
            entered.set()
            release.wait(5)
        return real(method, url, token, body)
    r.http = slow
    t1 = threading.Thread(target=lambda: (r.send(body()), order.append("sent")))
    t1.start()
    entered.wait(5)
    t2 = threading.Thread(target=lambda: (r.quiesce(), order.append("quiesced")))
    t2.start()
    t2.join(0.3)
    assert order == []                                               # quiesce is blocked behind the submission
    release.set()
    t1.join(5)
    t2.join(5)
    assert order == ["sent", "quiesced"]


def test_gmail_id_is_durable_before_the_metadata_call(env):
    setmode(env, "open")
    r = env.make()
    real = env.fake.__call__
    def boom(method, url, token, body=None):
        if "format=metadata" in url:
            raise RuntimeError("lost")
        return real(method, url, token, body)
    r.http = boom
    assert r.send(body())["gmail_id"] == "gid-1"
    saved = json.load(open(str(env.tmp / "s.json")))
    assert saved["messages"][MID]["gmail_id"] == "gid-1"
    assert r.status(MID) == {"state": "accepted", "gmail_id": "gid-1"}


def test_dsn_for_another_recipient_or_ambiguous_original_never_marks_a_bounce(env):
    setmode(env, "open")
    box = Mailbox([dsn_bytes(MID).replace(b"signer@example.test", b"someone-else@example.test")])
    r = R.Relay(approval=AP, mode_file=str(env.mode), state=R.State(str(env.tmp / "d.json")), audit=lambda e, **k: env.audit.append((e, k)),
                access_token=lambda s, sc: "t", live=True, http=box)
    r.send(body())
    r.poll_dsn()
    assert r.status(MID)["state"] == "accepted"
    assert R.parse_dsn(dsn_bytes(MID).replace(b"Message-ID: " + MID.encode() + b"\r\nFrom: R", b"Message-ID: <a@x>\r\nMessage-ID: <b@x>\r\nFrom: R")) is None


def test_dsn_detail_is_normalised_not_remote_text(env):
    parsed = R.parse_dsn(dsn_bytes(MID))
    assert parsed["failed"]["signer@example.test"] == "5.1.1 recipient address rejected"
    assert "user unknown" not in json.dumps(parsed)


def test_dsn_listing_is_paginated(env):
    setmode(env, "open")
    pages = {"": {"messages": [{"id": "d0"}], "nextPageToken": "p2"}, "p2": {"messages": [{"id": "d1"}]}}
    box = Mailbox([b"From: a@b.test\r\n\r\nx", dsn_bytes(MID)])
    base = box.__call__
    def paged(method, url, token, body=None):
        if method == "GET" and "/messages?maxResults" in url:
            return pages["p2" if "pageToken=p2" in url else ""]
        return base(method, url, token, body)
    r = R.Relay(approval=AP, mode_file=str(env.mode), state=R.State(str(env.tmp / "p.json")), audit=lambda e, **k: None,
                access_token=lambda s, sc: "t", live=True, http=paged)
    r.send(body())
    r.poll_dsn()
    assert r.status(MID)["state"] == "bounced"


def related_with_logo_and_pdf(pdf=b"%PDF-1.4 test", pdf_subtype="pdf", image_subtype="png"):
    m = EmailMessage()
    m["From"], m["To"], m["Subject"], m["Message-ID"] = "R <%s>" % MAILBOX, "signer@example.test", "Hello", MID
    m.set_content("hi")
    m.add_alternative("<p>hi</p>", subtype="html")
    m.get_payload()[1].add_related(b"\x89PNG\r\n\x1a\n" + b"x" * 20, "image", image_subtype, cid="<logo@fleet>", disposition="inline")
    m.add_attachment(pdf, maintype="application", subtype=pdf_subtype, filename="x.pdf")
    return m.as_bytes()


def test_the_three_shapes_send_produces_are_accepted():
    for raw in (message(), related_with_logo_and_pdf()):
        R.validate(raw, mailbox=MAILBOX, recipient="signer@example.test", message_id=MID, domain=DOMAIN)


def test_shape_violations_are_refused():
    for bad, code in [(related_with_logo_and_pdf(pdf=b"JUNK"), "pdf_payload_invalid"),
                      (related_with_logo_and_pdf(pdf_subtype="zip"), "mime_shape"),
                      (related_with_logo_and_pdf(image_subtype="svg+xml"), "mime_shape")]:
        with pytest.raises(R.Refused) as e:
            R.validate(bad, mailbox=MAILBOX, recipient="signer@example.test", message_id=MID, domain=DOMAIN)
        assert e.value.code == code


def test_dsn_with_body_text_message_id_and_split_scopes_is_not_a_hit():
    forged = dsn_bytes(MID).replace(b"failed\r\n--B", b"failed Message-ID: <fake@amforge.com>\r\n--B", 1)
    assert R.parse_dsn(forged)["original_id"] == MID                      # a Message-ID in the human text part is never read
    two = dsn_bytes(MID).replace(b"--B--", b"--B\r\nContent-Type: text/rfc822-headers\r\n\r\nMessage-ID: <other@amforge.com>\r\n\r\n--B--")
    assert R.parse_dsn(two) is None                                       # two returned-header sections are ambiguous


def test_quiesce_records_the_intent_and_resume_clears_it(env):
    r = env.make()
    q = r.quiesce({"mode": "off", "expect_epoch": 4})
    assert r.gate_status()["intent"] == {"mode": "off", "expect_epoch": 4, "allow": []}
    assert r.quiesce({"mode": "off", "expect_epoch": 4})["transition"] == q["transition"]    # an identical re-run keeps the id
    r.resume(5, q["transition"])
    assert r.gate_status()["intent"] is None
    q2 = r.quiesce({"mode": "off", "expect_epoch": 7})
    with pytest.raises(R.Refused) as e:                                              # a malformed intent never touches the gate
        r.quiesce({"mode": "bogus", "expect_epoch": "x"})
    assert e.value.code == "bad_intent" and e.value.status == 400
    assert r.gate_status()["transition"] == q2["transition"] and r.gate_status()["intent"]["expect_epoch"] == 7


def test_a_changed_intent_rotates_the_transition_so_a_delayed_resume_is_refused(env):
    r = env.make()
    first = r.quiesce({"mode": "pilot", "expect_epoch": 1, "allow": ["B@x.test", "a@x.test"]})
    assert r.gate_status()["intent"]["allow"] == ["a@x.test", "b@x.test"]          # normalised: lower-case, sorted
    second = r.quiesce({"mode": "pilot", "expect_epoch": 2, "allow": ["a@x.test"]})
    assert second["transition"] != first["transition"]
    with pytest.raises(R.Refused) as e:                                             # the first operation's delayed resume
        r.resume(2, first["transition"])
    assert e.value.code == "transition_mismatch" and r.gate_status()["quiesced"]
    other = r.quiesce({"mode": "pilot", "expect_epoch": 2, "allow": ["z@x.test"]})   # same epoch, different list: also a new transition
    assert other["transition"] != second["transition"]


def test_resume_must_carry_the_recorded_target_epoch(env):
    r = env.make()
    q = r.quiesce({"mode": "off", "expect_epoch": 4})
    with pytest.raises(R.Refused) as e:
        r.resume(9, q["transition"])                                                # not expect_epoch + 1
    assert e.value.code == "epoch_mismatch" and r.gate_status()["quiesced"] and r.gate_status()["min_epoch"] != 9
    r.resume(5, q["transition"])
    assert not r.gate_status()["quiesced"]


def test_an_oversized_admin_request_is_refused_with_413_and_never_changes_the_gate(env):
    r = env.make()
    server = HTTPServer(("127.0.0.1", 0), R.make_handler(r, "t" * 40, "a" * 40))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = "http://127.0.0.1:%d" % server.server_port

    def call(path, data):
        req = urllib.request.Request(base + path, data=json.dumps(data).encode(), headers={"Authorization": "Bearer " + "a" * 40})
        try:
            with urllib.request.urlopen(req) as resp:
                return resp.status, json.loads(resp.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())
    try:
        first = call("/quiesce", {"intent": {"mode": "off", "expect_epoch": 1}})[1]
        mails = ["signer-%03d@north-america.signing.example.test" % i for i in range(100)]
        big = {"intent": {"mode": "pilot", "expect_epoch": 2, "allow": mails}}
        assert len(json.dumps(big)) > 4096
        code, second = call("/quiesce", big)                                   # a 100-address pilot list is a legitimate request
        assert code == 200 and second["transition"] != first["transition"]
        assert call("/resume", {"epoch": 2, "transition": first["transition"]})[0] == 409
        code, _ = call("/quiesce", {"intent": {"mode": "pilot", "expect_epoch": 3, "allow": ["x" * 70000]}})
        assert code == 413                                                    # over the limit: refused, never silently emptied
        gate = r.gate_status()
        assert gate["transition"] == second["transition"] and gate["intent"]["expect_epoch"] == 2
        assert call("/quiesce", {"intent": {"mode": "bogus", "expect_epoch": "x"}})[0] == 400
        assert r.gate_status()["transition"] == second["transition"]
    finally:
        server.shutdown()


# ---------------------------------------------------------------- go-live G2 round-3 carried items 3, 4, 6, 8 (failing-first)
import socket
import time

SIGNER = "signer@example.test"


def test_outer_mode_restriction_during_token_acquisition_stops_the_submission(env):
    """Item 3: the relay's own mode file narrowed after the first read but before Gmail is called."""
    setmode(env, "open")
    r = env.make()
    def token(sub, scopes):
        setmode(env, "off")                                             # the owner switches the outer mode off mid-request
        return "tok"
    r.access_token = token
    refused(r, body(), "relay_mode_off")
    assert not [c for c in env.fake.calls if c[1].endswith("/messages/send")]          # nothing reached Gmail
    assert MID not in r.st.d["messages"] and r.st.d["days"].get(r.now().strftime("%Y-%m-%d"), 0) == 0   # definitely not sent: retryable
    assert any(e == "relay.refused_before_submission" for e, _ in env.audit)
    setmode(env, "open")
    r.access_token = lambda s, sc: "tok"
    assert r.send(body())["gmail_id"] == "gid-1"                         # the same message id may be retried


def test_pilot_narrowing_during_token_acquisition_stops_the_submission(env):
    setmode(env, "pilot", [SIGNER])
    r = env.make()
    r.access_token = lambda s, sc: (setmode(env, "pilot", ["someone-else@example.test"]), "tok")[1]
    refused(r, body(), "recipient_not_allowlisted")
    assert not env.fake.calls


def test_bounded_fetch_has_an_end_to_end_deadline_and_closes_the_socket():
    """Item 4: a provider that accepts and then stalls (or trickles) cannot outlive the deadline."""
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    seen = {}
    def serve():
        c, _ = srv.accept()
        c.settimeout(5)
        try:
            c.recv(65536)
            while True:                                                 # trickle one byte at a time: per-operation timeouts never fire
                c.sendall(b"H")
                time.sleep(0.1)
        except OSError:
            seen["closed"] = True
    import threading
    t = threading.Thread(target=serve, daemon=True)
    t.start()
    started = time.monotonic()
    with pytest.raises(TimeoutError):
        R.bounded_fetch("POST", "http://127.0.0.1:%d/x" % srv.getsockname()[1], {}, b"{}", total=0.6)
    assert time.monotonic() - started < 3
    t.join(3)
    assert seen.get("closed")                                           # the transport was torn down, not left running


def test_bounded_fetch_maps_http_errors_and_refuses_redirects_and_foreign_urls():
    import http.server
    class H(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a): pass
        def do_GET(self):
            code = 302 if self.path == "/r" else 404
            self.send_response(code); self.send_header("Location", "http://127.0.0.1:1/"); self.send_header("Content-Length", "2"); self.end_headers(); self.wfile.write(b"{}")
    srv = http.server.HTTPServer(("127.0.0.1", 0), H)
    import threading
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = "http://127.0.0.1:%d" % srv.server_port
    for path, code in (("/r", 302), ("/x", 404)):
        with pytest.raises(urllib.error.HTTPError) as e:
            R.bounded_fetch("GET", base + path, {}, None, total=3)
        assert e.value.code == code
    srv.shutdown()


def test_status_never_scans_the_mailbox_on_the_request_path(env):
    setmode(env, "open")
    box = Mailbox([])
    r = R.Relay(approval=AP, mode_file=str(env.mode), state=R.State(str(env.tmp / "n.json")), audit=lambda e, **k: None,
                access_token=lambda s, sc: "t", live=True, http=box)
    r.send(body())
    box.calls.clear()
    r.last_dsn = 0
    assert r.status(MID)["state"] == "accepted"
    assert not [c for c in box.calls if "maxResults" in c[1]]


def test_a_stalled_mailbox_scan_does_not_delay_the_restriction_endpoint(env):
    import threading
    setmode(env, "open")
    gate, entered = threading.Event(), threading.Event()
    box = Mailbox([])
    def stalled(method, url, token, body=None):
        if "maxResults" in url:
            entered.set()
            gate.wait(10)
        return box(method, url, token, body)
    r = R.Relay(approval=AP, mode_file=str(env.mode), state=R.State(str(env.tmp / "q.json")), audit=lambda e, **k: None,
                access_token=lambda s, sc: "t", live=True, http=stalled)
    r.send(body())
    t = threading.Thread(target=r.poll_dsn, daemon=True)
    t.start()
    assert entered.wait(5)
    started = time.monotonic()
    assert r.quiesce()["quiesced"] is True
    assert r.status(MID)["state"] == "accepted"
    assert time.monotonic() - started < 1.0                              # the scan holds no lock while it waits on Gmail
    gate.set()
    t.join(5)


def test_the_server_is_threaded_so_a_slow_request_cannot_queue_the_restriction_endpoint():
    import socketserver
    srv = R.make_server("127.0.0.1", 0, object)
    try:
        assert isinstance(srv, socketserver.ThreadingMixIn) and srv.daemon_threads
    finally:
        srv.server_close()


def part_replace(raw, old, new, count=1):
    assert old in raw, old
    return raw.replace(old, new, count)


def check_refused(raw, code=None):
    with pytest.raises(R.Refused) as e:
        R.validate(raw, mailbox=MAILBOX, recipient=SIGNER, message_id=MID, domain=DOMAIN)
    if code:
        assert e.value.code == code
    return e.value.code


def test_part_headers_and_encodings_are_pinned_per_part_type():
    """Item 6: ambiguous part headers, encodings, dispositions and image payloads."""
    good = related_with_logo_and_pdf()
    R.validate(good, mailbox=MAILBOX, recipient=SIGNER, message_id=MID, domain=DOMAIN)
    plain = message()
    # text parts: charset only; known transfer encodings only; no disposition or content-id
    check_refused(part_replace(plain, b'charset="utf-8"', b'charset="utf-7"'))
    check_refused(part_replace(plain, b'charset="utf-8"', b'charset="utf-8"; format=flowed'))
    check_refused(part_replace(plain, b"Content-Type: text/plain", b"Content-Disposition: attachment\nContent-Type: text/plain"))
    check_refused(part_replace(plain, b"Content-Type: text/plain", b"Content-ID: <x@y>\nContent-Type: text/plain"))
    check_refused(part_replace(plain, b"Content-Transfer-Encoding: 7bit", b"Content-Transfer-Encoding: x-uuencode"))
    # a header value with a parse defect (duplicate parameter / unterminated quote)
    check_refused(part_replace(plain, b'charset="utf-8"', b'charset="utf-8"; charset="ascii"'))
    check_refused(part_replace(plain, b'charset="utf-8"', b'charset="utf-8'))
    # encoded words and non-ASCII in part header values
    check_refused(part_replace(plain, b"Content-Type: text/plain", b"X-Part: =?utf-8?q?x?=\nContent-Type: text/plain"))
    # pdf: base64 + attachment disposition with a filename, nothing else
    check_refused(part_replace(good, b"Content-Transfer-Encoding: base64\nContent-Disposition: attachment", b"Content-Transfer-Encoding: 7bit\nContent-Disposition: attachment"))
    check_refused(part_replace(good, b"Content-Type: application/pdf", b"Content-Type: application/pdf; x=1"))
    check_refused(part_replace(good, b"Content-Disposition: attachment", b"Content-Disposition: inline"))
    check_refused(part_replace(good, b"Content-Disposition: attachment", b"Content-Disposition: attachment; size=9"))
    # image: inline with a content-id; payload must carry the declared type's magic
    check_refused(part_replace(good, b"Content-Disposition: inline", b"Content-Disposition: attachment"))
    check_refused(part_replace(good, b"Content-ID: <logo@fleet>", b"X-Id: <logo@fleet>"))
    check_refused(related_with_logo_and_pdf(image_subtype="jpeg"), "image_payload_invalid")      # PNG bytes labelled JPEG
    check_refused(part_replace(good, b"iVBORw0KGgp4eHh4eHh4eHh4eHh4eHh4eHh4eA==", base64.b64encode(b"NOTANIMAGE" * 3)), "image_payload_invalid")


def relay_over(env, http, name):
    return R.Relay(approval=AP, mode_file=str(env.mode), state=R.State(str(env.tmp / name)), audit=lambda e, **k: env.audit.append((e, k)),
                   access_token=lambda s, sc: "t", live=True, http=http)


def test_a_new_report_beyond_an_already_seen_page_is_still_found(env):
    """Item 8: the scan no longer stops at the first all-seen page."""
    setmode(env, "open")
    seen_page = [{"id": "s%d" % i} for i in range(100)]
    pages = {"": {"messages": seen_page, "nextPageToken": "p2"}, "p2": {"messages": [{"id": "dNEW"}]}}
    base = Mailbox([])
    def paged(method, url, token, body=None):
        if method == "GET" and "/messages?maxResults" in url:
            return pages["p2" if "pageToken=p2" in url else ""]
        if method == "GET" and "format=raw" in url and "/messages/dNEW" in url:
            return {"raw": base64.urlsafe_b64encode(dsn_bytes(MID)).decode()}
        if method == "GET" and "format=raw" in url:
            return {"raw": base64.urlsafe_b64encode(b"From: a@b.test\r\n\r\nx").decode()}
        return base(method, url, token, body)
    r = relay_over(env, paged, "beyond.json")
    r.send(body())
    r.st.d["dsn_seen"] = {i["id"]: time.time() for i in seen_page}
    r.poll_dsn()
    assert r.status(MID)["state"] == "bounced"


def test_seen_reports_are_pruned_by_age_not_by_a_count_that_forgets_recent_ones(env):
    setmode(env, "open")
    r = relay_over(env, Mailbox([]), "age.json")
    now = time.time()
    r.st.d["dsn_seen"] = {"old": now - 10 * 86400, **{"n%d" % i: now - 5 for i in range(1500)}}
    r.poll_dsn()
    assert "old" not in r.st.d["dsn_seen"] and len(r.st.d["dsn_seen"]) == 1500


def test_scan_progress_is_bounded_and_resumable(env):
    setmode(env, "open")
    urls = []
    def endless(method, url, token, body=None):
        if method == "GET" and "/messages?maxResults" in url:
            urls.append(url)
            n = len(urls)
            return {"messages": [{"id": "p%d-%d" % (n, i)} for i in range(2)], "nextPageToken": "tok%d" % n}
        if "format=raw" in url:
            return {"raw": base64.urlsafe_b64encode(b"From: a@b.test\r\n\r\nx").decode()}
        return {}
    old = R.DSN_MAX_PAGES
    R.DSN_MAX_PAGES = 3
    try:
        r = relay_over(env, endless, "resume.json")
        r.poll_dsn()
        assert len(urls) == 3 and r.st.d["dsn_resume"]["token"] == "tok3"
        r.poll_dsn()
        assert "pageToken=tok3" in urls[3]                                 # continues where it stopped
    finally:
        R.DSN_MAX_PAGES = old


@pytest.mark.parametrize("old,new", [
    (b"Action: failed\r\n", b"Action: failed\r\nAction: delayed\r\n"),
    (b"Status: 5.1.1\r\n", b"Status: 5.1.1\r\nStatus: 4.2.2\r\n"),
    (b"Final-Recipient: rfc822; signer@example.test\r\n", b"Final-Recipient: rfc822; signer@example.test\r\nFinal-Recipient: rfc822; other@example.test\r\n"),
])
def test_repeated_report_fields_make_the_report_ambiguous(old, new):
    assert R.parse_dsn(dsn_bytes(MID)) is not None
    assert R.parse_dsn(dsn_bytes(MID).replace(old, new, 1)) is None


def test_the_same_recipient_failed_twice_with_different_statuses_is_ambiguous():
    two = dsn_bytes(MID).replace(b"--B\r\nContent-Type: message/rfc822", b"Final-Recipient: rfc822; signer@example.test\r\nAction: failed\r\nStatus: 5.2.2\r\n\r\n--B\r\nContent-Type: message/rfc822", 1)
    assert R.parse_dsn(two) is None


@pytest.mark.parametrize("mutate", [
    lambda raw: raw.replace(b"From: Mail Delivery Subsystem <mailer-daemon@googlemail.com>", b"From: Mail Delivery Subsystem <mailer-daemon@evil.test>"),
    lambda raw: raw.replace(b"From: R <dwhaley@amforge.com>", b"From: R <someone@else.test>"),
    lambda raw: raw.replace(b"To: signer@example.test\r\n\r\n\r\n--B--", b"To: other@example.test\r\n\r\n\r\n--B--"),
])
def test_a_report_without_provenance_never_marks_a_bounce(env, mutate):
    setmode(env, "open")
    box = Mailbox([mutate(dsn_bytes(MID))])
    r = relay_over(env, box, "prov.json")
    r.send(body())
    r.poll_dsn()
    assert r.status(MID)["state"] == "accepted"


# ---------------------------------------------------------------- round 7 findings (failing-first)
def _trickle_body_server(head=b"HTTP/1.0 200 OK\r\nContent-Type: application/json\r\n\r\n"):
    """HTTP/1.0 (connection-close framing): the response body trickles forever. http.client drops its own socket reference
    after the headers, so a watchdog that looks at `conn.sock` would go blind exactly here."""
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    seen = {}
    def serve():
        c, _ = srv.accept()
        c.settimeout(5)
        try:
            c.recv(65536)
            c.sendall(head)
            for _ in range(100):                                          # at most ~5 s, so a missing deadline fails instead of hanging
                c.sendall(b" ")
                time.sleep(0.05)
            c.close()
        except OSError:
            seen["closed"] = True
    import threading
    t = threading.Thread(target=serve, daemon=True)
    t.start()
    return srv, t, seen


def test_a_trickling_connection_close_body_cannot_outlive_the_deadline():
    srv, t, seen = _trickle_body_server()
    started = time.monotonic()
    with pytest.raises(TimeoutError):
        R.bounded_fetch("GET", "http://127.0.0.1:%d/x" % srv.getsockname()[1], {}, None, total=0.5)
    assert time.monotonic() - started < 3
    t.join(3)
    assert seen.get("closed")


def test_a_bounce_for_a_message_sent_during_the_scan_is_matched_not_lost(env):
    """Finding: matching used a snapshot taken before the network reads; the bounce was marked seen and never matched."""
    setmode(env, "open")
    box = Mailbox([dsn_bytes("<rfc-gid-1@mail.gmail.com>")])
    r = relay_over(env, box, "race.json")
    def listing_then_send(method, url, token, body=None):
        if method == "GET" and "/messages?maxResults" in url and not r.st.d["messages"]:
            r.st.d["messages"][MID] = {"state": "sent", "to": SIGNER, "sha256": "x", "gmail_id": "gid-1", "rfc_id": "<rfc-gid-1@mail.gmail.com>"}
        return box(method, url, token, body)
    r.http = listing_then_send
    r.poll_dsn()
    assert r.status(MID)["state"] == "bounced"


def test_a_report_whose_message_is_not_yet_known_is_retried_for_a_grace_period(env):
    setmode(env, "open")
    box = Mailbox([dsn_bytes("<rfc-gid-1@mail.gmail.com>")])
    r = relay_over(env, box, "grace.json")
    r.send(body())
    del r.st.d["messages"][MID]["rfc_id"]                                 # the metadata call has not recorded Gmail's Message-ID yet
    r.poll_dsn()
    assert r.status(MID)["state"] == "accepted"
    r.st.d["messages"][MID]["rfc_id"] = "<rfc-gid-1@mail.gmail.com>"       # now it has
    r.poll_dsn()
    assert r.status(MID)["state"] == "bounced"


def test_an_unmatched_report_is_dropped_after_the_grace_period(env):
    setmode(env, "open")
    box = Mailbox([dsn_bytes("<someone-elses@mail.gmail.com>")])
    r = relay_over(env, box, "drop.json")
    r.poll_dsn()
    assert "d0" in r.st.d["dsn_unmatched"] and "d0" not in r.st.d["dsn_seen"]
    r.st.d["dsn_unmatched"]["d0"] = time.time() - 3600
    r.poll_dsn()
    assert "d0" in r.st.d["dsn_seen"] and "d0" not in r.st.d["dsn_unmatched"]


def test_a_failed_block_contradicted_by_a_delivered_block_for_the_same_recipient_is_ambiguous():
    both = dsn_bytes(MID).replace(b"--B\r\nContent-Type: message/rfc822", b"Final-Recipient: rfc822; signer@example.test\r\nAction: delivered\r\nStatus: 2.0.0\r\n\r\n--B\r\nContent-Type: message/rfc822", 1)
    assert R.parse_dsn(both) is None
    other = dsn_bytes(MID).replace(b"--B\r\nContent-Type: message/rfc822", b"Final-Recipient: rfc822; other@example.test\r\nAction: delivered\r\nStatus: 2.0.0\r\n\r\n--B\r\nContent-Type: message/rfc822", 1)
    assert R.parse_dsn(other)["failed"].keys() == {"signer@example.test"}      # a DIFFERENT recipient delivered: not a contradiction
