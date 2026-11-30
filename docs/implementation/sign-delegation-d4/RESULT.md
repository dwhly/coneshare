# Sign delegation D4 — evidence independence: RESULT

Spec: `docs/edd/EDD-sign-delegated-signing.md` §8 and `…-amend-1.md` A1/A3 (`dwhly/fleet-dealroom`, `agent/edd-delegated-signing`). Brief: `docs/edd/briefs/sign-delegation-slice4.md`. Owner defaults Q7 (one independent public TSA, preview first) and Q9 (delegation outside the fictional preview needs D4).

| Repo | Branch | Base | Head |
|---|---|---|---|
| Send (`dwhly/coneshare`) | `agent/sign-delegation-d4` | `agent/sign-delegation-d3` @ `91f0a6d2` | see `git log` (final SHA in the report) |
| Board (`dwhly/hermes-board`, `dwhly/fleet-board`) | `build/sign-delegation-d4` | `build/sign-delegation-d3` @ `d9abd88` | `e634634b` |
| Sign fork | **not touched** | 29 files / 798 lines of 30 / 822 | unchanged (the TSA is Sign's own `NEXT_PRIVATE_SIGNING_TIMESTAMP_AUTHORITY`: config only) |

## What was built

- **`timestamps.py`** (new; the only module importing pyHanko, pinned `pyhanko==0.38.2`, `pyhanko-certvalidator==0.33.0`): `stamp` (document timestamp, no signing key), `verify_document_timestamp` (stamped bytes begin with the exact generated certificate; exactly one `/DocTimeStamp`; intact, valid, chained to the **pinned** roots, entire-file coverage, timestamping EKU), `verify_seal` (Sign's PDF: seal intact, entire-file coverage so no later revision, RFC 3161 token on the signature value chained to the pinned roots, optional seal-certificate pin `SIGN_SEAL_SHA256`), `ready`/`enabled`/`roots`.
- **Hold, never skip** (`workflows._reconcile_locked`): Sign's seal timestamp is verified and the certificate stamped and verified **outside every lock** before staging. TSA unreachable, slow, garbage or untrusted → `SignError` (`tsa_unavailable`, `delegation_timestamp_invalid`, `seal_timestamp_missing`, `seal_timestamp_invalid`, `seal_identity_mismatch`, `tsa_misconfigured`, `tsa_not_configured`): nothing filed, no effect queued; the existing back-off retries and publishes when the TSA is back. The short publication transaction still revalidates and rechecks `voided_at`, so a Void that commits during a stalled TSA call vetoes publication.
- **Q9 as code**: `sign_for.provisioned()` also needs `timestamps.ready()` (a TSA URL **and** readable pinned roots, or the explicit preview switch). The production default (no TSA, switch off) is `not_delegable`. The only way to publish a delegation certificate untimestamped is `SIGN_TSA_PREVIEW_UNTIMESTAMPED`; it files a `signer.timestamp_off` fact and every completion mail says "No independent timestamp (preview)".
- **Manifest** (`ExecutedArtifact.tsa_time`, `.tsa_serial`; migration `0006_artifact_timestamps`, which touches no D3 table, so `d3_schema_preflight` and its snapshot are unchanged). `counterparty_mail.final_evidence(workflow)` reads only the manifest.
- **Final hash in every completion email**: counterparty copies (signers, CC, requester, principal; text and HTML) and the delegate copy print the sealed PDF SHA-256, its TSA time and serial, and the delegation certificate's hash, time and serial; link-only copies keep them.
- **Copy delivery per party**: `CounterpartyEffect.delivery` (`attached`/`link_only`) is recorded when the copy is composed (also after the 552 re-compose); the delegate's goes in `DelegationEffect.payload` (no D3 column change). `copy_status(workflow)` → `relay_accepted_attached | relay_accepted_link_only | uncertain | failed | pending`, with "Copy attached and accepted by the mail relay: N of M parties". Exposed as `copies` on the request detail (humans only; `null` otherwise) and the artifact manifest rows carry `tsa_time`/`tsa_serial`.
- **Board**: request page shows the copy line and each party's state, the "Independent timestamp … · serial …" beside the SHA-256 of any file that has one, and a label for the delegation certificate.
- **Settings** (`backend/settings.py`): `SIGN_TSA_URL`, `SIGN_TSA_ROOTS`, `SIGN_TSA_TIMEOUT`, `SIGN_TSA_PREVIEW_UNTIMESTAMPED`, `SIGN_SEAL_SHA256`. The URL is never in code.

## Tests

Local fake TSA only (`tests/fake_tsa.py`): a throw-away CA, a TSA leaf with the critical timestamping EKU, `openssl ts -reply` behind a loopback HTTP server; modes `ok`, `down` (503), `garbage`, `slow`, `rogue` (second CA), `wrong_imprint`, `no_eku` (pyHanko's dummy stamper, because openssl refuses to sign without the EKU). A guard fixture fails any non-loopback `socket.connect`. Sign's PDF is a real pyHanko-signed PDF with a signature timestamp from the same responder. `tests/test_delegation_d4.py`: 28 functions, 36 cases.

- **Red** (`evidence/d4-red.txt` at `8fd45b13`: collection error, the module is absent; `evidence/red-sqlite-91f0a6d2.txt`: missing modules stubbed on a frozen `91f0a6d2` so each test fails on its own): **35 of 36 cases fail**; the one pass, `test_delegation_is_delegable_with_a_tsa_and_roots`, is a control (the stub's `ready()` is true).
- **Green**: D4 file 36 passed; Send non-placement SQLite (every file except placement, 42 files) **932 passed, 31 skipped, 0 failed** (`evidence/g2-send-nonplacement-sqlite-*.txt`); D3 + D4 files on PostgreSQL (`d3-test-pg`; no container started, stopped or removed) **310 passed** (`evidence/g1-d3d4-pg-5283cd4e.txt`). Board full suite on `e634634`: **5 failures, identical to the D3 baseline** (`evidence/g1-board-full-e634634.txt` vs `…/sign-delegation-d3/evidence/amend1/g4-board-full-d9abd88.txt`); the new real-browser harness `sign_delegation_d4_ui_harness.cjs` is red on `d9abd88`'s `sign.js` and green on head (1440/390 px, light/dark, no console errors).
- Older mail tests stub `final_files` and file no manifest; an autouse fixture in `tests/conftest.py` gives them a neutral evidence block. Every manifest-backed test (amendment 1, D4) reads the real `final_evidence`.

## Mutations (`evidence/mutations.json`; frozen detached worktree, each restored with a clean `git status`)

See the file for the full list (M1–M22). Every guard is killed by a named test: stamped-bytes-start-with-original (M1), document-timestamp trust (M2), the timestamping EKU (M3: pyHanko enforces it too, so a dedicated unit test pins Send's own check), seal entire-file coverage (M4), seal token trust (M5), swallowing a TSA failure (M6), skipping the seal verification (M7), the `voided_at` recheck (M8), `provisioned()` without `ready()` (M9), the TSA call inside a transaction (M10), the `tsa_not_configured` hold (M11), the seal pin (M12), missing roots (M13), the evidence block in either composer (M14, M15), the manifest as the only source (M16), link-only counted as attached (M17), uncertain counted as accepted (M18), `delivery` never recorded as link-only (M19), copies exposed to non-humans (M20), TSA time/serial not filed (M21), a silent preview publish (M22).

## Budgets

Send (`git diff --numstat 91f0a6d2..HEAD`, docs excluded): code **+276 / −17** (includes the 28-line migration and 7 settings lines; limit +550), tests **+693 / −3** (fixture 163, tests 503, conftest 24); `sign_for.py` **+2 / −1** (limit +10). Board: `sign.js` +5 / −1 code, +88 test lines (limit +80 code). Sign **0 files / 0 lines**.

## Deviations and not built

- Brief mutation "imprint check dropped": the imprint comparison is inside pyHanko's validator and cannot be mutated from Send. It is covered by tamper tests (a flipped byte after stamping, appended bytes, a wrong-imprint TSA reply that the client rejects) and by M1/M2/M4/M5.
- Brief test `test_untrusted_wrong_imprint_and_no_eku_tokens…` became two: rogue and no-EKU reach the verifier (`delegation_timestamp_invalid`); wrong-imprint is rejected by pyHanko's client (`tsa_unavailable`) and is part of the hold test.
- **Not in this slice (Sign image and ops, listed in the brief's STOP rule):** the operator `enqueue-seal.ts` entry point and `test_installed_enqueue_seal_command_in_built_image`, the "Finishing stalled — operator retry needed" state, B-LTA verification, and the LTV preview proof (risk R1). Revocation is not checked (`allow_fetching=False`, soft-fail): the pinned roots and the short window between sealing and publication carry the trust; the worker would otherwise need egress to OCSP/CRL hosts as well.
- `tests/test_delegated_signing_amend1.py::publish` gained two optional keyword arguments (`sealed`, `completed_at`); nothing else in older tests changed.

## Deploy needs (no deploy was done)

1. **Egress to the TSA host only**: from the **Send worker/poll container that runs `reconcile`** (`send-poll` / `send-worker` on the host that runs Send; HTTP `timestamp.digicert.com:80` for the Q7 default) **and** from the **Sign container** (its own seal timestamp). Nothing else needs it; the web container and the board do not.
2. Mount the TSA **roots bundle** (PEM; for DigiCert, its timestamp CA roots, obtained and checked by a person) read-only into the Send worker/poll containers and set `SIGN_TSA_ROOTS`.
3. Env on Send: `SIGN_TSA_URL=http://timestamp.digicert.com`, `SIGN_TSA_ROOTS=<path>`, optionally `SIGN_TSA_TIMEOUT`, `SIGN_SEAL_SHA256` (the Fleet seal certificate's SHA-256). On the fictional preview only, if timestamping is deliberately off: `SIGN_TSA_PREVIEW_UNTIMESTAMPED=true`. Outside the preview, leave it unset: delegation then stays `not_delegable` until the TSA is configured (Q9).
4. Env on Sign: `NEXT_PRIVATE_SIGNING_TIMESTAMP_AUTHORITY=<the same URL>` (config only, one TSA: Sign picks at random among several).
5. `python manage.py d3_schema_preflight && python manage.py migrate --noinput` runs `0006_artifact_timestamps` (three nullable/blank columns; the preflight is unaffected). The D3 kit line is unchanged.
6. The Send image needs `pyhanko==0.38.2`, `pyhanko-certvalidator==0.33.0` (requirements.txt) and the `openssl` binary is **not** needed in production (tests only).
7. Still open before live delegation: the LTV preview proof (R1: the self-signed seal certificate with a TSA set), the operator re-seal runbook and "Finishing stalled" state, and the pinned-image e2e (`test_sign_for_lifecycle_against_pinned_image`).

## Gate 3

Reviews: `docs/edd/reviews/sign-delegation-d4.gate3-r*.md` in `dwhly/fleet-dealroom` (`agent/edd-delegated-signing`). Reviewer: Codex (`codex exec`, read-only, high reasoning, web search off). Outcome recorded below.
