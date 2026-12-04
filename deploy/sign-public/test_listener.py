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


class Echo(BaseHTTPRequestHandler):
    def _do(self):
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
def serve(mutate=lambda text: text):
    server = ThreadingHTTPServer(("127.0.0.1", 0), Echo)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    root = tempfile.mkdtemp(dir=os.environ.get("TMPDIR"))
    os.chmod(root, 0o755)
    gen.main(["--host", "sign-test.amforge.com", "--socket", "/run/sock/nginx.sock", "--upstream", "127.0.0.1:%d" % server.server_port,
              "--out", root, "--stem", "t"])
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


def test_probe_matrix_passes_against_the_real_config():
    with serve() as sock:
        out = probe(sock)
    assert out.returncode == 0, "\n".join(l for l in out.stdout.splitlines() if l.startswith("FAIL"))[:3000] + out.stderr[-500:]
    assert out.stdout.count("PASS ") > 80


# Each mutation must fail ITS designated assertion (not merely crash the probe).
MUTATIONS = {
    "no host check": (lambda t: t.replace('if ($sign_host_ok = 0) { return 421; }', ''), "wrong Host"),
    "no cf-ip check": (lambda t: t.replace('if ($sign_client_ip = "") { return 400; }', ''), "missing CF-Connecting-IP"),
    "no method check": (lambda t: t.replace('if ($request_method !~ ^(GET|POST)$) { return 405; }', ''), "method"),
    "no raw path vectors": (lambda t: __import__("re").sub(r'  if \(\$sign_raw_path ~ .*\n', '', t), "vector"),
    "no projection": (lambda t: t.replace('if ($sign_projected = 0) { return 404; }', ''), "deny GET"),
    "admin projected": (lambda t: t.replace('  default 0;\n', '  default 0;\n  "~^/admin/$" 1;\n', 1), "deny GET /admin/"),
    "xff passthrough": (lambda t: t.replace('proxy_set_header X-Forwarded-For $sign_client_ip;', ''), "forged headers"),
    "real-ip passthrough": (lambda t: t.replace('    proxy_set_header X-Real-IP "";\n', ''), "forged headers"),
    "proxy key passthrough": (lambda t: t.replace('    proxy_set_header X-Fleet-Proxy-Key "";\n', ''), "forged headers"),
    "duplicate referrer policy": (lambda t: t.replace('    proxy_hide_header Referrer-Policy;\n', ''), "exactly one referrer-policy"),
    "no hsts": (lambda t: t.replace('  add_header Strict-Transport-Security "max-age=31536000" always;\n', ''), "strict-transport-security"),
    "path guard checks the query too": (lambda t: t.replace('map $request_uri $sign_raw_path {\n  default $request_uri;\n  "~^(?<rawpath>[^?]*)" $rawpath;\n}', 'map $request_uri $sign_raw_path { default $request_uri; }'), "encoded query is allowed"),
    "json route referrer": (lambda t: t.replace('  "~^text/html" "same-origin";', '  "~^application/json" "same-origin";\n  "~^text/html" "same-origin";'), "JSON route"),
    "no xfo": (lambda t: t.replace('  add_header X-Frame-Options "DENY" always;\n', ''), "PDF route"),
    "xff list passes": (lambda t: t.replace('proxy_set_header X-Forwarded-For $sign_client_ip;', 'proxy_set_header X-Forwarded-For $http_x_forwarded_for;'), "X-Forwarded-For"),
    "referrer always no-referrer": (lambda t: t.replace('add_header Referrer-Policy $sign_referrer always;', 'add_header Referrer-Policy "no-referrer" always;'), "referrer-policy = same-origin"),
}


@pytest.mark.parametrize("name", sorted(MUTATIONS))
def test_every_control_is_mutation_proven(name):
    mutate, label = MUTATIONS[name]
    with serve(mutate) as sock:
        out = probe(sock)
    fails = [l for l in out.stdout.splitlines() if l.startswith("FAIL")]
    assert not any("[transport " in l for l in fails), f"{name}: an unrelated transport failure: {fails[:3]}"
    assert any(label in l and "[" in l for l in fails), f"{name}: expected a FAIL mentioning {label!r} with an observed result, got {fails[:5]} {out.stderr[-200:]}"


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
