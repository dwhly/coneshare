#!/usr/bin/env python3
"""Create the Cloudflare tunnel, ingress, DNS and (optionally) edge rules for ONE public signing hostname.

Run on h-af (it holds the 1Password service-account file the fleet uses for Cloudflare; same pattern as board_tunnel.py).
Dry run by default: only GETs. `--apply` writes. Idempotent. Additive only: it never deletes or overwrites a record,
tunnel or rule it did not create, and refuses if the hostname already exists as something else.
The API token is read from 1Password into memory and never printed; the tunnel token goes to a 0600 file.

  tunnel_setup.py --host sign-preview.amforge.com --tunnel amforge-sign-preview --ingress preview.ingress.json \
                  --token-file /root/.config/amforge/cloudflared-sign-preview.token [--edge-rules] [--apply]
"""
import argparse
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

OP_ITEM = "op://Hermes/Cloudflare API Token/credential"
SA_FILE = "/root/.config/amforge/op_sa_token"
ZONE = "amforge.com"
# The ONLY (hostname, tunnel, socket) triples this script will ever touch. Anything else is refused before any API call.
ALLOWED = {"sign.amforge.com": ("amforge-sign", "/run/fleet-sign-public/nginx.sock", "/root/.config/amforge/cloudflared-sign.token"),
           "sign-preview.amforge.com": ("amforge-sign-preview", "/run/fleet-sign-preview/nginx.sock", "/root/.config/amforge/cloudflared-sign-preview.token")}
BASE = "https://api.cloudflare.com/client/v4"


def get_token():
    env = dict(os.environ, OP_SERVICE_ACCOUNT_TOKEN=open(SA_FILE).read().strip())
    r = subprocess.run(["op", "read", "--no-newline", OP_ITEM], capture_output=True, text=True, env=env, cwd="/tmp")
    if not r.stdout.strip():
        raise SystemExit("no Cloudflare token from 1Password (" + r.stderr.strip()[:120] + ")")
    return r.stdout.strip()


def make_api(tok):
    def api(method, path, body=None, allow=()):
            req = urllib.request.Request(BASE + path, method=method, data=json.dumps(body).encode() if body is not None else None,
                                         headers={"Authorization": "Bearer " + tok, "Content-Type": "application/json"})
            try:
                r = json.load(urllib.request.urlopen(req, timeout=40))
            except urllib.error.HTTPError as e:
                r = json.load(e)
            if not r.get("success") and not any(str(x.get("code")) in allow for x in r.get("errors", [])):
                raise SystemExit(f"{method} {path}: " + "; ".join(f"{x.get('code')} {x.get('message')}" for x in r.get("errors", [])))
            return r.get("result")
    return api


RATE_REQUIRED = [   # (method, path prefix, max requests per minute per client IP): README item 3, sized from the measured phone walk
    ("GET", "/s/", 60),
    ("POST", "/s/", 20),
]
HOST_SCOPE = re.compile(r'^\(http\.host eq "([^"]+)"\)( and .*)?$')


def scoped_to(expr, host):
    """True only when the expression is EXACTLY the host condition: no narrowing term of any kind (a rule that covers only part
    of the host's traffic, a path or an address, is not the control the README requires)."""
    return expr == f'(http.host eq "{host}")'


def may_match(expr, host):
    """Could this rule apply to `host`? A rule for another single host cannot; anything we cannot parse, or without a host term, can."""
    m = HOST_SCOPE.match(expr)
    if m and not re.search(r"\b(or|not)\b", expr):
        return m.group(1) == host
    return True


def rate_ok(rule, host, method, prefix, per_minute):
    """The expression must be EXACTLY: host AND method AND path-prefix, nothing else (no address or other narrowing, no or/not)."""
    expr, rl = rule.get("expression", ""), rule.get("ratelimit") or {}
    period, count = rl.get("period"), rl.get("requests_per_period")
    if not (rule.get("enabled") and rule.get("action") == "block"):
        return False
    terms = expr.split(" and ")
    if sorted(terms) != sorted([f'(http.host eq "{host}")', f'http.request.method eq "{method}"', f'starts_with(http.request.uri.path, "{prefix}")']):
        return False
    if not (isinstance(period, int) and isinstance(count, int) and 0 < period <= 600 and count > 0):
        return False
    return "ip.src" in (rl.get("characteristics") or []) and count * 60 / period <= per_minute


def verify_edge(api, zone, host):
    """True only when, for exactly this host: the transforms-off configuration and the cache bypass are the EFFECTIVE (last
    matching, enabled) rule of their phase, and every required rate limit exists with its method, path, per-IP key and a
    threshold/window no looser than the README's."""
    need = {"http_config_settings": ("set_config", {"rocket_loader": False, "email_obfuscation": False, "server_side_excludes": False,
                                                   "automatic_https_rewrites": False, "rum": False}),
            "http_request_cache_settings": ("set_cache_settings", {"cache": False})}
    for phase, (action, params) in need.items():
        try:
            entry = api("GET", f"/zones/{zone}/rulesets/phases/{phase}/entrypoint", allow=("10003",))
        except SystemExit:
            return False
        applying = [r for r in (entry or {}).get("rules", []) if r.get("enabled") and may_match(r.get("expression", ""), host)]
        last = applying[-1] if applying else None                       # a later rule overrides an earlier one
        if not last or last.get("action") != action or not scoped_to(last.get("expression", ""), host) \
                or not all(last.get("action_parameters", {}).get(k) == v for k, v in params.items()):
            return False
    try:
        entry = api("GET", f"/zones/{zone}/rulesets/phases/http_ratelimit/entrypoint", allow=("10003",))
    except SystemExit:
        return False
    rules = (entry or {}).get("rules", [])
    return all(any(rate_ok(r, host, m, p, n) for r in rules) for m, p, n in RATE_REQUIRED)


LOCK_DIR = "/run/lock"
_LOCKS = []


def take_lock(tunnel):
    """One writer at a time per tunnel for --apply; held until main() returns, released if the process dies."""
    import fcntl
    fd = os.open(os.path.join(LOCK_DIR, "tunnel_setup-" + tunnel + ".lock"), os.O_WRONLY | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        raise SystemExit("refusing: another tunnel_setup run holds the lock for this tunnel")
    _LOCKS.append(fd)


def release_locks():
    while _LOCKS:
        os.close(_LOCKS.pop())


def write_token(path, token):
    """Atomic, complete, root-owned 0600 replacement through a UNIQUE temp file in the destination directory."""
    import tempfile
    data = token.encode()
    d = os.path.dirname(path)
    os.makedirs(d, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=os.path.basename(path) + ".", suffix=".new", dir=d)
    try:
        os.fchmod(fd, 0o600)
        os.fchown(fd, 0, 0)                                          # root-owned: connectors read it through systemd LoadCredential only
        done = 0
        while done < len(data):
            n = os.write(fd, data[done:])
            if n <= 0:
                raise SystemExit("refusing: incomplete credential write; the existing credential is kept")
            done += n
        os.fsync(fd)
        os.close(fd)
        fd = -1
        os.replace(tmp, path)
        tmp = None
    finally:
        if fd >= 0:
            os.close(fd)
        if tmp:
            try:
                os.unlink(tmp)
            except FileNotFoundError:
                pass


def main(argv=None, _api=None, _token=None):
    try:
        return _main(argv, _api, _token)
    finally:
        release_locks()


def _main(argv=None, _api=None, _token=None):
    p = argparse.ArgumentParser()
    p.add_argument("--host", required=True)
    p.add_argument("--tunnel", required=True)
    p.add_argument("--ingress", required=True)
    p.add_argument("--token-file", required=True)
    p.add_argument("--edge-rules", action="store_true")
    p.add_argument("--apply", action="store_true")
    p.add_argument("--update-ingress", action="store_true", help="replace the ingress of THE tunnel named by --expect-tunnel-id, only if its whole config equals --prior-ingress")
    p.add_argument("--expect-tunnel-id", default="")
    p.add_argument("--prior-ingress", default="", help="JSON file: the complete earlier {'ingress': [...]} config this script generated")
    a = p.parse_args(argv)
    if ALLOWED.get(a.host, (None, None, None))[0] != a.tunnel:
        raise SystemExit(f"refusing: only {sorted(ALLOWED)} with their fixed tunnel names are allowed")
    socket_path = ALLOWED[a.host][1]
    if a.token_file != ALLOWED[a.host][2]:
        raise SystemExit("refusing: the token file is bound to the selected tunnel: " + ALLOWED[a.host][2])
    if a.update_ingress and not (a.expect_tunnel_id and a.prior_ingress):
        raise SystemExit("refusing: --update-ingress needs --expect-tunnel-id and --prior-ingress (the complete earlier config)")
    ingress = json.load(open(a.ingress))
    from routes import PROJECTION                                  # the ingress must BE the reviewed projection, nothing more
    want_rules = [{"hostname": a.host, "path": r["regex"], "service": "unix:" + socket_path, "originRequest": {}} for r in PROJECTION]
    if ingress != {"ingress": want_rules + [{"service": "http_status:404"}]}:
        raise SystemExit("refusing: --ingress does not equal the projection generated from routes.py for this host and socket")
    if a.apply:
        take_lock(a.tunnel)
    api = _api or make_api(_token or get_token())

    def write(method, path, body, what):
        if not a.apply:
            print(f"  [dry-run] would {method} {path}  ({what})")
            return {}
        return api(method, path, body)

    zones = [z for z in api("GET", "/zones?per_page=50&name=" + ZONE) if z["name"] == ZONE]
    if len(zones) != 1:
        raise SystemExit("zone lookup is not unique")
    zone, acct = zones[0]["id"], zones[0]["account"]["id"]          # the account that OWNS the zone, never "the first visible"
    # ---- preflight: every read, every refusal, BEFORE any write ----
    recs = api("GET", f"/zones/{zone}/dns_records?name={a.host}")
    tun = [t for t in api("GET", f"/accounts/{acct}/cfd_tunnel?is_deleted=false&name={a.tunnel}") if t["name"] == a.tunnel]
    if len(tun) > 1 or len(recs) > 1 or (a.expect_tunnel_id and not tun) or (tun and a.expect_tunnel_id and tun[0]["id"] != a.expect_tunnel_id):
        raise SystemExit("refusing: ambiguous or unexpected tunnel/DNS lookup (pin --expect-tunnel-id)")
    tid = tun[0]["id"] if tun else None
    if a.apply and tid and a.expect_tunnel_id != tid:
        raise SystemExit("refusing: the tunnel already exists; applying anything to it needs --expect-tunnel-id equal to the discovered id (pin --expect-tunnel-id)")
    want = {"type": "CNAME", "name": a.host, "content": f"{tid or 'NEW'}.cfargotunnel.com", "proxied": True,
            "comment": "AmForge Sign public recipient origin (tunnel " + a.tunnel + ")"}
    if recs and not (tid and recs[0]["type"] == "CNAME" and recs[0]["content"] == want["content"] and recs[0].get("proxied")):
        raise SystemExit(f"{a.host} already exists as {recs[0]['type']} {recs[0]['content']}: not touching it, nothing changed")
    put_ingress = True
    have = {}
    if tid:
        have = (api("GET", f"/accounts/{acct}/cfd_tunnel/{tid}/configurations") or {}).get("config") or {}
        existing = have.get("ingress") or []
        if have and set(have) - {"ingress", "warp-routing"}:
            raise SystemExit("the tunnel carries other configuration (" + ",".join(sorted(set(have) - {"ingress"})) + "): refusing to replace it")
        if existing == ingress["ingress"]:
            put_ingress = False
            print("ingress already equal: no-op")
        elif existing or have:
            prior = json.load(open(a.prior_ingress)) if a.prior_ingress else None
            if not (a.update_ingress and prior is not None and have == prior):                # the COMPLETE config, every key
                raise SystemExit("the tunnel already has a different configuration: refusing (update only a config that EQUALS --prior-ingress, with --expect-tunnel-id)")
    # ---- writes (additive, idempotent) ----
    if tid:
        print("tunnel exists:", a.tunnel)
    else:
        tid = write("POST", f"/accounts/{acct}/cfd_tunnel", {"name": a.tunnel, "config_src": "cloudflare"}, "create tunnel").get("id", "DRY")
        print("tunnel", "created:" if a.apply else "would be created:", a.tunnel)
    if put_ingress:
        body = dict(ingress)
        if have.get("warp-routing") is not None:
            body["warp-routing"] = have["warp-routing"]                 # the pinned remote value survives the update
        if a.apply and tid != "DRY":
            now = (api("GET", f"/accounts/{acct}/cfd_tunnel/{tid}/configurations") or {}).get("config") or {}
            if now != have:                                           # read-to-write interval: nobody else may have changed it
                raise SystemExit("refusing: the tunnel configuration changed since the preflight read; nothing written, re-run")
        write("PUT", f"/accounts/{acct}/cfd_tunnel/{tid}/configurations", {"config": body}, f"ingress: {len(ingress['ingress']) - 1} anchored routes + 404")
        if a.apply:                                                     # Cloudflare offers no conditional (If-Match) update: verify by read-back
            after = (api("GET", f"/accounts/{acct}/cfd_tunnel/{tid}/configurations") or {}).get("config") or {}
            if after != body:
                raise SystemExit("ATTENTION: the tunnel configuration read back after the write differs from what was written (a concurrent writer?). Investigate before relying on it; exit 4")
    if recs:
        print("dns ok")
    else:
        write("POST", f"/zones/{zone}/dns_records", dict(want, content=f"{tid}.cfargotunnel.com"), "dns CNAME proxied")
        print("dns", "created:" if a.apply else "would be created:", a.host)
    incomplete = False
    verified = False
    if a.edge_rules:
        verified = verify_edge(api, zone, a.host)
        incomplete = not verified
        if incomplete:
            print("edge controls NOT verified: need ENABLED rules scoped exactly to the host for config (transforms off), cache bypass and rate limiting; set them in the dashboard")
    if a.apply:
        write_token(a.token_file, api("GET", f"/accounts/{acct}/cfd_tunnel/{tid}/token"))
        print("tunnel token written to", a.token_file, "(0600)")
    print(json.dumps({"tunnel_id": tid, "applied": a.apply, "edge_rules_verified": verified}))
    if a.edge_rules and incomplete:
        raise SystemExit(3)                                           # an incomplete apply is never a silent success


if __name__ == "__main__":
    main()
