# Slice D1 (Grants), RESULT

Spec: `docs/edd/EDD-sign-delegated-signing.md` and `docs/edd/briefs/sign-delegation-slice1.md` (fleet-dealroom, branch `agent/edd-delegated-signing` @ `0ae44f4f`).
Coder: the agent (Claude family). Gate-3 reviewer: Codex (a different family from the coder), three rounds; see "Review". D1 only: no signing change, no mail, no Sign (Documenso) change, nothing deployed.

| Repo | Branch | Base | Code head |
|---|---|---|---|
| Send (Coneshare fork) | `agent/sign-delegation-d1` | `ab9475d6` (`agent/sign-autoplace`) | the commit that holds this file (code last changed in `594c3eb1`) |
| Board | `build/sign-delegation-d1` | `e3934d7` (`build/sign-honest-send`) | `3405242` |

The brief names `release/af-sign-rowmenu` as the board base; the dispatch for this run set it to `build/sign-honest-send @ e3934d7` and the Send base to the current `agent/sign-autoplace` head. Both were used.

## Files changed

**Send** (`git diff ab9475d6..HEAD`)
- `backend/dealroom_sign/models.py`: `BoardStaffBinding.authority_epoch`, `SigningGrant` (immutable except revocation; `CheckConstraint(principal != delegate)`, `UniqueConstraint(principal, idempotency_key)`, unique `public_id` `DG-`+8 Crockford), `GrantEvent`.
- `backend/dealroom_sign/migrations/0004_signing_grants.py`: additive, depends on `0003_counterparty`. Applied, unapplied to `0003`, and re-applied on SQLite; `makemigrations --check` clean.
- `backend/dealroom_sign/bindings.py` (new): `update_binding` (the only writer; positional-only `board_id, login` so `login=` can be a change), `create_binding`, `lock_board_bindings`, `void_grants`.
- `backend/dealroom_sign/delegation.py` (new): `grant_is_valid`, `create_grant`, `renew_grant`, `revoke_grant`, `audit_rows`, `own_slot`, `slot_is_open`, `settle`, `require_human_board`.
- `backend/dealroom_sign/views.py`, `urls.py`, `serializers.py`: five routes, `BoardProxyAuthentication` only, `{code}` / `{code:'invalid_grant', reason}` errors; `SignatureRequestDetailView` gains `own_slot` (see deviations).
- `backend/dealroom_sign/management/commands/import_board_sign.py` (rewired to `update_binding`; omitted bindings disabled with `--apply`, listed on the dry run), `disable_board_binding.py` (new).
- Registry parity: `operations.py` (human-only), `tool_map.json`, `backend/dealroom/operations.json`, OpenAPI regenerated (`deploy/chief-send-v1/out/openapi.yaml` is git-ignored), `mcp-server/coneshare_mcp/dealroom_tools.json`, `mcp-server/scripts/generate_registry_tools.py` (skips `/dealroom-sign/delegation/`).
- `backend/dealroom_sign/tests/test_delegation_grants.py`: 38 tests.

**Board**
- `hermes_board/sign_view.py`: five BAPI routes, `is_sign_write`, error `reason` passthrough, board roster.
- `hermes_board/dealroom.py`: `Dealroom.product` passes allowlisted codes (409: `no_grant revoked expired not_delegable principal_active slot_busy not_your_turn snapshot_changed mark_no_room`; 422: `invalid_grant`) with a sanitised `reason`; every other error keeps today's mapping.
- `hermes_board/static/sign.js`, `sign.css`: Delegation button in the Sign header, `#delegation` page, "Let someone sign this one" on the caller's own people row.
- `tests/test_sign_delegation.py` (27 tests), `tests/sign_delegation_ui_harness.cjs`.

## Red to green

Send, `test_delegation_grants.py` on the **base** (`ab9475d6`), before any code: 23 failed (all of them), saved as `evidence/send-red-on-base.txt`; names: the four `via` cases of `test_grant_write_requires_human_board_context`, `test_principal_is_context_login_not_body`, `test_self_grant_rejected_by_db_and_api`, `test_foreign_board_request_or_slot_is_404`, `test_replayed_create_returns_same_grant`, `test_grant_rows_immutable_renew_supersedes`, `test_standing_expiry_default_12_months_and_bound`, `test_one_off_grant_pins_slot_and_ends_with_request`, `test_importer_disable_reenable_and_remap_restore_void_grant_permanently`, `test_manifest_omission_and_disable_command_void_grants_then_reenable_does_not_revive`, `test_update_binding_epoch_and_role_change`, `test_epoch_mismatch_voids_grant_even_without_update_binding`, `test_only_update_binding_writes_bindings`, `test_deactivated_send_user_fails_grant_predicate`, `test_expired_grant_fails_predicate_without_revoking`, `test_delegate_cannot_modify_principal_grant`, `test_grant_events_not_in_activity_api_two_boards_one_org`, `test_audit_list_principal_vs_manager_scope`, `test_grant_list_shows_only_own_grants_given_and_received`, `test_registry_tool_parity_delegation`. Then green on the first code run (24 tests; the `own_slot` test was added red, `KeyError: 'own_slot'`, and then green).

Fold tests were each run red against the previous code head, then green:
- vs `1f52883e` (review r1 folds): 7 failed / 23 passed: `test_registry_tool_parity_delegation`, `test_renew_after_deactivation_voids_durably_and_answers_200`, `test_revoking_a_renewed_grant_revokes_the_authority_it_became`, `test_replay_must_repeat_the_complete_terms`, `test_one_off_follows_slot_liveness_and_never_outlives_the_slot`, `test_update_binding_can_rename_a_login_and_grants_stay_void`, `test_lock_order_is_bindings_then_grants_and_grant_locks_skip_nullable_joins`.
- vs `a39ca363` (review r3 folds): 4 failed / 34 passed (`evidence/send-r3-fold-red.txt`): the lock-order test, `test_revoking_locks_the_whole_renewal_chain_in_pk_order`, `test_delegate_changed_between_lookup_and_lock_cannot_be_granted`, `test_revoke_sees_a_renewal_that_commits_while_it_waits_for_the_binding_locks`. `test_listing_settles_given_and_received_in_one_global_pk_order` failed 4 of 4 repeated runs on that code and passed once in the first run (random UUID order, about 5% by chance).
- vs `c508ccfc` (review r2 folds): 5 failed / 30 passed: the lock-order test, `test_stale_authentication_or_slot_ownership_cannot_create_a_grant`, `test_renewal_replay_must_repeat_the_terms_and_key`, `test_revoking_locks_the_whole_renewal_chain_in_pk_order`, `test_settle_processes_grants_in_pk_order_whatever_the_list_order`. (`test_lazy_invalidation_takes_row_locks_in_primary_key_order` is a behaviour guard and passed before; the settle test is the one that proves the order.)

Board, `test_sign_delegation.py` on base `e3934d7`: 13 failed (routes refused, CSRF/preview, roster, 9 allowlisted codes, D1 validation codes), 12 `test_existing_sign_error_mapping_unchanged` cases and the non-delegation passthrough test passed **by design** (they are characterisation guards for "other errors keep today's mapping"). The browser harness fails on the base (`Delegation` button absent, `TimeoutError`) and, for each review fold, fails on the previous `sign.js` (`edited terms get a new key`; the lost-response and re-entry cases time out). Final: 27 passed.

## Suites, base vs head

Send `dealroom_sign/tests`, every file except `test_placement*` (the placement files hold 58,015 parametrised cases and were out of reach; see below):

| | passed | failed |
|---|---|---|
| base `ab9475d6` (615 tests) | 615 | 0 |
| head `594c3eb1` | 653 | 0 |

`diff` of the `FAILED` lists: both empty, so identical. The head count is the base plus the 38 new tests. Outputs: `evidence/send-base-nonplacement.txt`, `evidence/send-head-nonplacement.txt`.

Placement tests (`test_placement*.py`): **not run in full.** They are 58,015 of the 58,654 collected tests and ran at roughly 2% in 25 minutes on this host. D1 does not touch any placement module (no placement file is in the diff). A sample of the 27 smaller placement files (1,887 tests) (every file with at most 400 cases) was run on base and head: **1,887 passed on both, 0 failed** (`evidence/send-base-placement-sample.txt`, `evidence/send-head-placement-sample.txt`). The full placement run (the large parametrised files) is **not done** and should be run on a faster host.

Board `tests/`: base `e3934d7` **5 failed, 1315 passed, 104 skipped**; head `3405242` **5 failed, 1342 passed, 104 skipped** (+27 new). The failure sets are identical (`diff` of the `FAILED` lines is empty): the five known baseline failures, `test_brand_labels::test_shared_package_has_no_tenant_names` (pre-existing `meetings_store.py` match), 3 x `test_cloud_edition`, `test_service::PreviewReadOnlyTests::test_writes_refused_reads_allowed`. Outputs: `evidence/board-base-full.txt`, `evidence/board-head-full.txt`. `node tests/sign_delegation_ui_harness.cjs`: passed (it also runs inside the suite).

## Review

Codex, read-only, high reasoning; files `docs/edd/reviews/sign-delegation-d1.gate3-r*.md` on fleet-dealroom `agent/edd-delegated-signing`. Rounds 1 to 3: CHANGES-REQUIRED, every finding folded (r1: PG lock on nullable joins, lock order, revoke/renew race, one-off slot liveness, durable void on renew; r2: ownership race, ambiguous retry, renewal replay, lock order; r3: delegate recheck, global lock pass, chain lock, unreconciled retry). Round 4 (Send) correct. Board rounds 4 and 5 CHANGES-REQUIRED, folded. **Round 6 (Board delta `7f1df2a..3200f9c`): APPROVED-WITH-SHOULD-ADDRESS**, no new findings; all three r5 fixes verified. The one SHOULD-ADDRESS is the open validation below (PostgreSQL execution, full placement run, preview walkthrough, Dan's panel review). Gate 3 closed on D1. Board head `3200f9c` full suite: 5 failed (the same five baseline failures), 1342 passed, 104 skipped (counted from the progress log).

## Mutation evidence

Each guard deleted, the named tests run, then restored with `git checkout` (`git diff` clean afterwards). Output: `evidence/mutation.txt`. Fold-red outputs: `evidence/send-r1-fold-red.txt`, `evidence/send-r2-fold-red.txt`, `evidence/board-red-on-base.txt`.

| Guard removed | Tests | Result |
|---|---|---|
| human-`via` check in `require_human_board` only | `test_grant_write_requires_human_board_context` | **still passes (4 passed)**: the registry `human_only` dispatch check in `dealroom/hooks.py` refuses the same callers. Two independent layers. |
| both layers (`require_human_board` via check **and** the `human_only` dispatch check) | same | 4 failed |
| principal from context (body `principal_login` honoured, strict input removed) | `test_principal_is_context_login_not_body` | 1 failed |
| `CheckConstraint(principal != delegate)` (model and migration) | `test_self_grant_rejected_by_db_and_api` | 1 failed |
| epoch bump in `update_binding` | `test_importer_disable_reenable_and_remap...`, `test_update_binding_epoch_and_role_change` | 2 failed |
| manifest-omission disable in the importer | `test_manifest_omission_and_disable_command_void_grants_then_reenable_does_not_revive` | 1 failed |
| Activity exclusion (grant events also written to `Activity`) | `test_grant_events_not_in_activity_api_two_boards_one_org` | 1 failed |

## Regenerated artifacts

- `backend/dealroom/operations.json`: +50 lines, only the five new operations (`dealroom_sign_DelegationGrantListView_endpoint_get|post`, `...RevokeView...post`, `...RenewView...post`, `...DelegationAuditView...get`), all `boundary: staff`, `human_only: true`.
- `tool_map.json`: five `human-only:not-agent-callable` entries (the file is now key-sorted, so two existing lines moved).
- `dealroom_tools.json`: **no delegation tool exists** (the generator skips `/dealroom-sign/delegation/` paths; `mcp-server/coneshare_mcp/dealroom.py` is unchanged from the base). The file did change by +121/-1 lines for **pre-existing drift**: the committed file had not been regenerated since slices C1b/E1 (`SignatureEmailRetryView`, `SignatureSignerRevokeView`, sender `board_id`/`placement`/`requester`/`company`/`title` input fields). Codex checked that every added item matches a capability already at the Send base and keeps its human-only flag. Say so in the merge note, or revert that file and regenerate at deploy.
- OpenAPI regenerated cleanly (0 errors); the file is git-ignored.

## Walk

1. **Test stack `https://h-do1.tailb554cd.ts.net:8828`** (unit `hermes-board-sign-fields`): the unit's `WorkingDirectory` drop-in was pointed at `/root/worktrees/board-delegation`, the unit restarted, walked, then **restored to `/root/worktrees/board-sign-honest-send` and restarted** (`systemctl is-active` = active, overview 200). Its Send is `fleet-dealroom-preview-boardroom-send-web-1` (`:9080`), which returns 404 for `/delegation/*`: it cannot run this Send branch. The walk (light and dark, 390 and 1440 px, no page or console errors) therefore shows the real board shell: History renders from the preview Send, the Delegation button opens the page, and the page shows "Delegation isn't available on this Send yet." with Retry. Screenshots `screenshots/teststack-*.png`. **The end-to-end walk on the preview stack awaits a preview deploy of this Send branch.**
2. **Isolated end-to-end on loopback** (fictional users `dan`, `priya`, `becki`@example.test; throwaway SQLite Send running this branch on :9181; this board branch on :8838; nothing shared and nothing live was touched; both stopped afterwards): the principal creates a standing grant through the real Send, creates a one-off from the request's people row, renews, is refused for self / unknown delegate / body principal with the right `reason`, revokes; the delegate sees the grant as received and read-only; a `manager` binding sees the whole board's log. Screenshots `screenshots/e2e-*.png`.
3. **Browser harness** (`tests/sign_delegation_ui_harness.cjs`): light and dark at 390 and 1440 px, no horizontal overflow, real theme applied (background luminance asserted), no console errors beyond the deliberate refusals. Screenshots `screenshots/harness-*.png`.

## Deviations from the brief

- **`own_slot` on the request detail** (Send `views.py`/`delegation.py`, board `sign.js`): the brief says "Only this request" is offered from a request's people row, but the board had no way to learn the caller's `SignerAccess` id. The detail response now carries `own_slot: {signer_id, email}` for a verified human context and only for the caller's own open slot; never another signer's id. Tested.
- **`delegation_enabled` and delegable-slot rules** (EDD S3 list) are D3; D1 grants do not check them.
- **All five routes are human-only, GETs included** (EDD says "any human binding" for the reads; a service context has no use for them).
- **422 body** is `{code:'invalid_grant', reason}`; reasons: `self delegate_not_on_board delegate_disabled not_your_slot slot_closed expiry_too_long expiry_in_past unsupported_scope bad_request idempotency_conflict not_renewable`. A replay returns 200 with the same row; a replay with different terms returns 422 `idempotency_conflict`.
- **Renew of a grant whose binding or user has changed answers 200 with the now-revoked grant** (not an error): Dealroom's atomic dispatch rolls back every >=400 response, which would undo the permanent void. Revoking a superseded (renewed) grant revokes the renewal chain.
- **User deactivation voids the grant permanently** (`binding_changed`), not just fails the predicate: a deactivate/reactivate toggle must not revive authority (the brief's "never revive").
- **One-off expiry is capped at the slot deadline**; slot liveness is `counterparty.access_state() == 'welcome'` plus request not ended (reviewer round 1).
- **The test-stack `WorkingDirectory` was repointed and restored**, as above.
- **Reviewer family.** The brief names Claude as the Gate-3 reviewer; this run's coder was Claude, so the cross-family reviewer was Codex, as the task instructed.

## Not verified here

- **PostgreSQL.** There is no Postgres in this sandbox. Row-lock behaviour (`select_for_update(of=('self',))`, one lock order: bindings by pk, then grants by pk) is covered by tests that record the lock requests, not by concurrent execution. Run the grant tests and the importer on PostgreSQL before deploy (EDD S9 asks for Postgres tests from D3 on).
- The full `test_placement*` suites (see above).
- Real Sign: D1 never calls it.

## Deploy needs (D1 only)

1. Merge/deploy the Send branch and run `manage.py migrate dealroom_sign` (0004, additive, reversible). Re-import each board's manifest or run `disable_board_binding` as part of the offboarding runbook (S3): the import now disables every binding of the board that the manifest omits, so review the dry run first.
2. Regenerate `operations.json`/OpenAPI/MCP if other slices landed first (`manage.py dealroom_registry --write`, `spectacular`, `generate_registry_tools.py`).
3. Deploy the board branch; no config change. Reads and writes need the board's proxy key and a verified human sign-in (`tailscale` or `cloudflare_access`).
4. Then walk the Delegation panel on the preview stack (fictional users) and show Dan the panel (EDD S11 wait).
5. D1 sends no mail and changes no signer-visible behaviour, so rollback is: redeploy the previous images; migration 0004 can stay or be reversed.
