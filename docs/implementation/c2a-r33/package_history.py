"""Copy immutable historical generators, oracles and archives; never execute in source tree."""
import hashlib
import io
import json
from pathlib import Path
import subprocess
import tarfile

ROOT = Path(__file__).resolve().parents[3]
OUT = Path(__file__).resolve().parent
SOURCE = Path('/root/worktrees/send-c1b')
selected = []
for revision in range(13, 30):
    folder = SOURCE / f'docs/implementation/c2a-r{revision}'
    selected += list(folder.glob('*.py'))
selected += list((SOURCE / 'docs/implementation/c2a-r26').glob('reviewer-*.py.txt'))
selected += [SOURCE / f'docs/implementation/c2a-r{r}/placements.json' for r in (4, 5, 13)]
for folder in ('c2a-r28/final', 'c2a-r29/verified'):
    selected += list((SOURCE / 'docs/implementation' / folder).glob('*-cases.json.gz'))
manifest = {}
with tarfile.open(OUT / 'history.tar.gz', 'w:gz') as archive:
    for path in sorted(set(selected)):
        relative = str(path.relative_to(SOURCE))
        data = path.read_bytes()
        manifest[relative] = hashlib.sha256(data).hexdigest()
        info = tarfile.TarInfo(relative)
        info.size, info.mode, info.mtime = len(data), 0o444, 0
        archive.addfile(info, io.BytesIO(data))
    relative = 'historical-r14.py'
    data = subprocess.check_output(['git', 'show', 'd88bfb889f3863796b276a6f0aef3da57539c4c3:backend/dealroom_sign/placement.py'], cwd=ROOT)
    manifest[relative] = hashlib.sha256(data).hexdigest()
    info = tarfile.TarInfo(relative)
    info.size, info.mode = len(data), 0o444
    archive.addfile(info, io.BytesIO(data))
(OUT / 'history-hashes.json').write_text(json.dumps(manifest, indent=2) + '\n')
print(len(manifest), 'files;', (OUT / 'history.tar.gz').stat().st_size, 'bytes')
