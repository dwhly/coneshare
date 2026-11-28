"""The approved new positives are reported separately from the frozen corpus."""
from collections import Counter
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[3]
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT/'backend'))
from dealroom_sign import placement, simple_placement
from dealroom_sign.tests.placement_d1_cases import SECOND, positives, negatives, pdf
from dealroom_sign.tests.test_placement_r14 import in_process


def canonical(result):
    return {k: v for k, v in result.items() if k != 'analysis_version'}


def main():
    for key in ('PLACE_MODEL', 'OPENROUTER_API_KEY'):
        os.environ.pop(key, None)
    os.environ['PLACEMENT_SIMPLE_ENABLED'] = '1'
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader('cohort_baseline', loader=None))
    module.__file__ = placement.__file__
    sys.modules[module.__name__] = module
    exec(compile(subprocess.check_output(['git', 'show', '6c42f99b:backend/dealroom_sign/placement.py'], cwd=ROOT), module.__name__, 'exec'), module.__dict__)
    records, transitions, counts = [], Counter(), Counter()
    forbidden = Mock(side_effect=AssertionError('External network forbidden'))
    cases = [(name, pages, boxes, signer, True) for name, pages, boxes, signer in positives()]
    cases += [(name, [rows], [], signer, False) for name, rows, signer in negatives()]
    with patch('httpx.Client.send', forbidden), patch.object(socket.socket, 'connect', forbidden):
        for name, pages, boxes, signer, positive in cases:
            source = pdf(pages)
            model = Mock(side_effect=AssertionError('Provider forbidden'))
            before = in_process(module, source, [signer], model)
            after = in_process(placement, source, [signer], model)
            assert placement.place(source, [signer], model_client=model) == after
            expected = [dict(type=typ, page=page, positionX=round(100*x/612,6), positionY=round(100*y/792,6), width=round(100*w/612,6), height=round(100*h/792,6)) for typ,page,x,y,w,h in boxes]
            if positive:
                assert before['status'] == 'bare' and before['reason_code'] == 'no_identity'
                assert after['status'] == 'placed' and simple_placement.validate_result(after, [signer])
                native = [{k:v for k,v in f.items() if k not in {'identifier','fieldMeta'}} for f in simple_placement.to_native_fields(after, signer['email'])]
                assert native == expected, (name, native, expected)
            else:
                assert after['fields'] == [] and canonical(before) == canonical(after), name
            people = [signer, SECOND]
            with patch.object(simple_placement, 'fallback', side_effect=AssertionError('Multi-signer fallback invoked')):
                assert canonical(in_process(module, source, people, model)) == canonical(in_process(placement, source, people, model))
            model.assert_not_called()
            transitions[before['status']+'->'+after['status']] += 1
            counts['positive' if positive else 'negative'] += 1
            records.append(dict(name=name, positive=positive, pdf_sha256=hashlib.sha256(source).hexdigest(), expected_native_points=boxes, before=before['status'], after=after['status'], reason=after['reason_code'], multi_signer_exact=True))
    forbidden.assert_not_called()
    report = dict(counts=counts, transitions=transitions, wrong=0, external_network_calls=0, provider_calls=0, cases=records)
    (HERE/'positive-cohort.json').write_text(json.dumps(report,indent=2)+'\n')
    print(json.dumps({k:v for k,v in report.items() if k!='cases'}))


if __name__ == '__main__':
    main()
