"""Shared helpers for the placement corpus (paths, case writing, backend import)."""
import hashlib, json, os, re, sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
BACKEND = ROOT.parent / 'backend'


def use_backend():
    """Make dealroom_sign importable and make sure no model can be reached."""
    for k in ('OPENROUTER_API_KEY', 'PLACE_MODEL'):
        os.environ.pop(k, None)
    if str(BACKEND) not in sys.path:
        sys.path.insert(0, str(BACKEND))


def slug(s):
    return re.sub(r'[^a-z0-9]+', '-', s.lower()).strip('-')


def write_case(family, case_id, pdf_bytes, signers, expect, *, fields=None, origin='', notes='', extra=None):
    """expect: 'hold' or 'place'. fields: [{type,page,box:[x,y,w,h] pt top-left, tol}]"""
    d = ROOT / family / case_id
    d.mkdir(parents=True, exist_ok=True)
    (d / 'case.pdf').write_bytes(pdf_bytes)
    exp = {'id': f'{family}/{case_id}', 'family': family, 'signers': signers, 'expect': expect,
           'fields': fields or [], 'sha256': hashlib.sha256(pdf_bytes).hexdigest(), 'notes': notes}
    if extra:
        exp.update(extra)
    (d / 'expected.json').write_text(json.dumps(exp, indent=1) + '\n')
    (d / 'origin.md').write_text(origin.rstrip() + '\n')
