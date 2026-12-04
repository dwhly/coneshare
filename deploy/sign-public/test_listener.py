"""Listener tests: the generated nginx config in a throwaway container against an echo stub. Needs docker."""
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
import gen  # noqa: E402

IMAGE = "nginx:1.28.0-alpine"


class Echo(BaseHTTPRequestHandler):
    def _do(self):
        body = json.dumps({"headers": dict(self.headers.items()), "path": self.path}).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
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
                     "--upstream", "send-web:8081", "--upstream-host", "127.0.0.1:9084"]) == 0


def test_probe_matrix_passes_against_the_real_config():
    with serve() as sock:
        out = probe(sock)
    assert out.returncode == 0, "\n".join(l for l in out.stdout.splitlines() if l.startswith("FAIL"))[:3000] + out.stderr[-500:]
    assert out.stdout.count("PASS ") > 80


MUTATIONS = {
    "no host check": lambda t: t.replace('if ($sign_host_ok = 0) { return 421; }', ''),
    "no cf-ip check": lambda t: t.replace('if ($sign_client_ip = "") { return 400; }', ''),
    "no method check": lambda t: t.replace('if ($request_method !~ ^(GET|POST)$) { return 405; }', ''),
    "no raw path vectors": lambda t: __import__("re").sub(r'  if \(\$request_uri ~ .*\n', '', t),
    "no projection": lambda t: t.replace('if ($sign_projected = 0) { return 404; }', ''),
    "admin projected": lambda t: t.replace('  default 0;\n', '  default 0;\n  "~^/admin/$" 1;\n', 1),
    "xff passthrough": lambda t: t.replace('proxy_set_header X-Forwarded-For $sign_client_ip;', ''),
    "real-ip passthrough": lambda t: t.replace('    proxy_set_header X-Real-IP "";\n', ''),
    "proxy key passthrough": lambda t: t.replace('    proxy_set_header X-Fleet-Proxy-Key "";\n', ''),
    "duplicate referrer policy": lambda t: t.replace('    proxy_hide_header Referrer-Policy;\n', ''),
    "no hsts": lambda t: t.replace('add_header Strict-Transport-Security "max-age=31536000" always;', ''),
}


@pytest.mark.parametrize("name", sorted(MUTATIONS))
def test_every_control_is_mutation_proven(name):
    with serve(MUTATIONS[name]) as sock:
        out = probe(sock)
    assert out.returncode != 0, name + " was not caught by the probe"
