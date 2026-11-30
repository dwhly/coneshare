"""Slice D3, Gate 3 r9 findings 43-48. Fictional data only. Timing values are owned by these tests."""
import time
from datetime import timedelta

import pytest
from django.utils import timezone

from dealroom_sign import models, sign_for
from dealroom_sign.client import SignError
from dealroom_sign.models import DelegatedSigning, ObservedSignEvent
from dealroom_sign.tests.test_delegated_signing import (BECKI, DAN, IVY, PREFIX, dw, give, grant_to_becki, pdf_pages,  # noqa: F401
                                                        post, run, sign, signed_op, world)
from dealroom_sign.tests.test_delegated_signing_r8 import certificate, listed

pytestmark = pytest.mark.django_db
VOID = f'{PREFIX}/requests/{{}}/delegation/void'


def lost_finish_voided_and_cancelled(dw):
    grant_to_becki(dw)
    sign(dw)
    dw.fake.fail['complete'] = 'lose'
    assert run(dw).state == 'fenced'
    assert post(VOID.format(dw.req.pk), {}, login=DAN).data == {'voided': True, 'reconciliation': 'pending'}
    dw.fake.status = 'CANCELLED'
    sign_for.cancel_voided(lambda work: None)
    stored = DelegatedSigning.objects.get()
    assert stored.state == 'terminal' and stored.step == 'reconcile'


# ================================================================ #43: a display name equal to the attribution

def test_a_display_name_equal_to_the_attribution_is_not_the_attribution(dw):
    """Eve's medium-weight display name IS Dan's exact line; Dan's own row has none. Both certificate paths."""
    op = signed_op(dw)
    work = listed(dw, 'eve@example.test')
    line = sign_for.certificate_line(op)
    bad = certificate(dw, op, [('Dan', DAN, None), (line, 'eve@example.test', None)], line_after=None)
    with pytest.raises(SignError):
        sign_for.check_certificate(work, bad)
    from io import BytesIO
    from pypdf import PdfReader
    pages = list(PdfReader(BytesIO(bad)).pages)
    assert not sign_for._certificate_pages_ok(pages, [op], work.source_sha256)       # the embedded-page check too
    good = certificate(dw, op, [('Dan', DAN, None), ('Eve', 'eve@example.test', None)], line_after=0)
    sign_for.check_certificate(work, good)                                          # control: the real row passes


def test_the_line_in_the_name_style_inside_the_principals_row_is_not_the_attribution(dw):
    """The renderer draws the attribution in the email's regular face at the small size, never as a name."""
    op = signed_op(dw)
    work = dw.slots[DAN].workflow
    line = sign_for.certificate_line(op)
    base = [(40.0, 390, 'Certificate of Completion', 'Helvetica-Bold', 10), (40.0, 370, 'Dan', 'Helvetica-Bold', 10),
            (40.0, 358, DAN, 'Helvetica', 10), (40.0, 40, sign_for.hash_line(work.source_sha256), 'Helvetica', 8)]
    with pytest.raises(SignError):
        sign_for.check_certificate(work, pdf_pages([((612.0, 400), [*base, (40.0, 336, line, 'Helvetica-Bold', 8)])]))
    sign_for.check_certificate(work, pdf_pages([((612.0, 400), [*base, (40.0, 336, line, 'Helvetica', 8)])]))


# ================================================================ #44: a read spanning the end of the window

def test_a_read_that_started_inside_the_window_never_settles(dw, monkeypatch):
    """The read snapshots CANCELLED/unsigned inside the window, Finish commits meanwhile, the read returns after
    the window: that snapshot proves nothing about the commit, so the op stays unresolved and finds it next time."""
    monkeypatch.setattr(sign_for, 'RECONCILE_WINDOW', timedelta(seconds=1))
    lost_finish_voided_and_cancelled(dw)
    DelegatedSigning.objects.update(completed_at=timezone.now() - timedelta(seconds=0.6), last_attempt_at=None)
    real = dw.fake.read

    def slow_read():
        snapshot = real()
        dw.fake._finish()                                     # the in-flight Finish commits inside the window
        time.sleep(0.8)                                       # ... and the read returns after it
        return snapshot
    monkeypatch.setattr(dw.fake, 'read', slow_read)
    sign_for.run_once(lambda op: dw.fake)
    assert DelegatedSigning.objects.get().step == 'reconcile'
    monkeypatch.setattr(dw.fake, 'read', real)
    DelegatedSigning.objects.update(last_attempt_at=None)
    sign_for.run_once(lambda op: dw.fake)
    stored = DelegatedSigning.objects.get()
    assert stored.completion_audit_id and stored.step == 'reconciled'


def test_a_read_started_after_the_window_settles(dw, monkeypatch):
    monkeypatch.setattr(sign_for, 'RECONCILE_WINDOW', timedelta(seconds=1))
    lost_finish_voided_and_cancelled(dw)
    DelegatedSigning.objects.update(completed_at=timezone.now() - timedelta(seconds=5), last_attempt_at=None)
    sign_for.run_once(lambda op: dw.fake)
    stored = DelegatedSigning.objects.get()
    assert stored.step == 'reconciled' and not stored.completion_audit_id


# ================================================================ #45: a 404 is not proof of deletion

def test_a_not_found_read_back_stays_unresolved(dw, monkeypatch):
    """The owner switched credentials after the cancel: the read now returns 404 although the envelope exists and
    the Finish committed on it. Nothing is settled; the next read with access records the completion."""
    lost_finish_voided_and_cancelled(dw)
    DelegatedSigning.objects.update(last_attempt_at=None)
    real = dw.fake.read

    def not_found():
        raise SignError('sign_http_404')
    monkeypatch.setattr(dw.fake, 'read', not_found)
    sign_for.run_once(lambda op: dw.fake)
    assert DelegatedSigning.objects.get().step == 'reconcile'
    dw.fake._finish()
    monkeypatch.setattr(dw.fake, 'read', real)
    DelegatedSigning.objects.update(last_attempt_at=None)
    sign_for.run_once(lambda op: dw.fake)
    stored = DelegatedSigning.objects.get()
    assert stored.completion_audit_id and stored.step == 'reconciled'


# ================================================================ #47: unresolved after the window

def test_after_the_window_an_unresolved_read_back_slows_down_and_is_surfaced(dw, monkeypatch):
    lost_finish_voided_and_cancelled(dw)
    op = DelegatedSigning.objects.get()

    def failing():
        raise SignError('sign_http_503')
    monkeypatch.setattr(dw.fake, 'read', failing)
    late = timezone.now() - timedelta(minutes=20)
    DelegatedSigning.objects.update(completed_at=late, last_attempt_at=timezone.now() - timedelta(minutes=2))
    assert sign_for.next_op() is None                         # past the window: not every minute any more
    DelegatedSigning.objects.update(completed_at=timezone.now(), last_attempt_at=timezone.now() - timedelta(minutes=2))
    assert sign_for.next_op() == op                           # inside the window: once a minute
    DelegatedSigning.objects.update(completed_at=late, last_attempt_at=timezone.now() - timedelta(minutes=16))
    assert sign_for.next_op() == op                           # still read back, at the slow rate
    sign_for.run_once(lambda op: dw.fake)
    stored = DelegatedSigning.objects.get()
    assert stored.step == 'reconcile'                         # an error proves nothing: never settled
    facts = ObservedSignEvent.objects.filter(kind='signer.delegation_reconcile_unresolved', source_id=f'reconcile_unresolved:{op.pk}')
    assert facts.count() == 1                                  # surfaced once for attention
    DelegatedSigning.objects.update(last_attempt_at=timezone.now() - timedelta(minutes=16))
    sign_for.run_once(lambda op: dw.fake)
    assert facts.count() == 1


# ================================================================ #46: who may retry a Void after the cancel

def two_slot_void(dw):
    """Dan's slot: a clean fence (deadline, nothing dispatched). The outside slot: Ivy's op with Finish on the wire."""
    grant_to_becki(dw)
    sign(dw)
    dan_op = DelegatedSigning.objects.get()
    DelegatedSigning.objects.update(state='fenced', step='fields', error='deadline_exceeded', fenced_at=timezone.now())
    dw.b['ivy'].role = 'writer'
    dw.b['ivy'].save()
    assert give(delegate=BECKI, login=IVY).status_code == 201
    ivy_grant = models.SigningGrant.objects.filter(principal=dw.b['ivy']).get()
    outside = dw.slots['outside@example.test']
    ivy_op = DelegatedSigning.objects.create(access=outside, grant=ivy_grant, delegate=dw.b['becki'], access_generation=outside.generation,
                                             state='completing', step='complete:dispatched', plan={'principal': 'Ivy', 'delegate': 'Becki'},
                                             idempotency_key='ivy-op', dispatched_at=timezone.now())
    assert post(VOID.format(dw.req.pk), {}, login=IVY).status_code == 403     # Ivy's op gave her no Void to start
    assert post(VOID.format(dw.req.pk), {}, login=DAN).data == {'voided': True, 'reconciliation': 'pending'}
    sign_for.cancel_voided(lambda work: None)
    return dan_op, ivy_op


def test_a_void_retry_is_authorised_by_the_operations_that_allowed_the_void(dw):
    two_slot_void(dw)
    r = post(VOID.format(dw.req.pk), {}, login=DAN)                           # his response was lost: the same result
    assert r.status_code == 200 and r.data == {'voided': True, 'reconciliation': 'pending'}, (r.status_code, r.data)
    r = post(VOID.format(dw.req.pk), {}, login='mgr@example.test')
    assert r.status_code == 200 and r.data == {'voided': True, 'reconciliation': 'pending'}, (r.status_code, r.data)
    assert post(VOID.format(dw.req.pk), {}, login=IVY).status_code == 403     # still no authority after the cancel


# ================================================================ #48: the substring mutant (T4a) is distinguishable

def test_a_prefixed_line_with_an_extraction_space_before_the_at_is_not_the_attribution(dw):
    """A run `Authentication Level: <line>` whose delegate address was extracted with a space before `@` holds no
    address token, so only the exact-run rule keeps it from counting as the line."""
    op = signed_op(dw)
    work = dw.slots[DAN].workflow
    line = sign_for.certificate_line(op)
    assert BECKI in line
    spaced = line.replace(BECKI, BECKI.replace('@', ' @'))
    items = [(40.0, 390, 'Certificate of Completion', 'Helvetica-Bold', 10), (40.0, 370, 'Dan', 'Helvetica-Bold', 10),
             (40.0, 358, DAN, 'Helvetica', 10), (40.0, 336, f'Authentication Level: {spaced}', 'Helvetica', 8),
             (40.0, 40, sign_for.hash_line(work.source_sha256), 'Helvetica', 8)]
    with pytest.raises(SignError):
        sign_for.check_certificate(work, pdf_pages([((612.0, 400), items)]))
