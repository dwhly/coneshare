#!/usr/bin/env python
"""Download the public source corpora into /root/work/placement-corpus-cache/ (never into the repo).

  CUAD v1 (The Atticus Project, CC BY 4.0): 510 SEC-filed contracts, `full_contract_pdf/` inside CUAD_v1.zip
      https://zenodo.org/records/4595826/files/CUAD_v1.zip   (also github.com/TheAtticusProject/cuad, HF theatticusproject/cuad)
  Kleister-NDA (Applica, github applicaai/kleister-nda): ~540 EDGAR NDAs rendered to PDF with Puppeteer;
      `documents/*.pdf` (726 files incl. test-A). Underlying filings are public SEC EDGAR documents;
      the repository carries no explicit licence file.
Idempotent. Also writes cache/index.json = {source: [relative pdf paths]}.
"""
import json, subprocess, sys, zipfile
from pathlib import Path
import urllib.request

CACHE = Path('/root/work/placement-corpus-cache')
CUAD_URL = 'https://zenodo.org/records/4595826/files/CUAD_v1.zip'
KLEISTER_GIT = 'https://github.com/applicaai/kleister-nda.git'


def main():
    CACHE.mkdir(parents=True, exist_ok=True)
    z = CACHE / 'CUAD_v1.zip'
    if not z.exists():
        print('downloading CUAD ...')
        urllib.request.urlretrieve(CUAD_URL, z)
    cuad = CACHE / 'cuad'
    if not cuad.exists():
        with zipfile.ZipFile(z) as f:
            f.extractall(cuad, [n for n in f.namelist() if n.lower().endswith('.pdf')])
    kl = CACHE / 'kleister-nda'
    if not kl.exists():
        subprocess.run(['git', 'clone', '--depth', '1', KLEISTER_GIT, str(kl)], check=True)
    index = {'cuad': sorted(str(p.relative_to(CACHE)) for p in (p for p in cuad.rglob('*') if p.suffix.lower() == '.pdf')),
             'kleister': sorted(str(p.relative_to(CACHE)) for p in (kl / 'documents').glob('*.pdf'))}
    (CACHE / 'index.json').write_text(json.dumps(index, indent=1))
    print({k: len(v) for k, v in index.items()})


if __name__ == '__main__':
    sys.exit(main())
