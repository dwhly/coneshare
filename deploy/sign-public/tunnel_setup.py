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
import subprocess
import sys
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

OP_ITEM = "op://Hermes/Cloudflare API Token/credential"
SA_FILE = "/root/.config/amforge/op_sa_token"
ZONE = "amforge.com"
# The ONLY (hostname, tunnel, socket) triples this script will ever touch. Anything else is refused before any API call.
ALLOWED = {"sign.amforge.com": ("amforge-sign", "/run/fleet-sign-public/nginx.sock"),
           "sign-preview.amforge.com": ("amforge-sign-preview", "/run/fleet-sign-preview/nginx.sock")}
BASE = "https://api.cloudflare.com/client/v4"


def get_token():
    env = dict(os.environ, OP_SERVICE_ACCOUNT_TOKEN=open(SA_FILE).read().strip())
    r = subprocess.run(["op", "read", "--no-newline", OP_ITEM], capture_output=True, text=True, env=env, cwd="/tmp")
    if not r.stdout.strip():
        raise SystemExit("no Cloudflare token from 1Password (" + r.stderr.strip()[:120] + ")")
    return r.stdout.strip()


def main(argv=None):
    p = argparse.ArgumentParser()
    p.add_argument("--host", required=True)
    p.add_argument("--tunnel", required=True)
    p.add_argument("--ingress", required=True)
    p.add_argument("--token-file", required=True)
    p.add_argument("--edge-rules", action="store_true")
    p.add_argument("--apply", action="store_true")
    p.add_argument("--update-ingress", action="store_true", help="replace the ingress of a tunnel THIS script created earlier (same hostname only)")
    a = p.parse_args(argv)
    if ALLOWED.get(a.host, (None, None))[0] != a.tunnel:
        raise SystemExit(f"refusing: only {sorted(ALLOWED)} with their fixed tunnel names are allowed")
    socket_path = ALLOWED[a.host][1]
    ingress = json.load(open(a.ingress))
    from routes import PROJECTION                                  # the ingress must BE the reviewed projection, nothing more
    want_rules = [{"hostname": a.host, "path": r["regex"], "service": "unix:" + socket_path, "originRequest": {}} for r in PROJECTION]
    if ingress != {"ingress": want_rules + [{"service": "http_status:404"}]}:
        raise SystemExit("refusing: --ingress does not equal the projection generated from routes.py for this host and socket")
    tok = get_token()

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
    tid = tun[0]["id"] if tun else None
    want = {"type": "CNAME", "name": a.host, "content": f"{tid or 'NEW'}.cfargotunnel.com", "proxied": True,
            "comment": "AmForge Sign public recipient origin (tunnel " + a.tunnel + ")"}
    if recs and not (tid and recs[0]["type"] == "CNAME" and recs[0]["content"] == want["content"] and recs[0].get("proxied")):
        raise SystemExit(f"{a.host} already exists as {recs[0]['type']} {recs[0]['content']}: not touching it, nothing changed")
    put_ingress = True
    if tid:
        have = (api("GET", f"/accounts/{acct}/cfd_tunnel/{tid}/configurations") or {}).get("config") or {}
        existing = have.get("ingress") or []
        if existing == ingress["ingress"]:
            put_ingress = False
            print("ingress already equal: no-op")
        elif existing and not (a.update_ingress and all(r.get("hostname") in (a.host, None) for r in existing)):
            raise SystemExit("the tunnel already has a different ingress: refusing (re-run with --update-ingress only for our own earlier version)")
    # ---- writes (additive, idempotent) ----
    if tid:
        print("tunnel exists:", a.tunnel)
    else:
        tid = write("POST", f"/accounts/{acct}/cfd_tunnel", {"name": a.tunnel, "config_src": "cloudflare"}, "create tunnel").get("id", "DRY")
        print("tunnel", "created:" if a.apply else "would be created:", a.tunnel)
    if put_ingress:
        write("PUT", f"/accounts/{acct}/cfd_tunnel/{tid}/configurations", {"config": ingress}, f"ingress: {len(ingress['ingress']) - 1} anchored routes + 404")
    if recs:
        print("dns ok")
    else:
        write("POST", f"/zones/{zone}/dns_records", dict(want, content=f"{tid}.cfargotunnel.com"), "dns CNAME proxied")
        print("dns", "created:" if a.apply else "would be created:", a.host)
    incomplete = False
    if a.edge_rules:
        host_expr = f'(http.host eq "{a.host}")'
        for phase, rule in [
            ("http_config_settings", {"action": "set_config", "description": "sign public: transforms off",
                "action_parameters": {"rocket_loader": False, "email_obfuscation": False, "server_side_excludes": False,
                                      "automatic_https_rewrites": False, "rum": False}}),
            ("http_request_cache_settings", {"action": "set_cache_settings", "description": "sign public: bypass cache",
                "action_parameters": {"cache": False}})]:
            try:
                entry = api("GET", f"/zones/{zone}/rulesets/phases/{phase}/entrypoint", allow=("10003",))
            except SystemExit as exc:
                print("edge rules NOT applied: the API token cannot read/write zone rulesets (" + str(exc)[-60:] + "); add them in the dashboard")
                incomplete = True
                break
            existing = [r for r in (entry or {}).get("rules", []) if r.get("description") == rule["description"] and host_expr in r.get("expression", "")]
            if existing:
                print("edge rule exists:", phase)
                continue
            rule = dict(rule, expression=host_expr, enabled=True)
            if entry:
                write("POST", f"/zones/{zone}/rulesets/{entry['id']}/rules", rule, f"append rule to existing {phase} ruleset ({len(entry.get('rules', []))} rules kept)")
            else:
                write("POST", f"/zones/{zone}/rulesets", {"name": phase, "kind": "zone", "phase": phase, "rules": [rule]}, f"new {phase} ruleset")
    if a.apply:
        t = api("GET", f"/accounts/{acct}/cfd_tunnel/{tid}/token")
        os.makedirs(os.path.dirname(a.token_file), exist_ok=True)
        fd = os.open(a.token_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        os.fchmod(fd, 0o600)                                         # also when the file already existed
        os.write(fd, t.encode())
        os.close(fd)
        print("tunnel token written to", a.token_file, "(0600)")
    print(json.dumps({"tunnel_id": tid, "applied": a.apply, "edge_rules_complete": not incomplete and a.edge_rules}))
    if a.edge_rules and incomplete:
        raise SystemExit(3)                                           # an incomplete apply is never a silent success


if __name__ == "__main__":
    main()
