# G2 review, round 3 (the last round for this slice)

Round 2 (g2-r2.md) was CHANGES-REQUIRED (1 BLOCKER, 10 MAJOR, 1 SHOULD). Fixes are in HEAD; verify each and say what is still wrong. Same brief as g2-brief.md.

| r2 | Response |
|---|---|
| 1 BLOCKER crossing a restriction | `mail_mode.snapshot_gate` returns (hold, epoch) from ONE read; send_effect sends exactly that epoch (`mode_epoch=snapshot_epoch`). The relay refuses `mode_epoch < min_epoch` after resume, so a submission authorised before a restriction can never carry the new epoch. Test: restriction lands right after the authorising read; the relay receives the old epoch (test_a_decision_and_its_epoch_come_from_one_snapshot). Start interlock: the quiesce + the epoch floor make a start that slips across the Docker check harmless (tests: pending-start re-check, quiesced/stale refusals). |
| 2 interrupted transition | Relay gate has a persisted `transition` id; `/resume` needs it (409 on mismatch, idempotent once open); `/gate` (admin bearer) exposes it; `status` shows the relay gate; `recover` finishes a committed transition; a `set` re-run treats a quiesced relay as an unfinished restriction. Tests: kill after quiesce, lost resume response then `recover`, idempotent recover. |
| 3 ack from a dead dispatcher | `applied()` requires the epoch line AND the same running container generation (status + StartedAt) before and after reading logs. Test: ack then exit -> not accepted, relay stays quiesced. |
| 4 transport | Send's opener: no env proxies, no redirects, scheme/address check. Host tool: same plus URL check. Relay's Gmail client: Gmail-host-only URLs, no redirects, no proxies. |
| 5 MIME | Exact structure allowlist (alternative; alternative with related logo; mixed + pdf), explicit part Content-Type, unique allowlisted part headers, decoded text, %PDF- check, image payload; positives for the three real shapes (relay tests and Django-composed invitation / attached / link-only copies). |
| 6 free-text links | Any `scheme:` token must be an exact destination; any dotted word with an alphabetic suffix is refused (only document extensions pass); tests for `mailto:` with params, long suffixes, other schemes. |
| 7 DSN | Direct children only, exactly one delivery-status and one returned-header section, one real Message-ID header, per-block failed recipient; up to 20 pages, stop at an all-seen page. |
| 8 starvation | Due rows are selected BEFORE the limit, never-checked first (`nulls_first`). Test with a full batch of recent checks ahead of an uncertain row. |
| 9 requester snapshot | `Workflow.external_requester` persisted at release; `sender_snapshot` uses it for external workflows. Test: owner email changed later. |
| 10 deployment evidence | `deploy/do1/preflight-mail` (+ tests) reads RENDERED container env: relay credential only in send-poll, dispatcher flag only in send-poll, EMAIL_HOST=mailpit everywhere else, Sign SMTP host/transport/FLEET_PIN_INSTANCE_MAIL, Mailpit forwarding unset. It is the G7 release precondition. The Django-to-relay test no longer rewrites the Message-ID; it sets the approved domain before composition. The Sign-side org-transport pin itself is a Sign fork edit (not in this repo). |
| 11 receipt/board | Receipt is download-only copy; board `email_effects` report `state: bounced` when the provider says so (raw state kept as `submission_state`). Board UI rendering is another repo. |
| 12 dry run budget | `relay_dry_run`, `relay_quiesced`, `external_mail_off` never count toward the six attempts: flat 2-minute backoff, never `failed`. Test: eight dry runs then a live send. |

Run: `/root/.hermes/cache/scratch/t.sh dealroom_sign/tests/test_golive_g2.py dealroom_sign/tests/test_golive_g2_release.py` (Redis is on docker network golive-test), `uv run --with pytest python -m pytest deploy -q`.
Output: verdict first (APPROVED / APPROVED-WITH-SHOULD-ADDRESS / CHANGES-REQUIRED), then numbered findings with severity, file:line, fix.
