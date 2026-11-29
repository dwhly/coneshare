# Placement corpus: first score report

Run time 1742 s, 1274 cases, 6026 scored runs (case x signer-set x engine). Model calls observed: 76 (keys unset; a raising client is passed).

"legacy" = `PLACEMENT_SIMPLE_ENABLED=0`; "simple" = `=1` (adds the single-signer fallback; multi-signer requests are identical to legacy).
A "run" is one placement request; public documents give several runs per case (one multi-signer request with every `/s/` name, plus one single-signer request per name).

## Corpus size

| family | cases |
|---|---:|
| breakers | 154 |
| public | 865 |
| synthetic | 255 |

### Totals per family

| group | engine | runs | placed-correct | placed-WRONG | held | timeout/error | hold rate |
|---|---|---:|---:|---:|---:|---:|---:|
| breakers | legacy | 154 | 0 | 0 | 154 | 0 | 100.0% |
| breakers | simple | 154 | 0 | 0 | 154 | 0 | 100.0% |
| public | legacy | 2604 | 2 | 0 | 2602 | 0 | 99.9% |
| public | simple | 2604 | 2 | 0 | 2602 | 0 | 99.9% |
| synthetic | legacy | 255 | 29 | 0 | 226 | 0 | 88.6% |
| synthetic | simple | 255 | 133 | 0 | 122 | 0 | 47.8% |

### Synthetic by sub-family

| group | engine | runs | placed-correct | placed-WRONG | held | timeout/error | hold rate |
|---|---|---:|---:|---:|---:|---:|---:|
| closing-letter | legacy | 40 | 0 | 0 | 40 | 0 | 100.0% |
| closing-letter | simple | 40 | 30 | 0 | 10 | 0 | 25.0% |
| footer-benign | legacy | 23 | 0 | 0 | 23 | 0 | 100.0% |
| footer-benign | simple | 23 | 18 | 0 | 5 | 0 | 21.7% |
| footer-identity | legacy | 7 | 0 | 0 | 7 | 0 | 100.0% |
| footer-identity | simple | 7 | 0 | 0 | 7 | 0 | 100.0% |
| footer-norule | legacy | 7 | 0 | 0 | 7 | 0 | 100.0% |
| footer-norule | simple | 7 | 6 | 0 | 1 | 0 | 14.3% |
| hold-ambiguous-lines | legacy | 6 | 0 | 0 | 6 | 0 | 100.0% |
| hold-ambiguous-lines | simple | 6 | 0 | 0 | 6 | 0 | 100.0% |
| hold-name-in-body | legacy | 6 | 0 | 0 | 6 | 0 | 100.0% |
| hold-name-in-body | simple | 6 | 0 | 0 | 6 | 0 | 100.0% |
| hold-other-person | legacy | 12 | 0 | 0 | 12 | 0 | 100.0% |
| hold-other-person | simple | 12 | 0 | 0 | 12 | 0 | 100.0% |
| hold-scan-line | legacy | 6 | 0 | 0 | 6 | 0 | 100.0% |
| hold-scan-line | simple | 6 | 0 | 0 | 6 | 0 | 100.0% |
| hold-witness-caption | legacy | 14 | 0 | 0 | 14 | 0 | 100.0% |
| hold-witness-caption | simple | 14 | 0 | 0 | 14 | 0 | 100.0% |
| lone-line | legacy | 30 | 0 | 0 | 30 | 0 | 100.0% |
| lone-line | simple | 30 | 30 | 0 | 0 | 0 | 0.0% |
| sig-block | legacy | 30 | 14 | 0 | 16 | 0 | 53.3% |
| sig-block | simple | 30 | 14 | 0 | 16 | 0 | 53.3% |
| two-signers-columns | legacy | 20 | 0 | 0 | 20 | 0 | 100.0% |
| two-signers-columns | simple | 20 | 0 | 0 | 20 | 0 | 100.0% |
| two-signers-stacked | legacy | 30 | 15 | 0 | 15 | 0 | 50.0% |
| two-signers-stacked | simple | 30 | 15 | 0 | 15 | 0 | 50.0% |
| vendor-form | legacy | 24 | 0 | 0 | 24 | 0 | 100.0% |
| vendor-form | simple | 24 | 20 | 0 | 4 | 0 | 16.7% |

### Public documents by source and request type

| group | engine | runs | placed-correct | placed-WRONG | held | timeout/error |
|---|---|---:|---:|---:|---:|---:|
| cuad/multi | legacy | 291 | 0 | 0 | 291 | 0 |
| cuad/multi | simple | 291 | 0 | 0 | 291 | 0 |
| cuad/single | legacy | 733 | 0 | 0 | 733 | 0 |
| cuad/single | simple | 733 | 0 | 0 | 733 | 0 |
| kleister/multi | legacy | 481 | 0 | 0 | 481 | 0 |
| kleister/multi | simple | 481 | 0 | 0 | 481 | 0 |
| kleister/single | legacy | 1099 | 2 | 0 | 1097 | 0 |
| kleister/single | simple | 1099 | 2 | 0 | 1097 | 0 |

## Every placed-WRONG row

0 rows. Verdict is the triage after opening the case: **bug** = the placement is at fault; **artefact** = the ground-truth heuristic is at fault.

None.

## Timeouts / errors: 0


## Findings (first run)

- **Zero placed-WRONG rows in 6,026 scored runs, both engines.** The safety bar held on all 154 breakers, 255 synthetic and 865 public documents (2,604 public requests).
- **The scorer can see wrong placements.** In the first synthetic pass it flagged 12 WRONG rows. Triage found both causes were authoring errors in the corpus, not engine bugs, and the ground truth was corrected before the final run:
  - `hold-scan-line` (6): the page I called "scan-like" had a title row, so a lone signature line is a legitimate placement. The case is now a genuinely text-free page (verdict: ground-truth artefact).
  - `footer-identity` without a rule (6): a footer row naming another person but with no rule or blank near it. No second blank exists, so the closing placement is right (verdict: ground-truth artefact; the cases moved to `footer-norule`, expect = place). The same rows *with* a footer-zone rule stay holds and the engine holds them.
- **Legacy (flag off) is very conservative on real contracts.** On public documents it placed 2 of 2,604 requests (both single-signer Kleister runs, both inside the `/s/` zone) and held the rest, mostly `ambiguous_identity`, `no_identity`, `placement_timeout`, `form_fields`, `identity_unreadable`. The simple fallback changes nothing on public documents: it only runs for a single signer when legacy says `bare/no_identity`, and real contracts rarely reach it with a clean lone line.
- **Simple fallback value shows on synthetic documents:** correct 133 vs 29, hold 122 vs 226, wrong 0 vs 0. Gains: lone line 30/30, closing letters 30/40, labelled vendor forms 20/24, benign footers 18/23, no-rule footers 6/7.
- **Legacy only places the engine's own NDA-fixture layout.** Every synthetic block written as `By: ____ / Name: X`, line over name, or line over a "Signature" caption, and every side-by-side column pair, was held (`ambiguous_identity`) by both engines. Only the layout with a company heading, a line, `Name / title: X, TITLE` and a separate Date column, preceded by a recital naming both companies, was placed (29 of 29 built that way). This is a coverage gap, not a safety problem.
- **Simple-fallback misses worth a look** (all holds): closings `Respectfully,` and `Thank you,` (10 of 40 closing letters), footer variants with a rule plus a running footer (5), vendor forms at spacing 34-40 with wide x (4).
- **Public hold rate is 99.9%** (2,602 of 2,604 held). About 13% of public requests ended `placement_timeout`, the engine's own 12 s budget, with five scorer processes running on a loaded host; those are holds, and the count is load-sensitive.
- **Model path.** No provider was reachable and the client passed in raises. Legacy tried to consult it in 76 runs (all public); those ended `model_error` hold. A production run with a real model could place more or fewer of these; this report does not cover that.
- **Ground-truth quality.** `/s/ Name` extraction was spot-checked on five documents and read correctly. Limits: names only from the same text line; one-word names skipped; the same person appearing twice on a page yields two zones; the zone is generous (24 pt up, 4 pt down, 20 left, 40 right of the run).

