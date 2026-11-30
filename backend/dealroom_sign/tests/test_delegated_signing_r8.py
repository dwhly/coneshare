"""Slice D3, Gate 3 r7 findings 29-36. Fictional data only."""
import time
from datetime import timedelta

import pytest
from django.utils import timezone

from dealroom_sign import models, sign_for
from dealroom_sign.client import SignError
from dealroom_sign.models import DelegatedSigning, DelegationEffect, ObservedSignEvent
from dealroom_sign.tests.test_delegated_signing import (BECKI, DAN, PREFIX, dw, get, give, grant_to_becki, post, run, sign, signed_op, world)
from dealroom_sign.tests.test_delegated_signing_r6 import private, timed  # noqa: F401

pytestmark = pytest.mark.django_db
VOID = f'{PREFIX}/requests/{{}}/delegation/void'


# ================================================================ #29: one cutoff, derived from the journal, enforced at the write

def test_advance_hands_the_gateway_the_journals_own_deadline(dw):
    """r7 #29: the cutoff is the persisted dispatch time + 35 s, converted with a fresh clock pair inside the
    gateway, never a remainder computed from a clock sampled earlier in `advance`."""
    grant_to_becki(dw)
    sign(dw)
    dispatched = timezone.now() - timedelta(seconds=30)
    DelegatedSigning.objects.update(state='staging', step='fields', dispatched_at=dispatched)
    seen = []
    dw.fake.set_deadline = seen.append
    real_expired = sign_for._expired
    sign_for._expired = lambda op: (time.sleep(0.3), real_expired(op))[1]  # a stall inside `advance` before the hand-over
    try:
        sign_for.advance(DelegatedSigning.objects.get(), dw.fake)
    finally:
        sign_for._expired = real_expired
    assert seen and seen[0] == dispatched + timedelta(seconds=sign_for.DEADLINE_SECONDS), seen


def test_set_deadline_converts_wall_time_with_a_fresh_clock_pair(dw):
    gateway = sign_for.NativeGateway(dw.slots[DAN])
    wall = timezone.now() + timedelta(seconds=5)
    time.sleep(0.2)
    gateway.set_deadline(wall)
    expected = time.monotonic() + (wall - timezone.now()).total_seconds()
    assert abs(gateway.deadline - expected) < 0.05


def test_the_cutoff_is_enforced_at_the_write_itself(dw, private, monkeypatch):
    """A stall after the last check and after the connection is up, right before the request bytes are written:
    nothing is written."""
    import httpcore
    server = private(first=0, drip=0)
    real_connect = httpcore.AnyIOBackend.connect_tcp

    async def connect_then_stall(self, *a, **k):
        stream = await real_connect(self, *a, **k)
        time.sleep(0.4)                                  # blocks the loop: no timer can fire before the write
        return stream
    monkeypatch.setattr(httpcore.AnyIOBackend, 'connect_tcp', connect_then_stall)
    gateway = sign_for.NativeGateway(dw.slots[DAN])
    gateway.set_budget(0.3)
    elapsed, error = timed(lambda: gateway.complete(7))
    time.sleep(0.3)
    assert error is not None and error.code == 'deadline_exceeded' and error.uncertain, error
    assert server.requests == 0 and server.received == [], server.received


# ================================================================ #30: a forward write's expiry is journaled first

def test_a_deadline_on_finish_is_journaled_before_any_read_back(dw):
    grant_to_becki(dw)
    sign(dw)
    real = dw.fake.complete

    def landed_but_late(document_id):
        real(document_id)
        raise SignError('deadline_exceeded', uncertain=True)
    dw.fake.complete = landed_but_late
    op = sign_for.advance(DelegatedSigning.objects.get(), dw.fake)
    assert op.state == 'fenced' and op.error == 'outcome_unknown' and op.step == 'complete:dispatched', (op.state, op.error)
    assert ObservedSignEvent.objects.filter(kind='signer.delegation_fenced', payload__data__reason='outcome_unknown').exists()
    assert sign_for.advance(DelegatedSigning.objects.get(), dw.fake).state == 'signed'   # positive evidence resolves it


def test_a_deadline_on_the_opening_read_is_journaled(dw):
    grant_to_becki(dw)
    sign(dw)
    DelegatedSigning.objects.update(state='completing', step='complete:dispatched', dispatched_at=timezone.now() - timedelta(seconds=20))

    def late():
        raise SignError('deadline_exceeded', uncertain=True)
    dw.fake.read = late
    op = sign_for.advance(DelegatedSigning.objects.get(), dw.fake)
    assert op.state == 'fenced' and op.error == 'outcome_unknown', (op.state, op.error)


# ================================================================ #31: outcomes commit under the same lock as Void

def test_a_cancelled_envelope_seen_after_a_concurrent_void_is_recorded_as_voided(dw):
    grant_to_becki(dw)
    sign(dw)
    DelegatedSigning.objects.update(state='fenced', step='fields', error='deadline_exceeded', fenced_at=timezone.now(),
                                    dispatched_at=timezone.now())
    real = dw.fake.read

    def void_during_read():
        sign_for.void_workflow(dw.slots[DAN].workflow)    # Void commits after the op (and its Workflow) were loaded
        dw.fake.status = 'CANCELLED'
        return real()
    dw.fake.read = void_during_read
    op = sign_for.advance(DelegatedSigning.objects.get(), dw.fake)
    assert op.state == 'terminal' and op.error == 'voided', op.error


def test_signed_takes_the_workflow_lock_around_its_void_check(dw, monkeypatch):
    """Lock-recording (SQLite): the completion outcome is decided and written inside one transaction holding the
    Workflow row lock that Void takes (PostgreSQL interleaving in test_delegated_signing_pg.py)."""
    from django.db import transaction
    depth = lambda: len(transaction.get_connection().savepoint_ids)   # nesting inside the test's own transaction
    events, base = [], depth()
    real_sfu = models.Workflow.objects.select_for_update
    monkeypatch.setattr(models.Workflow.objects, 'select_for_update', lambda *a, **k: (events.append(('lock', depth())), real_sfu(*a, **k))[1])
    real_voided = sign_for._voided_now
    monkeypatch.setattr(sign_for, '_voided_now', lambda op: (events.append(('check', depth())), real_voided(op))[1])
    op = signed_op(dw)
    assert op.state == 'signed'
    last = max(i for i, e in enumerate(events) if e[0] == 'check')   # the check `_signed` made
    assert events[last][1] > base and events[last - 1] == ('lock', events[last][1]), events


# ================================================================ #32: a late Finish is still read back after the cancel

def test_a_finish_that_lands_after_void_is_read_back_even_after_the_cancel(dw):
    grant_to_becki(dw)
    sign(dw)
    dw.fake.fail['complete'] = 'lose'
    assert run(dw).state == 'fenced'
    assert len(post(VOID.format(dw.req.pk), {}, login=DAN).data['review']) == 1
    dw.fake._finish()                                       # the lost Finish lands natively, after the Void
    dw.fake.status = 'CANCELLED'
    sign_for.cancel_voided(lambda work: None)               # the next cycle cancels first
    assert DelegatedSigning.objects.get().state == 'needs_review'
    DelegatedSigning.objects.update(last_attempt_at=None)                  # due for its read
    for _ in range(3):
        sign_for.run_once(lambda op: dw.fake)
    stored = DelegatedSigning.objects.get()
    assert stored.completion_audit_id, 'the native completion was never read back'
    assert ObservedSignEvent.objects.filter(kind='signer.delegation_completed_after_void').count() == 1
    assert stored.state == 'terminal' and stored.error == 'completed_after_void'
    assert not DelegationEffect.objects.filter(kind='delegated_signed').exists()
    reads = dw.fake.reads
    sign_for.run_once(lambda op: dw.fake)
    assert dw.fake.reads == reads                           # settled by evidence: no longer scheduled




















# ================================================================ #35/#36: who sees the pending Void, and a repeated Void

def test_the_request_page_shows_the_pending_void_the_caller_may_see(dw):
    grant_to_becki(dw)
    sign(dw)
    dw.fake.fail['complete'] = 'lose'
    older = run(dw)
    assert give(delegate=BECKI, login='mgr@example.test').status_code == 201
    mgr_grant = models.SigningGrant.objects.filter(principal=dw.b['mgr']).get()
    outside = dw.slots['outside@example.test']
    newer = DelegatedSigning.objects.create(access=outside, grant=mgr_grant, delegate=dw.b['becki'], access_generation=outside.generation,
                                            state='fenced', step='complete:dispatched', plan={'principal': 'Mgr', 'delegate': 'Becki'},
                                            idempotency_key='other', fenced_at=timezone.now(), dispatched_at=timezone.now())
    assert len(post(VOID.format(dw.req.pk), {}, login=DAN).data['review']) == 2
    sign_for.cancel_voided(lambda work: None)
    assert newer.created_at > older.created_at
    note = get(f'{PREFIX}/requests/{dw.req.pk}', login=DAN).data['delegation']      # Dan is the OLDER op's principal
    assert {i['op_id'] for i in note['review']} == {str(older.pk), str(newer.pk)}, note   # and still sees both items


def test_a_repeated_void_still_reports_the_pending_write(dw):
    grant_to_becki(dw)
    sign(dw)
    dw.fake.fail['complete'] = 'lose'
    run(dw)
    first = post(VOID.format(dw.req.pk), {}, login=DAN).data
    DelegatedSigning.objects.update(step='fields', error='deadline_exceeded')    # the journal marker cleared meanwhile
    assert post(VOID.format(dw.req.pk), {}, login=DAN).data == first            # membership is fixed by the Void: same body


