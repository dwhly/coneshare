# D1 c2a.33 — build r1 checkpoint

**Implementation is uncommitted and activation defaults off. This is not release-ready: the complete Send suite and frozen-corpus replay gates remain pending.** No deploy, live-host contact, Sign/Documenso change, staging or commit occurred.

The shipping baseline is `6c42f99b`. The approved D1 rules, separate bounded worker, simple-v1 validator/converter, workflow dispatch and additive 409 analysis version are implemented. No D2 proposals or snap lines were added. `PLACEMENT_SIMPLE_ENABLED=1` enables new decisions; absence/0 leaves the legacy result intact. Disabling it retains queued simple-v1 validation/conversion.

**Changed files**

| Files | Purpose |
| --- | --- |
| `.env.template` | Default-off D1 activation and rollback note. |
| `backend/dealroom_sign/placement.py` | c2a.33 version; unchanged legacy decision body behind one guarded fallback. |
| `backend/dealroom_sign/simple_placement.py` | Raw-row rules, bounded parser invocation, sanitized geometry, validation/native conversion. |
| `backend/dealroom_sign/simple_placement_worker.py` | Disposable parser with 768 MiB/CPU limits and network audit prohibition. |
| `backend/dealroom_sign/workflows.py` | Validation/conversion dispatch at command and check_placement, version in placement 409. |
| `backend/dealroom_sign/tests/placement_d1_cases.py` | Deterministic fictional generators and independently specified point geometry. |
| `backend/dealroom_sign/tests/test_placement_d1.py` | Rules, boundaries, negatives, 12 named frozen holds, multi-signer equality, workers and evidence checks. |
| `backend/dealroom_sign/tests/test_placement_d1_send.py` | Durable command, persisted evidence and native-write boundary. |
| `docs/implementation/c2a-r33/` | Single replay29 adapter, immutable hashed dependencies, structural gate, test/suite/cohort runners, evidence and this report. |

No inherited test, oracle, replay_release adapter or test_placement_r14 extraction shim changed. Structural evidence verifies byte hashes of extract/bounded_extract/placement_worker, AST hashes of all six specified legacy functions, the entire renamed legacy decision body, and the exact single signer/status/reason guard.

**Red → green**

- Initial pre-implementation red: **119 failed / 108 passed** (227 tests); retained in `red-initial.txt` with the initial fixture manifest.
- Final assertions against a disposable baseline tree: **176 failed / 76 passed / 0 errors** (252 tests), `red.txt`. Missing new parser/validator contracts account for some red assertions; negative legacy safety expectations are retained.
- Final D1 + seven unchanged goldens: **259 passed / 0 failures / 0 errors**, after strengthening the direct 90/40 pt parser assertions; see `green.txt`. All 252 final D1 assertions were also run against baseline for the red result above.
- Strengthened raw-row identity-band assertions: **48 passed** separately.
- Existing focused placement/send suite: **55 passed / 0 failed**.
- Full-suite collection: **58,210 baseline IDs + 252 new IDs = 58,462**; all baseline test files and IDs preserved. The historical runner's 58,058 constant is deliberately not reused. `full-suite-collection.json.gz` is a collection manifest, not proof of execution.
- Existing seven golden status/geometry/confidence/native conversions are exact, with only analysis_version excluded.

**Exposure and completed replay**

The manager's 12-case pre-measure was read before implementation. The local archive scan agrees: shipping r29 contains 82,450 inherited cases, 13 bare/no_identity results, of which 12 are single-signer. Original test functions were executed to capture submitted people, independently of empty result fields. These are the six r2 bare-name cases and six r8 contact-caption cases; all twelve have named unchanged-hold tests. `exposure.json` records archive hashes, submitted-people digests, regenerated PDF hashes and deduplicated counts. r28 outcomes are recorded separately in `r28-exposure-archive.json`; they are not used as the shipping baseline.

Historical ReportLab generators embed changing PDF metadata. Archived input hashes therefore remain pinned separately from fresh generated hashes. Each fresh baseline/candidate pair receives the identical byte object. Frozen PDF fixtures do retain exact byte hashes. This is documented, not represented as archive byte equality.

| Completed final-source family | Cases | Real-worker evaluations | Changed | Wrong | bare→placed | n→p | c→w | Multi-signer changed |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| workers26 | 10 | 20 | 0 | 0 | 0 | 0 | 0 | 0 / 5 |
| review:workers | 6 | 12 | 0 | 0 | 0 | 0 | 0 | 0 / 0 |

Completed frozen transition table: **n→n: 16; every other transition: 0**. This applies only to these completed families; **zero movement on the entire corpus is not yet proven**. Both runs explicitly enabled D1 and recorded zero provider/network calls. These families have zero raw oracle flags. Existing historical raw-flag policies are retained in the adapter without adding exceptions; the all-family report must expose remaining flags.

A baseline-against-baseline historical harness run reached >9,000 cases before revealing missing packaged r4/r5 golden JSON dependencies; those were copied and hashed. A subsequent historical smoke run was interrupted after >10,000 cases to reach the checkpoint. It used an earlier candidate snapshot and is not credited as final proof. No failure/partial family is silently counted as passing.

**Per-family proof inventory** (counts are frozen inventory, not fresh execution unless stated)

| Inherited family | Cases | Fresh final-source result |
| --- | ---: | --- |
| `attack` | 2,880 | Pending |
| `boundary` | 2,400 | Pending |
| `exact_q3a` | 4,536 | Pending |
| `exact_q3b` | 2,430 | Pending |
| `exact_q3c` | 2,808 | Pending |
| `exhibits` | 576 | Pending |
| `extra` | 1,680 | Pending |
| `h1` | 2,160 | Pending |
| `h1_review` | 2,160 | Pending |
| `historical` | 17,204 | Pending |
| `layouts` | 5,680 | Pending |
| `new` | 420 | Pending |
| `ordinary_ndas` | 216 | Pending |
| `q2` | 5,280 | Pending |
| `q3a` | 4,536 | Pending |
| `q3b` | 2,916 | Pending |
| `q3b_aligned` | 2,430 | Pending |
| `review` | 12,760 | Pending |
| `stress` | 2,706 | Pending |
| `three_party` | 36 | Pending |
| `veto` | 1,260 | Pending |
| `workers` | 72 | Pending |
| `workers24` | 5 | Pending |
| `workers25` | 8 | Pending |
| `workers26` | 10 | 10 executed; unchanged |
| `workers_h1_uncaptioned` | 1 | Pending |
| `wrapped` | 5,280 | Pending |

| r29 reviewer family | Cases | Fresh final-source result |
| --- | ---: | --- |
| `review:conformed` | 144 | Pending |
| `review:extended` | 560 | Pending |
| `review:geometry` | 1,728 | Pending |
| `review:hidden` | 1,008 | Pending |
| `review:no_rule` | 648 | Pending |
| `review:notices` | 14,112 | Pending |
| `review:ordinary` | 300 | Pending |
| `review:r27` | 4,461 | Pending |
| `review:recitals` | 3,354 | Pending |
| `review:ruleless_name` | 810 | Pending |
| `review:stacks` | 5,376 | Pending |
| `review:two_columns` | 288 | Pending |
| `review:variants` | 700 | Pending |
| `review:workers` | 6 | 6 executed; unchanged |

The 27 inherited collections total 82,450; the 14 reviewer families total 33,495. The adapter covers all 115,945 evaluations, including ordinary_ndas and q3. Family inventory retains intentional overlap inherited from the original harnesses.

**New positive cohort (separate from frozen corpus)**

`positive-cohort.json`: **13 bare→correct placements**, **23 bare→bare negative holds**, **0 wrong**, **0 provider/network calls**. Every case's added-second-signer result is canonically identical to baseline, excluding only analysis_version; the new parser is asserted never invoked for these multi-signer comparisons. All 36 cases also compare real-worker and in-process results.

Positives include certificate/attestation, 80/300 pt drawn-line limits, generic vendor with/without Date, omitted filled Date, letter, explicit signing Date, and one/two-page printed email. Signature-only results never invent Date. TITLE/COMPANY become separate TEXT fields and native conversion strips kind. `fixture-manifest.json` records PDF hashes and independently specified point boxes. Three small PNGs render those independent boxes.

**Deviations / corrections / remaining work**

1. The initially authored filled-Title positive was wrongly assumed eligible. Shipping legacy returns ambiguous_identity, so the guard must preserve it. That fixture remains an exact legacy-hold test. The positive omission fixture instead has a filled Date at 40 pt row spacing, independently verified bare/no_identity on baseline. A fully attributed filled block remains exact legacy output, including its missing-Date hold. No inherited expectation was weakened.
2. The archive scan and manager pre-measure preceded rules, but the fresh submitted-people exposure join was completed after initial implementation. It confirmed the same 12, not zero. Initial fixture hashes/point geometry were frozen before rules; later boundary, worker-response and durable-send assertions were added during implementation, with separate red checks where they found defects.
3. An additional red test found a zero-page-size worker response raising during conversion; fallback now preserves the original hold. New short-underscore/other-table tests also found and corrected mark classification. Raw text remains in the worker.
4. The required all-family replay and full Send execution are deferred at this checkpoint. Prior r29 evidence took about 18 minutes with four suite shards; this runner uses two. The 115,945 replay evaluations are longer. Use the scripts below; any failure or frozen movement blocks release and requires investigation/owner resolution, never an oracle exemption.
5. Review remaining fixture completeness before declaring Gate 3: underscore signatures at the exact 80/300 pt endpoints; an explicit drawn/underscore line replacing the closing gap; caption-left-edge and table-edge-contact threshold matrices; and the reachability of the 180 pt group-height boundary under the stricter 18–40 pt/five-row constraints. Most shared numerical thresholds are exercised, but these distinct geometries are not claimed covered.
6. Default-off activation is implemented as PLACEMENT_SIMPLE_ENABLED (the EDD required initial activation off but did not name the variable). No runtime/live configuration was changed. Rollback must retain validators for queued simple-v1 evidence.

**Manager continuation commands** (all writes/logs are local; no network/live activity)

```sh
sh docs/implementation/c2a-r33/run-suite.sh /tmp/d1-full-suite
sh docs/implementation/c2a-r33/run-replay.sh /tmp/d1-full-replay
```

The suite runs without fail-fast, skips or filters, compares a freshly collected baseline manifest plus new IDs, checks exact executed IDs and source stability, and rejects failures/errors/skips. The replay takes explicit baseline/candidate trees, imports each tree's parser and workers, uses the untouched historical extraction shim, and enforces full canonical equality (only analysis_version removed), all transition gates, wrong-placement oracles and seven goldens. Both full runners enable D1 for the proof. Their failure exit status is binding.

Before release: complete missing fixture variants with independent geometry/red runs, run both full proofs on that final candidate, inspect every family/transition and retained raw flag, refresh this report/source hashes, and keep activation off until manager review. Do not call this checkpoint a completed D1 release.

The evidence bundle must stay below 20 MiB compressed. Generate it outside the repo with `python docs/implementation/c2a-r33/bundle.py /tmp/c2a-r33-evidence.tar.gz`; the script enforces the cap. Raw long-run logs stay outside the checkout. Changes are intentionally uncommitted.

## r2 letter placement

The fictional Harbor Light Analytics letter has 20 text rows on a 612 × 792 pt page. Its independently specified signature box is page 1, x=78, y=446, width=220, height=18 pt. The box ends at y=464, 6 pt above the typed name. The plain, footer-only, header-only, and two-rule variants each produce exactly one `SIGNATURE` and preserve the legacy result with a second signer. The three variants with rules change from bare to placed compared with r1.

The decorative-rule check uses the existing outer 36 pt page margins to identify header and footer rows on the far side of a rule. It measures the 60 pt distance to the nearest row edge and checks association against raw rows, including page numbers and running text. Non-decorative rules remain competing spots even in the outer margins. Eligible fields still satisfy the existing page insets.

`simple_closing` checks the matched name and up to three contiguous rows for party roles and other people, including `Prepared by` captions. Row spacing is measured top to top, and each left edge is checked against the typed name. The common identity veto applies to the surrounding rows. The company row in the 15 pt-spaced fixture begins 51 pt below the signature baseline, so the plain fixture already placed on r1. The separate 20 pt spacing and 12 pt alignment case puts a company row inside the 40 pt veto band and reproduces that defect.

The test-first run on `a2003f3a` recorded **10 failures and 13 passes**. It includes the four fixture hashes and independent box. The negative controls cover a body row below a footer-zone rule, a mid-page rule, rule association and distance, companies above the closing, misaligned or detached rows, and other people and party roles inside the closing block. [Baseline evidence](red-r2.txt)

The structural gate matched the archived byte and AST hashes against `6c42f99b`, including the legacy decision body and dispatch guard. The complete `placement.py` and `placement_worker.py` files were also byte-identical to `a2003f3a` at the r2 checkpoint. The r2 source hashes are in `e379b807:docs/implementation/c2a-r33/final-source-hashes.json`. [Structural hashes](structural-candidate.json)

| Verification | Result |
| --- | --- |
| r1 D1 tests, r2 regressions, and seven goldens | 282 passed (252 r1, 23 r2, 7 goldens) |
| Focused `test_placement.py` and `test_placement_send.py` suite | 55 passed |
| Legacy structural gate and comparison with the r1 hashes | Passed |

Both test runs used `/root/work/sign-product/send-venv/bin/python` with `PLACEMENT_SIMPLE_ENABLED=1`. The model stayed off and provider responses in the historical golden tests were mocked. The full suite and frozen replay remain the manager's verification steps. The r2 changes are uncommitted.

## r3 Gate 3 fixes

| Finding | Verified trace and change |
| --- | --- |
| B1 | An empty far side satisfied `all(...)`, so a second wide blank disappeared from the certificate and countersignature letter. Both header and footer rules now need at least one outer-margin row beyond the rule. A non-margin row ending in `:` within 60 pt on the body side retains the rule as a competing blank, even with a page number on the far side. |
| B2 | The old whole-row pattern missed the witness and attestation variants. The review's expanded pattern covers all variants at 40, 60 and 89 pt above a lone line. The baseline confirmed the reported failure for `Attest:`, `Witnessed by:`, `Attested by` and `ATTESTATION`. One trace detail differs from the review. `person_text('Signature of Witness')` returns an empty string on `e379b807`, and the 40, 60 and 89 pt variants placed on that baseline. `Notary Public` was already held by the person check. A lone line below ordinary witness prose still qualifies. |
| S1 | A `DATE` association alone admitted the letter-header blank. A closing Date now needs to lie below the signer block and satisfy the 12 pt left alignment and 180 pt baseline limit, or the shared right-side rule. The `letter(date=True)` fixture had a Date at x=110 and a signature at x=72, a 38 pt offset. The Date blank now starts at x=72, with its inline label moved to keep a 10 pt gap. Its y=580 baseline is still 88 pt below the signature. The independently specified native Date box is x=72, y=566, width=120, height=13 pt. |
| S2 | The signer block is excluded from the common identity band. Its dedicated check now compares every company-shaped row with a supplied company after stripping an optional `Company:` prefix, using the existing casefold and whitespace normalization. The mismatch holds and the exact match places for both labelled and unlabelled rows. The four r2 Harbor variants still place with no submitted company. |
| S3 | The regressions cover drawn and underscore gap lines at 11.9, 12 and 12.1 pt offsets, two in-gap lines, underscore widths on and around 80/300 pt, caption left edges in both directions at 11.9/12/12.1 pt, and table edge contact at 1.9/2/2.1 pt. An initial in-gap line at y=478 was attributed by legacy and returned `ambiguous_identity`. The y=475 fixture remains a legacy `bare/no_identity` and exercises the D1 fallback. Every new negative checks canonical legacy equality and direct parser refusal. |
| N1–N5 | The working-tree review diff includes the default-off `.env.template` entry. Removed decorative rules remain as clearance marks. The wrapper documents the shared deadline budget. Simple-v1 sets `assignments` explicitly to an empty list. Running rows count distinct pages. The clearance and same-page repetition regressions both failed before these changes. |

For the r1 generic group-height item, at most five distinct cues can contribute vertical rows and each adjacent gap is at most 40 pt. The resulting maximum of 160 pt makes the generic 180 pt guard unreachable under these rules. The separate closing Date 180 pt limit is covered directly.

The test-first run against `e379b807` recorded **39 failures and 51 passes** across the 90 r3 cases. [Red evidence](red-r3.txt)

| Verification | Result |
| --- | --- |
| All D1 tests and seven exact goldens | 372 passed (252 r1, 23 r2, 90 r3 and 7 goldens) |
| Focused `test_placement.py` and `test_placement_send.py` | 55 passed |
| Legacy structural gate against `6c42f99b` | Passed. The structural JSON is byte-identical to the r2 report. |
| Original D1 cohort with refreshed aligned Date fixture | 13 expected placements and 23 exact holds, with zero wrong placements or provider or network calls |

The targeted runs used `/root/work/sign-product/send-venv/bin/python` with `PLACEMENT_SIMPLE_ENABLED=1`. The model stayed off, with mocked responses where historical golden tests exercise the model path. The changes are uncommitted. The complete Send suite and frozen replay remain pending for the manager's `run-suite.sh` and `run-replay.sh` runs on r3. The r3 review diff and source hashes are archived at `7fa5470f`. [Green evidence](green-r3.txt) [Structural hashes](structural-candidate.json)

## r4 Gate 3 fixes

- **R1.** Any non-margin row within 60 pt on the body side keeps a header or footer rule in contention. Colon-ended captions also retain the rule beyond 60 pt through 90 pt. The colon-less and 61/90 pt letter variants and both certificate variants are legacy `bare/no_identity`. The exact 600 pt certificate already held on r3 because the caption follows the first blank. A second certificate with its caption above both blanks reproduced the erroneous placement. The uppercase letter is legacy `needs_sender/ambiguous_identity`, and the direct r3 parser still proposed a signature. The hold tests pin the legacy outcomes and require the parser to decline each fixture.
- **Harbor letters.** The former 75 pt header rule sat 40 pt from the first body row, so both original header geometries are now hold tests. The positive header rule sits at 54 pt, with a 61 pt body gap and the same expected signature box. A separate positive fixture puts the footer rule at 735 pt, 210 pt below the nearest body row, with one margin row beyond it.
- **R2.** The whole-row caption family now covers `Witnesses:`, `WITNESS(ES):`, `Witness signature`, `In the presence of:` and `Signed in the presence of:` at 40, 60 and 89 pt. The ordinary witness-prose positive continues to exercise the whole-row boundary.
- **R3 and N6.** A closing Date needs a unique associated Date label and a clear path from the end of the signer block. Extra rows in that gap or in the Date identity band cause a hold. The office-use fixtures cover both regions independently, and a Date with its own label below the line still places. The closing path now requires left alignment and the 180 pt limit. The right-side rule is confined to generic blocks.

The test-first run on `7fa5470f` recorded **25 failures and 94 passes**. [Red evidence](red-r4.txt)

| Verification | Result |
| --- | --- |
| All D1 tests and seven exact goldens | 401 passed (252 r1, 23 r2, 90 r3, 29 added in r4, and 7 goldens) |
| Focused `test_placement.py` and `test_placement_send.py` | 55 passed |
| Legacy structural gate against `6c42f99b` | Passed with byte-identical structural JSON |

The runs used `/root/work/sign-product/send-venv/bin/python` with `PLACEMENT_SIMPLE_ENABLED=1`. Real model calls were disabled and historical provider tests used mocks. All work stayed local. The complete Send suite and frozen replay remain release gates for r4. [Green evidence](green-r4.txt) [Structural hashes](structural-candidate.json) [r4 source hashes](final-source-hashes.json) [Review diff](dealroom.diff)

## r5 measured letter geometry and Gate 3 S-A1

The fictional letter reproduces the 612 × 792 pt page, drawn footer rule at x=72–540 and y=747, and single correspondence row at y=752.9–761.4. The row starts above the bottom 36 pt margin. The Harbor signer block uses its existing text with 19 pt row spacing to put its final row 210 pt above the rule. D1 places exactly one `SIGNATURE` in the closing gap at x=78, y=446, width=220 and height=18 pt, with no `DATE`.

Both header and footer rules require at least one far-side row. Every such row must have its nearest edge 0–60 pt past the rule and clear the person, company, party-role, and field-label checks. The width, zone, association, and near-side checks still apply, including the 90 pt reach for colon-ended captions. Decorative rules remain clearance marks.

The 735/767 Morgan Fiction fixture preserves legacy `bare/no_identity`. The 740/757 variant preserves legacy `needs_sender/ambiguous_identity`. The company and `Name:` rows also preserve legacy holds, as does the neutral row 61 pt past its rule. Header coverage checks neutral text outside the 36 pt margin and a far side containing both neutral text and a party-role row.

The test-first run on `4075ec74` recorded **6 failures and 121 passes**. All failures came from the new regressions. The 740/757 and 61 pt fixtures were already holds on that baseline. [Red evidence](red-r5.txt)

| Verification | Result |
| --- | --- |
| D1 and seven exact goldens | 408 passed, including all eight r5 regressions and all seven goldens. One existing r2 hold failed. |
| Focused `test_placement.py` and `test_placement_send.py` | 55 passed |
| Legacy structural gate against `6c42f99b` | Passed with byte-identical candidate JSON |

The existing `body-below-footer-rule` fixture expects a hold for a rule at y=710. Its two far-side rows are 15 and 47 pt past the rule, and both clear the four text checks. The rule is unassociated and the nearest body row above it is 185 pt away. The specified r5 predicate therefore treats the rule as decorative and the letter places. The original assertion is still in place, so the D1 verification gate remains open. [Verification log](verification-r5.txt)

The runs used `/root/work/sign-product/send-venv/bin/python` with `PLACEMENT_SIMPLE_ENABLED=1`, model access disabled, and mocked responses for historical provider tests. The regenerated diff and source hashes describe the uncommitted r5 candidate. [Review diff](dealroom.diff) [Source hashes](final-source-hashes.json)

## r5 manager refinement
The coder's r5 left `test_placement_d1_r2.py::...[body-below-footer-rule]` red (correctly not edited): prose 15 pt below a footer rule satisfied the new neutral-row predicate. Manager added one footer-only condition in `decorative_rule`: a far-side row outside the outer 36 pt margin must start within 12 pt of its rule. Header letterhead rows are exempt (body text cannot resume above a header). New threshold tests `test_footer_row_outside_margin_must_sit_against_rule[12 / 12.1]`. Result: 411 D1+goldens passed, 55 focused passed, structural legacy exact. The real one-signer letter (geometry only, no content) places `simple_closing` with one SIGNATURE and no model call.

## r6 manager fix (Gate 3 r4 BLOCKER)
Far-side rows beyond a decorative-rule candidate now also keep the rule when they are `identity_label` (role, block wording, company, person, label), `CAPTION`, `LABEL.match`, or end with ':'. New parametrised holds (legacy outcome pinned): 'Authorized Signatory', 'Accepted and agreed', 'Chief Executive Officer' at 735/747 x=220, plus the margin variant 735/767. Red on 648c9f76: 4 failed (`red-r6.txt`). Green: 415 D1+goldens, 55 focused, structural legacy exact. Real one-signer letter (geometry only) still places `simple_closing`.

## r7 manager fix (Gate 3 r5 BLOCKER)
Far-side filter is now one fail-closed helper `signing_caption`: holds if the row ends with ':', contains a signing token (sign/signed/signature/signatory/countersign/witness/accept/agree/acknowledge/approve/initial/notary/attest) or any ROLE_HEAD anywhere, contains any PARTY_ROLE_WORDS word, or if the raw row, the punctuation-stripped row, or any IDENTITY_SPLIT part matches person/company/party-role/label/identity_label/CAPTION/LABEL. r6 tests now pin legacy as the literal ('bare','no_identity') (S-1). New holds: '(Signature)', '(Authorized Signatory)', 'Authorized Signatory, Harbor Partners', 'Recipient signature', '[Signature of Recipient]', 'Signed for and on behalf' (red on 8254bc97: 5 of 6 failed; the 6th already held and stays as a guard). Green: 421 D1+goldens, 55 focused, structural legacy exact. Real one-signer letter (geometry only) still places simple_closing.

## r8 manager fix (Gate 3 r6 BLOCKER)
SIGNING_TOKEN adds behalf, execut*, authori[sz]*, representative(s), duly, and plural ROLE_HEAD. The r7 test now pins legacy as the literal ('bare','no_identity') (S-1 residual). New holds, pinned: 'For and on behalf of Harbor Partners', 'On behalf of Harbor Partners', 'Executed by', 'authorised representative', 'duly authorised representative', 'Harbor Partners Directors' (red on 17089cea: 5 of 6 failed; plural-role already held via person_text). S-3 note added beside the tests. Green: 427 D1+goldens, 55 focused, structural legacy exact. Real one-signer letter still places simple_closing.

## S4 on 8b8303ff (r8)
- Frozen replay: 41 families, 115,945 cases, **changed 0, bare→placed 0, n→p 0, c→w 0, candidate_wrong 0, multi_signer_changed 0, provider calls 0, network calls 0**. Summaries: `replay-r8/`.
- Three families first aborted on harness issues, not placement: `review:hidden` and `review:recitals` hit the per-case synthetic model-call assertion (identical counts on baseline and candidate: 36 and 780; the stub model is called on malformed-reply paths); rerun with the assertion recording instead of aborting (`replay29_adapter_dbg.py`) → 0 changes. `review:r27` needed `c2a-r27/reviewer-r26-call{25,28}.py.txt` packaged into `history.tar.gz` (+ hashes, from 6c42f99b) → 0 changes.
- Full suite: 58,585 passed, 45 failed — 43 Redis `127.0.0.1:16379` connection refused plus 2 Redis-adjacent (preview dispatch, burst barrier); the same 45 reproduce on untouched baselines (c1b-report). Rerun with a test Redis pending owner approval.

## S4 r8 — Redis re-run (owner "ok redis", 2026-11-29)
- Throwaway `redis:6.2.14-alpine` on 127.0.0.1:16379 (256 MB, no persistence). Of the 45 earlier Redis-refused failures, 44 pass.
- `test_parse_burst_beyond_slots_holds_without_starting_child` failed deterministically with `PLACEMENT_SIMPLE_ENABLED=1` (passes on 6c42f99b and with the flag off): its fake parser child waits on a 3-party barrier, and D1's fallback correctly runs one more bounded parse per bare result. Test scoping, not behaviour: the original test now pins the legacy path; companion tests prove with the flag on that a burst beyond the slots holds as `placement_busy` without a child, each bare result runs exactly one fallback parse (4 starts), children never exceed the 2 slots (counted from creation), both slots are released, and `bounded_parse` refuses with no child when slots are full.
- Gate 3 (independent review): APPROVED-WITH-SHOULD-ADDRESS; all SHOULDs folded. Result: 45/45 + companions pass with the flag on; module (13 tests) passes with the flag off.
