"""Slice D3, Gate 3 r8 findings 37-42 (folded after the final review round). Fictional data only."""
import time
from datetime import timedelta

import httpx
import pytest
from django.utils import timezone

from dealroom_sign import models, sign_for
from dealroom_sign.client import SignError
from dealroom_sign.models import DelegatedSigning, ObservedSignEvent
from dealroom_sign.tests.test_delegated_signing import DAN, PREFIX, dw, grant_to_becki, post, run, sign, signed_op, world  # noqa: F401
from dealroom_sign.tests.test_delegated_signing_r8 import certificate, listed

pytestmark = pytest.mark.django_db
VOID = f'{PREFIX}/requests/{{}}/delegation/void'


def test_the_first_dispatch_never_hands_the_gateway_a_later_cutoff_than_it_journals(dw, monkeypatch):
    """r8 #37: a fresh operation; `advance` stalls between its first clock read and the hand-over."""
    grant_to_becki(dw)
    sign(dw)
    seen = []
    dw.fake.set_deadline = seen.append
    real_expired = sign_for._expired
    monkeypatch.setattr(sign_for, '_expired', lambda op: (time.sleep(0.3), real_expired(op))[1])
    sign_for.advance(DelegatedSigning.objects.get(), dw.fake)
    stored = DelegatedSigning.objects.get()
    journal = stored.dispatched_at + timedelta(seconds=sign_for.DEADLINE_SECONDS)
    assert seen and max(seen) <= journal and seen[-1] == journal, (seen, journal)


def lost_finish_voided_and_cancelled(dw):
    grant_to_becki(dw)
    sign(dw)
    dw.fake.fail['complete'] = 'lose'
    assert run(dw).state == 'fenced'
    assert post(VOID.format(dw.req.pk), {}, login=DAN).data == {'voided': True, 'reconciliation': 'pending'}
    dw.fake.status = 'CANCELLED'
    sign_for.cancel_voided(lambda work: None)


def test_a_cancelled_read_with_an_unsigned_recipient_keeps_reading_back(dw):
    """r8 #38: Sign checks PENDING before its completion transaction, which may still commit after the cancel.
    Seeing CANCELLED with the recipient unsigned proves nothing yet."""
    lost_finish_voided_and_cancelled(dw)
    sign_for.run_once(lambda op: dw.fake)
    assert DelegatedSigning.objects.get().step == 'reconcile'               # still unresolved
    dw.fake._finish()                                                       # the in-flight Finish commits now
    DelegatedSigning.objects.update(last_attempt_at=timezone.now() - sign_for.RECONCILE_BACKOFF * 2)
    sign_for.run_once(lambda op: dw.fake)
    stored = DelegatedSigning.objects.get()
    assert stored.completion_audit_id and stored.step == 'reconciled'
    assert ObservedSignEvent.objects.filter(kind='signer.delegation_completed_after_void').count() == 1


def test_reconciliation_backs_off_and_ends_after_its_window(dw):
    lost_finish_voided_and_cancelled(dw)
    sign_for.run_once(lambda op: dw.fake)
    reads = dw.fake.reads
    sign_for.run_once(lambda op: dw.fake)
    assert dw.fake.reads == reads                                           # backed off: not read again at once
    DelegatedSigning.objects.update(completed_at=timezone.now() - sign_for.RECONCILE_WINDOW - timedelta(seconds=1),
                                    last_attempt_at=timezone.now() - sign_for.RECONCILE_BACKOFF * 2)
    sign_for.run_once(lambda op: dw.fake)
    assert DelegatedSigning.objects.get().step == 'reconciled'              # closed, unsigned, past the window


def test_attribution_inside_another_recipients_name_is_not_an_attribution_run(dw):
    """r8 #39: Eve's display name contains her address and Dan's exact attribution; Dan's own row has none."""
    op = signed_op(dw)
    work = listed(dw, 'eve@example.test')
    line = sign_for.certificate_line(op)
    bad = certificate(dw, op, [('Dan', DAN, None), (f'eve@example.test {line}', 'eve@example.test', None)], line_after=None)
    with pytest.raises(SignError):
        sign_for.check_certificate(work, bad)


def test_a_retried_void_after_the_cancel_returns_the_pending_result(dw):
    """r8 #40: the first Void response was lost; by the retry the dispatcher has cancelled."""
    lost_finish_voided_and_cancelled(dw)
    for login in (DAN, 'mgr@example.test'):
        r = post(VOID.format(dw.req.pk), {}, login=login)
        assert r.status_code == 200 and r.data == {'voided': True, 'reconciliation': 'pending'}, (login, r.status_code, r.data)
    assert post(VOID.format(dw.req.pk), {}, login='ivy@example.test').status_code == 403


def test_an_unexpected_mounted_transport_is_refused_before_sending(dw):
    """r8 #41: the write guard covers HTTPX's own pools; any other populated mount is refused (fail closed)."""
    class Other(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request):
            raise AssertionError('sent')
    late = lambda: SignError('deadline_exceeded', uncertain=True)
    client = httpx.AsyncClient(mounts={'http://other.test': Other(), 'http://none.test': None})
    with pytest.raises(SignError) as refused:
        sign_for._guard_writes(client, time.monotonic() + 5, late)
    assert refused.value.code == 'sign_transport_unguarded'
    plain = httpx.AsyncClient(mounts={'http://none.test': None})
    sign_for._guard_writes(plain, time.monotonic() + 5, late)               # None mounts fall back to the guarded pool
    assert isinstance(plain._transport._pool._network_backend, sign_for._WriteGuard)
    proxied = httpx.AsyncClient(mounts={'http://proxied.test': httpx.AsyncHTTPTransport(proxy='http://127.0.0.1:9')})
    sign_for._guard_writes(proxied, time.monotonic() + 5, late)
    assert all(isinstance(t._pool._network_backend, sign_for._WriteGuard) for t in proxied._mounts.values())
