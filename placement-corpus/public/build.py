#!/usr/bin/env python
"""Derive /s/ ground truth from the cached public PDFs and materialise public cases.

  python placement-corpus/public/build.py scan            # scan every cached PDF (about 10-20 min, 8 procs), writes cache/gt.json
  python placement-corpus/public/build.py materialise     # write cache/cases/<id>/expected.json (+ repo manifest.json)
  python placement-corpus/public/build.py select REPORT   # copy a curated subset (<=40 PDFs, <15 MB) into placement-corpus/public/<id>/

Ground truth: a conformed signature is the text "/s/ Name" typed where a wet signature sat. Name = the
1-4 following name-like words on the same text line (stops at title words, a comma, a label such as "Name:").
Only names with >=2 words are used. The zone is the bounding box of the "/s/ Name" run grown 20 pt left,
40 pt right, 24 pt up and 4 pt down (see score.py docstring). PDFs without a text layer or without a usable
/s/ name are skipped (they are listed as `no_ground_truth` in the manifest counts).
"""
import hashlib, json, os, re, signal, sys
from multiprocessing import Pool
from pathlib import Path

ROOT = Path(__file__).resolve().parent
CACHE = Path('/root/work/placement-corpus-cache')
STOP = {'by', 'name', 'names', 'title', 'its', 'date', 'dated', 'president', 'chief', 'vice', 'ceo', 'cfo', 'coo', 'cto', 'director', 'manager', 'secretary',
        'treasurer', 'officer', 'executive', 'chairman', 'managing', 'general', 'senior', 'authorized', 'partner', 'member', 'and', 'of', 'the', 'for',
        'on', 'behalf', 'signature', 'signed', 'its:', 'duly', 'attorney', 'trustee', 'principal', 'owner', 'ceo,', 'evp', 'svp', 'vp', 'co-ceo'}
TOKEN = re.compile(r"^[A-Za-z][A-Za-z.'\u2019\-]*,?$")


def email_for(name):
    return re.sub(r'\.+', '.', ''.join(c if c.isalnum() else '.' for c in name.lower())).strip('.') + '@example.test'


def scan_one(rel):
    import pdfplumber
    signal.signal(signal.SIGALRM, lambda *_: (_ for _ in ()).throw(TimeoutError()))
    signal.alarm(90)
    out = {'rel': rel, 'sha256': hashlib.sha256((CACHE / rel).read_bytes()).hexdigest(), 'size': (CACHE / rel).stat().st_size, 'sigs': [], 'pages': 0, 'text_chars': 0}
    try:
        with pdfplumber.open(CACHE / rel) as pdf:
            out['pages'] = len(pdf.pages)
            for pg in pdf.pages:
                words = pg.extract_words(keep_blank_chars=False)
                out['text_chars'] += sum(len(w['text']) for w in words)
                for i, w in enumerate(words):
                    t = w['text']
                    if not t.lower().startswith('/s/') or len(t) > 40:
                        continue
                    toks, last = [], w
                    if len(t) > 3:
                        toks.append(t[3:])
                    for v in words[i + 1:i + 8]:
                        if abs(v['top'] - w['top']) > 3 or v['x0'] < last['x1'] - 1 or v['x0'] - last['x1'] > 25:
                            break
                        vt = v['text']
                        if not TOKEN.match(vt) or vt.lower().strip(',') in STOP:
                            break
                        toks.append(vt)
                        last = v
                        if vt.endswith(',') or len(toks) >= 4:
                            break
                    toks = [x for x in toks if TOKEN.match(x)]
                    name = ' '.join(toks).rstrip(',')
                    if len(toks) >= 2 and 5 <= len(name) <= 40:
                        out['sigs'].append({'name': name, 'page': pg.page_number, 'run': [round(w['x0'], 1), round(w['top'], 1), round(last['x1'], 1), round(w['bottom'], 1)],
                                            'page_size': [round(pg.width), round(pg.height)]})
    except BaseException as e:  # noqa
        out['error'] = repr(e)[:120]
    finally:
        signal.alarm(0)
    return out


def scan():
    idx = json.loads((CACHE / 'index.json').read_text())
    items = [(src, rel) for src, v in idx.items() for rel in v]
    with Pool(8) as p:
        res = []
        for n, r in enumerate(p.imap(scan_one, [r for _, r in items], chunksize=4), 1):
            r['source'] = next(s for s, rel in items if rel == r['rel']) if False else None
            res.append(r)
            if n % 100 == 0:
                print(n, len(items), flush=True)
    src = dict((rel, s) for s, rel in items)
    for r in res:
        r['source'] = src[r['rel']]
    (CACHE / 'gt.json').write_text(json.dumps(res))
    print('scanned', len(res), 'with /s/ names:', sum(1 for r in res if r['sigs']))


def case_id(r):
    return ('cuad-' if r['source'] == 'cuad' else 'kleister-') + re.sub(r'[^a-z0-9]+', '-', Path(r['rel']).stem.lower()).strip('-')[:60] + '-' + r['sha256'][:6]


def origin(r):
    if r['source'] == 'cuad':
        return ('CUAD v1, The Atticus Project, licence CC BY 4.0 (https://github.com/TheAtticusProject/cuad; PDF bundle '
                'https://zenodo.org/records/4595826/files/CUAD_v1.zip, path ' + r['rel'].split('cuad/', 1)[-1] + '). SEC-filed contract.')
    return ('Kleister-NDA (applicaai/kleister-nda, documents/' + Path(r['rel']).name + '). PDF rendered from an SEC EDGAR NDA; the filing is a public '
            'record, the repository has no explicit licence file (treated as research-use; do not redistribute beyond this corpus).')


def licence(r):
    return 'CC BY 4.0' if r['source'] == 'cuad' else 'public SEC EDGAR record; repo licence unspecified'


def expected_for(r):
    names = []
    for s in r['sigs']:
        if s['name'] not in names:
            names.append(s['name'])
    signers = [{'name': n, 'email': email_for(n)} for n in names]
    fields = []
    for s in r['sigs']:
        x0, y0, x1, y1 = s['run']
        e = email_for(s['name'])
        fields.append({'signer': e, 'type': 'SIGNATURE', 'page': s['page'], 'zone': [round(x0 - 20, 1), round(y0 - 24, 1), round(x1 + 40, 1), round(y1 + 4, 1)], 'tol': 0,
                       'evidence': {'name': s['name'], 'run': s['run']}})
    runs = []
    if len(signers) > 1:
        runs.append({'label': 'multi', 'signers': signers[:8]})
    for sg in signers[:6]:
        runs.append({'label': 'single:' + sg['name'], 'signers': [sg]})
    return {'id': 'public/' + case_id(r), 'family': 'public', 'source': r['source'], 'sha256': r['sha256'], 'expect': 'place', 'signers': signers, 'fields': fields, 'runs': runs,
            'notes': 'ground truth = conformed "/s/ Name" text position; see score.py docstring for the zone.'}


def materialise():
    gt = json.loads((CACHE / 'gt.json').read_text())
    usable = [r for r in gt if r['sigs'] and not r.get('error')]
    out = CACHE / 'cases'
    out.mkdir(exist_ok=True)
    manifest = {'note': 'Public documents are NOT committed except the curated subset in this folder; fetch with fetch.py and verify sha256.',
                'counts': {'scanned': len(gt), 'with_slash_s_ground_truth': len(usable), 'no_text_layer': sum(1 for r in gt if r['text_chars'] < 200),
                           'text_layer_but_no_slash_s_name': sum(1 for r in gt if r['text_chars'] >= 200 and not r['sigs'])}, 'docs': []}
    for r in usable:
        e = expected_for(r)
        cid = e['id'].split('/', 1)[1]
        d = out / cid
        d.mkdir(exist_ok=True)
        e['cache_pdf'] = str(CACHE / r['rel'])
        (d / 'expected.json').write_text(json.dumps(e, indent=1))
        manifest['docs'].append({'id': e['id'], 'source': r['source'], 'path': r['rel'].split('/', 1)[1], 'sha256': r['sha256'], 'bytes': r['size'], 'pages': r['pages'],
                                 'licence': licence(r), 'names': [s['name'] for s in e['signers']]})
    (ROOT / 'manifest.json').write_text(json.dumps(manifest, indent=1) + '\n')
    print(manifest['counts'], 'cases', len(usable))


def select(report_path=None, n_cuad=22, n_kl=14, max_bytes=300_000, seed=11):
    """Curated committed subset: every doc where an engine placed something (if a report is given) + seeded random fill."""
    import random, shutil
    cases = CACHE / 'cases'
    meta = {}
    for d in sorted(cases.glob('*/expected.json')):
        e = json.loads(d.read_text())
        pdf = Path(e['cache_pdf'])
        if pdf.stat().st_size <= max_bytes:
            meta[d.parent.name] = (e, pdf)
    must = set()
    if report_path:
        for r in json.loads(Path(report_path).read_text())['rows']:
            if r['family'] == 'public' and r['n_fields']:
                must.add(r['case'].split('/', 1)[1])
    rnd = random.Random(seed)
    chosen = [c for c in sorted(must) if c in meta]
    for src, n in (('cuad', n_cuad), ('kleister', n_kl)):
        pool = sorted(c for c, (e, _) in meta.items() if e['source'] == src and c not in chosen)
        have = sum(1 for c in chosen if meta[c][0]['source'] == src)
        chosen += rnd.sample(pool, max(0, n - have))
    total = 0
    for c in chosen:
        e, pdf = meta[c]
        d = ROOT / c
        d.mkdir(exist_ok=True)
        shutil.copy(pdf, d / 'case.pdf')
        e = {k: v for k, v in e.items() if k != 'cache_pdf'}
        (d / 'expected.json').write_text(json.dumps(e, indent=1) + '\n')
        rr = next(x for x in json.loads((CACHE / 'gt.json').read_text()) if x['sha256'] == e['sha256'])
        (d / 'origin.md').write_text(f"# {c}\n\nSource: {origin(rr)}\n\nLicence: {licence(rr)}.\nSHA-256 {e['sha256']}.\n\nGround truth: conformed signatures `/s/ Name` for {', '.join(s['name'] for s in e['signers'])}; "
                                     f"zones in `expected.json` (see `score.py`). Represents: real-world SEC contract signature page.\n")
        total += pdf.stat().st_size
    print('selected', len(chosen), 'bytes', total)


if __name__ == '__main__':
    cmd = sys.argv[1]
    if cmd == 'scan':
        scan()
    elif cmd == 'materialise':
        materialise()
    elif cmd == 'select':
        select(sys.argv[2] if len(sys.argv) > 2 else None)

