"""D5 on PostgreSQL: the scope is re-read under the decision's locks, across real connections. Skipped on SQLite."""
import threading

import pytest
from django.db import connection

from dealroom_sign import sign_for
from dealroom_sign.models import DelegatedSigning, SignatureRequest, SigningGrant
from dealroom_sign.tests.test_delegated_signing import BECKI, DAN, dw, give, panel, post, sign, world  # noqa: F401
from dealroom_sign.tests.test_delegated_signing_pg import in_thread
from dealroom_sign.tests.test_delegation_d5 import scoped
from dealroom_sign.tests.test_delegation_grants import GRANTS

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.skipif(connection.vendor != 'postgresql', reason='PostgreSQL (DATABASE_URL=postgres://...)')]


def parked(monkeypatch, then):
    reached, go = threading.Event(), threading.Event()
    real = sign_for.signature_page_sizes

    def hook(access, envelope):
        sizes = real(access, envelope)
        reached.set()
        assert go.wait(30)
        then()
        return sizes
    monkeypatch.setattr(sign_for, 'signature_page_sizes', hook)
    return reached, go


def test_scope_swap_on_a_second_connection_between_precheck_and_locks_is_denied(dw, monkeypatch):  # noqa: F811
    scoped(dw, 'doc_types', doc_types=['nda'])
    SignatureRequest.objects.filter(pk=dw.req.pk).update(doc_type='nda')
    hash_ = panel(dw).data['disclosure']['hash']
    reached, go = parked(monkeypatch, lambda: None)
    results = {}
    decider = in_thread('decide', results, lambda: sign(dw, hash_=hash_))
    assert reached.wait(30), results
    SignatureRequest.objects.filter(pk=dw.req.pk).update(doc_type='contract')      # committed on this connection while the decision waits
    go.set()
    decider.join(60)
    response = results['decide']
    assert not isinstance(response, BaseException), response
    assert response.status_code == 409 and response.data['code'] == 'out_of_scope', response.data
    assert DelegatedSigning.objects.count() == 0 and dw.fake.writes == []


def test_revoke_and_narrower_replacement_between_precheck_and_locks_pins_nothing_stale(dw, monkeypatch):  # noqa: F811
    old = scoped(dw, 'doc_types', doc_types=['nda'])
    SignatureRequest.objects.filter(pk=dw.req.pk).update(doc_type='nda')
    hash_ = panel(dw).data['disclosure']['hash']

    def swap():
        assert post(f'{GRANTS}/{old.pk}/revoke', {}, login=DAN).status_code == 200
        r = give(delegate=BECKI, login=DAN, scope_kind='doc_types', doc_types=['contract'])
        assert r.status_code == 201
    reached, go = parked(monkeypatch, lambda: None)
    results = {}
    decider = in_thread('decide', results, lambda: sign(dw, hash_=hash_))
    assert reached.wait(30), results
    swap()
    go.set()
    decider.join(60)
    response = results['decide']
    assert not isinstance(response, BaseException), response
    assert response.status_code == 409 and response.data['code'] == 'out_of_scope', response.data       # the live grant no longer covers this type
    assert DelegatedSigning.objects.count() == 0 and dw.fake.writes == [] and SigningGrant.objects.filter(revoked_at__isnull=True).count() == 1
