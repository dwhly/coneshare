"""One adapter for all inherited/reviewer r29 families, both explicit trees fresh.

Historical code is extracted unchanged into scratch. Only the old extraction
shim is patched; the candidate's simple parser always uses its real worker.
Usage: replay29_adapter.py BASELINE CANDIDATE OUT --family historical|review:geometry|all
A tree is a git revision or a checkout path (for the uncommitted candidate).
"""
import argparse
from collections import Counter
from contextlib import ExitStack
import copy
from functools import lru_cache
import gzip
import hashlib
import importlib
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tarfile
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from structural import check, sha

ROOT = Path(__file__).resolve().parents[3]
HERE = Path(__file__).resolve().parent
REVIEW = ('conformed', 'no_rule', 'geometry', 'ruleless_name', 'hidden', 'two_columns', 'workers', 'variants', 'ordinary', 'stacks', 'recitals', 'r27', 'extended', 'notices')
sys.dont_write_bytecode = True


def canonical(result):
    return json.dumps({k: v for k, v in result.items() if k != 'analysis_version'}, sort_keys=True, separators=(',', ':'))


def materialize(tree, destination):
    if Path(tree).is_dir():
        shutil.copytree(Path(tree) / 'backend/dealroom_sign', destination / 'backend/dealroom_sign', ignore=shutil.ignore_patterns('__pycache__'))
    else:
        data = subprocess.check_output(['git', 'archive', tree, 'backend/dealroom_sign'], cwd=ROOT)
        with tarfile.open(fileobj=io.BytesIO(data)) as archive:
            archive.extractall(destination, filter='data')
    return destination


def load_tree(tree, name):
    package = tree / 'backend/dealroom_sign'
    spec = importlib.util.spec_from_file_location(name, package / '__init__.py', submodule_search_locations=[str(package)])
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return importlib.import_module(name + '.placement')


def historical(root):
    with tarfile.open(HERE / 'history.tar.gz') as archive:
        archive.extractall(root, filter='data')
    manifest = json.loads((HERE / 'history-hashes.json').read_text())
    assert all(sha((root / p).read_bytes()) == digest for p, digest in manifest.items())
    base = root / 'docs/implementation'
    sys.path[:0] = [str(root / 'backend'), str(base / 'c2a-r29'), str(base / 'c2a-r24')]
    return importlib.import_module('replay29')


def reviewer_rows(family):
    from dealroom_sign.tests import placement_r27_review_cases as r27
    from dealroom_sign.tests import placement_r28_review_cases as r28
    from dealroom_sign.tests import placement_r29_review_cases as r29
    if family in {'variants', 'ordinary', 'stacks', 'recitals'}:
        cells = r28.captured(family)
    elif family == 'r27':
        cells = r27.captured('ABCD') + r27.captured('E')
    elif family == 'extended':
        cells = list(r28.extended())
    elif family == 'workers':
        cells = r29.workers()
    elif family == 'conformed':
        cells = [r for r in r29.captured('hidden') if r[0]['shape'] == 'conformed_s']
    else:
        cells = r29.captured(family)
    render = lru_cache(maxsize=16)(lambda s: r29.pdf(json.loads(s)))
    for index, (axes, pages, people, allowed) in enumerate(cells):
        policy = ((family == 'stacks' and axes['nm'] == 'Name: Pat Smith')
                  or (family == 'recitals' and axes['group'] == 'E' and axes['kind'] == 'E L-2 own line')
                  or (family == 'notices' and axes['nm'] == 'Pat Smith')
                  or (family == 'r27' and ((axes['group'] == 'D' and axes['variant'] != 'blank_name')
                      or (axes['group'] == 'B' and len(people) == 1)
                      or (axes['group'] == 'E' and axes['aff'] != 'HARBOR LIGHT GROUP, INC.')
                      or (axes['group'] in {'A', 'B', 'E'} and axes['recital'] == 'none'))))
        yield (family, str(index) + ':' + json.dumps(axes, sort_keys=True), render(json.dumps(pages)), people,
               None, None, allowed, family == 'workers'), policy


def run(args):
    args.output.mkdir(parents=True, exist_ok=True)
    preservation = check(args.baseline, args.candidate)
    (args.output / 'structural.json').write_text(json.dumps(preservation, indent=2))
    os.environ['PLACEMENT_SIMPLE_ENABLED'] = '1'
    for key in ('PLACE_MODEL', 'OPENROUTER_API_KEY'):
        os.environ.pop(key, None)
    with TemporaryDirectory(prefix='d1-replay-') as scratch, ExitStack() as stack:
        root = Path(scratch)
        base = materialize(args.baseline, root / 'baseline')
        candidate = materialize(args.candidate, root / 'candidate')
        history = materialize(args.baseline, root / 'history')
        replay = historical(history)
        if args.family == 'all':
            families = [*replay.PARTS, *('review:' + f for f in REVIEW)]
            codes = {}
            # Sequential by default: resource-limit tests must not compete for memory.
            for family in families:
                log = root / 'child.log'
                with log.open('w') as stream:
                    proc = subprocess.run([sys.executable, __file__, args.baseline, args.candidate, str(args.output), '--family', family], stdout=stream, stderr=subprocess.STDOUT)
                codes[family] = proc.returncode
                print(family, proc.returncode, flush=True)
                if proc.returncode:
                    print(log.read_text()[-6000:], flush=True)
            (args.output / 'returncodes.json').write_text(json.dumps(codes, indent=2))
            return int(any(codes.values()))
        tree_hashes = {name: {str(p.relative_to(tree)): sha(p.read_bytes())
                              for p in (tree/'backend/dealroom_sign').rglob('*')
                              if p.is_file() and '__pycache__' not in p.parts}
                       for name, tree in [('baseline', base), ('candidate', candidate)]}
        (args.output / (args.family.replace(':', '-') + '-sources.json')).write_text(json.dumps(tree_hashes, indent=2))
        modules = {n: load_tree(t, 'd1_' + n) for n, t in [('baseline', base), ('candidate', candidate)]}
        for module in modules.values():
            original = lru_cache(maxsize=16)(module.extract)
            stack.enter_context(patch.object(module, 'extract', lambda pdf, deadline=None, fn=original: copy.deepcopy(fn(pdf))))
        replay.measure.replay.prior.OUT = root
        generator = replay.measure.replay.prior.make_module('generator', (history / 'historical-r14.py').read_text(), stack)
        if args.family == 'historical':
            original = generator.extract
            def legacy_schema(pdf, *, deadline=None):
                blocks, sizes, roles = original(pdf, deadline=deadline)
                for b in blocks:
                    b.unclaimed_signing_peers = []
                return blocks, sizes, roles
            generator.extract = legacy_schema
        review = args.family.startswith('review:')
        archive, archived_rows, shipping, shipping_rows = {}, {}, {}, {}
        if not review:
            for folder, version in [('c2a-r28/final', 'r28'), ('c2a-r29/verified', 'r29')]:
                path = history / 'docs/implementation' / folder / (args.family + '-cases.json.gz')
                with gzip.open(path, 'rt') as stream:
                    data = json.load(stream)
                if version == 'r28':
                    archive = data
                    archived_rows = {(r['group'], r['case']): r for r in data['cases']} if data else {}
                else:
                    shipping = data
                    shipping_rows = {(r['group'], r['case']): r for r in data['cases']} if data else {}
        inputs = reviewer_rows(args.family[7:]) if review else ((r, False) for r in replay.inputs(args.family, generator))
        goldens = json.loads((history / 'docs/implementation/c2a-r13/placements.json').read_text())
        forbidden = Mock(side_effect=AssertionError('External network forbidden'))
        stack.enter_context(patch('httpx.Client.send', forbidden))
        stack.enter_context(patch.object(socket.socket, 'connect', forbidden))
        counts, transitions, records, eligible = Counter(), Counter(), [], []
        seen = set()
        for entry, policy in inputs:
            group, case, pdf, people, line, replies, allowed, worker = entry
            seen.add((group, case))
            expected = archived_rows.get((group, case))
            shipped = shipping_rows.get((group, case))
            record = dict(group=group, case=case, input_sha256=sha(pdf), signer_count=len(people), results={}, model_calls={}, raw_wrong={}, wrong={})
            results, states = {}, {}
            def client():
                if group == 'Seven goldens':
                    return Mock(side_effect=replay.measure.replay.old.model_answer)
                return None if replies == [] else Mock(side_effect=copy.deepcopy(replies)) if replies is not None else Mock()
            for name, module in modules.items():
                model = client()
                result = replay.measure.replay.old.r14.in_process(module, pdf, people, model)
                results[name] = result
                record['results'][name] = sha(canonical(result).encode())
                calls = model.call_count if model else 0
                record['model_calls'][name] = calls
                _exp = (len(replies) if replies is not None else int(group == 'Seven goldens' and case == 'unusual'))
                if calls != _exp:
                    counts[name + '_call_mismatch'] += 1
                    if counts[name + '_call_mismatch'] <= 3: print('CALLMISMATCH', name, group, case, 'calls', calls, 'expected', _exp, 'replies', None if replies is None else len(replies), 'status', result['status'], result.get('reason_code'), flush=True)
                if allowed is not None:
                    oracle = replay.measure.replay.prior.prior.new.wrong_fields if args.family in {'historical', 'review'} else replay.q3.rc.wrong_fields
                    raw = bool(result['fields']) if args.family == 'review:workers' else bool(oracle(result, allowed))
                elif line:
                    raw = bool(replay.measure.replay.old.r15.wrong_pat_fields(result, line))
                else:
                    raw = replay.measure.replay.old.earlier_wrong(group, case, result, archive['outcomes'][expected['results']['r21']] if expected else None)
                retained = policy or group == 'Q4 M1 ambiguity' or (group == 'Competition' and replay.measure.replay.prior.permitted_named_competition(case, result, allowed))
                wrong = raw and not retained
                record['raw_wrong'][name], record['wrong'][name] = raw, wrong
                counts[name + '_raw_wrong'] += raw
                counts[name + '_wrong'] += wrong
                states[name] = 'w' if wrong else {'placed': 'c', 'needs_sender': 'n', 'bare': 'b'}[result['status']]
                if group == 'Seven goldens':
                    counts['golden_diffs'] += canonical(result) != canonical(goldens[case])
                    counts['native_diffs'] += any(module.to_native_fields(result, p['email']) != module.to_native_fields(goldens[case], p['email']) for p in people)
                if worker or (len(people) == 1 and result['status'] == 'bare' and result['reason_code'] == 'no_identity'):
                    assert module.place(pdf, people, model_client=client()) == result, (args.family, case, name, 'worker differs')
                    counts['worker_evaluations'] += 1
            if shipped:
                record['archived_input_sha256'] = shipped['input_sha256']
                assert canonical(results['baseline']) == canonical(shipping['outcomes'][shipped['results']['r29']]), (group, case, 'shipping baseline differs')
            if len(people) == 1 and results['baseline']['status'] == 'bare' and results['baseline']['reason_code'] == 'no_identity':
                eligible.append(dict(family=args.family, group=group, case=case, input_sha256=record.get('archived_input_sha256'), replay_input_sha256=sha(pdf), signer_count=1))
            before, after = states.values()
            transitions[before + '->' + after] += 1
            counts['cases'] += 1
            counts['bare_to_placed'] += before == 'b' and after in {'c', 'w'}
            counts['n_to_p'] += before == 'n' and after in {'c', 'w'}
            counts['c_to_w'] += before == 'c' and after == 'w'
            changed = canonical(results['baseline']) != canonical(results['candidate'])
            counts['changed'] += changed
            counts['multi_signer'] += len(people) > 1
            counts['multi_signer_changed'] += len(people) > 1 and changed
            records.append(record)
            if len(records) % 1000 == 0:
                print(args.family, len(records), flush=True)
        if not review:
            assert seen == set(shipping_rows) == set(archived_rows), (len(seen), len(shipping_rows), len(archived_rows))
        forbidden.assert_not_called()
        name = args.family.replace(':', '-')
        with gzip.open(args.output / (name + '-cases.json.gz'), 'wt') as stream:
            json.dump(records, stream, separators=(',', ':'))
        summary = dict(family=args.family, counts=counts, transitions=transitions, eligible=eligible, external_network_calls=0,
                       provider_calls=0, simple_activation=True, source_manifest=name+'-sources.json', synthetic_model_calls=sum(sum(r['model_calls'].values()) for r in records))
        (args.output / (name + '-summary.json')).write_text(json.dumps(summary, indent=2))
        print(json.dumps(summary), flush=True)
        return int(any(counts[k] for k in ('candidate_wrong', 'bare_to_placed', 'n_to_p', 'c_to_w', 'changed', 'multi_signer_changed', 'golden_diffs', 'native_diffs')))


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('baseline')
    parser.add_argument('candidate')
    parser.add_argument('output', type=Path)
    parser.add_argument('--family', default='all')
    sys.exit(run(parser.parse_args()))
