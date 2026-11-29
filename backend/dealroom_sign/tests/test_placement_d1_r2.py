"""D1 letter regressions using fictional content and independently specified geometry."""

import time
from unittest.mock import Mock, patch

import pytest

from dealroom_sign import placement, simple_placement
from dealroom_sign.tests.placement_d1_cases import SECOND, SIGNER, line, pdf, text
from dealroom_sign.tests.test_placement import no_network  # noqa: F401
from dealroom_sign.tests.test_placement_d1 import canonical, legacy, simple_enabled  # noqa: F401
from dealroom_sign.tests.test_placement_r14 import in_process

RULES = {'header': line(75, 468, 72), 'footer': line(747, 468, 72)}
LETTER_VARIANTS = [(), ('footer',), ('header',), ('header', 'footer')]
LETTER_IDS = ['plain', 'footer', 'header', 'both']


def harbor_letter(rules=(), *, block=None):
    body = (
        'We are sending an update on the sample review.',
        'The first round of work finished on Monday.',
        'In that round we checked the inventory.',
        'We also reproduced the weekly figures.',
        'The results appear in the accompanying summary.',
        'Each section explains how to read the figures.',
        'Please review the notes on the final section.',
        'We welcome questions about the examples.',
        'Our team will collect feedback this week.',
        'The next review will take place on Friday.',
        'We will circulate another update afterwards.',
        'You can reply to this letter with comments.',
        'Thank you for taking the time to review it.',
    )
    if block is None:
        block = [text('Managing Director', 495, 78), text('research team', 510, 78),
                 text('Harbor Light Analytics LLC', 525, 78)]
    return [text('Project correspondence', 32, 245),
            *(text(value, 125 + 19 * i, 78) for i, value in enumerate(body)),
            text('Sincerely,', 430, 78), text(SIGNER['name'], 480, 78), *block,
            text('Correspondence reference 27', 767, 245), *(RULES[rule] for rule in rules)]


def place_letter(source, signers):
    model = Mock(side_effect=AssertionError('D1 must not call a provider'))
    actual = placement.place(source, signers, model_client=model)
    model.assert_not_called()
    return actual


@pytest.mark.parametrize('rules', LETTER_VARIANTS, ids=LETTER_IDS)
def test_letter_places_one_signature_in_measured_gap(rules, legacy):
    source = pdf([harbor_letter(rules)])
    baseline = in_process(legacy, source, [SIGNER], Mock())
    assert (baseline['status'], baseline['reason_code']) == ('bare', 'no_identity')
    actual = place_letter(source, [SIGNER])
    assert actual['status'] == 'placed', actual
    assert actual['reason_code'] == 'simple_closing'
    assert simple_placement.validate_result(actual, [SIGNER])
    field, = simple_placement.to_native_fields(actual, SIGNER['email'])
    assert (field['type'], field['page']) == ('SIGNATURE', 1)
    # The name tops at 470 pt. The box ends at 464 and starts at 446.
    assert [field[key] for key in ('positionX', 'positionY', 'width', 'height')] == [
        round(100 * 78 / 612, 6), round(100 * 446 / 792, 6),
        round(100 * 220 / 612, 6), round(100 * 18 / 792, 6),
    ]


@pytest.mark.parametrize('rules', LETTER_VARIANTS, ids=LETTER_IDS)
def test_letter_with_second_signer_preserves_legacy(rules, legacy):
    source = pdf([harbor_letter(rules)])
    people = [SIGNER, SECOND]
    with patch.object(simple_placement, 'fallback', side_effect=AssertionError('Multi-signer parser invoked')):
        actual = place_letter(source, people)
    assert canonical(actual) == canonical(in_process(legacy, source, people, Mock()))


@pytest.mark.parametrize('extra', [
    pytest.param([line(396, 468, 72)], id='rule-above-closing'),
    pytest.param([line(710, 468, 72), text('The review resumes here.', 735, 180)],
                 id='body-below-footer-rule'),
    pytest.param([line(747, 468, 72), text('Reference:', 762, 72)], id='associated-footer-rule'),
    pytest.param([line(760, 468, 72), text('Page 1', 775, 72)], id='associated-outer-margin-rule'),
    pytest.param([line(696.9, 468, 72)], id='footer-row-more-than-60-points-away'),
    pytest.param([line(747, 367.1, 72)], id='rule-narrower-than-60-percent'),
    pytest.param([text('Riverstone Printing LLC', 405, 430)], id='company-above-closing'),
])
def test_letter_holds_with_competing_rule_or_identity_above(extra, legacy):
    source = pdf([harbor_letter() + extra])
    actual = place_letter(source, [SIGNER])
    assert actual['fields'] == []
    assert canonical(actual) == canonical(in_process(legacy, source, [SIGNER], Mock()))
    assert simple_placement.parse(source, SIGNER, time.monotonic() + 10) is None


@pytest.mark.parametrize('block', [
    pytest.param([text('Prepared by Jordan Example', 495, 78)], id='prepared-by-other-person'),
    pytest.param([text('Managing Director', 495, 78), text('research team', 510, 78),
                  text('Jordan Example', 525, 78)], id='other-person-third-row'),
    pytest.param([text('Managing Director', 495, 78), text('research team', 510, 78),
                  text('RECIPIENT:', 525, 78)], id='party-role-third-row'),
    pytest.param([text('Harbor Light Analytics LLC', 500.1, 78)], id='row-spacing-over-20'),
    pytest.param([text('Harbor Light Analytics LLC', 500, 90.1)], id='row-indent-over-12'),
])
def test_letter_block_does_not_hide_conflicts(block, legacy):
    source = pdf([harbor_letter(block=block)])
    actual = place_letter(source, [SIGNER])
    assert actual['fields'] == []
    assert canonical(actual) == canonical(in_process(legacy, source, [SIGNER], Mock()))
    assert simple_placement.parse(source, SIGNER, time.monotonic() + 10) is None


def test_letter_block_includes_rows_at_spacing_and_alignment_limits():
    source = pdf([harbor_letter(block=[text('Harbor Light Analytics LLC', 500, 90)])])
    assert place_letter(source, [SIGNER])['reason_code'] == 'simple_closing'


@pytest.mark.parametrize('rule', [line(697, 468, 72), line(747, 367.2, 72)], ids=['distance-60', 'width-60-percent'])
def test_decorative_rule_at_threshold(rule):
    source = pdf([harbor_letter() + [rule]])
    assert place_letter(source, [SIGNER])['reason_code'] == 'simple_closing'
