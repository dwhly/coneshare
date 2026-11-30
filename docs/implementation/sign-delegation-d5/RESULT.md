# Sign delegation D5 (Send): scoped grants, the sender's pick, the agent's read-only lookup

Branch `agent/sign-delegation-d5` (remote `origin`, `dwhly/coneshare`), from `agent/sign-delegation-d4` @ `b39dc3fd`. Board half: `build/sign-delegation-d5` (see its own RESULT). Sign fork: **unchanged, 0 files / 0 lines** (stays 29 / 798 of 30 / 822). No deploy, no restart; no container started, stopped or removed (the existing `d3-test-pg` was used). Brief: `docs/edd/briefs/sign-delegation-slice5.md` in `dwhly/fleet-dealroom` (`agent/edd-delegated-signing`). Gate 3 reviews: `docs/edd/reviews/sign-delegation-d5.gate3-r*.md` in the same repo.

## What it does

- **Scopes.** `SigningGrant.scope_kind` gains `doc_types` (a nonempty subset of `nda`, `order_form`, `contract`, `offer_letter`, `other`) and `counterparties` (1-25 outside-signer emails). The lists live in `scope` (`v:1`) and are as immutable as the row. The principal creates them from their own signed human context, exactly as before. `renew_grant` copies the lists.
- **`SignatureRequest.doc_type`** (nullable), set once by the human sender at creation; `legacy_request` refuses to change it (or the designations) on a replay, and both are part of the `command()` idempotency digest.
- **One reading of a scope**: `delegation.scope_covers` (pure, fails closed) behind `delegation.grant_covers(grant, access, facts)`. `matching_grant` (the decision, rechecked under the decision's locks), the sign-for panel, `signable_slots` (the "Sign for Dan" offer), `notify_slot_open` (invitations) and the lookup all use it. `request_facts` reads the request's `doc_type` and its non-CC, non-board-person recipients fresh from the database on every call. A `doc_types` grant never covers a null type; a `counterparties` grant never covers a request with no outside signer and needs every outside signer listed.
- **A distinct denial**: 409 `out_of_scope` ("Dan's grant to you doesn't cover this document type.") from the decision, and the panel's `blocked` code. Most-specific wins (one-off, then document-type/counterparty, then `all`; newest first) and is pinned as before.
- **`POST /api/v1/dealroom-sign/delegation/candidates`** (`GrantCandidatesView`): signed board context of an enabled binding (any `via`, so the agent's service session can read); body `{principal_emails[<=5], doc_type?, counterparty_emails[<=25], delegate_login?}`; returns `candidates` (`principal`, `delegate`, `grant_public_id`, `scope_label`, names only) and, with `delegate_login`, `picks` (`allowed`, `code` in ok/no_grant/revoked/expired/out_of_scope, `reason`). It uses `grant_is_live` (no lazy `binding_changed` revocation), writes no row, event or mail, and takes no lock. Registered read-only (`tier read_only`, not human-only), `tool_map` `board-read:not-agent-callable`; no MCP tool. Every grant, renew, revoke, sign-for, resolve and void route is unchanged and still human-only.
- **Designations.** The board's create call may carry `doc_type` and `designated_delegates`; the view revalidates every pick with `check_designations` (same coverage, against the request's real recipients) and answers 422 `designated_delegate_invalid` with the reason before anything is created. The accepted pick is stored in `source_context` for display and **grants nothing**: signing re-decides against the pinned live grant.
- **Migration `0007_scoped_grants`**: adds `SignatureRequest.doc_type` and changes only the `choices` of `SigningGrant.scope_kind`. No D3 table is touched, so `d3_schema_preflight` and its snapshot are unchanged on a database that applied 0005.

## Red to green

Tests were written first and run on `b39dc3fd` (code absent): `evidence/red-send-sqlite-b39dc3fd.txt` (29 failures; the 14 that passed are negative guards that already held on the base: `test_create_validates_scope_lists` x13 and `test_request_scope_cannot_carry_lists`) and `evidence/red-send-pg-b39dc3fd.txt` (both PostgreSQL tests). After the code and the Gate 3 r1 fold: `test_delegation_d5.py` **76 passed** (SQLite) and `test_delegation_d5_pg.py` **2 passed**. The r1 fold's tests were also run against the pre-fold code (`evidence/red-send-r1-fold-before-fix.txt`: 18 failures: the lost-response replay, the saved-picks lookup, and the damaged-scope cases through every consumer).

| Property | Named tests |
|---|---|
| Coverage is one predicate, strict, fails closed | `test_doc_types_grant_covers_only_listed_type_and_null_is_never_covered`, `test_counterparties_grant_requires_all_outside_signers_listed_and_at_least_one`, `test_board_colleagues_and_ccs_are_not_outside_signers`, `test_malformed_scope_covers_nothing` (x13), `test_malformed_counterparty_scope_covers_nothing` (x6), `test_damaged_scope_reaches_no_consumer` (x12: decision, panel, offer, invitation and lookup), `test_grant_covers_is_the_only_interpreter_of_scope` |
| Signing-time recheck, fresh, under locks | `test_scope_recheck_uses_the_request_as_it_is_at_the_decision`, `test_most_specific_grant_wins_and_is_pinned`, PostgreSQL: `test_scope_swap_on_a_second_connection_between_precheck_and_locks_is_denied`, `test_revoke_and_narrower_replacement_between_precheck_and_locks_pins_nothing_stale` |
| Offers, invitations, panel | `test_offers_invites_and_panel_follow_scope`, `test_one_off_grant_covers_only_its_own_slot_in_offers_and_invitations` |
| No self-widening, no agent writes | `test_create_scoped_grants_and_replay`, `test_create_validates_scope_lists` (x13), `test_request_scope_cannot_carry_lists`, `test_renew_keeps_scope_and_never_widens`, `test_delegate_and_agent_cannot_create_or_change_a_grant`, `test_agent_can_read_candidates_but_every_grant_and_sign_route_refuses_service` |
| Read-only lookup | `test_candidates_lists_covering_delegates_only` (expired and revoked grants not listed), `test_candidates_picks_codes_and_reasons`, `test_candidates_checks_each_named_delegate_for_the_saved_picks`, `test_candidates_is_read_only_no_write_queries_and_no_lazy_revoke` (captures every query: no INSERT/UPDATE/DELETE/FOR UPDATE; a stale-epoch grant is not revoked), `test_candidates_accepts_service_via_but_not_jwt_or_api_key_or_foreign_board_or_unknown_login`, `test_candidates_ignores_non_board_principals_and_limits_input` |
| Designations and the request row | `test_check_designations_uses_the_same_coverage`, `test_create_stores_doc_type_and_revalidates_designations`, `test_command_stores_doc_type_and_replays_only_identical_inputs` (the real `command()`), `test_a_lost_response_then_a_revocation_still_replays_the_created_request` (the real view and `command()`), `test_legacy_request_sets_doc_type_once_and_refuses_changes`, `test_designation_grants_nothing_at_signing` |
| Migration | `test_migration_0007_adds_only_doc_type_and_scope_choices` |

## Gate 3

- **r2: CHANGES-REQUIRED** (1 MAJOR, 1 SHOULD; `...gate3-r2.md`; r1 #1, #3, #4 confirmed closed). Folded: the stored scope version must be the integer 1: JSON `true` and `1.0` equal 1 in Python and were accepted (new cases in both damaged-scope tests, M5a/M5f killed). The SHOULD (board roster test config key) is on the board side.
- **r1: CHANGES-REQUIRED** (3 MAJOR, 3 SHOULD-ADDRESS; `docs/edd/reviews/sign-delegation-d5.gate3-r1.md`). Folded here: #1 an identical replay of a create is resolved by `command()` before designations are admitted, so a lost response followed by a revocation returns the created request, not a 422 (new requests are still admitted against the current grants); #2 a stored scope is validated in full (`stored_scope`: version 1, only its own list, every entry valid and canonical, no repeats) by the one predicate every consumer uses; #3 the digest and replay tests now run the real `command()` and the real view (the board side runs the real `Dealroom.send` body); #5 the lookup also returns verdicts for the draft's saved picks (`delegate_logins`); #6 the evidence now has the lookup's API-key admission, revoked-grant and principal-in-body mutations (M31-M33), and the final board failure-set comparison. #4 is on the board side.

## Mutation checks

`evidence/mutations-send.md`: every guard in the brief weakened on a frozen detached worktree, its named test shown to fail, the file restored byte-exact. **40 of 41 rows killed**, 2 on PostgreSQL with two real connections; the one survivor, M28a, is deliberate (removing only the grant view's own human check is masked by the registry's human-only gate; M28 removes both layers and is killed). First-run survivors were fixed, not excused (M14 redundant guards, M28 layering, M29 a missing test).

## Suites (at the post-r1 head)

- **Send non-placement SQLite**, every `test_*.py` except `placement*` (44 files): **987 passed, 34 skipped (the PostgreSQL files), 0 failed** (`evidence/green-send-sqlite-nonplacement-r2-fold.txt`; the runner prints no summary with `-q`, so the counts are of its progress characters, as in D3/D4). The `b39dc3fd` baseline was 911 passed / 32 skipped / 0 failed; the difference is the 76 + 2 new tests (the parametrized cases count). The failure set is identical (empty).
- **PostgreSQL on the existing `d3-test-pg`** (D3, D4 and D5 files, 14 files): **399 passed** at the r1 fold (`evidence/green-send-pg-d3d4d5-r1-fold.txt`; after the one-line r2 fold the D5 and grant PostgreSQL files were re-run: 116 passed; D4 recorded 327 for its files, plus the 72 D5 tests). Earlier runs are kept in `evidence/superseded/`.

## Budgets

`git diff --numstat b39dc3fd..HEAD -- backend` at the post-r1 head: code **+393** (11 of those lines are the regenerated `operations.json` and `tool_map.json`; STOP was above +500), tests **+599**. `sign_for.py` +18 / -8 (net +10; cap 25). Sign 0 / 0.

## Deviations and limits

- `remind-delegates` (EDD §4) is not built: the task scoped D5 to the three items above, and the lookup is the only agent surface added.
- Counterparty entries are emails only, not domains.
- The lookup is named `GrantCandidatesView` (not `Delegation...`) because an older registry test forbids any other `Delegation*` operation outside the human-only set; the route is `delegation/candidates` as in the EDD.
- `dealroom/registry.py` gets a three-line rule classifying that one POST as `read_only`/non-widening (it is a POST only because it takes a body); `operations.json` was regenerated with `manage.py dealroom_registry --write`.

## Deploy needs (nothing was deployed)

`manage.py migrate` for `0007_scoped_grants`; the regenerated `operations.json` and `tool_map.json` ship with the code. No setting, secret, container or Sign image change. The board needs its D5 build to show the pick; Send alone is backward compatible (a board that sends neither new field behaves as before).
