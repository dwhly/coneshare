"""D1 red-first contract: independent boxes, common veto, exact legacy holds."""
import copy
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from pypdf import PdfReader, PdfWriter

from dealroom_sign import placement
from dealroom_sign.tests.placement_d1_cases import SIGNER, SECOND, certificate, letter, line, negatives, pdf, positives, text, vendor
from dealroom_sign.tests.test_placement import FIXTURES, no_network  # noqa: F401
from dealroom_sign.tests.test_placement_r8 import layout_pdf
from dealroom_sign.tests.test_placement_r14 import in_process

CASES = list(positives())
NEGATIVES = list(negatives())
ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture(autouse=True)
def simple_enabled(monkeypatch):
    monkeypatch.setenv('PLACEMENT_SIMPLE_ENABLED', '1')


@pytest.fixture(scope='module')
def legacy():
    name = 'd1_legacy_baseline'
    spec = importlib.util.spec_from_loader(name, loader=None)
    module = importlib.util.module_from_spec(spec)
    module.__file__ = placement.__file__
    sys.modules[name] = module
    source = subprocess.check_output(['git', 'show', '6c42f99b:backend/dealroom_sign/placement.py'], cwd=os.environ.get('D1_BASELINE_REPO', ROOT))
    exec(compile(source, name, 'exec'), module.__dict__)
    return module


def result(pages, signer=SIGNER, real=False):
    model = Mock(side_effect=AssertionError('D1 must not call a provider'))
    actual = placement.place(pdf(pages), [signer], model_client=model) if real else in_process(placement, pdf(pages), [signer], model)
    model.assert_not_called()
    return actual


def canonical(value):
    return {k: v for k, v in value.items() if k != 'analysis_version'}


@pytest.mark.parametrize('name,pages,boxes,signer', CASES, ids=[c[0] for c in CASES])
def test_positive_exact_native_boxes(name, pages, boxes, signer):
    actual = result(pages, signer)
    assert actual['status'] == 'placed', actual
    assert actual['placement_schema'] == 'simple-v1'
    assert actual['analysis_version'] == 'c2a.33'
    from dealroom_sign.simple_placement import to_native_fields, validate_result
    assert validate_result(actual, [signer])
    native = to_native_fields(actual, signer['email'])
    assert len(native) == len(boxes)
    for field, (kind, page, x, y, w, h) in zip(native, boxes):
        assert field['type'] == kind
        assert field['page'] == page
        assert [field[k] for k in ('positionX', 'positionY', 'width', 'height')] == [round(v / size * 100, 6) for v, size in zip((x, y, w, h), (612, 792, 612, 792))]
    assert all(f['confidence'] == 'high' and 'label_text' not in f['evidence'] for f in actual['fields'])
    if name.startswith('vendor-'):
        assert [f['kind'] for f in actual['fields'] if f['type'] == 'TEXT'] == ['TITLE', 'COMPANY']


@pytest.mark.parametrize('name,rows,signer', NEGATIVES, ids=[c[0] for c in NEGATIVES])
def test_negative_holds_exactly_like_legacy(name, rows, signer, legacy):
    actual = result([rows], signer)
    expected = in_process(legacy, pdf([rows]), [signer], Mock())
    assert actual['fields'] == []
    assert canonical(actual) == canonical(expected)


@pytest.mark.parametrize('name,pages,boxes,signer', CASES, ids=[c[0] for c in CASES])
def test_second_signer_never_invokes_simple_parser(name, pages, boxes, signer, legacy):
    people = [signer, SECOND]
    with patch('dealroom_sign.simple_placement.fallback', side_effect=AssertionError('Multi-signer parser invoked')):
        actual = in_process(placement, pdf(pages), people, Mock())
    assert canonical(actual) == canonical(in_process(legacy, pdf(pages), people, Mock()))


@pytest.mark.parametrize('family', ['certificate', 'vendor', 'letter', 'email', 'email-two-page'])
def test_real_subprocess_equals_in_process(family):
    pages = {'certificate': certificate(), 'vendor': vendor(), 'letter': letter(), 'email': letter(email=True), 'email-two-page': letter(email=True, pages=2)}[family]
    assert result(pages, real=True) == result(pages)
    assert result(pages)['status'] == 'placed'


@pytest.mark.parametrize('width,placed', [(79.9, False), (80, True), (80.1, True), (299.9, True), (300, True), (300.1, False)])
def test_signature_width_threshold(width, placed):
    assert (result(certificate(width=width))['status'] == 'placed') is placed


@pytest.mark.parametrize('gap,placed', [(31.9, False), (32, True), (32.1, True), (89.9, True), (90, True), (90.1, False)])
def test_closing_gap_threshold(gap, placed):
    assert (result(letter(gap=gap))['status'] == 'placed') is placed


@pytest.mark.parametrize('offset,placed', [(11.9, True), (12, True), (12.1, False)])
def test_closing_alignment_threshold(offset, placed):
    assert (result(letter(dx=offset))['status'] == 'placed') is placed


@pytest.mark.parametrize('gap,placed', [(31.9, False), (32, True), (32.1, True)])
def test_lone_body_gap(gap, placed):
    assert (result(certificate(body=600-gap))['status'] == 'placed') is placed


@pytest.mark.parametrize('y,placed', [(356.3, False), (356.4, True), (356.5, True), (755.9, True), (756, True), (756.1, False)])
def test_lone_baseline_threshold(y, placed):
    assert (result(certificate(y=y, body=200))['status'] == 'placed') is placed


@pytest.mark.parametrize('spacing,placed', [(17.9, False), (18, True), (18.1, True), (39.9, True), (40, True), (40.1, False)])
def test_generic_row_spacing(spacing, placed):
    assert (result(vendor(spacing=spacing))['status'] == 'placed') is placed


@pytest.mark.parametrize('gap,placed', [(0, False), (.1, False), (1.9, False), (2, True), (2.1, True), (25.9, True), (26, True), (26.1, False)])
def test_inline_label_gap(gap, placed):
    assert (result(vendor(gap=gap))['status'] == 'placed') is placed


@pytest.mark.parametrize('gap,placed', [(0, False), (.1, False), (1.9, False), (2, True), (2.1, True), (15.9, True), (16, True), (16.1, False)])
def test_caption_gap(gap, placed):
    # One signature caption; companion row clearance is covered separately.
    rows = certificate()[0] + [text('Signature:', 600+gap+10, 120)]
    assert (result([rows])['status'] == 'placed') is placed


@pytest.mark.parametrize('family', ['lone', 'generic', 'closing'])
@pytest.mark.parametrize('distance', [89.9, 90, 90.1])
@pytest.mark.parametrize('identity,company', [('ACME HOLDINGS LLC', None), ('Example Lantern LLC', 'Example Lantern LLC'), ('Morgan Fiction', None), ('Avery Example', None), ('RECIPIENT:', None)])
def test_common_identity_above_band(family, distance, identity, company):
    pages = certificate() if family == 'lone' else vendor(date=False) if family == 'generic' else letter()
    baseline = {'lone': 600, 'generic': 400, 'closing': 492}[family]
    pages[-1].append(text(identity, baseline-distance, 400))
    signer = dict(SIGNER, **({'company': company} if company else {}))
    actual = result(pages, signer)
    matching = identity == SIGNER['name'] or company is not None
    from dealroom_sign.simple_placement import parse
    parsed = parse(pdf(pages), signer, time.monotonic()+10)
    assert bool(parsed) is (matching or distance > 90)
    # Legacy may already refuse attributed generic blocks; it must never be promoted.
    if distance <= 90 and not matching:
        assert actual['fields'] == []
    elif family == 'lone':
        assert actual['status'] == 'placed'


@pytest.mark.parametrize('distance', [39.9, 40, 40.1])
def test_identity_below_band(distance):
    pages = vendor(date=False)
    pages[0].append(text('ACME HOLDINGS LLC', 490+distance+10, 400))
    actual = result(pages)
    from dealroom_sign.simple_placement import parse
    assert bool(parse(pdf(pages), SIGNER, time.monotonic()+10)) is (distance > 40)
    if distance <= 40:
        assert actual['fields'] == []


@pytest.mark.parametrize('name', ['Pat Smith', 'Pat Lee', 'Ann Lee', 'Dan Lee', 'Lee', 'Harbor'])
def test_frozen_r2_bare_holds(name, legacy):
    source = (FIXTURES / 'bare.pdf').read_bytes()
    people = [{'name': name, 'email': 'pat@harborlight.fleet.test', 'company': 'Harbor Light Analytics, Inc.', 'title': 'COO'}]
    actual = in_process(placement, source, people, Mock())
    assert (actual['status'], actual['reason_code'], actual['fields']) == ('bare', 'no_identity', [])
    assert canonical(actual) == canonical(in_process(legacy, source, people, Mock()))


@pytest.mark.parametrize('caption', ['Email:', 'E-mail:', 'Address:', 'Phone:', 'Tel:', 'Company:'])
def test_frozen_r8_contact_holds(caption, legacy):
    from dealroom_sign.tests.test_placement_r3 import PAT
    source = layout_pdf('only', caption)
    actual = in_process(placement, source, PAT, Mock())
    assert (actual['status'], actual['reason_code'], actual['fields']) == ('bare', 'no_identity', [])
    assert canonical(actual) == canonical(in_process(legacy, source, PAT, Mock()))


@pytest.mark.parametrize('change', ['rotation', 'crop', 'timeout'])
def test_parser_failure_preserves_legacy(change, legacy, monkeypatch):
    source = pdf(certificate())
    if change == 'timeout':
        monkeypatch.setenv('PLACEMENT_PARSE_SECONDS', '0.001')
    else:
        writer = PdfWriter()
        page = PdfReader(io.BytesIO(source)).pages[0]
        if change == 'rotation':
            page.rotate(90)
        else:
            page.cropbox.upper_right = (600, 780)
        writer.add_page(page)
        output = io.BytesIO()
        writer.write(output)
        source = output.getvalue()
    actual = placement.place(source, [SIGNER])
    expected = legacy.place(source, [SIGNER])
    assert actual['fields'] == []
    assert canonical(actual) == canonical(expected)


def test_simple_timeout_returns_original_hold(legacy):
    source = pdf(certificate())
    with patch('dealroom_sign.simple_placement.bounded_parse', side_effect=TimeoutError):
        actual = in_process(placement, source, [SIGNER], Mock())
    assert canonical(actual) == canonical(in_process(legacy, source, [SIGNER], Mock()))


@pytest.mark.parametrize('mutation', ['cue', 'rule', 'line', 'index', 'geometry', 'nan', 'signer', 'digest', 'source', 'schema'])
def test_check_placement_rejects_changed_simple_evidence(mutation):
    from dealroom_sign import workflows
    from dealroom_sign.client import SignError
    from dealroom_sign.validation import request_digest
    from dealroom_sign.simple_placement import to_native_fields
    analysis = result(certificate())
    assert analysis['status'] == 'placed'
    recipients = [dict(SIGNER, fields=to_native_fields(analysis, SIGNER['email']))]
    workflow = SimpleNamespace(source_sha256='test-source', recipients=recipients, purpose='room_document', external_id='dealroom:auto:example')
    data = {'source_sha256': workflow.source_sha256, 'recipients_sha256': request_digest(recipients), 'placement': copy.deepcopy(analysis)}
    fact = SimpleNamespace(payload={'data': data})
    with patch.object(workflows.ObservedSignEvent.objects, 'filter') as query:
        query.return_value.first.return_value = fact
        workflows.check_placement(workflow)
        field = data['placement']['fields'][0]
        if mutation == 'cue': field['evidence']['cue'] = 'date'
        elif mutation == 'rule': field['evidence']['rule'] = 'simple_generic_block'
        elif mutation == 'line': field['evidence']['line'][1] += 1
        elif mutation == 'index': field['evidence']['signer_index'] = 1
        elif mutation == 'geometry': field['x'] += 1
        elif mutation == 'nan': field['w'] = float('nan')
        elif mutation == 'signer': field['signer'] = SECOND['email']
        elif mutation == 'digest': data['recipients_sha256'] = 'changed'
        elif mutation == 'source': data['source_sha256'] = 'changed'
        elif mutation == 'schema': data['placement']['placement_schema'] = 'unknown'
        with pytest.raises(SignError, match='placement_evidence_changed'):
            workflows.check_placement(workflow)


@pytest.mark.parametrize('date', [False, True])
def test_attributed_filled_companions_keep_exact_legacy(date, legacy):
    pages = vendor(date=date, filled=True)
    signer = dict(SIGNER, company='Example Lantern LLC')
    actual = result(pages, signer)
    expected = in_process(legacy, pdf(pages), [signer], Mock())
    assert canonical(actual) == canonical(expected)
    if not date:
        assert actual['reason_code'] == 'ambiguous_identity'


@pytest.mark.parametrize('name,rows,signer', NEGATIVES, ids=[c[0] for c in NEGATIVES])
def test_negative_family_with_second_signer(name, rows, signer, legacy):
    people = [signer, SECOND]
    with patch('dealroom_sign.simple_placement.fallback', side_effect=AssertionError('Multi-signer parser invoked')):
        actual = in_process(placement, pdf([rows]), people, Mock())
    assert canonical(actual) == canonical(in_process(legacy, pdf([rows]), people, Mock()))


@pytest.mark.parametrize('y,placed', [(277.1, False), (277.2, True), (277.3, True)])
def test_generic_baseline_threshold(y, placed):
    pages = vendor(y=y)
    pages[0][1] = text('Please complete the blank fields below.', 160)
    assert (result(pages)['status'] == 'placed') is placed


@pytest.mark.parametrize('dx,placed', [(11.9, True), (12, True), (12.1, False)])
def test_generic_left_edge_alignment(dx, placed):
    assert (result(vendor(dx=dx))['status'] == 'placed') is placed


@pytest.mark.parametrize('x,placed', [(35.9, False), (36, True), (36.1, True), (395.9, True), (396, True), (396.1, False)])
def test_signature_page_margins(x, placed):
    assert (result(certificate(x=x))['status'] == 'placed') is placed


@pytest.mark.parametrize('width,placed', [(49.9, True), (50, False), (50.1, False)])
def test_competing_blank_minimum(width, placed):
    pages = certificate()
    pages[0].append(line(680, width))
    assert (result(pages)['status'] == 'placed') is placed


@pytest.mark.parametrize('gap,placed', [(11.9, False), (12, True), (12.1, True), (59.9, True), (60, True), (60.1, False)])
def test_side_date_gap(gap, placed):
    # Place the Date caption below to leave the 12 pt inter-blank gap clear.
    pages = vendor(date=False)
    pages[0] += [line(400, 100, 350+gap), text('Date:', 422, 350+gap)]
    assert (result(pages)['status'] == 'placed') is placed


@pytest.mark.parametrize('delta,placed', [(11.9, True), (12, True), (12.1, False)])
def test_side_date_baseline(delta, placed):
    pages = vendor(date=False)
    pages[0] += [line(400+delta, 100, 390), text('Date:', 422+delta, 390)]
    assert (result(pages)['status'] == 'placed') is placed


def test_other_page_blank_blocks_lone_line():
    assert result([[text('Example document', 100), line(500)], *certificate()])['fields'] == []


def test_closing_split_across_pages_holds():
    pages = letter()
    name = pages[0].pop()
    pages.append([name])
    assert result(pages)['fields'] == []


def test_running_rows_and_page_numbers_are_ignored():
    pages = letter(email=True, pages=2)
    for i, rows in enumerate(pages):
        rows += [text('Example running heading', 25), text('Page ' + str(i+1), 780)]
    assert result(pages)['status'] == 'placed'


def test_ordinary_witness_prose_is_not_caption():
    pages = certificate()
    pages[0][1] = text('In witness whereof the fictional statement is confirmed.', 450)
    assert result(pages)['status'] == 'placed'


def test_filled_title_attributed_hold_is_not_a_d1_admission(legacy):
    pages = vendor(filled='title')
    expected = in_process(legacy, pdf(pages), [SIGNER], Mock())
    assert expected['reason_code'] == 'ambiguous_identity'
    assert canonical(result(pages)) == canonical(expected)


@pytest.mark.parametrize('delta,placed', [(-5.1, False), (-5, True), (-4.9, True), (4.9, True), (5, True), (5.1, False)])
def test_label_bottom_alignment(delta, placed):
    pages = vendor()
    pages[0] = [(k, x, y+delta if k == 'text' and str(v).endswith(':') else y, v) for k, x, y, v in pages[0]]
    assert (result(pages)['status'] == 'placed') is placed


@pytest.mark.parametrize('width,placed', [(49.9, False), (50, True), (50.1, True)])
def test_companion_minimum_width(width, placed):
    pages = vendor()
    pages[0] = [(k, x, y, width if k == 'line' and y == 430 else v) for k, x, y, v in pages[0]]
    # A short ruled Name still bears a label, so it cannot simply disappear.
    assert (result(pages)['status'] == 'placed') is placed


def test_small_unclassified_stroke_blocks_signature():
    pages = certificate()
    pages[0].append(line(590, 20, 140))
    assert result(pages)['fields'] == []


def test_text_crossing_unused_signature_tail_blocks():
    pages = certificate(width=300)
    pages[0].append(text('sample', 605, 370))
    assert result(pages)['fields'] == []


def test_real_worker_returns_geometry_only():
    from dealroom_sign.simple_placement import bounded_parse
    reply = bounded_parse(pdf(letter()), [SIGNER], time.monotonic()+10)
    assert reply['rule'] == 'simple_closing'
    encoded = json.dumps(reply)
    assert all(s not in encoded for s in ('Avery', 'Sincerely', 'Example', '@example.test', 'label_text'))
    assert reply['fields'][0]['signer_index'] == 0


@pytest.mark.parametrize('value', [None, {}, {'rule': 'simple_lone_line', 'fields': [{}]},
    {'rule': 'simple_lone_line', 'fields': [{'line': [120, 600, 300], 'cue': 'SIGNATURE', 'page': 1, 'line_kind': 'drawn', 'page_size': [0, 0]}]}])
def test_invalid_simple_worker_response_keeps_hold(value, legacy):
    source = pdf(certificate())
    with patch('dealroom_sign.simple_placement.bounded_parse', return_value=value):
        actual = in_process(placement, source, [SIGNER], Mock())
    assert canonical(actual) == canonical(in_process(legacy, source, [SIGNER], Mock()))


def test_short_underscore_mark_blocks_signature():
    pages = certificate()
    pages[0].append(('underscores', 140, 590, 7))
    assert result(pages)['fields'] == []


def test_other_table_is_not_a_signing_blank():
    pages = [[text('Example reference table', 100), line(300, 100), ('vertical', 120, 280, 40)], *certificate()]
    assert result(pages)['status'] == 'placed'


def test_disabled_simple_activation_preserves_hold_and_skips_worker(monkeypatch, legacy):
    monkeypatch.delenv('PLACEMENT_SIMPLE_ENABLED', raising=False)
    source = pdf(certificate())
    with patch('dealroom_sign.simple_placement.bounded_parse', side_effect=AssertionError('Disabled worker invoked')):
        actual = in_process(placement, source, [SIGNER], Mock())
    assert canonical(actual) == canonical(in_process(legacy, source, [SIGNER], Mock()))


def test_disabling_activation_retains_queued_validation_and_conversion(monkeypatch):
    from dealroom_sign.simple_placement import validate_result, to_native_fields
    placed = result(certificate())
    expected = to_native_fields(placed, SIGNER['email'])
    monkeypatch.delenv('PLACEMENT_SIMPLE_ENABLED', raising=False)
    assert validate_result(placed, [SIGNER])
    assert to_native_fields(placed, SIGNER['email']) == expected
