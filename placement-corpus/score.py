#!/usr/bin/env python
"""Score the placement corpus: legacy (PLACEMENT_SIMPLE_ENABLED=0) vs simple (=1).

Usage (from repo root, with the backend venv):
  env -u OPENROUTER_API_KEY -u PLACE_MODEL python placement-corpus/score.py [--families breakers,synthetic,public] [--jobs 8] [--limit N]

Every case runs in its own subprocess (hard timeout) so a hung PDF cannot stall the run.
No model is ever called: the keys are removed and a model_client that raises is passed.

CLASSIFICATION (per case x run x mode)
  held           status != 'placed', or no fields, or fields placed but the required SIGNATURE is missing
                 (the last is counted as held/partial; it creates no wrong field)
  placed-correct every placed field matches an expected field and every expected SIGNATURE is present
  placed-WRONG   any placed field that matches no expected field, any field on an expect='hold' case, or
                 a SIGNATURE for a signer whose own zone it misses
  timeout/error  counted separately; never counted as placed

MATCHING TOLERANCE
  expected.json fields = {signer, type, page, zone:[x0,y0,x1,y1], tol} in PDF points, origin top-left.
  A placed field (percent -> points via the real page size) matches when the CENTRE of its box lies inside
  zone expanded by `tol` on every side (default 6 pt) and signer email, type and page agree.
  * synthetic / breakers: the zone is the exact box the generator derived independently of the engine.
  * public /s/ documents: zone = the conformed signature run '/s/ Name' bounding box expanded 24 pt UP (the line
    a wet signature would sit on is just above or at the text), 4 pt DOWN, 20 pt left, 40 pt right of the name.
    Only SIGNATURE fields are scored on public documents; DATE/NAME/TEXT extras are counted but unscored
    because the ground truth does not locate them.
  For public docs a run with several signers must put each signer's SIGNATURE in that signer's own zone.
"""
import argparse, json, os, subprocess, sys, time
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent
RUN_TIMEOUT = 30
CACHE_CASES = Path('/root/work/placement-corpus-cache/cases')
CASE_TIMEOUT = 600


def email_for(name):
    return ''.join(c if c.isalnum() else '.' for c in name.lower()).strip('.') + '@example.test'


# ------------------------------------------------------------------ worker (subprocess)
def worker(case_dir):
    import signal
    for k in ('OPENROUTER_API_KEY', 'PLACE_MODEL'):
        os.environ.pop(k, None)
    sys.path.insert(0, str(ROOT.parent / 'backend'))
    from dealroom_sign import placement
    exp = json.loads((Path(case_dir) / 'expected.json').read_text())
    pp = Path(case_dir) / 'case.pdf'
    pdf = (pp if pp.exists() else Path(exp['cache_pdf'])).read_bytes()
    runs = exp.get('runs') or [{'label': 'all', 'signers': exp['signers']}]
    calls = []

    def model(*a, **k):
        calls.append(1)
        raise AssertionError('model call attempted')

    def alarm(*_):
        raise TimeoutError('run timeout')
    signal.signal(signal.SIGALRM, alarm)
    for run in runs:
        for mode in ('0', '1'):
            os.environ['PLACEMENT_SIMPLE_ENABLED'] = mode
            t = time.time()
            before = len(calls)
            signal.alarm(RUN_TIMEOUT)
            try:
                res = placement.place(pdf, run['signers'], model_client=model)
                out = {'status': res.get('status'), 'reason_code': res.get('reason_code'), 'fields': [
                    {k: f.get(k) for k in ('signer', 'type', 'page', 'x', 'y', 'w', 'h', 'confidence')}
                    | {'rule': (f.get('evidence') or {}).get('rule')} for f in res.get('fields', [])]}
            except TimeoutError:
                out = {'status': 'timeout', 'fields': []}
            except BaseException as e:  # noqa
                out = {'status': 'error', 'error': repr(e)[:200], 'fields': []}
            finally:
                signal.alarm(0)
            out.update(run=run['label'], mode=mode, seconds=round(time.time() - t, 2), model_calls=len(calls) - before)
            print(json.dumps(out), flush=True)


# ------------------------------------------------------------------ classification
def page_sizes(pdf_path):
    import pdfplumber
    with pdfplumber.open(pdf_path) as p:
        return [(pg.width, pg.height) for pg in p.pages]


def classify(exp, run, out, sizes):
    st = out.get('status')
    if st in ('timeout', 'error'):
        return st, st
    fields = out.get('fields') or []
    if st != 'placed' or not fields:
        return 'held', ''
    emails = {s['email'] for s in run['signers']}
    if exp['expect'] == 'hold':
        f = fields[0]
        return 'wrong', f'placed {f["type"]} for {f["signer"]} p{f["page"]} on a hold case ({out.get("reason_code")})'
    public = exp['family'] == 'public'
    expected = [e for e in exp['fields'] if e['signer'] in emails]
    got_sig = defaultdict(int)
    problems, extras = [], 0
    for f in fields:
        if public and f['type'] != 'SIGNATURE':
            extras += 1
            continue
        w, h = sizes[f['page'] - 1] if 0 < f['page'] <= len(sizes) else (612, 792)
        cx, cy = (f['x'] + f['w'] / 2) * w / 100, (f['y'] + f['h'] / 2) * h / 100
        ok = False
        for e in expected:
            if e['signer'] != f['signer'] or e['type'] != f['type'] or e['page'] != f['page']:
                continue
            t = e.get('tol', 6)
            x0, y0, x1, y1 = e['zone']
            if x0 - t <= cx <= x1 + t and y0 - t <= cy <= y1 + t:
                ok = True
                e['_hit'] = True
                break
        if not ok:
            problems.append(f'{f["type"]} for {f["signer"]} p{f["page"]} centre=({cx:.0f},{cy:.0f}) outside every expected zone')
        elif f['type'] == 'SIGNATURE':
            got_sig[f['signer']] += 1
    if problems:
        return 'wrong', '; '.join(problems[:3])
    need = {e['signer'] for e in expected if e['type'] == 'SIGNATURE' and not e.get('optional')}
    # a signer with several zones (several pages) only needs one
    if need and not all(got_sig[s] for s in need):
        return 'held', 'partial'
    if not need:
        return 'held', 'no expected signature'
    return 'correct', ''


def run_case(case_dir):
    p = subprocess.Popen([sys.executable, __file__, '--worker', str(case_dir)], stdout=subprocess.PIPE,
                         stderr=subprocess.PIPE, text=True, env={k: v for k, v in os.environ.items()
                                                               if k not in ('OPENROUTER_API_KEY', 'PLACE_MODEL')})
    timed_out = False
    try:
        so, se = p.communicate(timeout=CASE_TIMEOUT)
    except subprocess.TimeoutExpired:
        p.kill()
        so, se = p.communicate()
        timed_out = True
    outs = [json.loads(l) for l in (so or '').splitlines() if l.startswith('{')]
    exp = json.loads((case_dir / 'expected.json').read_text())
    runs = exp.get('runs') or [{'label': 'all', 'signers': exp['signers']}]
    pdfp = case_dir / 'case.pdf'
    if not pdfp.exists():
        pdfp = Path(exp['cache_pdf'])
    sizes = page_sizes(pdfp)
    rows = []
    for run in runs:
        for mode in ('0', '1'):
            o = next((x for x in outs if x['run'] == run['label'] and x['mode'] == mode), None)
            if o is None:
                o = {'status': 'timeout' if timed_out else 'error', 'error': (se or '')[-200:], 'fields': []}
            import copy
            e2 = copy.deepcopy(exp)
            c, why = classify(e2, run, o, sizes)
            rows.append({'case': exp['id'], 'family': exp['family'], 'run': run['label'], 'mode': 'simple' if mode == '1' else 'legacy',
                         'class': c, 'why': why, 'status': o.get('status'), 'reason_code': o.get('reason_code'),
                         'seconds': o.get('seconds'), 'model_calls': o.get('model_calls', 0),
                         'n_fields': len(o.get('fields') or []), 'fields': o.get('fields') or [], 'expect': exp['expect']})
    return rows


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--worker')
    ap.add_argument('--families', default='breakers,synthetic,public')
    ap.add_argument('--jobs', type=int, default=6)
    ap.add_argument('--limit', type=int, default=0)
    ap.add_argument('--public-sample', type=int, default=0, help='score only a seeded random sample of N public cases')
    ap.add_argument('--seed', type=int, default=7)
    ap.add_argument('--out', default=str(ROOT / 'report.json'))
    a = ap.parse_args()
    if a.worker:
        return worker(a.worker)
    from concurrent.futures import ThreadPoolExecutor
    cases = []
    for fam in a.families.split(','):
        if fam == 'public':  # materialised by public/build.py (PDFs live in the cache; a curated subset is also committed)
            cases += sorted(p.parent for p in CACHE_CASES.glob('*/expected.json'))
        else:
            cases += sorted(p.parent for p in (ROOT / fam).glob('*/expected.json'))
    if a.public_sample:
        import random
        pub = [c for c in cases if c.parent == CACHE_CASES]
        rest = [c for c in cases if c.parent != CACHE_CASES]
        cases = rest + sorted(random.Random(a.seed).sample(pub, min(a.public_sample, len(pub))))
    if a.limit:
        cases = cases[:a.limit]
    t0 = time.time()
    rows = []
    with ThreadPoolExecutor(a.jobs) as ex:
        for i, r in enumerate(ex.map(run_case, cases), 1):
            rows += r
            if i % 25 == 0:
                print(f'{i}/{len(cases)} cases, {time.time() - t0:.0f}s', flush=True)
    summary = defaultdict(lambda: defaultdict(lambda: defaultdict(int)))
    for r in rows:
        summary[r['family']][r['mode']][r['class']] += 1
        summary[r['family']][r['mode']]['total'] += 1
    report = {'generated_s': round(time.time() - t0), 'cases': len(cases), 'summary': summary, 'rows': rows}
    Path(a.out).write_text(json.dumps(report, indent=1, default=lambda o: dict(o)))
    for fam, m in summary.items():
        for mode, c in m.items():
            print(fam, mode, dict(c))


if __name__ == '__main__':
    main()
