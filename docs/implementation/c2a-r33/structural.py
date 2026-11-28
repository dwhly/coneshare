"""Byte/AST preservation gate against the approved shipping commit."""
import ast
import copy
import hashlib
import json
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[3]
PRODUCT = 'backend/dealroom_sign/placement.py'
FUNCTIONS = ('extract', 'prepare_blocks', 'score', 'assignment', 'validate_result', 'to_native_fields')


def sha(data):
    return hashlib.sha256(data).hexdigest()


def source(tree, path):
    tree = Path(tree)
    return (tree / path).read_bytes() if tree.is_dir() else subprocess.check_output(['git', 'show', str(tree) + ':' + path], cwd=ROOT)


def check(baseline, candidate):
    texts = [source(t, PRODUCT).decode() for t in (baseline, candidate)]
    trees = [ast.parse(s) for s in texts]
    rows = {}
    for name in (*FUNCTIONS, 'bounded_extract'):
        nodes = [next(n for n in t.body if isinstance(n, ast.FunctionDef) and n.name == name) for t in trees]
        if name in FUNCTIONS:
            hashes = [sha(ast.dump(n, include_attributes=False).encode()) for n in nodes]
            rows['ast:' + name] = hashes
        if name in {'extract', 'bounded_extract'}:
            rows['bytes:' + name] = [sha(''.join(s.splitlines(True)[n.lineno-1:n.end_lineno]).encode()) for s, n in zip(texts, nodes)]
    rows['bytes:placement_worker.py'] = [sha(source(t, 'backend/dealroom_sign/placement_worker.py')) for t in (baseline, candidate)]
    assert all(a == b for a, b in rows.values()), rows
    # Existing tests and fixture oracles must remain byte-identical.
    paths = subprocess.check_output(['git', 'ls-tree', '-r', '--name-only', str(baseline), 'backend/dealroom_sign/tests'], cwd=ROOT).decode().splitlines()
    assert all(source(baseline, p) == source(candidate, p) for p in paths)
    calls = [n for n in ast.walk(trees[1]) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == 'fallback']
    if calls:
        old = next(n for n in trees[0].body if isinstance(n, ast.FunctionDef) and n.name == 'place')
        new = next(n for n in trees[1].body if isinstance(n, ast.FunctionDef) and n.name == '_legacy_place')
        new = copy.deepcopy(new)
        new.name = old.name
        assert ast.dump(old, include_attributes=False) == ast.dump(new, include_attributes=False), 'legacy decision body changed'
        assert len(calls) == 1
        wrapper = next(n for n in trees[1].body if isinstance(n, ast.FunctionDef) and n.name == 'place')
        guard = next(n for n in ast.walk(wrapper) if isinstance(n, ast.If) and calls[0] in list(ast.walk(n)))
        assert ast.dump(guard.test, include_attributes=False) == ast.dump(ast.parse("len(signers) == 1 and result['status'] == 'bare' and result['reason_code'] == 'no_identity'", mode='eval').body, include_attributes=False)
    return dict(baseline=str(baseline), candidate=str(candidate), hashes=rows, fallback_calls=len(calls), legacy_tests_exact=True)


if __name__ == '__main__':
    print(json.dumps(check(*sys.argv[1:3]), indent=2))
