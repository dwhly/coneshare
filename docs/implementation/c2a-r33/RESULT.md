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

The structural gate matched the archived byte and AST hashes against `6c42f99b`, including the legacy decision body and dispatch guard. The complete `placement.py` and `placement_worker.py` files are also byte-identical to `a2003f3a`. [Structural hashes](structural-candidate.json) [r2 source hashes](final-source-hashes.json)

| Verification | Result |
| --- | --- |
| r1 D1 tests, r2 regressions, and seven goldens | 282 passed (252 r1, 23 r2, 7 goldens) |
| Focused `test_placement.py` and `test_placement_send.py` suite | 55 passed |
| Legacy structural gate and comparison with the r1 hashes | Passed |

Both test runs used `/root/work/sign-product/send-venv/bin/python` with `PLACEMENT_SIMPLE_ENABLED=1`. The model stayed off and provider responses in the historical golden tests were mocked. The full suite and frozen replay remain the manager's verification steps. The r2 changes are uncommitted.
