# G2 review, round 2

Round 1 (docs/golive/reviews/g2-r1.md) was CHANGES-REQUIRED (2 BLOCKER, 10 MAJOR). Fixes are in HEAD. Verify each; say what is still wrong. Same read-only rules and the same brief as g2-brief.md.

| r1 | Response |
|---|---|
| 1 BLOCKER human release | `released_by_human` now accepts ONLY a verified BoardProxyAuthentication binding with a human `via` (and not an API key). The shared JWT, API keys and board service tokens are never human. `SigningEnvelopeViewSet` now lists BoardProxyAuthentication so a signed board context can reach it. Endpoint tests: tests/test_golive_g2_release.py (tailscale/cloudflare -> external; service, JWT -> not; API key -> 202 held). CONSEQUENCE: today's board does not sign a human context on envelope create, so until the board change (separate repo, not built here) no live release becomes external: fail safe. |
| 2 BLOCKER kill switch vs relay | Relay has a persisted gate: `/quiesce` (waits on the in-flight submission, then refuses every /send) and `/resume {epoch}` on a SEPARATE admin bearer; `/send` requires `mode_epoch >= min_epoch`. The tool: stop -> quiesce -> re-check State right before CAS -> CAS -> start -> applied (logs `--since` this run) -> resume(epoch). Tool death leaves both stopped/quiesced. Tests in deploy/sign-relay/test_relay.py and deploy/do1/test_sign_mail_mode.py (incl. paused in-flight submission and pending-start re-check). |
| 3 redirects / http | `_check_url` (https, or http only to loopback/tailnet 100.64/10), a no-redirect opener, redirect -> RelayUncertain. |
| 4 MIME / replay | Every top-level header exactly once, required headers, one Reply-To address, whole MIME tree allowlisted (no message/*), replay bound to recipient + sha256 (`message_id_reused`). |
| 5 link contract | Exact destination set (this effect's personal URL, `/s/access`, exact report mailto, vetted URLs); no punctuation stripping on explicit hrefs; any 2-letter or listed TLD is domain-like text; mutation tests assert the mutation applied (no skips). |
| 6 dry run | Relay answers 202 `{dry_run}` without a gmail_id; Send treats it as `relay_dry_run`, pending, never an acceptance. |
| 7 lost acceptance | Gmail id saved (fsync + dir fsync) before the metadata call; `/status` returns it; `poll_delivery` reconciles `delivery_uncertain` rows read-only (succeeded only when the relay holds an id; never resends). |
| 8 DSN | Per-block parse, `Final-Recipient` must equal the recorded recipient, single original Message-ID, pagination (5x100), normalised reason text only. |
| 9 pilot requester | Default requester copy address (owner email) is checked at release. |
| 10 applied epoch | sign_poll logs `mail mode loaded epoch=N` on start AND on every epoch change; the tool reads logs `--since` its own start. |
| 11 second send path evidence | PARTIAL: a real Django-composed invitation passes the relay validator. Rendered-service checks (Mailpit routing, relay creds scoped to send-poll, Sign org-transport pin) belong to the live preflight in G7 and the Sign fork; not built in this slice. |
| 12 receipt/board | Receipt no longer says "emailed" on `done`; board `email_effects` carry provider/provider_id/provider_state/detail. Board UI rendering is in the board repo (not changed). |

Run: `/root/.hermes/cache/scratch/t.sh dealroom_sign/tests/test_golive_g2.py dealroom_sign/tests/test_golive_g2_release.py` (now with Redis on network golive-test), `cd deploy/sign-relay && uv run --with pytest python -m pytest -q`, same for deploy/do1.
Output format as before: verdict, numbered findings with severity, file:line, fix.
