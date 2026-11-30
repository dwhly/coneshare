# RESULT — Sign delegation D3 (sign for someone + certificate/audit evidence)

| Repo | Worktree | Branch | Base |
|---|---|---|---|
| Send | `/root/worktrees/send-delegation-d3` | `agent/sign-delegation-d3` | `77c0071d` |
| Board | `/root/worktrees/board-delegation-d3` | `build/sign-delegation-d3` | `3200f9c` |
| Sign fork | `/root/worktrees/sign-delegation-d3` | `agent/sign-delegation-d3` | `3a6672dda` (live-image branch `agent/c4a-sign`) |

Brief: `docs/edd/briefs/sign-delegation-slice3.md` (fleet-dealroom, `agent/edd-delegated-signing`).
No deploy, no image build, no live or preview change.

## What D3 does

A delegate with a valid grant signs for the principal from the board. `sign_for.decide` (web request) checks everything under the EDD lock order and journals one immutable `decision`; the single dispatcher (`manage.py run_sign_for_dispatcher`, to run in `send-web`) then creates marks, inserts mark text first, applies the principal's typed fields, verifies by read and completes. Recovery is by positive read-back only: no write is re-sent after an ambiguous dispatch, otherwise the slot is `fenced` (exit: Void). Publication is gated, marks are validated on every reconcile, the Sign certificate names the delegate, and Send checks the standalone and embedded certificate.

## Files

Send (`backend/dealroom_sign/`): `sign_for.py` (new, ~1,000 lines), `delegation_mail.py` (new), `management/commands/run_sign_for_dispatcher.py` (new), `migrations/0005_delegated_signing.py` (new), `models.py` (+`DelegatedSigning`, `DelegationEffect`, `SignerAccess.principal_write_at`, `Workflow.voided_at`, `SignatureRequest.delegation_revision`), `views.py`/`urls.py`/`serializers.py`/`operations.py` (+`DelegationSignForView`, human-only), `recipient_proxy.py` (mark-field denial, reserved wording, principal-write fence), `exports.py` + `views.py::page_artifact` (revision + fence capture and recheck), `workflows.py` (gate, `record_private_fact`, certificate check, void recheck, slot-open and copy mail, quarantine codes), `delegation.py` (`signable_slots`, audit `delegated_signings`), `requests.py` (list rows offer `sign_for`), registry artifacts (`operations.json`, `tool_map.json`, `mcp-server/scripts/generate_registry_tools.py` skips `/sign-for`; `dealroom_tools.json` unchanged, so no agent tool exists), tests `test_delegated_signing.py` (see `evidence/`; 70+ test functions, 120+ cases) and `tests/fixtures/reserved_wording_vectors.json`. One existing assertion in `test_delegation_grants.py::test_registry_tool_parity_delegation` was extended (it forbade any other `*Delegation*` operation; the two sign-for operations are now allowed and asserted human-only).

Board: `sign_view.py` (routes, `is_sign_write`, board-observed client IP/UA), `dealroom.py` (`invalid_sign_for` 422 passes with its reason), `static/sign.js` (offers on History rows and the request page, the Sign-for panel, outcome polling, reasons), `tests/test_sign_delegation_d3.py`, `tests/sign_delegation_d3_ui_harness.cjs`. One existing harness assertion changed: D1's placeholder "Signing for someone else arrives in a later update." is replaced by the D3 line in `sign_delegation_ui_harness.cjs` (deliberate: that text is what D3 removes).

Sign fork (first-party, excluded directories, free): `chief/certificate/extras-core.ts` (pure logic), `extras.ts` (Prisma + Konva glue), `reserved-wording.ts` (+ shared vectors JSON), tests `extras.test.ts`, `reserved-wording.test.ts` (`node --experimental-strip-types --test chief/certificate/*.test.ts`: 7 pass); `packages/fleet-ui/signature-styles.tsx` (typed-signature text refused before PNG rendering). Upstream: `generate-certificate-pdf.ts` +6/-1 and `render-certificate.ts` +9.

## Sign fork ceiling (STOP rule)

`git diff --numstat d3b7f7c6...<head>` minus `chief/spike/first-party-directories.txt` (script: `budget.py`):

| | files | lines |
|---|---|---|
| Base `3a6672dda` (reproduces the EDD) | 29 | 782 |
| D3 head | **29** | **798** |
| Ceiling | 30 | 822 |

D3 adds 0 upstream files and 16 upstream lines (limit 24). Headroom left: 1 file, 24 lines.

## Red → green

- Send: on base `77c0071d`, `test_delegated_signing.py` fails at collection (`ImportError: cannot import name 'delegation_mail'`; `evidence/send-red-on-base.txt`). On head: all pass (named tests are listed in the file; each name in the brief's D3 list is covered except the Postgres-only ones, see below).
- Board: on base `3200f9c`, `tests/test_sign_delegation_d3.py` fails 16 of 17 non-browser cases (`evidence/board-red-on-base.txt`); on head all pass, plus the D3 and the D1 browser harnesses.
- Sign: `extras.test.ts` and `reserved-wording.test.ts` 7/7.

## Suites

- Send non-placement files (32 files, placement suite skipped): head 736 passed, 0 failed; base 653 passed, 0 failed (`evidence/send-head-nonplacement.txt`, `send-base-nonplacement.txt`). Difference = the new file.
- Board full suite: see `evidence/board-head-full.txt`.
- Browser harness: `node tests/sign_delegation_d3_ui_harness.cjs` prints `sign-for: passed` (light/dark at 390 and 1440 px, no console problems other than the deliberate 409).

## Mutation evidence

`evidence/mutation.txt`: 13 guards (grant at signing time, revoke-before-decision, no re-delegation, human-only, principal-write fence, reserved wording, publication gate, no resend, interim reads, interim exports, mark validation, Finish resend, void recheck, compensation). Each fails its named test and was restored byte-exactly. Note 3: the view guard alone is shadowed by the registry's human-only gate, so it has its own source-level test, and the combined removal of all three layers fails the behaviour test.

## Not run / not done (honest list)

- **The EDD's three Postgres-only tests are still not written** (the r6 fold added and ran PostgreSQL interleavings for Void vs the dispatch boundary only, `test_delegated_signing_pg.py`; the three names exist only in the EDD and the brief): `test_offboarding_and_decision_are_ordered`, `test_offboarding_disable_first_denies_while_roster_lists_principal`, `test_void_commits_while_reconcile_paused_after_artifact_read`. SQLite ignores `FOR UPDATE`; the lock order is implemented as written but unproven on Postgres. The Void-vs-publication ordering has only a source-order test.
- **Users lock:** Django has no `FOR SHARE`; `_lock_all` takes `FOR NO KEY UPDATE` on the two Send user rows instead. Stricter than the EDD, never weaker.
- **Pinned-image e2e** (`test_sign_for_lifecycle_against_pinned_image`, `delegated_sign_pat_robin` harness with Mailpit) and the Sign image build are deploy-time work. The native calls (`envelope/field/create-many`, `envelope/field/delete`, tRPC `envelope.field.sign` / `recipient.completeDocumentWithToken` through the private listener, value shapes, and the `RECIPIENT_ALREADY_SIGNED` text) follow the EDD but have only been exercised against `FakeNative`. Expect fixes there.
- **Certificate rendering in Sign** (Konva/Prisma glue in `extras.ts`, the two hook sites) is not built or run here (the Sign checkout has no `node_modules`); the pure logic is tested. The Send side tests the checks against reportlab-made PDFs, and `pypdf` extraction of the real Konva output on the pinned image is still to prove.
- **Denials are not durable:** Dealroom rolls back error responses, so a denied sign-for leaves no `GrantEvent(denied)` or journal row (the 409 and the board message are the record). `decision.allowed` is therefore always true in stored rows.
- **Resend/redistribute fence:** the Send base has no resend or redistribute endpoint (R8 not in this base), so there is nothing to fence yet; `guard_principal_write` and the export fence exist.
- **Pages viewed:** the board sends `pages_viewed: []` (the request page's page tracking is not wired to the panel), so the review evidence records the disclosure hash and time but no pages.
- **Void:** the request-level Void endpoint and board action were added in the Gate 3 folds (see below); there is still no general request Void outside a delegated signature.
- **Reminder/notification wording** for the grant, slot-open, completion and delegate-copy mail is plain text (no HTML template); mail goes through `fail_silently=False`, never blind-resent.
- §7.3 text: the request's people rows carry `signed_by:{name, for[, grant for humans]}` (agents get name and for only) and the board shows "by Becki Brown (authorized delegate) · grant DG-…"; the Activity-feed sentences for delegation and the board's relabel of the native audit PDF ("Sign slot log (names the recipient slot, not the person)") are **not** done. Self-signing shows no delegation text (tested).

## Deploy needs (not done)

1. Migration `0005_delegated_signing` on Send.
2. Run `manage.py run_sign_for_dispatcher` as one process in `send-web` (it needs the private-listener key file).
3. Sign image from `agent/sign-delegation-d3`; set `FLEET_DELEGATION_TEAM_IDS`, leave `NEXT_PRIVATE_USE_PLAYWRIGHT_PDF` unset, turn `includeSigningCertificate` on.
4. Send settings: `SIGN_DELEGATION_CERTIFICATE = {'include_signing_certificate': True, 'playwright_pdf': False}` and per-board `delegation_enabled: true` (and `public_url` for mail links). Without them every slot is "not delegable".
5. Offboarding runbook step one: `manage.py disable_board_binding <board> <login>`.

## Gate 3

Reviews: `docs/edd/reviews/sign-delegation-d3.gate3-r*.md` in `dwhly/fleet-dealroom` (`agent/edd-delegated-signing`). Reviewer: Codex (`codex exec`, read-only, high reasoning).

**r1: CHANGES-REQUIRED (9 MAJOR, 3 MINOR, 1 SHOULD-ADDRESS). Folded in the r1 fold commits:**

| # | r1 finding | Fold |
|---|---|---|
| 1 | native payloads (string ids, lower-case types) | numeric `fieldId`, upper-case `FieldType`, DATE boolean, numeric delete id; `test_native_request_shapes_match_signs_schemas` |
| 2 | restart could resend Finish; compensation not journaled | `step=complete:dispatched` before the call, restart reads back only; compensation journaled as `compensating` and re-reads before acting; `test_restart_after_finish_dispatch_reads_back_only`, `test_restart_during_compensation_...` |
| 3 | HTTP under the decision lock; user/access lock breadth | page sizes read before the transaction (fixture asserts no lock is held); `_lock_all` takes `of=('self',)` for the access row. **Not folded:** the base `workflows.reconcile` holds the Workflow lock across its remote reads. Void therefore waits for an in-flight reconcile. Safety holds (never published after a committed Void, never voided after publication); liveness differs from the EDD. Refactoring `reconcile` is outside D3 and needs the Postgres harness. |
| 4 | verification ignored values | every planned value compared, and each confirmed by its recipient-bound insert audit row; `test_verification_checks_every_planned_value_not_just_which_fields`, `test_signature_value_needs_its_bound_audit_row` |
| 5 | audit shape; late confirmation never resumed | native shape (`data.fieldId` = `secondaryId`, `data.field.data`, `data.recipientId`); a fenced op resumes only from positive evidence (late-visible creation or insertion) without resending; `test_late_visible_*` |
| 6 | page response escaped the fence | recheck after the stored page is read and before serving; recheck after remote staging before the artifact row is written; `test_page_response_is_rechecked_after_the_stored_page_is_read` |
| 7 | post-seal check searched whole-PDF text | mark text must sit in its journaled box on its journaled page; the line must be on an embedded certificate page (after the source pages) that also carries the recipient's email; hash line required; `test_post_seal_check_binds_mark_position_and_recipient_row` |
| 8 | one fenced op starved the dispatcher | `last_attempt_at`, least-recently-attempted first; `test_one_fenced_operation_does_not_starve_the_dispatcher` |
| 9 | no human exit | `POST requests/{id}/delegation/void` (human, writer/manager, only with a fenced/paused op), board button and stalled/paused states; the dispatcher performs the native cancel after `voided_at` committed (`cancel_voided`); `test_void_*` and the browser harness. The path is `delegation/void` on purpose: the base asserts that `requests/{id}/void` does not exist. |
| 10 | one-off completion showed "no authority" | the caller's own operation is always returned and shown; `test_panel_keeps_showing_the_operation_after_the_one_off_grant_ends` |
| 11 | `data:image/` prefix bypassed wording | only a real base64 image URL is exempt (Send and Sign share the vectors file) |
| 12 | delegate copies duplicated per op | key is request + completion + copy kind (+ recipient via the effect's unique key) |
| 13 | `or True`, weak page test, evidence wording | removed; real page-endpoint test; Postgres tests described as neither written nor run |

Board evidence: the 6th failure in the first full run was `test_sign_prompt.py::test_09_real_browser_layout...`, caused by my overriding `NODE_PATH` (a Playwright build without the matching browser). The full run in `evidence/board-head-full.txt` uses the stock environment.

**r2: CHANGES-REQUIRED (r1: 7 fixed, 5 partial; new 14-17). Folded in the r2 fold commits:**

| # | r2 finding | Fold |
|---|---|---|
| 2 | compensation calls not journaled | each native compensation call is journaled (`plan.comp_dispatched`) before it is sent and confirmed (`comp_done`) after; a restart treats a dispatched call whose effect is visible as done, and fences (never resends) when it is not; `test_compensation_calls_are_journaled_...`, `test_compensation_dispatched_call_with_visible_effect_continues`, `test_restart_during_compensation_never_repeats_a_dispatched_native_call` |
| 4 | any historical matching audit row accepted | the field's LATEST effective mutation (insert or uninsert, by time then order) must be the planned insertion; `test_a_later_principal_write_supersedes_the_planned_insertion`, `test_a_removal_after_the_planned_insertion_also_supersedes_it` |
| 7 | line bound only to an email on the same page | line must sit in the recipient's own column directly below their email with no other email between; `test_certificate_line_must_sit_in_the_recipients_own_row` |
| 9 | no Void for the principal/manager | `requests/{id}` carries `delegation` (stalled/paused state, `can_void`) for people who may Void; the request page shows "Delegated signature needs attention" with the Void button (harness) |
| 14 | Void open to any writer | `may_void`: board manager, the request's creator or a collaborator, or the principal/delegate of that very operation; unrelated writers get 403 (`test_void_authority_...`, `test_void_is_the_human_exit_...`) |
| 15 | failed cancel stops the dispatcher | `cancel_voided` contains failures with backoff on `Workflow.next_attempt_at`/`attempts`, never blocks other ops; the command loop catches per-cycle errors; `test_a_failed_native_cancel_backs_off_...` |
| 16 | "Nothing was signed" after Void | a voided op reports `voided` and the board says so without claiming anything about signatures; harness uses the real `failed/voided` response |
| 17 | recovery bypassed the deadline | deadline checked before every new forward write (create, each field, Finish) and before resuming a fenced op; `test_recovery_after_the_deadline_never_authorises_new_writes` |
| 13 | manual revision bumps | the other-slot case now decides, stages and signs a real `DelegatedSigning` through the module's own journal writer |
| 3 | Workflow lock across remote reads (reviewer: acceptable as SHOULD-ADDRESS) | unchanged; needs the Postgres harness and a `reconcile` refactor outside D3 |

Board full-suite evidence: the stock-environment run shows the five known baseline failures (`test_brand_labels`, three `test_cloud_edition`, `test_service`) plus `test_hermes_session_attach::test_abrupt_viewer_cancellation_does_not_end_shared_child`, which passed twice on its own and failed only while the Send suite and the reviewer ran on the same host. The final run is in `evidence/board-head-full.txt`.

**r3: CHANGES-REQUIRED (fixed 2, 9, 14, 15; partial 4, 7, 13, 16, 17; new 18). Folded in the r3 fold commits:**

| # | r3 finding | Fold |
|---|---|---|
| 4 | equal-timestamp ties broken by response order | mutations sharing the latest timestamp that disagree are not a confirmation, whatever their order; `test_equal_timestamp_conflicting_mutations_are_not_a_confirmation` |
| 7 | only a 24-character prefix located in the row | the whole attribution (whitespace-insensitive, since Konva wraps by character) is compared against the text of the recipient's own row region (from their email down to the next recipient's email); `test_certificate_attribution_is_bound_whole_to_the_recipients_row` |
| 16 | lost cancel response became `request_ended`; Void not shown at once | a committed Void is shown at once as `failed/voided` and `request_ended` is replaced by `voided` when the request was voided; `test_cancellation_seen_after_a_lost_response_keeps_the_void_reason` |
| 17 | deadline checked before another remote read | re-checked after the last read and before the Finish dispatch; the gateway's HTTP timeout is bounded by the remaining budget; `test_deadline_is_rechecked_after_the_last_read_and_before_finish` |
| 18 | after a committed Void, forward dispatch continued while the native cancel was backing off | `advance` stops all forward dispatch for a voided workflow (read-back, completion detection and terminal handling continue), `decide` refuses a voided request; `test_committed_void_stops_forward_dispatch_but_not_other_requests`, `test_a_voided_request_cannot_be_signed_for` |
| 13 | `or True` again; second-slot test bypassed decision/dispatch; board baseline | tautology replaced by a real two-request test; **second-slot progression through the real decide/advance path is still not exercised** (it needs a second delegable principal in the fake native; the writer path is the module's own `_set`) and the Postgres tests remain unwritten; matched board baseline: see `evidence/board-base-full.txt` vs `board-head-full.txt` |

**r4: CHANGES-REQUIRED (fixed 4, 7, 16; partial 17, 18; new 19, 20; 3 and 13a/b remain SHOULD-ADDRESS). Folded in the r4 fold commits:**

| # | r4 finding | Fold |
|---|---|---|
| 17 | transport budget fixed once per `advance` | the gateway keeps an absolute deadline and recomputes `_remaining()` for EVERY native call (owner API client timeout and recipient transport alike); a spent budget raises an uncertain `deadline_exceeded`; `test_each_native_call_is_clipped_to_what_is_left_of_the_budget` (fake clock, supplied `timeout`) |
| 18 | Void read from a cached Workflow object | `_stop()` re-reads `voided_at` from the database at every forward-dispatch boundary (before marks, before each field, before Finish and after the last read before Finish) and in fenced recovery; `test_void_committed_during_the_first_read_...`, `..._between_staged_fields_...`, `..._during_the_native_read_...`. Residual: a native write already in flight when Void commits still lands (one call; the post-seal gate and the cancel cover it). |
| 19 | row region reached into the second column | the region is bounded to the renderer's first column (30% of the table content, margins symmetric: `ex + 0.30 x (page - 2 ex)`); realistic 612-pt fixtures with second-column text interleaved; `test_certificate_row_uses_only_the_first_rendered_column` |
| 20 | request page said "Finishing" after a committed Void | the voided state renders first, no Void button; harness exercises the pending-cancellation response |

Mutation (r4 guards): removing the database re-check, the column bound, or the per-call clipping each fails its named test.

**r5 (final round; cap reached): CHANGES-REQUIRED. 19, 20 fixed; 3, 13a, 13b remain SHOULD-ADDRESS (accepted by the reviewer); 17, 18 and 21 open at the review.**

- 21 (substring email match) is fixed after the review, with `test_certificate_row_matches_the_whole_email_not_a_substring`. It was NOT re-reviewed.
- **17 open (reviewer: blocking).** The per-call timeout is an httpx phase timeout, not a wall-clock deadline: a call can overrun the 35 s budget by up to one phase timeout and a Finish body can be sent just after the deadline. Fix needs a cancellable wall-clock deadline across connect/upload/response on both transports, with expiry journaled as ambiguous.
- **18 open (reviewer: blocking).** `_stop()` re-reads Void at each boundary, but Void can still commit in the window between that check and the native send (the journal write and the HTTP send are separate steps). Closing it needs a shared interlock between Void's commit and the dispatcher boundary (for example a short-held row lock taken by both, with the native send ordered after a committed "dispatch claimed" marker that Void respects). Needs the PostgreSQL interleaving harness to prove.
- The two blockers are residual windows of one native call after a committed Void or the deadline. They do not weaken the grant check, the human-only gates, the position-aware certificate gate, or the post-seal publication gate; but under the EDD's contract ("no write after a committed Void or past the deadline") they are open, so this slice is NOT approved.

**r5 fold (Send `036b3781`, board `2c3a47f`). Tests first: each new test fails on `18b4503c` (`evidence/r6-red-sqlite-18b4503c.txt`: 10 of 11, the 11th is the clean-Void control; `evidence/r6-red-pg-18b4503c.txt`: 2 of 2) and passes on head.**

| # | r5 finding | Fold |
|---|---|---|
| 17 | per-phase httpx timeout, not a wall-clock deadline | `DeadlineTransport`: each native HTTP request (owner API through `Documenso(..., transport=)`, private listener through `httpx.Client(transport=)`, every page of a paginated read) runs as one asyncio task under `asyncio.wait_for(remaining)`, so connect, upload and the whole response share ONE absolute deadline; on expiry the connection is closed mid-flight and the call raises `deadline_exceeded` (uncertain). HTTPX's own phase timeouts sit 1 s beyond it. A spent deadline inside a write or its read-back is journaled by `_spent` as `fenced/outcome_unknown` (step kept as `...:dispatched`, fact carries the call); it is never re-sent (completion read-back or Void only). Tests drive the real HTTPX stack against a local TCP server: a response trickled one byte per 30 ms (old code: success after 1.7 s), the same on the owner API, five paginated pages, a 16 MB upload the server never reads (server never gets the full body), a 1 s connect (never reaches the send), and the journaling. |
| 18 | Void could commit between the dispatcher's check and the native send | `_authorize`: every native write (marks, each mark text and field, Finish, each compensation call) takes `SELECT ... FOR UPDATE NOWAIT` on the Workflow row, re-reads `voided_at` and the deadline, and journals the call as dispatched in the same transaction; the lock is released before the send (no HTTP under a DB lock). A locked row (a Void committing, a reconcile) yields the cycle without sending. `void_workflow` takes the same lock (blocking) and, under it, flags every op whose journal shows a dispatched-but-unconfirmed write: fact `signer.delegation_void_in_flight`, return `(True, 'in_flight')`, endpoint `{"voided": true, "reconciliation": "pending"}`, op shown and ended as `voided_in_flight` (never a clean `voided`); the board says the step may have landed after the Void and never "Nothing was signed". |
| 21 | substring email match | (fixed after r5 in `18b4503c`) whole-address match; re-review requested in r6 |

PostgreSQL (throwaway `postgres:16-alpine`, removed after the run): `test_delegated_signing_pg.py` interleaves two real connections. (A) the dispatcher is parked inside its boundary transaction: Void waits for the row lock, then reports the write in flight. (B) Void is parked inside its transaction with `voided_at` written: the boundary sends nothing and yields; later cycles send nothing. The whole D3 Send set (grants, D3, r6, PG; 175 tests) also passes on PostgreSQL (`evidence/r6-green-pg-036b3781.txt`). On SQLite the PG file skips; `test_every_dispatch_boundary_takes_the_workflow_lock_with_the_void_check` records the lock/check/journal order instead.

Mutation (`evidence/r6-mutations.json`, frozen copy of `036b3781`, each restored with a clean `git status`): removing the wall-clock `wait_for` (5 tests fail), the `outcome_unknown` journaling (1), the advance-level catch (1), the boundary Void check (4 SQLite + 1 PG), the boundary row lock (1 SQLite + 2 PG), NOWAIT (1 PG), Void's in-flight detection (2 + 1 PG), the compensation boundary (1), the `voided_in_flight` cancel outcome (1), the panel reason (1), the endpoint flag (1) each fails a named test.

Suites on the fold heads: Send non-placement (34 files) **788 passed, 2 skipped (the PG file), 0 failed** (`evidence/r6-send-nonplacement-036b3781.txt`). Board full suite on `2c3a47f`: 1357 passed, 104 skipped, 5 failed; the failure set is identical to the base set (`evidence/r6-board-failure-diff.txt`). Board D3 harness: red on `1444e37` (no in-flight wording), green on head.

Residual (declared): with r5 #3 unchanged, a slow `reconcile` holding the Workflow lock makes the dispatcher yield its boundary, so an op can fence on its deadline meanwhile (safe: nothing is sent). A recovery read-back after the deadline still runs with a 0.1 s budget (pre-existing). Native write paths have still only met `FakeNative` and the local test server, not the pinned Sign image.

**r6: CHANGES-REQUIRED (17, 18, 21 partial; new 22-26 MAJOR, 27-28 SHOULD-ADDRESS). Folded in Send `cc533b9f`, `54381690`, `98bc4aca` (board unchanged since `2c3a47f`). The new tests fail on `3c8b997d` (`evidence/r7-red-sqlite-3c8b997d.txt`: 20 of the 23 cases in `test_delegated_signing_r7.py`, plus the reshaped r6 resolver test and the 5 updated older tests; the 3 that pass there are no-false-reject controls that pin new certificate guards under mutation; `evidence/r7-red-pg-3c8b997d.txt`: the deadlock test) and pass on head.**

| # | r6 finding | Fold |
|---|---|---|
| 22 | a stall after the budget was taken could still send late; `asyncio.run` waited for a slow resolver | `asyncio.timeout_at(end)` on the same monotonic clock `_limit` computed `end` on; `end` re-checked in an HTTPX request hook right before the connection; an answer after `end` is discarded (uncertain); own event loop closed without waiting for resolver threads. Tests: stall inside the transport, slow resolver on both transports (`socket.getaddrinfo`), loop-blocking late answer, blocking stall before the send. |
| 23 | expiry in the opening read / in compensation not journaled | `advance` runs `_spent` for an expired staging/completing op before its first read; after the deadline writes are refused before sending while reads keep their own cap (read-only completion read-back works); `sign_call_timeout` = per-call cap with budget left, `deadline_exceeded` = the op's deadline only; a deadline in compensation goes through `_spent` with `comp_dispatched` kept. |
| 24 | Void missed fenced/paused ops with an unresolved write | Void flags every ACTIVE op whose journal shows a dispatched-but-unresolved call. A Void after a lost Finish or creation is therefore `reconciliation: pending` / `voided_in_flight` (four older tests updated); a fence with nothing dispatched is still clean (control). |
| 25 | a late Finish overwrote the outcome; the request page dropped it | `_signed` after a committed Void records `terminal/voided_in_flight` with the native `completion_audit_id`, a `signer.delegation_completed_after_void` fact and no completion notice; the request page keeps showing it after the cancel; a CANCELLED read keeps `voided_in_flight`. |
| 26 | `o'dan@`, wrapped `….evil` and wrapped other rows accepted | the first column is one whitespace-free stream; every complete occurrence of every recipient address is a row start (an occurrence continued inside its own fragment is another address, a longer address covering it shadows it), every other address-shaped token too (unlisted lookalikes), attribution lines are masked; exactly one principal anchor, no overlapping row starts, the exact line between that anchor and the next row start. Standalone and embedded. |
| 27 | FOR UPDATE could deadlock with a decision's deferred FK check | `FOR NO KEY UPDATE` for the boundary (NOWAIT) and Void; only SQLSTATE 55P03 yields. PostgreSQL two-connection test. |
| 28 | two transport tests could not be red / pagination gap | connect test patches `socket.getaddrinfo` (both stacks); the last page trickles past the deadline. |

Mutation (`evidence/r7-mutations.json`, frozen copies of `54381690` for R1-R13 and R21-R28, `98bc4aca` for the certificate guards R14-R20): 28 guards, each removed alone fails at least one named test (PostgreSQL ones on the throwaway container), each restored with a clean `git status`.

Suites on `98bc4aca`: Send non-placement (35 files) **811 passed, 3 skipped (the PostgreSQL file), 0 failed** (`evidence/r7-send-nonplacement-98bc4aca.txt`); the D3 Send set on PostgreSQL (grants, D3, r6, r7, PG files) **199 passed** (`evidence/r7-green-pg-98bc4aca.txt`). Board unchanged since `2c3a47f` (full suite there: 5 failures, identical to base).

**r7: CHANGES-REQUIRED (24, 27, 28 fixed; 17, 18, 21-23, 25, 26 partial; new 29, 31-33 MAJOR, 30, 34-36 SHOULD-ADDRESS). Two launches of r7 stopped on the provider's content filter while the reviewer ran its own socket experiments; the third reviewed from code, tests and recorded runs. Folded in Send `20391c4a` and `6bbf23fc`. New tests fail on `98bc4aca` (`evidence/r8-red-sqlite-98bc4aca.txt`: 13 of 15 then-new cases, the 2 passing are controls; `evidence/r8-red-pg-98bc4aca.txt`: the completion-vs-Void interleaving) and pass on head.**

| # | r7 finding | Fold |
|---|---|---|
| 29 | cutoff could drift past the journal's deadline; the last check preceded the socket write | `advance` hands the gateway the journal's own deadline (`dispatched_at + 35 s`), converted with a fresh clock pair in `NativeGateway.set_deadline`; every socket write (request line, headers, each body chunk) is checked against the call's end by an httpcore network-backend wrapper on the client's transport and proxy mounts (fail closed if that shape is missing). |
| 30 | a forward write's expiry went to read-back first | `deadline_exceeded` from marks, a field, Finish or the opening read goes straight to `_spent` (`outcome_unknown`, call kept); a later cycle's completion read-back resolves it. |
| 31 | Void could commit between `_signed`'s check and its write; CANCELLED path used a stale Void flag | `_under_void_lock`: the completion (state, fact, notice) and the CANCELLED/REJECTED terminal commit in one short transaction holding the Workflow row lock Void takes (NO KEY UPDATE, NOWAIT; busy = re-derive next cycle), Void read fresh under it. PostgreSQL test: Void waits while a completion is being recorded. |
| 32 | the cancel ended read-back before a late Finish's evidence was collected | in-flight ops end the cancel as `terminal/voided_in_flight` with `step='reconcile'`; the dispatcher keeps scheduling them and `_reconcile` (read-only; the gateway refuses writes) records a late completion's audit id and fact, or marks `reconciled` once the envelope is closed. |
| 33 | name and email runs joined into an address never printed; unlisted wrapped address no row start | the first column is read as the renderer's text runs (same font and size, same line or next line at the same left edge); runs are never glued; address-shaped tokens are found per run, so wrapped ones count. Fixtures draw names in a bold font as the renderer does. |
| 34 | display name equal to the address rejected a valid row | a name run equal to the address directly above the email run is the same row. |
| 35 | request page could hide the pending Void from an affected signer | `recovery()` picks the newest pending (then stalled) op the caller may see. |
| 36 | a repeated Void could report clean | pending while the durable Void-in-flight fact exists. |

Mutation (`evidence/r8-mutations.json`): 20 new guards (S1-S20; frozen copies of `20391c4a`, and `6bbf23fc` for S14, S19, S20), each removed alone fails a named test (S7 also on PostgreSQL), each restored with a clean `git status`. The r7 transport, journal and lock guards (R1-R13, R21-R28 in `evidence/r7-mutations.json`) are unchanged code; the r7 certificate guards were replaced by S12-S20.

Suites on `6bbf23fc`: Send non-placement (36 files) **828 passed, 4 skipped (the PostgreSQL file), 0 failed** (`evidence/r8-send-nonplacement-6bbf23fc.txt`); the D3 Send set on PostgreSQL **217 passed** (`evidence/r8-green-pg-6bbf23fc.txt`). Board and Sign unchanged since r6 (`2c3a47f`, `d32e5b4e7`).

**r8 (final round of the r6-r8 cap): CHANGES-REQUIRED.** Fixed per the reviewer: 24, 27, 28, 30, 31, 34, 35. Partial: 17, 18, 21-23, 25, 26, 29, 32, 33, 36. New: 37-39 MAJOR, 40-42 SHOULD-ADDRESS. The review loop stops here (cap reached); the r8 findings were folded afterwards and are **not reviewed**:

| # | r8 finding | Fold (Send `6e40017b`, `a93d2cfa`; unreviewed) |
|---|---|---|
| 37 | a fresh op handed the gateway a later cutoff than it journaled | the first dispatch journals `dispatched_at` from a fresh clock and re-derives the gateway cutoff from it before any write |
| 38 | a CANCELLED read settled an unsigned in-flight Finish | read-back continues past a closed envelope with an unsigned recipient, at most once a minute (`RECONCILE_BACKOFF`), for `RECONCILE_WINDOW` (15 min) after the cancel; settled `reconciled` with nothing found only after that |
| 39 | attribution inside another recipient's name run accepted | an attribution run must be exactly one line; a run that merely contains a line is not masked, so its addresses stay row starts |
| 40 | a Void retry after the cancel got 403/409 | on a voided request, the retry is authorised against the operations the Void-in-flight facts name and returns the pending result |
| 41 | an unexpected mounted transport bypassed the write guard | any populated mount that is not HTTPX's own transport is refused before sending (`sign_transport_unguarded`); `None` mounts fall back to the guarded pool |
| 42 | no NOWAIT test for the outcome lock | PostgreSQL test: with the row held elsewhere, recording a completion returns at once, writes nothing, and the retry records it |

New tests fail on `6bbf23fc` (`evidence/r9-red-sqlite-6bbf23fc.txt`: 8 of 8) and pass on head. Mutation (`evidence/r9-mutations.json`): 8 guards removed one at a time, 7 fail a named test (T7 on PostgreSQL); T4a (line matched as a substring) is an equivalent mutant given T4b and is recorded as such. Suites on `a93d2cfa`: Send non-placement (37 files) **836 passed, 5 skipped (the PostgreSQL file), 0 failed**; the D3 Send set on PostgreSQL **226 passed**. Board unchanged since `2c3a47f`, Sign since `d32e5b4e7`.

**Gate 3 status: NOT approved.** The last reviewed verdict is r8 CHANGES-REQUIRED; the r8 MAJORs (37-39) are folded with red-to-green tests and mutation checks but need a further review round before this slice can be called approved. Still not proven: real Konva certificate extraction and the pinned-image end-to-end run (deploy-time).

**r9 (review of the r8 fold): CHANGES-REQUIRED.** Fixed per the reviewer: 17, 22, 23, 29, 37, 41, 42. Partial: 18, 21, 25, 26, 32, 33, 36, 38-40. New: 43-45 MAJOR, 46-48 SHOULD-ADDRESS. One fold round (Send `db5ddecb`):

| # | r9 finding | Fold |
|---|---|---|
| 43 | a display name equal to the attribution passed the gate | an attribution run must be in the principal's email face and no larger (the renderer draws names in `fontMedium`, email and attribution in the regular face); a line in another face is neither the line nor masked, on both certificate paths |
| 44 | a read begun inside the window could settle a Finish committed during it | the window is judged from the read's START; only a read begun after the window that sees a closed envelope and an unsigned recipient settles `reconciled` |
| 45 | a 404 read-back settled `reconciled` | any read error, 404 included, leaves the op unresolved (no deletion shortcut) |
| 46 | Void retry authority changed after the cancel | the fenced/paused ops that authorised the Void are recorded with it (`signer.delegation_void_eligible`, same transaction); a retry after the cancel is authorised against exactly those (plus the usual manager/creator/collaborator rule) |
| 47 | unresolved read-back polled every minute forever | after the window: read back every 15 min (`RECONCILE_LATE_BACKOFF`) and a one-time private fact `signer.delegation_reconcile_unresolved` on the request; never settled without a conclusive read |
| 48 | evidence overstated (r9 backoff test, T4a) | the r9 backoff test uses its own timing values and asserts the op is still eligible before checking backoff; a spaced-extraction case (`becki @example.test` in a prefixed run) fails on the T4a substring mutant |

New tests fail on `c5ecca5d` (`evidence/r10-red-sqlite-c5ecca5d.txt`: 6 of 8; the other 2 are a control and the T4a case). Mutation (`evidence/r10-mutations.json`, frozen worktree of `db5ddecb`): 8 guards (U1-U7, T4a) removed one at a time, each fails a named test, restored clean. D3 Send set on SQLite (grants, D3, r6-r10, PG file): **229 passed, 5 skipped (the PostgreSQL file)** (`evidence/r10-green-sqlite-db5ddecb.txt`). PostgreSQL and the full non-placement suite were not rerun for this fold. One existing test changed only mechanically: the r6 Void-endpoint wrapper passes the new `eligible` argument through. Board unchanged since `2c3a47f`, Sign since `d32e5b4e7`.

**r10 (review of the r9 fold, last round): CHANGES-REQUIRED** (`fd-edd-delegation` `docs/edd/reviews/sign-delegation-d3.gate3-r10.md`). Fixed: 45, 48. New: 49-51 MAJOR (a display name supplying both the address anchor and the line; a closed post-window read settling while a delayed Finish can still commit; a SIGNED recipient without a matching audit row, or a missing recipient, settled with no evidence), 52-54 SHOULD-ADDRESS. Not folded: this brief allowed one fold round. The r10 red-record count was corrected from 9 to 8 cases (r10 #54); nothing else changed. **Gate 3 status: NOT approved.**

<!-- AMEND1-BEGIN -->
## Amendment 1 rebuild (EDD amendment 1, Gate 2 APPROVED r7; brief `sign-delegation-slice3-amend-1.md`)

**Gate 3: three rounds run (r1 CHANGES-REQUIRED: 7 MAJOR + 4 SHOULD-ADDRESS; r2 CHANGES-REQUIRED: r1 #1/#3/#9 partial, no new MAJOR; r3 CHANGES-REQUIRED on r1 #1 only, #3 and #9 FIXED, no new MAJOR). Verdict at the round limit: CHANGES-REQUIRED with one residual (below); no new MAJOR defect after r1.** Reviews: `fleet-dealroom` branch `agent/edd-delegated-signing`, `docs/edd/reviews/sign-delegation-d3-amend-1.gate3-r1..r3.md`.

| Repo | Worktree | Branch | Base -> head |
|---|---|---|---|
| Send | `/root/worktrees/send-delegation-d3` | `agent/sign-delegation-d3` | `2ce725df` -> `fb91e739` |
| Board | `/root/worktrees/board-delegation-d3` | `build/sign-delegation-d3` | `2c3a47f` -> `d9abd88` (pushed to `origin` hermes-board and `fleet-board`) |
| Sign fork | not touched | | 0 files, 0 lines (stays 29 / 798) |

### What changed
- **Removed (Send runtime, `sign_for.py`):** the certificate parser (`source_page_count`, `_flat`, `_text_items`, `_mark_at`, `_ATEXT`, `_ADDRESS`, `_styled_items`, `_first_column_runs`, `_first_column_styled_runs`, `_anchors`, `_find_all`, `_line_in_row`, `_certificate_pages_ok`, `check_certificate`, `certificate_line`, `hash_line`, `COLUMN_ONE_PERCENT`) and its call in `workflows.py`; time settlement (`RECONCILE_BACKOFF/WINDOW/LATE_BACKOFF`, `VOID_ELIGIBLE`, `VOID_IN_FLIGHT`, `_reconcile`, `_reconcile_unresolved`, `_void_in_flight`, the `terminal` + `step='reconcile'` pseudo-state, `reconciled`, the retry branch of the Void view); the old `0005` (replaced, not followed by a 0006). Board: the `reconciliation==='pending'` toast and every `voided_in_flight` branch (`SIGN_FOR_VOIDED_IN_FLIGHT`).
- **Tests deleted:** 36 = 26 certificate-parser tests (8 + 6 + 6 + 3 + 3) and 10 time-settlement/void-flag tests (2 + 3 + 4 + 1), exactly the brief's lists, plus their PDF helpers (`pdf_pages`, `cert_items`, `mark_item`, `sealed_pdf`, `WIDE` in `test_delegated_signing.py`; `row`, `certificate`, `listed`, `BOLD/REG/SMALL` in `_r8`). Board: the `{'reconciliation': 'pending'}` pass-through case and the `voided_in_flight` harness modes.
- **Rewritten (the brief's five + one note):** `test_void_is_the_human_exit_for_a_fenced_slot_and_the_dispatcher_cancels`, `_r7::test_void_of_an_op_with_an_unresolved_write_is_not_reported_clean`, `_r7::test_request_page_keeps_the_in_flight_void_after_the_dispatcher_cancels`, `_r8::test_a_finish_that_lands_after_void_is_read_back_even_after_the_cancel`, `_r8::test_the_request_page_shows_the_pending_void_the_caller_may_see`, `_r8::test_a_repeated_void_still_reports_the_pending_write`. Slice3's `test_fenced_slot_exits_only_by_void` is unchanged and still true; the needs-review set is the new tests.
- **Adapted, not in the brief's list (assertions that named a removed body, reason or step; each keeps its property):** `test_delegated_signing.py::test_voided_operation_reports_voided_not_a_claim_about_signatures`, `::test_committed_void_stops_forward_dispatch_but_not_other_requests`, `::test_cancellation_seen_after_a_lost_response_keeps_the_void_reason`, `::test_decision_reads_the_source_pdf_before_locking_and_locks_only_its_own_rows` (the lock now sits in `_decision_tx`), `_r6::test_clean_void_of_a_fenced_op_still_reports_clean`, `_r7::test_a_finish_that_lands_after_a_committed_void_is_not_a_normal_signing`, `_r10::test_a_not_found_read_back_stays_unresolved` (404 now leaves `needs_review`), `test_delegation_grants::test_registry_tool_parity_delegation` (the Resolve view is exempted from the "no other Delegation view" sweep and has its own parity assertion). The dw fixture gained `SIGN_IMAGE_DIGEST` and a tested digest in `SIGN_DELEGATION_CERTIFICATE`.
- **Added (Send):** `delegation_certificate.py`; `d3_schema_preflight` + `d3_schema_amend1.json`; 0005 rewritten in place (single schema, marker in the same transaction); `needs_review` (admission lock, Void commit, `cancel_voided`, `record_closure`, `_review`, cadence, `delegation_evidence`); Resolve; the manifest readers (`storage.manifest`, `final_files`, board downloads, recipient room, both composers); certificate hash in every completion mail, the request page and History; the tested-image-digest gate; `client.cancel` returns the envelope it read so a correlated read records closure.
- **Added (board):** `signReviewItem` (review item for every human viewer, Resolve form with a 10-500 character reason, counter, `reviewed_read_id`), the Resolve route, wording for `stale_review`/`not_resolvable`/`already_settled`/403, the Void toast reads `review.length`, the delegation certificate row.

### Red -> green
- Send SQLite, new/rewritten tests on `2ce725df` (frozen worktree; the missing `delegation_certificate` module and `d3_schema_preflight` command stubbed so each test fails on its own, not at import): `evidence/amend1/red-sqlite-2ce725df.txt` **57 failed** (44 of the 45 new `test_delegated_signing_amend1.py` tests; the one that passes, `test_no_finish_authorized_after_void`, is a control: the base already stopped the boundary) + 13 adapted older tests. PostgreSQL: `evidence/amend1/red-pg-2ce725df.txt` **19 failed, 1 passed** (`test_decision_and_reconcile_provision_do_not_deadlock` is a control: the base held the lock across reconcile, so it was deadlock-free by serialising). Board: `evidence/amend1/red-board-2c3a47f.txt` (3 of the new tests fail on the base).
- Honest order note: the implementation was drafted before the new tests were run; the red record above is the new tests run against the base.

### Mutation checks (frozen detached worktrees of the head, restored byte-exactly, `git status` clean)
| Guard removed or weakened | Named test | Result | Restore |
|---|---|---|---|
| M1 preflight index-predicate compare reduced to "contains needs_review" | `narrowed_active_index_predicate` | 1 failed | clean |
| M2 remnant check allows empty/any D3 tables | `rejects_empty_or_nonempty_remnants_without_record` | 2 failed | clean |
| M3 marker check removed | `rejects_old_0005_record_even_with_empty_tables` | 1 failed | clean |
| M4 client_ua length 512 -> 300 in 0005 (snapshot compare) | `snapshot_regenerated_from_0005_equals_committed` | 1 failed | clean |
| M5 delegate veto moved after the manager check | `resolve_delegate_veto_first` | 1 failed | clean |
| M6 closure precondition accepts a local cancelled state | `resolve_needs_correlated_closure_evidence_not_local_cancelled` | 1 failed | clean |
| M7 stale_review check removed | `stale_review_refused` | 1 failed | clean |
| M8 require_human_board removed from Resolve | `agent_and_service_cannot_resolve` | 1 failed | clean |
| M9a a 404 read settles a needs_review op | `survives_404_cancelled_completed_unsigned_missing_recipient` | 1 failed | clean |
| M9b a clock (15 minutes after opening) settles a needs_review op | `needs_review_survives_any_clock` | 1 failed | clean |
| M10 decide without the Workflow lock first | `decision_and_void_serialize_on_workflow_lock` | 2 failed | clean |
| M11 voided_at recheck removed from the publication transaction | `certificate_filed_in_publication_transaction_and_vetoed_by_void` | 1 failed | clean |
| M12 a pypdf text read reintroduced in _reconcile_locked | `publication_never_reads_sign_certificate_text` | 1 failed | clean |
| M13 manifest bypassed in the delegate composer | `manifest_drives_board_room_and_every_composer` | 1 failed | clean |
| M14 (board) is_sign_write without the resolve path | `resolve_route_refuses_service_and_needs_csrf_and_preview_policy` | 1 failed | clean |
| M15 evidence in hand no longer waits for the Workflow lock | `evidence_in_hand_waits_for_a_resolve` | 1 failed | clean |
| M16 publication overwrites a workflow cancelled without a Void (NDA reset) | `cancelled_meanwhile_without_a_void` | 1 failed | clean |
| M17 delegation_certificate no longer a protected export kind | `certificate_is_human_only_for_exports` | 1 failed | clean |
| M18 certificate font set on the first page only | `every_certificate_page_draws_in_the_pinned_font` | 1 failed | clean |
| M19 preflight ignores checks on shared-table D3 columns (first form; not a valid mutation, see below) | `changed_check_on_a_shared_table_column` | no test failed | clean |
| M20 resolver notice looked up by login alone | `resolver_notice_is_scoped_to_the_operations_board` | 1 failed | clean |
| M21 delegate copy ignores a definite 552 | `delegate_copy_falls_back_to_link_only` | 1 failed | clean |
| M22 review item carries no outcome | `review_items_carry_the_outcome` | 1 failed | clean |
| M23 (board) every terminal item is called completed | `ui_harness` | 1 failed | clean |
| M19 preflight ignores checks on shared-table D3 columns | `changed_check_on_a_shared_table_column` | 2 failed | clean |
| M24 evidence in hand gives up after one lock timeout | `evidence_in_hand_outlasts_one_lock_timeout` | 1 failed | clean |
| M25 cancel_voided updates the revision row before locking the ops (first form; not a valid mutation, see below) | `cancel_and_resolve_do_not_deadlock` | no test failed | clean |
| M26 dispatcher _set waits without a bound for the revision row | `dispatcher_state_write_is_bounded` | 1 failed | clean |
| M27 delegation_certificate missing from the registry human-only kinds | `agent_key_cannot_export` | 1 failed | clean |
| M28 link-only mail omits the audit hash | `every_hash` | 1 failed | clean |
| M25 cancel_voided updates the revision row before locking the ops | `cancel_takes_the_op_rows_before_the_revision_row` | 1 failed | clean |

`evidence/amend1/mutations.json` (M1-M28; M15-M28 are the Gate 3 folds, run on the real worktrees with `git status` clean after each). M19's and M25's first forms failed no test (M25: the cancel/Resolve test cannot see the order because both take the Workflow lock first); each was replaced by a mutation of the guard and a test that sees it. M8 first passed against the mutant (the dispatch gate in `dealroom/hooks.py` already refuses non-human callers, so the view's own `require_human_board` was untested); the test now bypasses that gate (`dealroom.hooks.human_staff` patched) and then fails on the mutant.

### Suites (Send `fb91e739`, board `d9abd88`)
- Send non-placement (SQLite, every file except placement, 40 files): **860 passed, 31 skipped, 0 failed** (`evidence/amend1/r4-send-nonplacement-sqlite-4018d35c.txt`; the runner prints no summary line with `-q`, the counts are of its progress characters). Previous: 857 passed, 30 skipped at `fb91e739` (g6). The first run at `e4700948` had one failure, `test_crash_after_native_commit_resolves_signed` (its crash simulation reverted the op state but left the already-applied evidence row; the test now drops the evidence row too, as a real crash loses both together): kept as `r4-send-nonplacement-sqlite-e4700948.txt` and `r4-d3-pg-e4700948.txt`.
- Send D3 files on PostgreSQL (the existing `d3-test-pg` container; no container started, stopped or removed; grants, D3, r6-r10, pg, amend1, amend1_pg): **275 passed** in 241.46s (`evidence/amend1/r4-d3-pg-4018d35c.txt`). Previous: 271 passed at `fb91e739`.
- Board full suite (`rt.sh`, background): **5 failed, 1361 passed, 104 skipped, 1 warning, 661 subtests passed** in 463.69s (`evidence/amend1/g4-board-full-d9abd88.txt`): exactly the five known baseline failures (`test_brand_labels::test_shared_package_has_no_tenant_names`, `test_cloud_edition` x3, `test_service::PreviewReadOnlyTests::test_writes_refused_reads_allowed`). Board code did not change after `d9abd88`.
- Intermediate failures, fixed, kept in `evidence/amend1/`: the #8 change first broke 7 older tests whose fixtures have no audit artifact (an absent audit entry is now omitted); the r1 #1 fold made the old r8 #42 PostgreSQL test (`a_busy_workflow_row...`) wait instead of yield at once (`g4-d3-pg-...-1-failure-busy-row-test.txt`; the test now sets `EVIDENCE_ATTEMPTS=1`). The r1 fold itself (`08f8997c`) had only a partial SQLite run recorded; the g4-g6 runs are the first full runs of it.
- Outside the two sets: `backend/tests/dealroom/test_foundation.py::test_schema_mcp_static_parity` **also fails on base `ab9475d6`** (checked in a temporary worktree, removed afterwards; `evidence/amend1/r4-parity-base-ab9475d6.txt`). On base the staff operations without an MCP tool are `SignatureSignerRevokeView` and `SignatureEmailRetryView`; at D3 head the delegation operations join that set (`r4-parity-head.txt`). The failure pre-exists; D3 widens it by its human-only staff operations. Left alone.
- Not run: `test_sign_for_lifecycle_against_pinned_image` (deploy-time), the ~58k-case placement suite, any real Sign.

### Gate 3 findings and folds
- r1 (11): #1 evidence in hand waits for the Workflow lock; #2 publication revalidates cancellation (NDA reset) under the lock; #3 `delegation_certificate` human-only for exports; #4 font set on every certificate page; #5 review items carry their outcome (Send and board); #6 preflight compares checks on shared-table D3 columns; #7 delegate copy honours SMTP SIZE and 552; **#8 link-only mail lists the audit log's hash** (red `red-8-link-only-audit-hash.txt`: 3 failed; green `green-8-link-only-audit-hash.txt`: passed; M28); #9 `cancel_voided` locks ops before the revision row and `_set` is bounded; #10 resolver notice scoped to its board; #11 budgets recounted below, overrun accepted.
- r2 fold: #1 retry up to `EVIDENCE_ATTEMPTS` (20) lock timeouts (red `red-r2-1-evidence-retry.txt`, green `green-r2-1-evidence-retry.txt`, M24); #3 registry, `operations.json`, MCP tool map and view description plus the API-key test parametrised with the kind (red `red-r2-3-protected-kind-parity.txt`, M27); #9 two new PostgreSQL tests (M25, M26).
- r3: CHANGES-REQUIRED on r1 #1 only (PARTIAL); #3 and #9 FIXED; no new MAJOR.
- r4 (strictly scoped to r1 #1 and the evidence-persistence change): **APPROVED, r1 #1 FIXED, no new MAJOR defects** (`docs/edd/reviews/sign-delegation-d3-amend-1.gate3-r4.md`, `fleet-dealroom` `agent/edd-delegated-signing` @ `02c8593`). Reviewer: Codex (`codex exec`, read-only sandbox, high reasoning, web search off, code and recorded runs only). No r5 was needed. **Amendment 1 Gate 3: approved (r4).** The earlier un-numbered line above ("Gate 3 status: NOT approved") belongs to the original D3 Gate 3 history (r8); amendment 1 has its own series.
- **r3 residual, now closed (r1 #1; owner decision: persist the evidence, do not retry without bound).** Completion evidence is first written to the append-only `DelegationEvidence` table (in the rewritten 0005; keyed by op, unique on (op, Sign audit row id), no foreign keys so the insert takes no Workflow or op lock). It is then applied under the normal Workflow -> op lock order: at once if the Workflow row is free (one NOWAIT try), else by `settle_evidence`, which `run_once` calls first on every dispatcher pass. `applied_at` is set in the applying transaction, so it is applied once. A Resolve that commits first keeps the evidence: it is appended to the op's history (`signer.delegation_completed_after_resolution`) and the resolution is never rewritten (B4). `EVIDENCE_ATTEMPTS` and the lock-timeout retry are gone. Preflight: `TABLES`, `d3_schema_amend1.json` (regenerated from 0005 on PostgreSQL) and the marker (`d3_schema_revision=amend-1-evidence`; a database that applied the earlier 0005 is refused). Tests: SQLite `test_evidence_is_persisted_before_the_lock_and_applied_once_by_a_later_pass`, `test_persisted_evidence_survives_a_resolve_that_commits_first_and_shows_in_history`, `test_evidence_for_an_op_that_ended_without_it_is_kept_and_shown`; PostgreSQL `test_resolve_holding_the_lock_past_the_retry_window_then_commit_keeps_evidence_applied_once`, `test_evidence_in_hand_while_resolve_holds_the_lock_is_persisted_then_appended`, `test_two_passes_apply_one_piece_of_evidence_once`, and the rewritten `test_a_busy_workflow_row_persists_the_evidence_and_a_later_pass_applies_it` (it used to assert a wait). Red: SQLite 3 failed (`r4-red-sqlite-f0650d10.txt`); PostgreSQL on the old code: the retry-window test fails with the evidence dropped (`assert 0 == 1`, `r4-red-pg-retry-window-f0650d10.txt`), the others on the missing table (`r4-red-pg-f0650d10.txt`; the old code's parked threads also deadlocked that run's teardown). Mutations M29-M34 (`evidence/amend1/r4-mutations.json`): M29 persist is a no-op (SQLite 6 failed, PostgreSQL 3); M30 persist not idempotent (3); M31 dispatcher pass does not settle (SQLite 2, PostgreSQL 2); M32 `applied_at` not recorded (3); M33 ended op drops late evidence (5); M34 apply waits for the lock instead of NOWAIT (PostgreSQL busy-row test fails). Each restored, `git status` clean. M34 is caught only by the busy-row test: a waiting apply still ends with the evidence applied once, it just blocks the pass.

### Budgets (`git diff --numstat`, Send `2ce725df`..HEAD, board `2c3a47f`..HEAD)
| | Added | Deleted | Brief |
|---|---|---|---|
| Send code (py, templates; excl. tests, migration, data) | +818 | -414 | about +250 / -238; **STOP if added > +350** |
| Send code incl. migration 0005 | +839 | -417 | |
| Send tests | +1319 | -569 | about +330 / -400 |
| Send data (`d3_schema_amend1.json`, `operations.json`, `tool_map.json`, MCP tool map, DejaVu font) | +534 | -2 | not budgeted |
| `sign_for.py` alone | +366 | -333 | must drop net: **net +33 against the brief** (net +6 at `fb91e739`, net -6 at `042f3fc5`). The owner accepted the net +6 overrun (recorded). The evidence-persistence fold adds +65/-38 on top, net +27 more; it is reported as is: the evidence record, its apply and the settle pass, in place of the retry code it removes. |
| Board code (`dealroom.py`, `sign_view.py`, `sign.js`) | +51 | -14 | about +60; STOP above +120 |
| Board tests | +90 | -14 | about +40 |
| Sign fork | 0 | 0 | 0 files, 0 lines |

**Accepted overrun (owner-side decision by the orchestrating agent):** the Send code-size overrun (+818 against the +350 STOP; Gate 3 r1 counted +773/-397 at `042f3fc5`) is accepted. Cause: the three-case preflight (`d3_schema_preflight.py`, 115 lines, plus the 441-line snapshot as data) and the manifest scope were added at Gate 2, after the estimate. No working guard was cut to meet the number and no scope was added for it. The owner has since accepted the `sign_for.py` net +6 as well (see the budget row); the Gate 3 r4 fold's further net +27 is reported there.

### Deviations (with reasons)
1. **`reconcile` no longer holds the `Workflow` lock across its remote reads, staging and certificate generation** (it fetches the row unlocked; the short publication transaction takes the lock, rechecks `voided_at`, a `cancelled` Void and the certificate's input fingerprint). The amendment requires generation outside every DB lock and a Void able to commit meanwhile; the earlier RESULT (r2 #3) had left this open. It changes liveness only (Void no longer waits for a reconcile), safety is the same recheck, proved on PostgreSQL by `test_certificate_filed_in_publication_transaction_and_vetoed_by_void`.
2. **The dispatcher's `_set`/`_touch` no longer wait for an op row a web writer holds** (Void now writes `resolution.call` on every active op under the Workflow lock): `_set` takes the row `NOWAIT` outside a lock section and `advance` yields on SQLSTATE 55P03; `_touch` skips a locked row. Needed so the existing PostgreSQL test `test_a_void_mid_commit_stops_the_boundary_before_any_write` keeps passing unchanged. A yield mid-sequence is the same as a crash there: the journal's read-back recovers.
3. **The artifact manifest is `ExecutedArtifact`** (kind, item, SHA-256, size, written by `publish` in the publication transaction), read through `storage.manifest`; no new table. `final_files` still returns `(name, bytes)` pairs so the existing tests that patch it are unchanged.
4. **History states the certificate hash** through a private fact `signer.delegation_certificate` (`sha256` is now exposed on activity items); the request page shows it in the Downloads row; every completion mail carries every attached file's SHA-256 (counterparty and delegate copies).
5. The tested-image gate: `provisioned()` requires `SIGN_DELEGATION_CERTIFICATE['tested_image_digest'] == settings.SIGN_IMAGE_DIGEST` (fails closed when absent). Both are deploy configuration.
6. The board caps the observed user agent at 512 (was 300) and Send's client serializer allows 512, matching `client_ua` and the certificate's bound.
7. `d3_schema_amend1.json` is committed with `indent=1` (435 lines of data), not counted as code.

### Deploy needs (no deploy was done)
- **Kit line** (`fleet-dealroom` `deploy/dealroom/compose.yml`, service `migrate-send`, the one `command` line; not edited here). Today: `- chown coneshare:coneshare /data /home/coneshare/app/media; exec gosu coneshare python manage.py migrate --noinput`. Becomes:
  `      - chown coneshare:coneshare /data /home/coneshare/app/media; gosu coneshare python manage.py d3_schema_preflight && exec gosu coneshare python manage.py migrate --noinput`
  (`/bin/sh -ec` stops the deploy on a non-zero preflight, before any migrate and before application services start).
- Provisioning record: `SIGN_DELEGATION_CERTIFICATE` gets `tested_image_digest` and the Send environment `SIGN_IMAGE_DIGEST` is the running Sign image digest, set only after `test_sign_for_lifecycle_against_pinned_image` passed on that image.
- **Live delegation needs D4** (Send timestamps the delegation certificate with the same TSA; Q9). Preview only until then.
- The pinned-image e2e (mark and Sign's display line on real Konva output) is a deploy-time need and was not run.
- Image: the DejaVu Sans font (`backend/dealroom_sign/fonts/`) ships with `COPY . ${APP_DIR}`; no new dependency (reportlab, pypdf already present).
- `OpenAPI` (`deploy/chief-send-v1/out/openapi.yaml`) is a generated, untracked artefact (its export description now names `delegation_certificate`; the registry, `operations.json` and the MCP tool map changed with it, so publish them together): regenerate with `manage.py spectacular` when the registry is next published.
<!-- AMEND1-END -->
