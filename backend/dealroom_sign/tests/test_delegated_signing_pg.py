"""Slice D3, Gate 3 r5 #18 on PostgreSQL: Void and the dispatcher's check-then-dispatch boundary, interleaved in
real transactions on two connections. Skipped on SQLite (FOR UPDATE is a no-op there; the lock-recording test in
`test_delegated_signing_r6.py` covers the same boundary). Run with DATABASE_URL pointing at a throwaway PostgreSQL.

Each scenario parks one side INSIDE its transaction (after its check and write, before commit) by holding the
request-revision bump that both sides perform last, then lets the other side run."""
import sys
import threading
import time

import pytest
from django.db import connection, transaction
from django.utils import timezone

from dealroom_sign import sign_for
from dealroom_sign.models import DelegatedSigning, ObservedSignEvent
from dealroom_sign.tests.test_delegated_signing import DAN, dw, grant_to_becki, sign, world  # noqa: F401

pytestmark = [pytest.mark.django_db(transaction=True),
              pytest.mark.skipif(connection.vendor != 'postgresql', reason='PostgreSQL interleavings (DATABASE_URL=postgres://...)')]


class Park:
    def __init__(self):
        self.reached, self.go = threading.Event(), threading.Event()


def park_bump(monkeypatch, thread_name, where):
    """Hold the thread `thread_name` inside its open transaction at the first `bump` whose caller matches `where`."""
    park, real = Park(), sign_for.bump

    def bump(pk):
        caller = sys._getframe(1)
        if threading.current_thread().name == thread_name and not park.reached.is_set() and where(caller):
            park.reached.set()
            assert park.go.wait(20)
        return real(pk)
    monkeypatch.setattr(sign_for, 'bump', bump)
    return park


def field_dispatch(frame):
    """The journal write of a principal-field (or mark-text) dispatch, in the old `_set` or the new `_authorize`."""
    changes = frame.f_locals.get('journal') or frame.f_locals.get('changes') or {}
    step = str(changes.get('step', ''))
    return step.startswith('field:') and step.endswith(':dispatched')


def in_thread(name, results, fn):
    def body():
        try:
            results[name] = fn()
        except BaseException as exc:                   # surfaced by the assertions below
            results[name] = exc
        finally:
            connection.close()
    thread = threading.Thread(target=body, name=name, daemon=True)
    thread.start()
    return thread




def test_a_void_mid_commit_stops_the_boundary_before_any_write(dw, monkeypatch):
    """Void first: it holds the Workflow row lock with `voided_at` written, not yet committed. The dispatcher's
    boundary must not send (it cannot see the uncommitted Void, so it must not proceed without the lock)."""
    grant_to_becki(dw)
    sign(dw)
    op, work, results = DelegatedSigning.objects.get(), dw.slots[DAN].workflow, {}
    park = park_bump(monkeypatch, 'void', lambda frame: frame.f_code.co_name == 'void_workflow')
    voider = in_thread('void', results, lambda: sign_for.void_workflow(work))
    assert park.reached.wait(20), results
    dispatcher = in_thread('dispatcher', results, lambda: sign_for.advance(op, dw.fake))
    dispatcher.join(10)
    blocked = dispatcher.is_alive()
    writes_while_void_open = list(dw.fake.writes)
    park.go.set()
    voider.join(30)
    dispatcher.join(30)
    assert not isinstance(results.get('dispatcher'), BaseException), results
    assert writes_while_void_open == [], writes_while_void_open
    assert not blocked                                  # it yields the cycle instead of waiting on the lock
    assert results['void'] == (True, '')
    for _ in range(3):
        sign_for.advance(DelegatedSigning.objects.get(), dw.fake)
    assert dw.fake.writes == []                         # and the committed Void stops every later cycle


def test_a_decision_on_another_slot_and_the_dispatch_boundary_do_not_deadlock(dw):
    """r6 #27: a decision's last steps bump the request revision, then insert rows referencing the Workflow (their
    deferred foreign-key check takes FOR KEY SHARE on it at commit). The boundary holds the Workflow row and waits
    on that revision row. With FOR UPDATE that is a deadlock; FOR NO KEY UPDATE does not conflict with KEY SHARE."""
    grant_to_becki(dw)
    sign(dw)
    DelegatedSigning.objects.update(state='staging', step='fields', dispatched_at=timezone.now())
    row, work, results, park = dw.req, dw.slots[DAN].workflow, {}, Park()

    def decision_tail():
        with transaction.atomic():
            sign_for.bump(row.pk)
            sign_for.record_private_fact(work, 'signer.delegate_signed_for', 'decided:another-slot', {})
            park.reached.set()
            assert park.go.wait(20)
    decider = in_thread('decide', results, decision_tail)
    assert park.reached.wait(20), results
    op = DelegatedSigning.objects.select_related('access__workflow').get()
    dispatcher = in_thread('dispatcher', results, lambda: sign_for._authorize(op, step='field:f-title:dispatched'))
    dispatcher.join(1.0)                                # it holds the Workflow row and waits for the revision row
    park.go.set()
    decider.join(30)
    dispatcher.join(30)
    assert not decider.is_alive() and not dispatcher.is_alive()
    assert not any(isinstance(v, BaseException) for v in results.values()), results
    assert DelegatedSigning.objects.get().step == 'field:f-title:dispatched'


def test_void_waits_while_a_completion_is_being_recorded(dw, monkeypatch):
    """r7 #31: the completion outcome (state, fact, notice) and Void serialise on the Workflow row: Void cannot
    commit between `_signed`'s Void check and its write."""
    grant_to_becki(dw)
    sign(dw)
    DelegatedSigning.objects.update(state='completing', step='complete:dispatched', dispatched_at=timezone.now())
    op_id, work, results = DelegatedSigning.objects.get().pk, dw.slots[DAN].workflow, {}
    park = park_bump(monkeypatch, 'dispatcher', lambda frame: (frame.f_locals.get('changes') or {}).get('state') == 'signed')
    load = lambda: DelegatedSigning.objects.select_related('access__workflow', 'grant', 'delegate__send_user').get(pk=op_id)
    dispatcher = in_thread('dispatcher', results, lambda: sign_for._signed(load(), 'audit-1'))
    assert park.reached.wait(20), results
    voider = in_thread('void', results, lambda: sign_for.void_workflow(work))
    voider.join(1.5)
    void_waited = voider.is_alive()
    park.go.set()
    dispatcher.join(30)
    voider.join(30)
    assert not any(isinstance(v, BaseException) for v in results.values()), results
    assert void_waited, 'Void committed inside the completion record'
    assert DelegatedSigning.objects.get().state == 'signed' and results['void'] == (True, '')


def test_a_busy_workflow_row_persists_the_evidence_and_a_later_pass_applies_it(dw):
    """r8 #42, restated by the evidence record: while another connection holds the Workflow row, recording a completion
    (a bound row in hand) takes no wait: the evidence is persisted, the dispatch marker stays and no outcome, fact or
    notice is written; once the row is free the next dispatcher pass applies it, once."""
    from dealroom_sign.models import DelegationEffect, DelegationEvidence
    from dealroom_sign import models
    grant_to_becki(dw)
    sign(dw)
    DelegatedSigning.objects.update(state='completing', step='complete:dispatched', dispatched_at=timezone.now())
    op_id, work, results, park = DelegatedSigning.objects.get().pk, dw.slots[DAN].workflow, {}, Park()

    def hold_row():
        with transaction.atomic():
            models.Workflow.objects.select_for_update().get(pk=work.pk)
            park.reached.set()
            assert park.go.wait(20)
    holder = in_thread('holder', results, hold_row)
    assert park.reached.wait(20), results
    load = lambda: DelegatedSigning.objects.select_related('access__workflow', 'grant', 'delegate__send_user').get(pk=op_id)
    started = time.monotonic()
    sign_for._signed(load(), 'audit-1')
    assert time.monotonic() - started < 2.5            # no wait for the lock
    stored = DelegatedSigning.objects.get()
    assert stored.state == 'completing' and stored.step == 'complete:dispatched' and not stored.completion_audit_id
    assert not ObservedSignEvent.objects.filter(kind='signer.delegated_completed').exists()
    assert not DelegationEffect.objects.filter(kind='delegated_signed').exists()
    assert DelegationEvidence.objects.filter(op_id=op_id, audit_id='audit-1', applied_at__isnull=True).count() == 1
    park.go.set()
    holder.join(30)
    sign_for.settle_evidence()
    assert DelegatedSigning.objects.get().state == 'signed'
    sign_for.settle_evidence()
    sign_for._signed(load(), 'audit-1')
    assert ObservedSignEvent.objects.filter(kind='signer.delegated_completed').count() == 1
    assert DelegationEvidence.objects.count() == 1
