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

Send (`backend/dealroom_sign/`): `sign_for.py` (new, ~1,000 lines), `delegation_mail.py` (new), `management/commands/run_sign_for_dispatcher.py` (new), `migrations/0005_delegated_signing.py` (new), `models.py` (+`DelegatedSigning`, `DelegationEffect`, `SignerAccess.principal_write_at`, `Workflow.voided_at`, `SignatureRequest.delegation_revision`), `views.py`/`urls.py`/`serializers.py`/`operations.py` (+`DelegationSignForView`, human-only), `recipient_proxy.py` (mark-field denial, reserved wording, principal-write fence), `exports.py` + `views.py::page_artifact` (revision + fence capture and recheck), `workflows.py` (gate, `record_private_fact`, certificate check, void recheck, slot-open and copy mail, quarantine codes), `delegation.py` (`signable_slots`, audit `delegated_signings`), `requests.py` (list rows offer `sign_for`), registry artifacts (`operations.json`, `tool_map.json`, `mcp-server/scripts/generate_registry_tools.py` skips `/sign-for`; `dealroom_tools.json` unchanged, so no agent tool exists), tests `test_delegated_signing.py` (63 test functions; 80+ cases) and `tests/fixtures/reserved_wording_vectors.json`. One existing assertion in `test_delegation_grants.py::test_registry_tool_parity_delegation` was extended (it forbade any other `*Delegation*` operation; the two sign-for operations are now allowed and asserted human-only).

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

- **Postgres-only tests not run** (no throwaway Postgres in this session): `test_offboarding_and_decision_are_ordered`, `test_offboarding_disable_first_denies_while_roster_lists_principal`, `test_void_commits_while_reconcile_paused_after_artifact_read`. SQLite ignores `FOR UPDATE`; the lock order is implemented as written but unproven on Postgres. The Void-vs-publication ordering has only a source-order test.
- **Users lock:** Django has no `FOR SHARE`; `_lock_all` takes `FOR NO KEY UPDATE` on the two Send user rows instead. Stricter than the EDD, never weaker.
- **Pinned-image e2e** (`test_sign_for_lifecycle_against_pinned_image`, `delegated_sign_pat_robin` harness with Mailpit) and the Sign image build are deploy-time work. The native calls (`envelope/field/create-many`, `envelope/field/delete`, tRPC `envelope.field.sign` / `recipient.completeDocumentWithToken` through the private listener, value shapes, and the `RECIPIENT_ALREADY_SIGNED` text) follow the EDD but have only been exercised against `FakeNative`. Expect fixes there.
- **Certificate rendering in Sign** (Konva/Prisma glue in `extras.ts`, the two hook sites) is not built or run here (the Sign checkout has no `node_modules`); the pure logic is tested. The Send side tests the checks against reportlab-made PDFs, and `pypdf` extraction of the real Konva output on the pinned image is still to prove.
- **Denials are not durable:** Dealroom rolls back error responses, so a denied sign-for leaves no `GrantEvent(denied)` or journal row (the 409 and the board message are the record). `decision.allowed` is therefore always true in stored rows.
- **Resend/redistribute fence:** the Send base has no resend or redistribute endpoint (R8 not in this base), so there is nothing to fence yet; `guard_principal_write` and the export fence exist.
- **Pages viewed:** the board sends `pages_viewed: []` (the request page's page tracking is not wired to the panel), so the review evidence records the disclosure hash and time but no pages.
- **Void:** `sign_for.void_workflow` implements and tests the lock/`voided_at` rule; no Void endpoint or board action exists in this base.
- **Reminder/notification wording** for the grant, slot-open, completion and delegate-copy mail is plain text (no HTML template); mail goes through `fail_silently=False`, never blind-resent.
- §7.3 text: the request's people rows carry `signed_by:{name, for[, grant for humans]}` (agents get name and for only) and the board shows "by Becki Brown (authorized delegate) · grant DG-…"; the Activity-feed sentences for delegation and the board's relabel of the native audit PDF ("Sign slot log (names the recipient slot, not the person)") are **not** done. Self-signing shows no delegation text (tested).

## Deploy needs (not done)

1. Migration `0005_delegated_signing` on Send.
2. Run `manage.py run_sign_for_dispatcher` as one process in `send-web` (it needs the private-listener key file).
3. Sign image from `agent/sign-delegation-d3`; set `FLEET_DELEGATION_TEAM_IDS`, leave `NEXT_PRIVATE_USE_PLAYWRIGHT_PDF` unset, turn `includeSigningCertificate` on.
4. Send settings: `SIGN_DELEGATION_CERTIFICATE = {'include_signing_certificate': True, 'playwright_pdf': False}` and per-board `delegation_enabled: true` (and `public_url` for mail links). Without them every slot is "not delegable".
5. Offboarding runbook step one: `manage.py disable_board_binding <board> <login>`.
