"""Listener tests: the generated nginx config in a throwaway container against an echo stub. Needs docker."""
import argparse
import json
import os
import subprocess
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import edge_probe_public as edge  # noqa: E402
import gen  # noqa: E402

IMAGE = "nginx:1.28.0-alpine"


RECEIVED = []                  # (method, raw path) of every request that reached the stub upstream


class Echo(BaseHTTPRequestHandler):
    def _do(self):
        RECEIVED.append((self.command, self.path))
        remaining = int(self.headers.get("Content-Length") or 0)        # consume the body so a large POST is never reset mid-upload
        while remaining > 0:
            remaining -= len(self.rfile.read(min(65536, remaining)))
        body = json.dumps({"headers": dict(self.headers.items()), "header_lines": self.headers.items(), "path": self.path}).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        if self.path.startswith("/api/trpc/"):
            ctype = "application/json"
        elif self.path.startswith("/api/files/"):
            ctype = "application/pdf"
        else:
            ctype = "text/html; charset=utf-8"
        self.send_header("Content-Type", ctype)
        self.send_header("Strict-Transport-Security", "max-age=1")
        self.send_header("Referrer-Policy", "same-origin")
        self.end_headers()
        self.wfile.write(body)
    do_GET = do_POST = _do

    def log_message(self, *a):
        pass


import contextlib
import time


@contextlib.contextmanager
def serve(mutate=lambda text: text, gen_args=()):
    del RECEIVED[:]
    server = ThreadingHTTPServer(("127.0.0.1", 0), Echo)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    root = tempfile.mkdtemp(dir=os.environ.get("TMPDIR"))
    os.chmod(root, 0o755)
    gen.main(["--host", "sign-test.amforge.com", "--socket", "/run/sock/nginx.sock", "--upstream", "127.0.0.1:%d" % server.server_port,
              "--out", root, "--stem", "t", *gen_args])
    conf = os.path.join(root, "t.conf")
    text = mutate(open(conf).read())
    open(conf, "w").write(text)
    wrapper = os.path.join(root, "nginx.conf")
    open(wrapper, "w").write("events {}\nhttp {\n include /etc/nginx/t.conf;\n}\n")
    name = "sign-public-listener-test"
    subprocess.run(["docker", "rm", "-f", name], capture_output=True)
    mounts = ["-v", f"{root}:/run/sock", "-v", f"{conf}:/etc/nginx/t.conf:ro", "-v", f"{wrapper}:/etc/nginx/nginx.conf:ro"]
    chk = subprocess.run(["docker", "run", "--rm", *mounts, IMAGE, "nginx", "-t"], capture_output=True, text=True)
    assert chk.returncode == 0, chk.stderr
    subprocess.run(["docker", "run", "-d", "--name", name, "--network", "host", *mounts, IMAGE], check=True, capture_output=True)
    try:
        for _ in range(50):
            if os.path.exists(os.path.join(root, "nginx.sock")):
                break
            time.sleep(0.1)
        os.chmod(os.path.join(root, "nginx.sock"), 0o666)
        yield os.path.join(root, "nginx.sock")
    finally:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True)
        server.shutdown()


def probe(sock):
    return subprocess.run([sys.executable, os.path.join(HERE, "edge_probe_public.py"), "--unix", sock, "--host", "sign-test.amforge.com", "--echo"],
                          capture_output=True, text=True)


def test_generated_files_are_current():
    assert gen.main(["--check", "--stem", "public-listener"]) == 0
    assert gen.main(["--check", "--stem", "preview", "--host", "sign-preview.amforge.com", "--socket", "/run/fleet-sign-preview/nginx.sock",
                     "--upstream", "send-web:8081", "--upstream-host", "127.0.0.1:9084",
                     "--origin-rewrite", "https://sign-preview.amforge.com=https://127.0.0.1:9084"]) == 0


def parse(out):
    """-> (passes, fails{label: detail}, completed). `completed` means the probe ran to its RESULT line, not that it crashed."""
    passes, fails = set(), {}
    for line in out.stdout.splitlines():
        if line.startswith("PASS "):
            passes.add(line[5:])
        elif line.startswith("FAIL "):
            label, _, detail = line[5:].partition("  [")
            fails[label] = detail.rstrip("]")
    completed = any(l.startswith("RESULT ") for l in out.stdout.splitlines()) and "Traceback" not in out.stderr
    return passes, fails, completed


def test_probe_matrix_passes_against_the_real_config():
    with serve() as sock:
        out = probe(sock)
        received = list(RECEIVED)
    passes, fails, completed = parse(out)
    assert out.returncode == 0 and completed and not fails, "\n".join(f"{k} [{v}]" for k, v in fails.items())[:3000] + out.stderr[-500:]
    assert len(passes) > 120
    # Upstream receipts: every allowed sample reached the upstream, and nothing the matrix denies ever did.
    got = {path for _, path in received}
    assert set(edge.ALLOWED_SAMPLES) <= got
    hostile = set(edge.DENIED_SAMPLES) | set(edge.VECTORS)
    assert not hostile & got, sorted(hostile & got)


# A mutation must make exactly its designated assertions fail, in a probe run that COMPLETED, while healthy positive controls
# (a route that must be reachable, and hardening that must hold) still pass.
CONTROLS = ["reach /s/access", "upstream received /s/access", "HTML route: exactly one x-frame-options = DENY",
            "wrong Host -> 421", "deny GET /admin/", "listener-generated 404 status"]


def hardening_labels(header, routes=("HTML route", "JSON route", "PDF route", "listener-generated 404", "listener-generated 421",
                                       "listener-generated 400", "listener-generated 405")):
    value = {"strict-transport-security": "max-age=31536000", "x-frame-options": "DENY", "x-content-type-options": "nosniff"}.get(header)
    return [f"{r}: exactly one {header} = {value or ('same-origin' if r == 'HTML route' else 'no-referrer')}" for r in routes]


def forged(header):
    return [f"forged {header} neutralised ({ip})" for ip in ("203.0.113.9", "2001:db8::1")]


def raw_path_guard(without):
    pattern = {"percent": "%|", "dots": "|/\\.\\.?(/|$)", "semicolon": ";|", "backslash": "[\\x5c]|"}[without]
    def mutate(t):
        import re
        line = re.search(r'if \(\$sign_raw_path ~ "(.*)"\) \{ return 404; \}', t)
        assert line and pattern in line.group(1), (without, line and line.group(1))
        return t.replace(line.group(1), line.group(1).replace(pattern, "", 1))
    return mutate


import re as _re  # noqa: E402

MUTATIONS = {
    "no host check": (lambda t: t.replace('if ($sign_host_ok = 0) { return 421; }', ''), ["wrong Host -> 421"]),
    "no cf-ip check": (lambda t: t.replace('if ($sign_client_ip = "") { return 400; }', ''), ["missing CF-Connecting-IP -> 400"] + ["bad CF-Connecting-IP %r -> 400" % b for b in ("1.2.3.4, 5.6.7.8", "not-an-ip", "1.2.3.4:80", "999.1.1.1", "1.2.3", "::::::::::", "")]),
    "no method check": (lambda t: t.replace('if ($request_method !~ ^(GET|POST)$) { return 405; }', ''), ["method PUT", "method DELETE", "method PATCH", "listener-generated 405 status"]),
    "no percent guard": (raw_path_guard("percent"), ["vector /s/acces%73"]),
    "no dot-segment guard": (raw_path_guard("dots"), ["vector /admin/../s/access", "vector /s/./access", "vector /sign/../s/access", "vector /assets/./x.js"]),
    "no semicolon guard": (raw_path_guard("semicolon"), ["vector /api/files/token/t;v=1/envelopeItem/i"]),
    "no backslash guard": (raw_path_guard("backslash"), ["vector /api/files/token/t\\x/envelopeItem/i"]),
    "no raw path rule at all": (lambda t: _re.sub(r'  if \(\$sign_raw_path ~ .*\n', '', t), ["vector /s/acces%73", "vector /admin/../s/access", "vector /s/./access", "vector /api/files/token/t;v=1/envelopeItem/i", "vector /api/files/token/t\\x/envelopeItem/i"]),
    "no projection": (lambda t: t.replace('if ($sign_projected = 0) { return 404; }', ''), ["deny GET /admin/", "deny GET /mcp", "deny GET /signup", "listener-generated 404 status"]),
    "admin projected": (lambda t: t.replace('  default 0;\n', '  default 0;\n  "~^/admin/$" 1;\n', 1), ["deny GET /admin/", "listener-generated 404 status"]),
    "xff passthrough": (lambda t: t.replace('proxy_set_header X-Forwarded-For $sign_client_ip;', ''), forged("X-Forwarded-For") + ["exactly one X-Forwarded-For line reaches Send (203.0.113.9)", "exactly one X-Forwarded-For line reaches Send (2001:db8::1)"]),
    "xff list passes": (lambda t: t.replace('proxy_set_header X-Forwarded-For $sign_client_ip;', 'proxy_set_header X-Forwarded-For $http_x_forwarded_for;'), forged("X-Forwarded-For") + ["duplicate X-Forwarded-For lines: exactly one canonical XFF reaches Send"]),
    "real-ip passthrough": (lambda t: t.replace('    proxy_set_header X-Real-IP "";\n', ''), forged("X-Real-IP")),
    "true-client-ip passthrough": (lambda t: t.replace('    proxy_set_header True-Client-IP "";\n', ''), forged("True-Client-IP")),
    "forwarded passthrough": (lambda t: t.replace('    proxy_set_header Forwarded "";\n', ''), forged("Forwarded")),
    "x-forwarded-host passthrough": (lambda t: t.replace('    proxy_set_header X-Forwarded-Host "";\n', ''), forged("X-Forwarded-Host")),
    "proxy key passthrough": (lambda t: t.replace('    proxy_set_header X-Fleet-Proxy-Key "";', ''), forged("X-Fleet-Proxy-Key")),
    "listener marker not set": (lambda t: t.replace('    proxy_set_header X-Fleet-Recipient-Listener 1;\n', ''), forged("X-Fleet-Recipient-Listener")),
    "cf-connecting-ip passed on": (lambda t: t.replace('    proxy_set_header CF-Connecting-IP "";\n', ''), ["X-Forwarded-Proto is https and CF-Connecting-IP is not passed on (203.0.113.9)", "X-Forwarded-Proto is https and CF-Connecting-IP is not passed on (2001:db8::1)"]),
    "duplicate referrer policy": (lambda t: t.replace('    proxy_hide_header Referrer-Policy;\n', ''), ["HTML route: exactly one referrer-policy = same-origin"]),
    "no hsts": (lambda t: t.replace('  add_header Strict-Transport-Security "max-age=31536000" always;\n', ''), hardening_labels("strict-transport-security")),
    "no xfo": (lambda t: t.replace('  add_header X-Frame-Options "DENY" always;\n', ''), hardening_labels("x-frame-options")),
    "no nosniff": (lambda t: t.replace('  add_header X-Content-Type-Options "nosniff" always;\n', ''), hardening_labels("x-content-type-options")),
    "referrer always no-referrer": (lambda t: t.replace('add_header Referrer-Policy $sign_referrer always;', 'add_header Referrer-Policy "no-referrer" always;'), ["HTML route: exactly one referrer-policy = same-origin"]),
    "json route referrer": (lambda t: t.replace('  "~^text/html" "same-origin";', '  "~^application/json" "same-origin";\n  "~^text/html" "same-origin";'), ["JSON route: exactly one referrer-policy = no-referrer"]),
    "path guard checks the query too": (lambda t: t.replace('map $request_uri $sign_raw_path {\n  default $request_uri;\n  "~^(?<rawpath>[^?]*)" $rawpath;\n}', 'map $request_uri $sign_raw_path { default $request_uri; }'), ["encoded query is allowed (tRPC input)"]),
    "body limit too high": (lambda t: t.replace("client_max_body_size 1m;", "client_max_body_size 2m;"), [">1 MiB body -> 413"]),
    "body limit too low": (lambda t: t.replace("client_max_body_size 1m;", "client_max_body_size 512k;"), ["exactly 1 MiB body is accepted"]),
}


@pytest.mark.parametrize("name", sorted(MUTATIONS))
def test_every_control_is_mutation_proven(name):
    mutate, designated = MUTATIONS[name]
    with serve(mutate) as sock:
        out = probe(sock)
    passes, fails, completed = parse(out)
    assert completed and out.returncode == 1, f"{name}: the probe did not run to completion: {out.stdout[-300:]} {out.stderr[-300:]}"
    assert not any(v.startswith("transport ") for v in fails.values()), f"{name}: a transport failure is not an observed outcome: {fails}"
    missing = [label for label in designated if label not in fails]
    assert not missing, f"{name}: designated assertions did not fail: {missing}; failed instead: {sorted(fails)[:6]}"
    for label in designated:
        assert fails[label], f"{name}: {label!r} failed without an observed result"
    # Healthy positive controls still pass in the mutated run (the probe itself is working), unless this mutation targets them.
    for control in CONTROLS:
        assert control in passes or control in designated, f"{name}: positive control {control!r} did not pass: {sorted(fails)[:6]}"
    # And the failures are CONFINED to the mutated control: nothing unrelated broke.
    stray = [k for k in fails if k not in designated and not k.startswith(COLLATERAL.get(name, ()))]
    assert not stray, f"{name}: unrelated failures {stray[:6]}"


# Failures a mutation legitimately causes beyond its headline assertions: the same control seen from other samples (label prefixes).
COLLATERAL = {
    "no raw path rule at all": ("vector ",),
    "no dot-segment guard": ("vector ",),
    "no projection": ("deny GET ", "vector ", "listener-generated 404"),
    "admin projected": ("deny GET ", "listener-generated 404"),
    "no method check": ("method ", "listener-generated 405"),
    "no cf-ip check": ("bad CF-Connecting-IP", "duplicate CF-Connecting-IP", "listener-generated 400"),
    "no host check": ("listener-generated 421",),
    "duplicate referrer policy": ("JSON route: exactly one referrer-policy", "PDF route: exactly one referrer-policy"),
    "xff passthrough": ("duplicate X-Forwarded-For",),
    "xff list passes": ("exactly one X-Forwarded-For",),
}


def test_redundant_raw_path_guards_are_defence_in_depth_not_the_only_barrier():
    """`//` is refused by the raw-path rule AND by every projection regex (a `//` yields an empty segment none of them accept):
    removing it changes no verdict. (Percent, dot segments, `;` and backslash are NOT redundant: see the per-guard mutations.)"""
    def drop(alt):
        def mutate(t):
            m = _re.search(r'if \(\$sign_raw_path ~ "(.*)"\) \{ return 404; \}', t)
            assert alt in m.group(1)
            return t.replace(m.group(1), m.group(1).replace(alt, "", 1))
        return mutate
    for alt in ("//|",):
        with serve(drop(alt)) as sock:
            out = probe(sock)
            received = list(RECEIVED)
        passes, fails, completed = parse(out)
        assert completed and out.returncode == 0 and not fails, (alt, sorted(fails)[:4])
        assert not set(edge.VECTORS) & {p for _, p in received}


def test_bearer_markers_never_reach_the_listener_logs():
    marker = "BEARERMARKER" + "Z" * 31
    with serve() as sock:
        probe_args = argparse.Namespace(unix=sock, url=None, host="sign-test.amforge.com", echo=False)
        do = edge.make(probe_args)
        do("GET", "/s/" + marker + "AAAA", {"Referer": "https://x.test/s/" + marker})
        do("GET", "/sign/" + marker + "?token=" + marker)
        do("GET", "/api/files/token/" + marker + "/envelopeItem/i")
        do("GET", "/nothing/" + marker)
        logs = subprocess.run(["docker", "logs", "sign-public-listener-test"], capture_output=True, text=True)
    assert "GET" in logs.stdout and marker not in logs.stdout + logs.stderr


def test_connector_units_are_unprivileged_fatal_log_and_separate():
    units = {n: open(os.path.join(HERE, n)).read() for n in ("cloudflared-sign.service", "cloudflared-sign-preview.service")}
    users = set()
    for name, text in units.items():
        assert "--loglevel fatal" in text and "--transport-loglevel fatal" in text      # no URL-bearing diagnostics reach the journal
        assert "LoadCredential=token:" in text and "NoNewPrivileges=yes" in text and "User=root" not in text
        users.add((text.split("User=")[1].split()[0], text.split("Group=")[1].split()[0]))
    assert len(users) == 2                                                                # each connector has its own user and group
    tmp = open(os.path.join(HERE, "fleet-sign-public.tmpfiles.conf")).read()
    for user, group in users:
        assert group in tmp


# ---------------------------------------------------------------- round-3 item 5: the preview Origin shim, through the generated config
PREVIEW_SHIM = ["--origin-rewrite", "https://sign-preview.amforge.com=https://127.0.0.1:9084"]


def origin_seen(sock, origin):
    do = edge.make(argparse.Namespace(unix=sock, url=None, host="sign-test.amforge.com", echo=True))
    status, _, body = do("POST", "/s/access", {"Content-Type": "application/json", **({"Origin": origin} if origin is not None else {})}, b"{}")
    assert status == 200
    return {k.lower(): v for k, v in json.loads(body)["header_lines"]}.get("origin")


def test_preview_maps_the_public_origin_to_sends_loopback_origin_and_rejects_a_supplied_loopback_origin():
    with serve(gen_args=PREVIEW_SHIM) as sock:
        assert origin_seen(sock, "https://sign-preview.amforge.com") == "https://127.0.0.1:9084"       # what Send is configured to accept
        assert origin_seen(sock, "https://127.0.0.1:9084") == "https://blocked.invalid"                  # a forged loopback origin never reaches Send intact
        assert origin_seen(sock, "https://evil.test") == "https://evil.test"                             # others pass unchanged: Send's exact-Origin check refuses them
        assert origin_seen(sock, None) is None


def test_the_non_preview_listener_has_no_origin_shim():
    with serve() as sock:
        assert origin_seen(sock, "https://sign-preview.amforge.com") == "https://sign-preview.amforge.com"
        assert origin_seen(sock, "https://127.0.0.1:9084") == "https://127.0.0.1:9084"
    text = open(os.path.join(HERE, "public-listener.conf")).read()
    assert "sign_origin_up" not in text and "blocked.invalid" not in text
    assert "sign_origin_up" in open(os.path.join(HERE, "preview.conf")).read()


def test_the_shim_matches_what_send_accepts_from_its_own_settings():
    """Send accepts an Origin only when it EQUALS `origin()` (SIGN_RECIPIENT_ORIGIN). The shim's internal side must be that value."""
    conf = open(os.path.join(HERE, "preview.conf")).read()
    internal = conf.split('"https://sign-preview.amforge.com" "')[1].split('"')[0]
    assert internal == "https://127.0.0.1:9084"
    proxy = open(os.path.join(HERE, "..", "..", "backend", "dealroom_sign", "recipient_proxy.py")).read()
    assert "request.headers['Origin'] != origin()" in proxy or "request.headers.get('Origin') != origin()" in proxy
