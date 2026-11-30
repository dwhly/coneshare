"""Slice D3, Gate 3 r8 findings 37-42 (folded after the final review round). Fictional data only."""
import time
from datetime import timedelta

import httpx
import pytest

from dealroom_sign import sign_for
from dealroom_sign.client import SignError
from dealroom_sign.models import DelegatedSigning
from dealroom_sign.tests.test_delegated_signing import DAN, PREFIX, dw, grant_to_becki, post, run, sign, world  # noqa: F401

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




