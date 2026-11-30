"""Slice D3, Gate 3 r9 findings 43-48. Fictional data only. Timing values are owned by these tests."""

import pytest
from django.utils import timezone

from dealroom_sign import models, sign_for
from dealroom_sign.client import SignError
from dealroom_sign.models import DelegatedSigning
from dealroom_sign.tests.test_delegated_signing import BECKI, DAN, IVY, PREFIX, dw, give, grant_to_becki, post, run, sign, world

pytestmark = pytest.mark.django_db
VOID = f'{PREFIX}/requests/{{}}/delegation/void'


def lost_finish_voided_and_cancelled(dw):
    grant_to_becki(dw)
    sign(dw)
    dw.fake.fail['complete'] = 'lose'
    assert run(dw).state == 'fenced'
    assert len(post(VOID.format(dw.req.pk), {}, login=DAN).data['review']) == 1
    dw.fake.status = 'CANCELLED'
    sign_for.cancel_voided(lambda work: None)
    assert DelegatedSigning.objects.get().state == 'needs_review'


# ================================================================ #43: a display name equal to the attribution





# ================================================================ #44: a read spanning the end of the window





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
    assert DelegatedSigning.objects.get().state == 'needs_review'
    dw.fake._finish()
    monkeypatch.setattr(dw.fake, 'read', real)
    DelegatedSigning.objects.update(last_attempt_at=None)
    sign_for.run_once(lambda op: dw.fake)
    stored = DelegatedSigning.objects.get()
    assert stored.completion_audit_id and stored.state == 'terminal' and stored.error == 'completed_after_void'


# ================================================================ #47: unresolved after the window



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




# ================================================================ #48: the substring mutant (T4a) is distinguishable

