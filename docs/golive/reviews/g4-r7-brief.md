# G4 review, round 7 (scoped to the carried round-3 items 3-7; base 82ba3b82)
g4-r6.md APPROVED but round-3 items 3-7 were "carried". Fixed, each failing-first. Review `git diff 82ba3b82..HEAD -- deploy/sign-public backend/dealroom_sign/recipient_proxy.py backend/dealroom_sign/tests/test_golive_g4_drift.py`.

| r3 item | fix | tests |
|---|---|---|
| 3 edge verification | `verify_edge`: host scope EXACT (`(http.host eq "<h>")` optionally `and ...`, never `or`/`not`); config + cache bypass must be the LAST enabled rule that can match the host; rate rules checked for method, `starts_with` path, `ip.src`, per-minute threshold, block action | `test_edge_verification_checks_effective_scope_order_and_rate_parameters` (+ README) |
| 4 mutation suite | probe: one label per forged header, all four hardening headers on html/json/pdf and on listener-generated 404/421/400/405, exact-1-MiB accepted and >1 MiB refused, upstream receipt checks; harness: probe must COMPLETE (RESULT line), designated exact labels must FAIL with an observed result, positive controls must still PASS, failures confined; raw-path guards: percent and dot-segment proven independently with vectors whose removal is observable; backslash, `//`, `;` shown redundant (every projection refuses them) | test_listener.py (31) |
| 5 preview Origin shim | behavioural test through the generated preview config: public Origin -> Send's loopback origin, forged loopback Origin -> blocked.invalid, others unchanged, absent stays absent; non-preview config has no shim | `test_preview_maps_the_public_origin...` |
| 6 client-IP contract | `recipient_proxy.handle` validates the hop address once, before any route (zone ids refused); test over 5 routes x 5 valid (compressed IPv6, mapped IPv4) and 13 invalid literals | test_golive_g4_drift.py |
| 7 drift test | AST inventory of `handle`/`forward` (path literal/prefix/regex + same-condition method guards), tRPC procedure+method table, compared with an independent allowed/denied/omitted table and all FOUR generated projections (public+preview, nginx map + ingress) | test_golive_g4_drift.py (172 incl. IP tests) |

Not done here (needs Dan/G7): dated dashboard evidence of the zone controls; real phone walk; deploying the redacted Send logging config (item 1/2 were verified in earlier rounds).
Run: `pytest deploy/sign-public` (docker + nginx:1.28.0-alpine for test_listener) and `pytest backend/dealroom_sign/tests/test_golive_g4_drift.py test_public_projection_drift.py`. Report only BLOCKER/MAJOR new or still-open in this diff. Verdict first, under 300 words.
