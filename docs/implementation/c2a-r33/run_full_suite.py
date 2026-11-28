"""Baseline manifest + new IDs, exact execution/source checks, no skipped tests."""
import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
import gzip
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile
from tempfile import TemporaryDirectory
from xml.etree import ElementTree as ET

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]


def hashes():
    return {str(p.relative_to(ROOT)): hashlib.sha256(p.read_bytes()).hexdigest() for p in (ROOT/'backend/dealroom_sign').rglob('*') if p.is_file() and '__pycache__' not in p.parts}


def collect(tree, log):
    proc = subprocess.run([sys.executable, str(HERE/'run_tests.py'), 'dealroom_sign/tests', '--collect-only'], env=dict(os.environ, D1_TEST_TREE=str(tree)), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    log.write_text(proc.stdout)
    assert proc.returncode == 0, proc.stdout[-2000:]
    ids = [s for s in proc.stdout.splitlines() if s.startswith('dealroom_sign/tests/') and '::' in s]
    assert ids and len(ids) == len(set(ids))
    return ids


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--jobs', type=int, default=2)
    parser.add_argument('--collect-only', action='store_true')
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    before = hashes()
    with TemporaryDirectory(prefix='d1-full-suite-') as scratch:
        scratch = Path(scratch)
        baseline = scratch/'baseline'
        data = subprocess.check_output(['git', 'archive', '6c42f99b'], cwd=ROOT)
        with tarfile.open(fileobj=io.BytesIO(data)) as archive:
            archive.extractall(baseline, filter='data')
        original = collect(baseline, scratch/'baseline-collection.txt')
        candidate = collect(ROOT, scratch/'candidate-collection.txt')
        assert set(original) <= set(candidate), sorted(set(original)-set(candidate))
        for path in {n.split('::')[0] for n in original}:
            assert (baseline/'backend'/path).read_bytes() == (ROOT/'backend'/path).read_bytes(), path
        files = sorted({n.split('::')[0] for n in candidate})
        counts = Counter(n.split('::')[0] for n in candidate)
        shards = [[] for _ in range(args.jobs)]
        loads = [0]*args.jobs
        for path in sorted(files, key=counts.get, reverse=True):
            i = min(range(args.jobs), key=loads.__getitem__)
            shards[i].append(path)
            loads[i] += counts[path]
        manifest = dict(baseline='6c42f99b', baseline_ids=original, new_ids=sorted(set(candidate)-set(original)), candidate_ids=candidate, shards=shards, source_sha256=before, fail_fast=False, skip_filters=False)
        with gzip.open(args.output/'full-suite-manifest.json.gz', 'wt') as stream:
            json.dump(manifest, stream)
        if args.collect_only:
            print(json.dumps(dict(baseline=len(original), candidate=len(candidate), added=len(candidate)-len(original))))
            return 0
        os.environ['PLACEMENT_SIMPLE_ENABLED'] = '1'
        def run(i):
            with (scratch/f'part{i}.txt').open('w') as stream:
                proc = subprocess.run([sys.executable, str(HERE/'run_tests.py'), *shards[i], '--tb=short', '--junitxml='+str(scratch/f'part{i}.xml')], stdout=stream, stderr=subprocess.STDOUT)
            return i, proc.returncode
        codes = {}
        with ThreadPoolExecutor(max_workers=args.jobs) as pool:
            for future in as_completed([pool.submit(run, i) for i in range(args.jobs)]):
                i, code = future.result()
                codes[i] = code
                print('shard', i, 'exit', code, flush=True)
        actual, results, failures = [], Counter(), []
        for i in range(args.jobs):
            root = ET.parse(scratch/f'part{i}.xml').getroot()
            for case in root.iter('testcase'):
                node = case.attrib['classname'].replace('.', '/')+'.py::'+case.attrib['name']
                actual.append(node)
                status = 'failed' if case.find('failure') is not None else 'errors' if case.find('error') is not None else 'skipped' if case.find('skipped') is not None else 'passed'
                results[status] += 1
                if status != 'passed':
                    failures.append(dict(node=node, detail=ET.tostring(case, encoding='unicode')))
        exact = Counter(actual) == Counter(candidate)
        unchanged = before == hashes()
        summary = dict(counts=results, returncodes=codes, collected_ids_exact=exact, source_hashes_unchanged=unchanged, baseline_count=len(original), new_count=len(candidate)-len(original), failures=failures)
        (args.output/'full-suite-summary.json').write_text(json.dumps(summary, indent=2))
        print(json.dumps(summary), flush=True)
        return int(not exact or not unchanged or any(codes.values()) or any(results[k] for k in ('failed', 'errors', 'skipped')))


if __name__ == '__main__':
    sys.exit(main())
