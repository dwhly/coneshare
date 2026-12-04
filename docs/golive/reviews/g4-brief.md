# Review brief: go-live G4 (public recipient-only signing address, preview only)

You are the cross-family attack reviewer (gate: APPROVED / APPROVED-WITH-SHOULD-ADDRESS / CHANGES-REQUIRED). Read-only. Review the files in
deploy/sign-public/ (routes.py, gen.py, public-listener.conf, preview.conf, *.ingress.json, edge_probe_public.py, test_listener.py,
tunnel_setup.py, cloudflared-*.service, fleet-sign-public.tmpfiles.conf, README.md) and backend/dealroom_sign/tests/test_public_projection_drift.py,
against EDD D3/D4 at /root/worktrees/fd-edd-golive/docs/edd/EDD-sign-go-live-outside.md.

Owner decisions (Dan, 2026-12-02): public address sign.amforge.com via a Cloudflare tunnel; ONLY recipient routes reachable; staff stays tailnet-only.
This slice built the PREVIEW hostname sign-preview.amforge.com (tunnel amforge-sign-preview, connector cloudflared-sign-preview.service on h-do1,
Unix-socket nginx listener container `fleet-sign-public-preview-nginx` -> preview-boardroom send-web:8081, fictional data). Live is not touched.
The Cloudflare API token could create the tunnel and DNS but NOT zone rulesets (Rocket Loader/Email Obfuscation/cache bypass/rate rules must be added by Dan in the dashboard).

Attack it: path projection regexes (RE2/Go for cloudflared, PCRE for nginx: any bypass, any route the proxy serves that is not intended public), raw-path vectors,
Host / CF-Connecting-IP / X-Forwarded-* forgery and duplicate headers, header duplication, method handling, body limits, log redaction (bearers in logs), socket permissions and
tmpfiles, the tunnel_setup.py blast radius (it must be additive and idempotent; it touches a production zone), the drift test's blind spots, and the probe's blind spots
(does each mutation in test_listener.py really prove its control?). Run: `cd deploy/sign-public && uv run --with pytest python -m pytest -q` (needs docker), and
`python3 deploy/sign-public/edge_probe_public.py --url https://sign-preview.amforge.com` (live read-only probe of the preview), and the Django drift test via
`/root/.hermes/cache/scratch/t.sh dealroom_sign/tests/test_public_projection_drift.py`.

Output: a verdict line, then numbered findings with severity (BLOCKER / MAJOR / SHOULD-ADDRESS / NIT), file:line, and the fix you want.
