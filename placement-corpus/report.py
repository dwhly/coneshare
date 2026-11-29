#!/usr/bin/env python
"""Render REPORT.md from report.json (+ verdicts.json, the human triage of every WRONG row)."""
import json, sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent
rep = json.loads((ROOT / 'report.json').read_text())
verd = json.loads((ROOT / 'verdicts.json').read_text()) if (ROOT / 'verdicts.json').exists() else {}
rows = rep['rows']
CL = ['correct', 'wrong', 'held', 'timeout', 'error']


def table(keyf, title, only=None):
    agg = defaultdict(lambda: defaultdict(int))
    for r in rows:
        if only and r['family'] != only:
            continue
        agg[(keyf(r), r['mode'])][r['class']] += 1
        agg[(keyf(r), r['mode'])]['n'] += 1
    keys = sorted({k for k, _ in agg})
    out = [f'### {title}', '', '| group | engine | runs | placed-correct | placed-WRONG | held | timeout/error | hold rate |', '|---|---|---:|---:|---:|---:|---:|---:|']
    for k in keys:
        for mode in ('legacy', 'simple'):
            a = agg[(k, mode)]
            n = a['n'] or 1
            out.append(f"| {k} | {mode} | {a['n']} | {a['correct']} | {a['wrong']} | {a['held']} | {a['timeout'] + a['error']} | {100 * a['held'] / n:.1f}% |")
    return '\n'.join(out)


fam_cases = defaultdict(set)
for r in rows:
    fam_cases[r['family']].add(r['case'])
lines = ['# Placement corpus: first score report', '',
         f"Run time {rep['generated_s']} s, {rep['cases']} cases, {len(rows)} scored runs (case x signer-set x engine). "
         f"Model calls observed: {sum(r['model_calls'] or 0 for r in rows)} (keys unset; a raising client is passed).", '',
         '"legacy" = `PLACEMENT_SIMPLE_ENABLED=0`; "simple" = `=1` (adds the single-signer fallback; multi-signer requests are identical to legacy).',
         'A "run" is one placement request; public documents give several runs per case (one multi-signer request with every `/s/` name, plus one single-signer request per name).', '',
         '## Corpus size', '', '| family | cases |', '|---|---:|'] + [f'| {f} | {len(c)} |' for f, c in sorted(fam_cases.items())] + ['']
lines.append(table(lambda r: r['family'], 'Totals per family'))
lines.append('')
lines.append(table(lambda r: r['case'].split('/')[1].rsplit('-', 1)[0], 'Synthetic by sub-family', 'synthetic') if any(r['family'] == 'synthetic' for r in rows) else '')
lines.append('')
pub = [r for r in rows if r['family'] == 'public']
if pub:
    for r in pub:
        r['_k'] = r['case'].split('/')[1].split('-')[0] + ('/multi' if r['run'] == 'multi' else '/single')
    agg = defaultdict(lambda: defaultdict(int))
    for r in pub:
        agg[(r['_k'], r['mode'])][r['class']] += 1
        agg[(r['_k'], r['mode'])]['n'] += 1
    lines += ['### Public documents by source and request type', '', '| group | engine | runs | placed-correct | placed-WRONG | held | timeout/error |', '|---|---|---:|---:|---:|---:|---:|']
    for (k, m), a in sorted(agg.items()):
        lines.append(f"| {k} | {m} | {a['n']} | {a['correct']} | {a['wrong']} | {a['held']} | {a['timeout'] + a['error']} |")
    lines.append('')
wrong = [r for r in rows if r['class'] == 'wrong']
lines += ['## Every placed-WRONG row', '', f'{len(wrong)} rows. Verdict is the triage after opening the case: **bug** = the placement is at fault; **artefact** = the ground-truth heuristic is at fault.', '']
if wrong:
    lines += ['| case | run | engine | what was placed | verdict |', '|---|---|---|---|---|']
    for r in wrong:
        v = verd.get(f"{r['case']}|{r['run']}|{r['mode']}") or verd.get(r['case']) or verd.get(r['case'].rsplit('-', 1)[0]) or 'untriaged'
        lines.append(f"| {r['case']} | {r['run']} | {r['mode']} | {r['why'][:140]} | {v} |")
else:
    lines.append('None.')
bad = [r for r in rows if r['class'] in ('timeout', 'error')]
lines += ['', f'## Timeouts / errors: {len(bad)}', '']
for r in bad[:30]:
    lines.append(f"- {r['case']} {r['run']} {r['mode']}: {r['class']} {r['why']}")
lines += ['', (ROOT / 'findings.md').read_text() if (ROOT / 'findings.md').exists() else '']
(ROOT / 'REPORT.md').write_text('\n'.join(lines) + '\n')
print('\n'.join(lines[:60]))
