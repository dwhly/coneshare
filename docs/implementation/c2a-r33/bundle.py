"""Build a compact checkpoint bundle; raw long-run logs stay outside the repo."""
import argparse
import hashlib
import io
import json
from pathlib import Path
import subprocess
import tarfile

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
parser = argparse.ArgumentParser()
parser.add_argument('output', type=Path)
args = parser.parse_args()
files = [p for p in HERE.rglob('*') if p.is_file() and '__pycache__' not in p.parts]
files += [ROOT/p for p in ('.env.template', 'backend/dealroom_sign/placement.py', 'backend/dealroom_sign/workflows.py',
    'backend/dealroom_sign/simple_placement.py', 'backend/dealroom_sign/simple_placement_worker.py',
    'backend/dealroom_sign/tests/placement_d1_cases.py', 'backend/dealroom_sign/tests/test_placement_d1.py',
    'backend/dealroom_sign/tests/test_placement_d1_send.py', 'backend/dealroom_sign/tests/test_placement_d1_r2.py',
    'backend/dealroom_sign/tests/test_placement_d1_r3.py')]
manifest = {str(p.relative_to(ROOT)): hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(files)}
with tarfile.open(args.output, 'w:gz') as archive:
    for p in sorted(files):
        archive.add(p, arcname=str(p.relative_to(ROOT)), recursive=False)
    data = (json.dumps(manifest, indent=2)+'\n').encode()
    info = tarfile.TarInfo('bundle-sha256.json')
    info.size = len(data)
    archive.addfile(info, io.BytesIO(data))
assert args.output.stat().st_size < 20*1024*1024, args.output.stat().st_size
print(args.output, args.output.stat().st_size, 'bytes')
