#!/usr/bin/env python3
"""Edge probe for the public recipient origin (go-live EDD D4). Unix socket (listener tests) or the public URL.

  edge_probe_public.py --unix /run/fleet-sign-public/nginx.sock --host sign.amforge.com [--echo]
  edge_probe_public.py --url https://sign-preview.amforge.com

Every case names its EXACT expected status. A transport failure is a failure. The public mode needs a successful positive
control (`/s/access` 200) before any deny result counts. `--echo` (a stub upstream reflecting the headers it received)
adds ingress-forgery, duplicate-header and positive-route cases. Prints no secrets; exit status non-zero on any failure.
"""
import argparse
import http.client
import json
import os
import socket
import ssl
import sys
import urllib.parse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from routes import ALLOWED_SAMPLES, DENIED_SAMPLES  # noqa: E402

VECTORS = ["/s/%2e%2e/admin", "/s/%2Fadmin", "/assets/../admin/", "/assets/./x.js", "//admin/", "/s//" + "A" * 43,
           "/s/access;x=1", "/api/trpc/a%2fb", "/s/" + "A" * 43 + "%00", "/sign/x\\y", "/ASSETS/x.js", "/S/access",
           "/s/access/..", "/s/access/.", "/s/acces%73", "/admin/../s/access", "/s/./access", "/sign/../s/access",
           "/api/files/token/t;v=1/envelopeItem/i", "/api/files/token/t\\x/envelopeItem/i"]
# Independent vectors for the guards in the listener's raw-path rule. Percent, dot segments, `;` and backslash are each OBSERVABLE: the
# file routes' `[^/]+` segments would project them. `//` is redundant (no projection regex can match it).
HARDENING = (("referrer-policy", None), ("x-content-type-options", "nosniff"), ("x-frame-options", "DENY"),
             ("strict-transport-security", "max-age=31536000"))
FORGED = {"X-Forwarded-For": "6.6.6.6", "X-Forwarded-Host": "evil", "Forwarded": "for=6.6.6.6", "X-Real-IP": "6.6.6.6",
          "True-Client-IP": "6.6.6.6", "X-Fleet-Proxy-Key": "forged", "X-Fleet-Recipient-Listener": "0"}


class UnixConn(http.client.HTTPConnection):
    def __init__(self, path, timeout=10):
        super().__init__("localhost", timeout=timeout)
        self.path = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.path)


def make(args):
    def do(method, path, headers=None, body=None):
        h = {"Host": args.host}
        if args.unix:
            h["CF-Connecting-IP"] = "203.0.113.9"
        h.update(headers or {})
        if args.unix:
            conn = UnixConn(args.unix)
        else:
            u = urllib.parse.urlsplit(args.url)
            conn = http.client.HTTPSConnection(u.hostname, u.port or 443, timeout=15, context=ssl.create_default_context())
        conn.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
        for k, v in h.items():
            if v is not None:
                conn.putheader(k, v)
        conn.putheader("Content-Length", str(len(body or b"")))
        conn.endheaders(body or b"")
        r = conn.getresponse()
        data = r.read(65536)
        out = (r.status, r.getheaders(), data)
        conn.close()
        return out
    return do


def raw_exchange(sock_path, payload):
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(10)
    s.connect(sock_path)
    s.sendall(payload)
    data = b""
    while b"\r\n\r\n" not in data:
        chunk = s.recv(65536)
        if not chunk:
            break
        data += chunk
    s.close()
    head, _, rest = data.partition(b"\r\n\r\n")
    return int(head.split(b" ", 2)[1]), rest


def header_values(headers, name):
    return [v for k, v in headers if k.lower() == name]


def raw_exchange_all(sock_path, payload):
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(10)
    s.connect(sock_path)
    s.sendall(payload)
    data = b""
    while True:
        chunk = s.recv(65536)
        if not chunk:
            break
        data += chunk
    s.close()
    head, _, rest = data.partition(b"\r\n\r\n")
    return int(head.split(b" ", 2)[1]), rest


def run(args):
    do = make(args)
    fails = []

    def expect(label, ok, detail=""):
        print(("PASS " if ok else "FAIL ") + label + ("" if ok else "  [" + detail + "]"))
        if not ok:
            fails.append(label)

    def call(label, want, method, path, **kw):
        try:
            status, headers, body = do(method, path, **kw)
        except Exception as exc:                       # a transport failure is a failure, never a pass
            expect(label, False, "transport " + type(exc).__name__)
            return None, [], b""
        expect(label, status in want, f"status {status}, wanted {sorted(want)}")
        return status, headers, body

    def hardening(route, headers, referrer):
        """Exactly one of each hardening header, with its exact value, on this route (one label per route and header)."""
        for name, value in HARDENING:
            want = referrer if name == "referrer-policy" else value
            got = header_values(headers, name)
            expect("%s: exactly one %s = %s" % (route, name, want), got == [want], str(got))

    if args.url:
        status, _, _ = call("public positive control GET /s/access", {200}, "GET", "/s/access")
        if status != 200:
            print("RESULT FAIL (no positive control: nothing below counts)")
            return 1
    deny = {404} if args.unix else {404}
    for path in DENIED_SAMPLES:
        call("deny GET " + path, deny, "GET", path)
    for path in VECTORS:
        call("vector " + path, {400, 404}, "GET", path)
    for method in ("HEAD", "OPTIONS", "PUT", "DELETE", "PATCH"):
        call("method " + method, {405} if args.unix else {404, 405}, method, "/s/access")
    if args.unix:
        query = "input=%7B%22json%22%3A%7B%22token%22%3A%22x%22%7D%7D"
        status, hdrs, body = call("encoded query is allowed (tRPC input)", {200} if args.echo else {200, 403, 404, 400, 401}, "GET",
                                  "/api/trpc/envelope.signingStatus?" + query)
        if args.echo and status == 200:
            expect("encoded query reaches Send unchanged", json.loads(body).get("path", "").endswith("?" + query), body[:200].decode(errors="replace"))
            hardening("JSON route", hdrs, "no-referrer")
            s2, h2, _ = do("GET", "/api/files/token/t/envelopeItem/i")
            expect("PDF route: reached Send", s2 == 200, str(s2))
            hardening("PDF route", h2, "no-referrer")
        call("wrong Host -> 421", {421}, "GET", "/s/access", headers={"Host": "evil.example"})
        call("missing CF-Connecting-IP -> 400", {400}, "GET", "/s/access", headers={"CF-Connecting-IP": None})
        status, _ = raw_exchange(args.unix, b"GET /s/access HTTP/1.1\r\nHost: " + args.host.encode() + b"\r\nCF-Connecting-IP: 203.0.113.9\r\nCF-Connecting-IP: 198.51.100.1\r\n\r\n")
        expect("duplicate CF-Connecting-IP lines -> 400", status == 400, str(status))
        for bad in ("1.2.3.4, 5.6.7.8", "not-an-ip", "1.2.3.4:80", "999.1.1.1", "1.2.3", "::::::::::", ""):
            call("bad CF-Connecting-IP %r -> 400" % bad, {400}, "GET", "/s/access", headers={"CF-Connecting-IP": bad})
        call(">1 MiB body -> 413", {413}, "POST", "/s/access", body=b"x" * (1024 * 1024 + 1), headers={"Content-Type": "application/json"})
        if args.echo:
            call("exactly 1 MiB body is accepted", {200}, "POST", "/s/access", body=b"x" * (1024 * 1024), headers={"Content-Type": "application/json"})
        host = args.host.encode()
        status, _ = raw_exchange(args.unix, b"GET /s/access HTTP/1.1\r\nHost: " + host + b"\r\nHost: evil.example\r\nCF-Connecting-IP: 203.0.113.9\r\n\r\n")
        expect("duplicate Host -> 400", status == 400, str(status))
    if args.echo:
        for ip in ("203.0.113.9", "2001:db8::1"):
            status, hdrs, body = do("GET", "/s/access", {"CF-Connecting-IP": ip, **FORGED})
            pairs = [(k.lower(), v) for k, v in json.loads(body or b"{}").get("header_lines", [])]
            seen = dict(pairs)
            expect("exactly one X-Forwarded-For line reaches Send (%s)" % ip, [v for k, v in pairs if k == "x-forwarded-for"] == [ip], str(pairs)[:300])
            for header in FORGED:
                key = header.lower()
                if key == "x-forwarded-for":
                    ok = seen.get(key) == ip
                elif key == "x-fleet-recipient-listener":
                    ok = seen.get(key) == "1"
                else:
                    ok = not seen.get(key)
                expect("forged %s neutralised (%s)" % (header, ip), status == 200 and ok, str(seen.get(key)))
            expect("X-Forwarded-Proto is https and CF-Connecting-IP is not passed on (%s)" % ip,
                   seen.get("x-forwarded-proto") == "https" and not seen.get("cf-connecting-ip"), json.dumps(seen)[:200])
        host = args.host.encode()
        status, full = raw_exchange_all(args.unix, b"GET /s/access HTTP/1.1\r\nHost: " + host + b"\r\nCF-Connecting-IP: 203.0.113.9\r\n"
                                        b"X-Forwarded-For: 6.6.6.6\r\nX-Forwarded-For: 7.7.7.7\r\nConnection: close\r\n\r\n")
        lines = [(k.lower(), v) for k, v in json.loads(full[full.index(b"{"):] or b"{}").get("header_lines", [])] if status == 200 else []
        expect("duplicate X-Forwarded-For lines: exactly one canonical XFF reaches Send", status == 200 and [v for k, v in lines if k == "x-forwarded-for"] == ["203.0.113.9"], str(lines)[:300])
        for path in ALLOWED_SAMPLES:
            status, _, body = call("reach " + path, {200}, "GET", path)
            if status == 200:
                expect("upstream received " + path, json.loads(body or b"{}").get("path") == path, body[:120].decode(errors="replace"))
    status, headers, _ = do("GET", "/s/access")
    if status == 200:
        hardening("HTML route", headers, "same-origin")
    # Listener-generated error responses carry the same hardening (no framing/sniffing of an error page).
    if args.unix:
        for label, method, path, extra in (("404", "GET", "/admin/", {}), ("421", "GET", "/s/access", {"Host": "evil.example"}),
                                           ("400", "GET", "/s/access", {"CF-Connecting-IP": None}), ("405", "PUT", "/s/access", {})):
            code, err_headers, _ = do(method, path, headers=extra)
            expect("listener-generated %s status" % label, code == int(label), str(code))
            hardening("listener-generated %s" % label, err_headers, "no-referrer")
    print("RESULT", "FAIL %d" % len(fails) if fails else "OK")
    return 1 if fails else 0


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--unix")
    p.add_argument("--url")
    p.add_argument("--host", default="sign.amforge.com")
    p.add_argument("--echo", action="store_true")
    a = p.parse_args()
    if bool(a.unix) == bool(a.url):
        raise SystemExit("give exactly one of --unix / --url")
    if a.url:
        a.host = urllib.parse.urlsplit(a.url).hostname
    sys.exit(run(a))
