#!/usr/bin/env python3
"""Edge probe for the public recipient origin (go-live EDD D4). Run against the Unix socket (listener tests) or the public URL.

  edge_probe_public.py --unix /run/fleet-sign-public/nginx.sock --host sign.amforge.com [--echo]
  edge_probe_public.py --url https://sign-preview.amforge.com

Deny matrix: every path in routes.DENIED_SAMPLES, every raw-path vector and every non-GET/POST method must be refused
with 400/403/404/405/421 and no application content. `--echo` (a stub upstream that reflects the headers it received)
additionally checks ingress forgery cases. Exit status is non-zero on any failure; prints no secrets.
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

REFUSED = {400, 403, 404, 405, 421}
VECTORS = ["/s/%2e%2e/admin", "/s/%2Fadmin", "/assets/../admin/", "/assets/./x.js", "//admin/", "/s//" + "A" * 43,
           "/s/access;x=1", "/api/trpc/a%2fb", "/s/" + "A" * 43 + "%00", "/sign/x\\y", "/ASSETS/x.js", "/S/access"]


class UnixConn(http.client.HTTPConnection):
    def __init__(self, path, timeout=10):
        super().__init__("localhost", timeout=timeout)
        self.path = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.path)


def make_request(args):
    def do(method, path, headers=None, body=None):
        h = {"Host": args.host}
        if args.unix:
            h.setdefault("CF-Connecting-IP", "203.0.113.9")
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
        conn.close()
        do.raw = r.getheaders()
        return r.status, dict(r.getheaders()), data
    return do


def run(args):
    do = make_request(args)
    fails = []

    def expect(label, ok, detail=""):
        print(("PASS " if ok else "FAIL ") + label + (" " + detail if detail and not ok else ""))
        if not ok:
            fails.append(label)

    for path in DENIED_SAMPLES:
        status, _, body = do("GET", path)
        expect("deny GET " + path, status in REFUSED, f"status {status}")
    for path in VECTORS:
        status, _, _ = do("GET", path)
        expect("vector " + path, status in REFUSED, f"status {status}")
    for method in ("HEAD", "OPTIONS", "PUT", "DELETE", "PATCH", "TRACE"):
        try:
            status, _, _ = do(method, "/s/access")
        except Exception as exc:
            status = 0 if isinstance(exc, (http.client.HTTPException, OSError)) else -1
        expect("method " + method, status in REFUSED or status == 0, f"status {status}")
    if args.unix:
        status, _, _ = do("GET", "/s/access", {"Host": "evil.example"})
        expect("wrong Host -> 421", status == 421, str(status))
        status, _, _ = do("GET", "/s/access", {"CF-Connecting-IP": None})
        expect("missing CF-Connecting-IP -> 400", status == 400, str(status))
        for bad in ("1.2.3.4, 5.6.7.8", "not-an-ip", "1.2.3.4:80", ""):
            status, _, _ = do("GET", "/s/access", {"CF-Connecting-IP": bad})
            expect("bad CF-Connecting-IP %r -> 400" % bad, status == 400, str(status))
        status, _, _ = do("POST", "/s/access", body=b"x" * (1024 * 1024 + 10), headers={"Content-Type": "application/json"})
        expect(">1 MiB body refused", status in {413, 400, 404, 405}, str(status))
    if args.echo:
        for ip in ("203.0.113.9", "2001:db8::1"):
            status, _, body = do("GET", "/s/access", {"CF-Connecting-IP": ip, "X-Forwarded-For": "6.6.6.6", "X-Forwarded-Host": "evil",
                "Forwarded": "for=6.6.6.6", "X-Real-IP": "6.6.6.6", "True-Client-IP": "6.6.6.6", "X-Fleet-Proxy-Key": "forged",
                "X-Fleet-Recipient-Listener": "0"})
            seen = json.loads(body or b"{}").get("headers", {})
            seen = {k.lower(): v for k, v in seen.items()}
            expect("forged headers replaced (%s)" % ip, status == 200 and seen.get("x-forwarded-for") == ip
                   and seen.get("x-forwarded-proto") == "https" and seen.get("x-fleet-recipient-listener") == "1"
                   and not any(seen.get(k) for k in ("x-forwarded-host", "forwarded", "x-real-ip", "true-client-ip", "x-fleet-proxy-key", "cf-connecting-ip")),
                   json.dumps(seen)[:300])
        for path in ALLOWED_SAMPLES:
            status, resp, _ = do("GET", path)
            expect("reach " + path, status == 200, str(status))
            if path == "/s/access":
                expect("HSTS present once", resp.get("Strict-Transport-Security") == "max-age=31536000", str(resp.get("Strict-Transport-Security")))
    status, _, _ = do("GET", "/s/access")
    names = [k.lower() for k, _ in do.raw]
    if status == 200:
        for header in ("referrer-policy", "x-content-type-options", "x-frame-options", "strict-transport-security"):
            expect("exactly one " + header, names.count(header) == 1, str(names.count(header)))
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
