"""Gate 3 regressions for competing blanks, captions and closing geometry."""

import time
from unittest.mock import Mock

import pytest
from reportlab.pdfbase.pdfmetrics import stringWidth

from dealroom_sign import simple_placement
from dealroom_sign.tests.placement_d1_cases import SIGNER, certificate, letter, line, pdf, text
from dealroom_sign.tests.test_placement import no_network  # noqa: F401
from dealroom_sign.tests.test_placement_d1 import canonical, legacy, simple_enabled  # noqa: F401
from dealroom_sign.tests.test_placement_d1_r2 import harbor_letter, place_letter
from dealroom_sign.tests.test_placement_r14 import in_process

LEGACY_BARE = ('bare', 'no_identity')


def assert_hold(pages, legacy, signer=SIGNER, *, legacy_outcome=None):
    source = pdf(pages)
    actual = place_letter(source, [signer])
    expected = in_process(legacy, source, [signer], Mock())
    if legacy_outcome is not None:
        assert (expected['status'], expected['reason_code']) == legacy_outcome
    parsed = simple_placement.parse(source, signer, time.monotonic() + 10)
    assert canonical(actual) == canonical(expected)
    assert parsed is None


def fields(pages, rule, signer=SIGNER):
    result = place_letter(pdf(pages), [signer])
    assert result['reason_code'] == rule, result
    assert result['assignments'] == []
    assert simple_placement.validate_result(result, [signer])
    return result['fields']


def date_blank(y, x):
    return [text('Date:', y, x - 10 - stringWidth('Date:', 'Helvetica', 10)), line(y, 120, x)]


def test_certificate_holds_with_second_wide_footer_zone_blank(legacy):
    assert_hold([certificate()[0] + [line(700, 400, 72)]], legacy)


@pytest.mark.parametrize('far_side', [[], [text('Page 1', 770, 280)]], ids=['empty', 'page-number'])
def test_letter_holds_with_countersignature_line(far_side, legacy):
    rows = letter()[0] + [text('Acknowledged and agreed by Morgan Fiction:', 690), line(720, 400, 72)]
    assert_hold([rows + far_side], legacy)


@pytest.mark.parametrize('caption,bottom,legacy_outcome', [
    pytest.param('Acknowledged and agreed by Morgan Fiction', 690, LEGACY_BARE, id='colon-less'),
    pytest.param('ACKNOWLEDGED AND AGREED', 690, ('needs_sender', 'ambiguous_identity'), id='uppercase'),
    pytest.param('Acknowledged and agreed by Morgan Fiction:', 659, LEGACY_BARE, id='caption-61-points-above'),
    pytest.param('Acknowledged and agreed by Morgan Fiction:', 630, LEGACY_BARE, id='caption-90-points-above'),
])
def test_letter_holds_with_footer_acceptance_blank(caption, bottom, legacy_outcome, legacy):
    rows = letter()[0] + [text(caption, bottom), line(720, 400, 72), text('Page 1', 767, 280)]
    assert_hold([rows], legacy, legacy_outcome=legacy_outcome)


@pytest.mark.parametrize('signature_y,caption_bottom', [(600, 690), (700, 665)],
                         ids=['review-geometry', 'caption-above-both-blanks'])
def test_certificate_holds_with_footer_acceptance_blank(signature_y, caption_bottom, legacy):
    rows = certificate(y=signature_y)[0] + [
        text('Acknowledged and agreed by Morgan Fiction', caption_bottom),
        line(720, 400, 72), text('Page 1', 767, 280),
    ]
    assert_hold([rows], legacy, legacy_outcome=LEGACY_BARE)


@pytest.mark.parametrize('rules', [(), ('footer',)], ids=['header', 'both'])
def test_harbor_letter_holds_with_header_rule_near_body(rules, legacy):
    rows = harbor_letter(rules) + [line(75, 468, 72)]
    assert_hold([rows], legacy, legacy_outcome=LEGACY_BARE)


def test_harbor_letter_places_with_measured_footer_clearance():
    # One margin row follows the rule, 210 pt below the closest body row.
    signature, = fields([harbor_letter() + [line(735, 468, 72)]], 'simple_closing')
    assert signature['evidence']['line'] == [78, 464, 298]


def test_letter_places_with_noncaption_row_more_than_60_points_from_footer():
    rows = letter()[0] + [text('This concludes the project update.', 659),
                          line(720, 400, 72), text('Page 1', 767, 280)]
    signature, = fields([rows], 'simple_closing')
    assert signature['evidence']['line'] == [72, 492, 292]


@pytest.mark.parametrize('extra', [
    pytest.param([line(75, 400, 72)], id='empty-far-side'),
    pytest.param([text('Page 1', 32, 280), line(75, 400, 72), text('For review:', 120)],
                 id='near-side-caption'),
])
def test_letter_holds_with_unaccounted_header_zone_line(extra, legacy):
    rows = [text('Example project update', 160)] + letter()[0][1:]
    assert_hold([rows + extra], legacy)


@pytest.mark.parametrize('distance', [40, 60, 89])
@pytest.mark.parametrize('caption', [
    'Witness:', 'Witnessed:', 'Witness by', 'Witnessed by:',
    'Attest:', 'Attested:', 'Attest by', 'Attested by', 'ATTESTATION',
    'Notary:', 'Notary Public', 'Countersignature:', 'Approved by:', 'Approved-by:',
    'Signature of Witness',
    'Witnesses:', 'WITNESS(ES):', 'Witness signature', 'In the presence of:', 'Signed in the presence of:',
])
def test_caption_above_lone_line_holds(caption, distance, legacy):
    assert_hold([certificate()[0] + [text(caption, 600 - distance)]], legacy)


def test_witness_phrase_in_prose_allows_lone_line():
    rows = certificate()[0] + [text('The parties sign in witness whereof.', 540)]
    signature, = fields([rows], 'simple_lone_line')
    assert signature['evidence']['line'] == [120, 600, 300]


def test_letter_header_date_holds(legacy):
    rows = [text('Date:', 80, 72), line(80, 120, 110)] + letter()[0][1:]
    assert_hold([rows], legacy)


@pytest.mark.parametrize('y,x', [
    pytest.param(580, 84.1, id='left-edge-offset-over-12'),
    pytest.param(672.1, 72, id='baseline-distance-over-180'),
])
def test_letter_date_outside_group_holds(y, x, legacy):
    assert_hold([letter()[0] + date_blank(y, x)], legacy)


def test_letter_date_at_grouping_limits_places():
    rows = letter()[0] + date_blank(672, 84)
    signature, date = fields([rows], 'simple_closing')
    assert signature['type'] == 'SIGNATURE'
    assert date['type'] == 'DATE'
    assert date['evidence']['line'] == [84, 672, 204]


@pytest.mark.parametrize('office_bottom,date_y', [
    pytest.param(545, 580, id='office-use-in-gap'),
    pytest.param(545, 650, id='office-use-in-gap-outside-identity-band'),
    pytest.param(610, 580, id='office-use-below-in-identity-band'),
])
def test_letter_date_holds_with_office_use_row(office_bottom, date_y, legacy):
    rows = letter()[0] + [text('For office use only', office_bottom)] + date_blank(date_y, 72)
    assert_hold([rows], legacy, legacy_outcome=LEGACY_BARE)


def test_letter_date_with_own_label_below_places():
    rows = letter()[0] + [line(580, 120, 72), text('Date:', 600)]
    signature, date = fields([rows], 'simple_closing')
    assert signature['type'] == 'SIGNATURE'
    assert date['type'] == 'DATE'
    assert date['evidence']['line'] == [72, 580, 192]


@pytest.mark.parametrize('prefix', ['', 'Company: '], ids=['bare', 'labelled'])
def test_letter_signer_block_company_mismatch_holds(prefix, legacy):
    signer = dict(SIGNER, company='Example Lantern LLC')
    assert_hold([harbor_letter(block=[text(prefix + 'ACME HOLDINGS LLC', 495, 78)])], legacy, signer)


@pytest.mark.parametrize('prefix', ['', 'Company: '], ids=['bare', 'labelled'])
def test_letter_signer_block_matching_company_places(prefix):
    signer = dict(SIGNER, company='Example Lantern LLC')
    rows = harbor_letter(block=[text(prefix + signer['company'], 495, 78)])
    signature, = fields([rows], 'simple_closing', signer)
    assert signature['evidence']['line'] == [78, 464, 298]


@pytest.mark.parametrize('kind', ['line', 'sized_underscores'], ids=['drawn', 'underscores'])
@pytest.mark.parametrize('offset', [11.9, 12, 12.1])
def test_closing_in_gap_line_alignment(kind, offset, legacy):
    x, y = 72 + offset, 475
    pages = [letter()[0] + [(kind, x, y, 180)]]
    if offset > 12:
        assert_hold(pages, legacy)
    else:
        signature, = fields(pages, 'simple_closing')
        assert signature['evidence']['line_kind'] == ('drawn' if kind == 'line' else 'underscores')
        assert signature['evidence']['line'] == pytest.approx([x, y, x + 180], abs=1e-7)


def test_letter_holds_with_two_in_gap_lines(legacy):
    assert_hold([letter()[0] + [line(470, 180, 72), ('sized_underscores', 72, 482, 180)]], legacy)


@pytest.mark.parametrize('width', [79.9, 80, 80.1, 299.9, 300, 300.1])
def test_lone_underscore_signature_width(width, legacy):
    pages = [certificate()[0][:-1] + [('sized_underscores', 120, 600, width)]]
    if not 80 <= width <= 300:
        assert_hold(pages, legacy)
    else:
        signature, = fields(pages, 'simple_lone_line')
        assert signature['evidence']['line_kind'] == 'underscores'
        assert signature['evidence']['line'] == pytest.approx([120, 600, 120 + width], abs=1e-7)


@pytest.mark.parametrize('offset', [-12.1, -12, -11.9, 11.9, 12, 12.1])
def test_signature_caption_left_edge_threshold(offset, legacy):
    pages = [certificate()[0] + [text('Signature:', 616, 120 + offset)]]
    if abs(offset) > 12:
        assert_hold(pages, legacy)
    else:
        signature, = fields(pages, 'simple_generic_block')
        assert signature['evidence']['line'] == [120, 600, 300]


@pytest.mark.parametrize('contact', ['left', 'right', 'below'])
@pytest.mark.parametrize('distance', [1.9, 2, 2.1])
def test_table_edge_contact_threshold(contact, distance, legacy):
    x, y = {'left': (120 - distance, 580), 'right': (300 + distance, 580),
            'below': (120, 600 + distance)}[contact]
    pages = [certificate()[0] + [('vertical', x, y, 40)]]
    if distance <= 2:
        assert_hold(pages, legacy)
    else:
        signature, = fields(pages, 'simple_lone_line')
        assert signature['evidence']['line'] == [120, 600, 300]


def test_decorative_rule_blocks_overlapping_field(legacy):
    rows = certificate(y=720)[0] + [line(710, 400, 72), text('Page 1', 767, 280)]
    assert_hold([rows], legacy)


def test_duplicate_margin_rows_on_one_page_are_not_running_text(legacy):
    pages = certificate() + [[text('Project correspondence', 16), text('Project correspondence', 32)]]
    assert_hold(pages, legacy)


def test_margin_row_repeated_across_pages_is_running_text():
    pages = [certificate()[0] + [text('Project correspondence', 32)], [text('Project correspondence', 32)]]
    signature, = fields(pages, 'simple_lone_line')
    assert signature['page'] == 1
