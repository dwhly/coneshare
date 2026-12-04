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
