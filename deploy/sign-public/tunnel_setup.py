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

OP_ITEM = "op://Hermes/Cloudflare API Token/credential"
SA_FILE = "/root/.config/amforge/op_sa_token"
ZONE = "amforge.com"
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
    a = p.parse_args(argv)
    if not a.host.endswith("." + ZONE) or a.host in ("amforge.com", "www." + ZONE, "board." + ZONE):
        raise SystemExit("refusing host " + a.host)
    ingress = json.load(open(a.ingress))
    assert all(r.get("hostname", a.host) == a.host for r in ingress["ingress"])
    assert ingress["ingress"][-1] == {"service": "http_status:404"}, "last rule must be the 404"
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

    acct = api("GET", "/accounts")[0]["id"]
    zone = next(z for z in api("GET", "/zones?per_page=50") if z["name"] == ZONE)["id"]
    tun = [t for t in api("GET", f"/accounts/{acct}/cfd_tunnel?is_deleted=false&name={a.tunnel}") if t["name"] == a.tunnel]
    if tun:
        tid = tun[0]["id"]
        print("tunnel exists:", a.tunnel)
    else:
        tid = write("POST", f"/accounts/{acct}/cfd_tunnel", {"name": a.tunnel, "config_src": "cloudflare"}, "create tunnel").get("id", "DRY")
        print("tunnel", "created:" if a.apply else "would be created:", a.tunnel)
    write("PUT", f"/accounts/{acct}/cfd_tunnel/{tid}/configurations", {"config": ingress}, f"ingress: {len(ingress['ingress']) - 1} anchored routes + 404")
    recs = api("GET", f"/zones/{zone}/dns_records?name={a.host}")
    want = {"type": "CNAME", "name": a.host, "content": f"{tid}.cfargotunnel.com", "proxied": True,
            "comment": "AmForge Sign public recipient origin (tunnel " + a.tunnel + ")"}
    if recs:
        r0 = recs[0]
        if r0["type"] == "CNAME" and r0["content"] == want["content"] and r0.get("proxied"):
            print("dns ok")
        else:
            raise SystemExit(f"{a.host} already exists as {r0['type']} {r0['content']}: not touching it")
    else:
        write("POST", f"/zones/{zone}/dns_records", want, "dns CNAME proxied")
        print("dns", "created:" if a.apply else "would be created:", a.host)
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
        os.write(fd, t.encode())
        os.close(fd)
        print("tunnel token written to", a.token_file, "(0600)")
    print(json.dumps({"tunnel_id": tid, "applied": a.apply}))


if __name__ == "__main__":
    main()
