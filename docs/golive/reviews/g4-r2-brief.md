# G4 review, round 2

Round 1 (docs/golive/reviews/g4-r1.md) was CHANGES-REQUIRED (3 BLOCKER, 6 MAJOR, 2 SHOULD). Fixes are in HEAD. Verify each; say what is still wrong. Same brief as g4-brief.md.

| r1 | Response |
|---|---|
| 1 BLOCKER preview Origin/Host | PREVIEW-ONLY shim in the generated preview.conf: `--origin-rewrite public=internal` maps the browser Origin to the preview Send's configured origin (Send's exact Origin + CSRF checks are untouched). Live has no rewrite: Host and Origin pass through and must equal `SIGN_RECIPIENT_ORIGIN`. A real browser/phone walk of invitation->sign->download is NOT done: it needs the G7 stack with `SIGN_RECIPIENT_ORIGIN=https://sign-preview...` (cannot recreate another agent's preview stack here). |
| 2 BLOCKER raw-path guard | Guard now runs on the RAW PATH only (`$sign_raw_path`, query stripped); backslash via `[\x5c]`; probe has an encoded-query case, and a mutation (guard on the query too) is caught by it. |
| 3 BLOCKER tunnel_setup | Only the two fixed (host, tunnel, socket) triples; ingress must equal the generated projection; account = the account that owns the zone; ALL reads and refusals (DNS conflict, existing tunnel ingress) before any write; equal ingress = no-op; `--update-ingress` only for our own earlier version; incomplete edge rules exit 3. Offline refusal cases run on h-af (wrong tunnel, board hostname). |
| 4 Referrer-Policy | `same-origin` for text/html, `no-referrer` otherwise, exactly one; mutation caught. |
| 5 projection breadth | tRPC limited to the 7 procedures (+ comma batches), item download only `original`, `/chief/` only asset-typed leaves; drift test ties the names to `recipient_proxy.RPC`. A4 phone traces may still add exact files. |
| 6 units / ownership | Dedicated `cloudflared-sign` user + `fleet-sign-public` group, tmpfiles for both socket dirs, token via LoadCredential (root-owned 0600, read by systemd). Verified on h-do1: unrelated user `nobody` gets EACCES on the socket; the connector user passes; public probe OK. |
| 7 log redaction | gunicorn `access_log_format` no longer records request line/path/referrer (the preview image still has the OLD format: a synthetic marker appeared in its access log, 0 hits in the listener, cloudflared and Sign logs). Test: the listener never logs a marker; gunicorn config test. |
| 8 probe strength | Exact expected status per case, transport failure = failure, positive control required in public mode, 413/405/421/400 explicit, header values and counts, HSTS on listener-generated errors, mutation tests must fail their DESIGNATED assertion (13 mutations). |
| 9 dashboard controls | README lists the exact controls and the acceptance evidence; `--edge-rules` exits 3 until they exist. NOT set (token lacks rulesets permission). |
| 10 IP / duplicates | Octet-checked IPv4 and structural IPv6 regexes (Send still parses with `ipaddress`); raw-socket duplicate Host (400) and duplicate X-Forwarded-For (never reaches Send). Duplicate `CF-Connecting-IP` lines: nginx exposes only the first; Cloudflare sets exactly one; the socket is reachable only by the connector. |
| 11 drift test | Partial: still source-text based, plus the tRPC names and the gunicorn format. A structured method+path inventory is a follow-up. |

Run: `cd deploy/sign-public && uv run --with pytest python -m pytest -q` (docker), `python3 deploy/sign-public/edge_probe_public.py --url https://sign-preview.amforge.com`, and `/root/.hermes/cache/scratch/t.sh dealroom_sign/tests/test_public_projection_drift.py`.
Output format as before.
