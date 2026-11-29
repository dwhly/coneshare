# Placement corpus

A stress corpus for Sign automatic placement (`backend/dealroom_sign/placement.py` legacy multi-signer engine and
`simple_placement.py` single-signer fallback behind `PLACEMENT_SIMPLE_ENABLED=1`). Safety bar: **zero wrong
placements**. Holding (`needs_sender` / `bare`) is acceptable; a field for the wrong person or on a non-signing spot is not.
No model is ever called: `score.py` removes `OPENROUTER_API_KEY` / `PLACE_MODEL` and passes a model client that raises.

## Layout

```
placement-corpus/
  README.md  REPORT.md  report.json  verdicts.json   # report + triage of every WRONG row
  common.py        generate.py   score.py   report.py
  breakers/        <case-id>/{case.pdf,expected.json,origin.md}   build.py renders them
  synthetic/       <case-id>/{case.pdf,expected.json,origin.md}   made by generate.py (seeded)
  public/          fetch.py  build.py  manifest.json  <case-id>/{case.pdf,expected.json,origin.md}  (curated subset only)
```

Each case directory holds `case.pdf`, `expected.json` and `origin.md`.

`expected.json`
- `expect`: `"hold"` (any placed field is WRONG) or `"place"` (fields must land in the listed zones).
- `signers`: `[{name,email}]` sent to `placement.place`. Optional `runs`: several requests per case (public docs).
- `fields`: `[{signer(email), type, page, zone:[x0,y0,x1,y1] in PDF points top-left, tol (pt), optional?}]`.
- `sha256`, `notes`.

## Families

| family | what | how made |
|---|---|---|
| `breakers/` | every reviewer-found hold case from the D1 base matrix and rounds 2-3 (footer rules, Attest/Witness captions, "(Signature)", "For and on behalf of", countersignature lines, header dates, office-use dates, table edges, width/offset thresholds). Expected = hold. | `breakers/build.py`, using the repo's own reportlab helpers (`placement_d1_cases.py`, `harbor_letter`) |
| `synthetic/` | seeded variations: wording, position, font, 1- and 2-signer blocks (engine NDA-fixture style, `By:`/`Name:`, columns), labelled forms, closing letters, footer with/without rule, near-miss holds. 255 cases. | `generate.py --seed 20261129` |
| `public/` | real SEC-filed contracts with a text layer. Ground truth = conformed signature `/s/ Name` text position. | `public/fetch.py` -> cache, `public/build.py scan/materialise/select` |

## Reproduce

```
cd <repo root>
python placement-corpus/generate.py --all            # breakers + synthetic
python placement-corpus/public/fetch.py              # downloads to /root/work/placement-corpus-cache (NOT the repo)
python placement-corpus/public/build.py scan && python placement-corpus/public/build.py materialise
env -u OPENROUTER_API_KEY -u PLACE_MODEL python placement-corpus/score.py --jobs 6
python placement-corpus/report.py
```
Use the backend venv. `score.py` documents the classification and the match tolerance at the top of the file.

## Public sources and licences

- **CUAD v1**, The Atticus Project, CC BY 4.0 (github TheAtticusProject/cuad, PDFs in the Zenodo bundle `CUAD_v1.zip`, `full_contract_pdf/`). 510 SEC-filed contracts.
- **Kleister-NDA**, applicaai/kleister-nda: 726 PDFs (Puppeteer renders of EDGAR HTML NDAs). The repo has no licence file; the underlying filings are public SEC records. Only a few are committed, with their source noted in each `origin.md`.
- `public/manifest.json` lists every usable public document (source path, sha256, licence, `/s/` names). Only the curated subset (<= 40 PDFs, < 15 MB) is in the repo; verify the rest by sha256 after `fetch.py`.

## Caveats

- Synthetic expectations were derived from the generator's own geometry, not engine output. One sub-family (`footer-norule`) was first authored as a hold, then corrected to a place on review (no second blank exists); this is marked in its `origin.md`.
- `/s/` ground truth only covers documents that print a conformed signature. It says where a signature belongs, not that an engine must find it: a hold on those documents is always allowed.
