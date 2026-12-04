# sign-public: the public recipient-only origin (G4)

- `routes.py` is the ONE route projection. `gen.py` renders `public-listener.conf` (nginx, Unix-socket listener, rules below) and
  `public-listener.ingress.json` (the tunnel's anchored ingress). `python3 gen.py --check` fails on drift.
- Listener rules: 421 unless Host is exactly the public hostname; 400 unless `CF-Connecting-IP` is one IPv4/IPv6 address; GET/POST only;
  raw-path vectors refused before normalisation; unprojected paths 404; forged `X-Forwarded-*`, `Forwarded`, `X-Real-IP`, `True-Client-IP`,
  `X-Fleet-Proxy-Key` cleared; XFF set from `CF-Connecting-IP`; HSTS; route-label-only access log; error log at `crit`.
- `edge_probe_public.py` is the matrix (Unix socket or public URL). `test_listener.py` runs it against the generated config in a
  throwaway nginx container and mutates ten controls: each mutation must make the probe fail.
- `tunnel_setup.py` creates the tunnel, ingress, DNS and edge rules (dry run by default; additive only). `cloudflared-sign.service`
  and `fleet-sign-public.tmpfiles.conf` are the host units.
- Preview: `gen.py --host sign-preview.amforge.com --socket /run/fleet-sign-preview/nginx.sock --upstream send-web:8081 --upstream-host 127.0.0.1:9084 --stem preview`
  (the preview stack's own recipient origin is `https://127.0.0.1:9084`, so the preview listener rewrites Host upstream; live does not).
- Live is NOT changed by anything here. Rollout is G7, after the acceptance test.

## Dashboard controls the API token CANNOT set (Dan or a wider token; verify and record before accepting a hostname)
The token can create tunnels and DNS but is refused on zone rulesets (`10000 Authentication error`). `tunnel_setup.py --edge-rules` exits 3 (incomplete)
until these exist, scoped to `http.host eq "<public host>"`:
1. Configuration Rule: Rocket Loader off, Email Obfuscation off, Server-Side Excludes off, Automatic HTTPS Rewrites off, RUM off.
2. Cache Rule: bypass cache.
3. Rate-limiting rules sized from a measured phone walk (EDD D4): invitation GET (scanner) 60/min/IP; POST entry + `/s/access` 20/min/IP; `/sign/`, `/api/` per the cellular walk.
4. Zone: Pseudo IPv4 off; no Worker routes or Workers on the zone.
5. No Logpush, no Transform/Redirect rules on the hostname.
Acceptance: a dated screenshot or export of each rule in the review file.
