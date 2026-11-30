"""Slice D5 (PRD R9.2/R9.3): narrower grants (document types, counterparties), the sender's designation and the
agent's read-only delegate lookup. Fictional data only; the Sign engine is the in-memory fake of the D3 suite."""
import ast
import uuid
from datetime import timedelta
from unittest.mock import Mock, patch

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import RefreshToken

from core.authentication import generate_raw_api_key
from core.models import APIKey
from dealroom_sign import delegation, models, sign_for
from dealroom_sign.models import DelegatedSigning, DelegationEffect, SignatureRequest, SigningGrant
from dealroom_sign.tests.test_delegated_signing import BECKI, DAN, IVY, PACKAGE, dw, get, give, grant_to_becki, panel, post, sign, world  # noqa: F401
from dealroom_sign.tests.test_delegation_grants import GRANTS, PREFIX

pytestmark = pytest.mark.django_db
CAND = PREFIX + '/delegation/candidates'
OUTSIDE = 'outside@example.test'
AGENT = 'service:fixture-agent'


def scoped(dw, kind, login=DAN, delegate=BECKI, **lists):
    r = give(delegate=delegate, login=login, scope_kind=kind, **lists)
    assert r.status_code == 201, r.data
    return SigningGrant.objects.get(public_id=r.data['public_id'])


def doc_type(dw, value, req=None):
    SignatureRequest.objects.filter(pk=(req or dw.req).pk).update(doc_type=value)


def lookup(login=BECKI, via='tailscale', **body):
    body = {'principal_emails': [DAN], 'doc_type': 'nda', 'counterparty_emails': [OUTSIDE], **body}
    return post(CAND, body, login=login, via=via)


# ================================================================ coverage: one predicate, fail closed

def test_doc_types_grant_covers_only_listed_type_and_null_is_never_covered(dw):
    scoped(dw, 'doc_types', doc_types=['nda', 'contract'])
    doc_type(dw, 'nda')
    assert panel(dw).data['blocked'] is None and panel(dw).data['grant']
    doc_type(dw, 'order_form')
    r = sign(dw)
    assert r.status_code == 409 and r.data['code'] == 'out_of_scope', r.data
    doc_type(dw, None)
    assert sign(dw).data['code'] == 'out_of_scope'
    assert panel(dw).data['grant'] is None and panel(dw).data['blocked']['code'] == 'out_of_scope'
    assert DelegatedSigning.objects.count() == 0 and dw.fake.writes == []


def test_counterparties_grant_requires_all_outside_signers_listed_and_at_least_one(dw):
    scoped(dw, 'counterparties', counterparties=[OUTSIDE.upper()])            # stored lower-cased
    assert panel(dw).data['blocked'] is None
    work = dw.req.workflow
    work.recipients = work.recipients + [{'email': 'second@example.test', 'name': 'Second', 'role': 'SIGNER'}]
    work.save(update_fields=['recipients'])
    r = sign(dw)
    assert r.status_code == 409 and r.data['code'] == 'out_of_scope'          # one outside signer is not listed
    work.recipients = [r for r in work.recipients if r['email'] == DAN]       # no outside signer at all
    work.save(update_fields=['recipients'])
    assert sign(dw).data['code'] == 'out_of_scope'
    assert DelegatedSigning.objects.count() == 0 and dw.fake.writes == []


def test_board_colleagues_and_ccs_are_not_outside_signers(dw):
    scoped(dw, 'counterparties', counterparties=[OUTSIDE])
    work = dw.req.workflow
    work.recipients = work.recipients + [{'email': IVY, 'name': 'Ivy', 'role': 'SIGNER'},
                                         {'email': 'copy@example.test', 'name': 'Copy', 'role': 'CC'}]
    work.save(update_fields=['recipients'])
    assert panel(dw).data['blocked'] is None and sign(dw).status_code == 202


DAMAGED = [{}, {'v': 1}, {'v': 1, 'doc_types': []}, {'v': 1, 'doc_types': 'nda'}, {'v': 1, 'doc_types': None}, {'v': 1, 'doc_types': [3]},
           {'v': 1, 'counterparties': [OUTSIDE]}, {'v': 1, 'doc_types': ['nda', 'bogus']}, {'v': 2, 'doc_types': ['nda']}, {'doc_types': ['nda']},
           {'v': 1, 'doc_types': ['nda'], 'counterparties': [OUTSIDE]}, {'v': 1, 'doc_types': ['nda', 'nda']}, {'v': '1', 'doc_types': ['nda']},
           {'v': True, 'doc_types': ['nda']}, {'v': 1.0, 'doc_types': ['nda']}, {'v': None, 'doc_types': ['nda']}]


@pytest.mark.parametrize('scope', DAMAGED)
def test_malformed_scope_covers_nothing(dw, scope):
    grant = scoped(dw, 'doc_types', doc_types=['nda'])
    SigningGrant.objects.filter(pk=grant.pk).update(scope=scope)             # rows are immutable through the model; this simulates damage
    doc_type(dw, 'nda')
    assert panel(dw).data['grant'] is None
    assert sign(dw).data['code'] == 'out_of_scope'
    SigningGrant.objects.filter(pk=grant.pk).update(scope_kind='something_new')
    assert sign(dw).data['code'] == 'out_of_scope' and dw.fake.writes == []


@pytest.mark.parametrize('scope', [{'v': 1, 'counterparties': [OUTSIDE, 'not-an-email']}, {'v': 1, 'counterparties': [OUTSIDE.upper()]},
                                   {'v': 1, 'counterparties': [OUTSIDE, OUTSIDE]}, {'v': 1, 'counterparties': [f'p{i}@example.test' for i in range(25)] + [OUTSIDE]},
                                   {'v': 1, 'counterparties': [OUTSIDE], 'doc_types': ['nda']}, {'v': 1, 'counterparties': [OUTSIDE + ' ']}])
def test_malformed_counterparty_scope_covers_nothing(dw, scope):
    grant = scoped(dw, 'counterparties', counterparties=[OUTSIDE])
    assert panel(dw).data['grant'] is not None                                   # the clean row does cover this request
    SigningGrant.objects.filter(pk=grant.pk).update(scope=scope)
    assert panel(dw).data['grant'] is None and sign(dw).data['code'] == 'out_of_scope' and dw.fake.writes == []


@pytest.mark.parametrize('scope', DAMAGED[1:])
def test_damaged_scope_reaches_no_consumer(dw, scope):
    """The decision, the panel, the offer, the invitation and the lookup all read the same strict predicate."""
    grant = scoped(dw, 'doc_types', doc_types=['nda'])
    doc_type(dw, 'nda')
    path = f'{PREFIX}/requests/{dw.req.pk}'
    assert [o['principal'] for o in get(path, login=BECKI).data['sign_for']] == ['Dan']      # clean: offered
    SigningGrant.objects.filter(pk=grant.pk).update(scope=scope)
    assert get(path, login=BECKI).data['sign_for'] == []
    sign_for.notify_slot_open(dw.slots[DAN], dw.fake.envelope())
    assert DelegationEffect.objects.filter(kind='slot_open').count() == 0
    assert lookup(delegate_login=BECKI).data['candidates'] == [] and lookup(delegate_login=BECKI).data['picks'][0]['allowed'] is False
    assert sign(dw).data['code'] == 'out_of_scope' and DelegatedSigning.objects.count() == 0 and dw.fake.writes == []


def test_scope_recheck_uses_the_request_as_it_is_at_the_decision(dw, monkeypatch):
    """The panel offered the grant; before the locks the request's type changes: the decision must read it fresh."""
    scoped(dw, 'doc_types', doc_types=['nda'])
    doc_type(dw, 'nda')
    hash_ = panel(dw).data['disclosure']['hash']
    real = sign_for.signature_page_sizes

    def swapped(access, envelope):
        SignatureRequest.objects.filter(pk=dw.req.pk).update(doc_type='contract')
        return real(access, envelope)
    monkeypatch.setattr(sign_for, 'signature_page_sizes', swapped)
    r = sign(dw, hash_=hash_)
    assert r.status_code == 409 and r.data['code'] == 'out_of_scope', r.data
    assert DelegatedSigning.objects.count() == 0 and dw.fake.writes == []


def test_most_specific_grant_wins_and_is_pinned(dw):
    doc = scoped(dw, 'doc_types', doc_types=['nda'])
    standing = grant_to_becki(dw)                                              # newer, but less specific
    doc_type(dw, 'nda')
    assert sign(dw).status_code == 202
    assert DelegatedSigning.objects.get().decision['grant_public_id'] == doc.public_id
    DelegatedSigning.objects.all().delete()
    doc_type(dw, 'contract')                                                   # the doc-type grant no longer covers: the standing one
    assert sign(dw).status_code == 202
    assert DelegatedSigning.objects.get().decision['grant_public_id'] == standing.public_id


def test_offers_invites_and_panel_follow_scope(dw):
    scoped(dw, 'doc_types', doc_types=['nda'])
    path = f'{PREFIX}/requests/{dw.req.pk}'
    doc_type(dw, 'contract')
    assert get(path, login=BECKI).data['sign_for'] == []
    sign_for.notify_slot_open(dw.slots[DAN], dw.fake.envelope())
    assert DelegationEffect.objects.filter(kind='slot_open').count() == 0
    doc_type(dw, 'nda')
    assert [o['principal'] for o in get(path, login=BECKI).data['sign_for']] == ['Dan']
    sign_for.notify_slot_open(dw.slots[DAN], dw.fake.envelope())
    assert DelegationEffect.objects.filter(kind='slot_open').count() == 1


def test_one_off_grant_covers_only_its_own_slot_in_offers_and_invitations(dw):
    from dealroom_sign.tests.test_delegation_grants import make_request
    req2, slots2 = make_request(dw, 'fixture', 'Second NDA', [DAN, OUTSIDE])
    r = give(delegate=BECKI, login=DAN, scope_kind='request', request_id=str(dw.req.pk), signer_id=str(dw.slots[DAN].pk))
    assert r.status_code == 201, r.data
    assert [o['principal'] for o in get(f'{PREFIX}/requests/{dw.req.pk}', login=BECKI).data['sign_for']] == ['Dan']
    assert get(f'{PREFIX}/requests/{req2.pk}', login=BECKI).data['sign_for'] == []
    sign_for.notify_slot_open(slots2[DAN], dw.fake.envelope())
    assert DelegationEffect.objects.filter(kind='slot_open').count() == 0
    sign_for.notify_slot_open(dw.slots[DAN], dw.fake.envelope())
    assert DelegationEffect.objects.filter(kind='slot_open').count() == 1


# ================================================================ creating scoped grants

def test_create_scoped_grants_and_replay(dw):
    g = give(scope_kind='doc_types', doc_types=['contract', 'nda', 'nda'], key='k-doc')
    assert g.status_code == 201 and g.data['scope_kind'] == 'doc_types'
    assert g.data['doc_types'] == ['contract', 'nda'] and 'NDA' in g.data['scope_label'] and 'Contract' in g.data['scope_label']
    assert give(scope_kind='doc_types', doc_types=['nda', 'contract'], key='k-doc').status_code == 200
    clash = give(scope_kind='doc_types', doc_types=['nda'], key='k-doc')
    assert clash.status_code == 422 and clash.data['reason'] == 'idempotency_conflict'
    c = give(scope_kind='counterparties', counterparties=['B@example.test', 'a@example.test'], key='k-cp')
    assert c.status_code == 201 and c.data['counterparties'] == ['a@example.test', 'b@example.test']
    assert SigningGrant.objects.count() == 2


@pytest.mark.parametrize('body', [
    {'scope_kind': 'doc_types'}, {'scope_kind': 'doc_types', 'doc_types': []}, {'scope_kind': 'doc_types', 'doc_types': ['spa']},
    {'scope_kind': 'doc_types', 'doc_types': 'nda'}, {'scope_kind': 'doc_types', 'doc_types': ['nda'], 'counterparties': [OUTSIDE]},
    {'scope_kind': 'counterparties'}, {'scope_kind': 'counterparties', 'counterparties': []},
    {'scope_kind': 'counterparties', 'counterparties': ['not-an-email']},
    {'scope_kind': 'counterparties', 'counterparties': [f'p{i}@example.test' for i in range(26)]},
    {'scope_kind': 'counterparties', 'counterparties': [OUTSIDE], 'doc_types': ['nda']},
    {'scope_kind': 'all', 'doc_types': ['nda']}, {'scope_kind': 'all', 'counterparties': [OUTSIDE]},
    {'scope_kind': 'something_else', 'doc_types': ['nda']}])
def test_create_validates_scope_lists(dw, body):
    r = give(**body)
    assert r.status_code == 422 and r.data['code'] == 'invalid_grant', r.data
    assert SigningGrant.objects.count() == 0


def test_request_scope_cannot_carry_lists(dw):
    slot = dw.slots[DAN]
    r = give(scope_kind='request', request_id=str(dw.req.pk), signer_id=str(slot.pk), doc_types=['nda'])
    assert r.status_code == 422 and SigningGrant.objects.count() == 0


def test_renew_keeps_scope_and_never_widens(dw):
    g = scoped(dw, 'doc_types', doc_types=['nda'])
    renewed = post(f'{GRANTS}/{g.pk}/renew', {'idempotency_key': 'r1'}, login=DAN)
    assert renewed.status_code == 201 and renewed.data['scope_kind'] == 'doc_types' and renewed.data['doc_types'] == ['nda']
    assert SigningGrant.objects.get(pk=renewed.data['id']).scope['doc_types'] == ['nda']
    doc_type(dw, 'contract')
    assert sign(dw).data['code'] == 'out_of_scope'
    c = scoped(dw, 'counterparties', delegate=IVY, counterparties=[OUTSIDE])
    renewed = post(f'{GRANTS}/{c.pk}/renew', {'idempotency_key': 'r2'}, login=DAN)
    assert SigningGrant.objects.get(pk=renewed.data['id']).scope['counterparties'] == [OUTSIDE]


def test_delegate_and_agent_cannot_create_or_change_a_grant(dw):
    g = scoped(dw, 'doc_types', doc_types=['nda'])
    snapshot = lambda: list(SigningGrant.objects.order_by('pk').values_list('pk', 'scope', 'scope_kind', 'revoked_at'))
    before = snapshot()
    assert post(f'{GRANTS}/{g.pk}/renew', {'idempotency_key': 'x'}, login=BECKI).status_code == 404
    assert post(f'{GRANTS}/{g.pk}/revoke', {}, login=BECKI).status_code == 404
    r = give(delegate=IVY, login=BECKI, scope_kind='doc_types', doc_types=['nda'], principal_login=DAN)
    assert r.status_code == 422
    assert not SigningGrant.objects.filter(principal=dw.b['dan'], delegate=dw.b['ivy']).exists()
    for via in (AGENT, 'dev', ''):
        body = {'delegate_login': BECKI, 'scope_kind': 'doc_types', 'doc_types': ['nda'], 'idempotency_key': 'a' + via}
        assert post(GRANTS, body, login=DAN, via=via).status_code == 403
        assert post(f'{GRANTS}/{g.pk}/renew', {}, login=DAN, via=via).status_code == 403
        assert post(f'{GRANTS}/{g.pk}/revoke', {}, login=DAN, via=via).status_code == 403
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION='Bearer ' + str(RefreshToken.for_user(dw.users['dan']).access_token))
    assert client.post(GRANTS, {'delegate_login': BECKI, 'scope_kind': 'doc_types', 'doc_types': ['nda'], 'idempotency_key': 'j'}, format='json').status_code in (401, 403)
    assert snapshot() == before
    g.scope = {'v': 1, 'doc_types': ['nda', 'contract', 'other']}
    with pytest.raises(ValueError):
        g.save()
    with pytest.raises(ValueError):
        g.save(update_fields=['scope'])
    assert SigningGrant.objects.get(pk=g.pk).scope['doc_types'] == ['nda']
    for method in ('put', 'patch'):                                             # there is no route that edits a grant
        assert getattr(APIClient(), method)(f'{GRANTS}/{g.pk}', {}, format='json').status_code in (401, 403, 404, 405)


# ================================================================ the agent's read-only lookup

def test_candidates_lists_covering_delegates_only(dw):
    nda = scoped(dw, 'doc_types', doc_types=['nda'])
    scoped(dw, 'doc_types', delegate=IVY, doc_types=['contract'])              # does not cover this request
    r = lookup()
    assert r.status_code == 200, r.data
    assert r.data['candidates'] == [{'principal': 'Dan', 'principal_email': DAN, 'delegate': 'Becki', 'delegate_login': BECKI,
                                     'grant_public_id': nda.public_id, 'scope_label': delegation.scope_label(nda)}]
    assert 'NDA' in r.data['candidates'][0]['scope_label']
    assert [c['delegate_login'] for c in lookup(doc_type='contract').data['candidates']] == [IVY]
    assert lookup(doc_type=None).data['candidates'] == []
    scoped(dw, 'counterparties', delegate=IVY, counterparties=['x@example.test'])
    assert IVY not in [c['delegate_login'] for c in lookup(doc_type='nda').data['candidates']]
    assert IVY in [c['delegate_login'] for c in lookup(doc_type='nda', counterparty_emails=['x@example.test']).data['candidates']]
    assert IVY not in [c['delegate_login'] for c in lookup(doc_type='nda', counterparty_emails=[]).data['candidates']]
    contract = SigningGrant.objects.get(principal=dw.b['dan'], delegate=dw.b['ivy'], scope_kind='doc_types')
    assert IVY in [c['delegate_login'] for c in lookup(doc_type='contract').data['candidates']]
    post(f'{GRANTS}/{contract.pk}/revoke', {}, login=DAN)
    assert IVY not in [c['delegate_login'] for c in lookup(doc_type='contract').data['candidates']]           # a revoked grant is not offered
    SigningGrant.objects.filter(pk=nda.pk).update(expires_at=timezone.now() - timedelta(seconds=1))
    assert BECKI not in [c['delegate_login'] for c in lookup().data['candidates']]


def test_candidates_picks_codes_and_reasons(dw):
    picks = lambda **kw: lookup(delegate_login=BECKI, **kw).data['picks']
    assert picks() == [{'principal_email': DAN, 'delegate_login': BECKI, 'allowed': False, 'code': 'no_grant',
                        'reason': "Dan hasn't delegated to Becki."}]
    g = scoped(dw, 'doc_types', doc_types=['contract'])
    p = picks()[0]
    assert p['allowed'] is False and p['code'] == 'out_of_scope' and "doesn't cover" in p['reason'] and 'Dan' in p['reason']
    ok = scoped(dw, 'doc_types', doc_types=['nda'])
    assert picks() == [{'principal_email': DAN, 'delegate_login': BECKI, 'allowed': True, 'code': 'ok', 'reason': '',
                        'grant_public_id': ok.public_id}]
    post(f'{GRANTS}/{ok.pk}/revoke', {}, login=DAN)
    assert picks()[0]['code'] == 'out_of_scope'                                # the contract grant is still live
    post(f'{GRANTS}/{g.pk}/revoke', {}, login=DAN)
    assert picks()[0]['code'] == 'revoked'
    g2 = scoped(dw, 'doc_types', delegate=IVY, doc_types=['nda'])
    SigningGrant.objects.filter(pk=g2.pk).update(expires_at=timezone.now() - timedelta(seconds=1))
    assert lookup(delegate_login=IVY).data['picks'][0]['code'] == 'expired'
    assert 'picks' not in lookup().data                                        # picks only for a named delegate


def test_candidates_checks_each_named_delegate_for_the_saved_picks(dw):
    scoped(dw, 'doc_types', doc_types=['nda'])
    scoped(dw, 'doc_types', delegate=IVY, doc_types=['contract'])
    r = lookup(delegate_login=BECKI, delegate_logins=[IVY, BECKI.upper(), 'nobody@example.test'])
    assert [(p['delegate_login'], p['allowed'], p['code']) for p in r.data['picks']] == [
        (BECKI, True, 'ok'), (IVY, False, 'out_of_scope'), ('nobody@example.test', False, 'no_grant')]
    assert 'picks' not in lookup().data
    assert lookup(delegate_logins=[f'x{i}@example.test' for i in range(6)]).status_code == 422


def test_candidates_is_read_only_no_write_queries_and_no_lazy_revoke(dw):
    g = scoped(dw, 'doc_types', doc_types=['nda'])
    models.BoardStaffBinding.objects.filter(pk=dw.b['becki'].pk).update(authority_epoch=7)    # the grant is stale: not offered
    counts = (SigningGrant.objects.count(), models.GrantEvent.objects.count(), DelegationEffect.objects.count())
    with CaptureQueriesContext(connection) as queries:
        r = lookup(delegate_login=BECKI)
    assert r.status_code == 200 and r.data['candidates'] == [] and r.data['picks'][0]['allowed'] is False
    writes = [q['sql'] for q in queries if q['sql'].lstrip().split(None, 1)[0].upper() in {'INSERT', 'UPDATE', 'DELETE'}
              or 'FOR UPDATE' in q['sql'].upper() or 'FOR SHARE' in q['sql'].upper() or 'FOR NO KEY' in q['sql'].upper()]
    assert writes == [], writes
    g.refresh_from_db()
    assert g.revoked_at is None                                                 # grant_is_valid would have revoked it (binding_changed)
    assert counts == (SigningGrant.objects.count(), models.GrantEvent.objects.count(), DelegationEffect.objects.count())


def test_candidates_accepts_service_via_but_not_jwt_or_api_key_or_foreign_board_or_unknown_login(dw):
    scoped(dw, 'doc_types', doc_types=['nda'])
    assert lookup(via=AGENT).status_code == 200 and len(lookup(via=AGENT).data['candidates']) == 1
    assert lookup(via='dev').status_code == 200
    assert lookup(login='visitor@example.test').status_code == 403
    dw.b['becki'].enabled = False
    dw.b['becki'].save()
    assert lookup(login=BECKI).status_code == 403
    dw.b['becki'].enabled = True
    dw.b['becki'].save()
    other = post(CAND, {'principal_emails': [DAN], 'doc_type': 'nda', 'counterparty_emails': [OUTSIDE]}, login=DAN, board='other')
    assert other.status_code == 200 and other.data['candidates'] == []        # grants of another board are invisible
    body = {'principal_emails': [DAN], 'doc_type': 'nda'}
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION='Bearer ' + str(RefreshToken.for_user(dw.users['becki']).access_token))
    assert client.post(CAND, body, format='json').status_code in (401, 403)
    raw, prefix, hashed = generate_raw_api_key()
    APIKey.objects.create(user=dw.users['becki'], name='Fixture agent', prefix=prefix, hashed_key=hashed, tier='full_access')
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION='Bearer ' + raw)
    assert client.post(CAND, body, format='json').status_code in (401, 403)
    assert APIClient().post(CAND, body, format='json').status_code in (401, 403)


def test_candidates_ignores_non_board_principals_and_limits_input(dw):
    scoped(dw, 'doc_types', doc_types=['nda'])
    r = lookup(principal_emails=[OUTSIDE, DAN.upper()], delegate_login=BECKI)
    assert [c['principal_email'] for c in r.data['candidates']] == [DAN] and [p['principal_email'] for p in r.data['picks']] == [DAN]
    assert lookup(principal_emails=[OUTSIDE]).data['candidates'] == []
    for bad in ({'principal_emails': [f'p{i}@example.test' for i in range(6)]}, {'principal_emails': []}, {'principal_emails': 'dan'},
                {'doc_type': 'spa'}, {'counterparty_emails': [f'c{i}@example.test' for i in range(26)]}, {'counterparty_emails': ['nope']},
                {'extra': 1}, {'board': 'other'}):
        r = lookup(**bad)
        assert r.status_code == 422 and r.data['code'] == 'invalid_grant', (bad, r.data)


def test_agent_can_read_candidates_but_every_grant_and_sign_route_refuses_service(dw):
    g = grant_to_becki(dw)
    assert lookup(via=AGENT).status_code == 200
    hash_ = panel(dw).data['disclosure']['hash']
    before = (SigningGrant.objects.count(), DelegatedSigning.objects.count())
    path = f'{PREFIX}/requests/{dw.req.pk}/signers/{dw.slots[DAN].pk}/sign-for'
    assert post(path, {'values': {}, 'disclosure_hash': hash_, 'idempotency_key': 'k'}, login=BECKI, via=AGENT).status_code == 403
    assert get(path, login=BECKI, via=AGENT).status_code == 403
    assert post(GRANTS, {'delegate_login': BECKI, 'scope_kind': 'all', 'idempotency_key': 'z'}, login=DAN, via=AGENT).status_code == 403
    assert get(GRANTS, via=AGENT).status_code == 403 and get(PREFIX + '/delegation/audit', via=AGENT).status_code == 403
    assert (SigningGrant.objects.count(), DelegatedSigning.objects.count()) == before and dw.fake.writes == [] and g.revoked_at is None


# ================================================================ the sender's designation (create)

def recipients(*emails):
    return [{'email': e, 'name': e.split('@')[0].title(), 'role': 'SIGNER'} for e in emails]


def test_check_designations_uses_the_same_coverage(dw):
    scoped(dw, 'doc_types', doc_types=['nda'])
    ok = {'principal_email': DAN, 'delegate_login': BECKI}
    both = recipients(DAN, OUTSIDE)
    assert delegation.check_designations('fixture', both, 'nda', [ok]) is None
    bad = delegation.check_designations('fixture', both, 'contract', [ok])
    assert bad['code'] == 'out_of_scope' and "doesn't cover" in bad['reason']
    assert delegation.check_designations('fixture', both, None, [ok])['code'] == 'out_of_scope'
    assert delegation.check_designations('fixture', both, 'nda', [{'principal_email': DAN, 'delegate_login': IVY}])['code'] == 'no_grant'
    assert delegation.check_designations('fixture', recipients(OUTSIDE), 'nda', [ok])['code'] == 'not_a_signer'     # Dan is not on the request
    assert delegation.check_designations('fixture', both, 'nda', [ok, ok])['code'] == 'duplicate'
    assert delegation.check_designations('fixture', both, 'nda', []) is None
    assert delegation.check_designations('other', both, 'nda', [ok])['code'] == 'no_grant'


def create_body(dw, **extra):
    return {'room_id': str(dw.room.pk), 'version_id': str(dw.version.pk), 'idempotency_key': extra.pop('idempotency_key', uuid.uuid4().hex),
            'recipients': [{'email': DAN, 'name': 'Dan'}, {'email': OUTSIDE, 'name': 'Outside'}], 'board_id': 'fixture', **extra}


def test_create_stores_doc_type_and_revalidates_designations(dw):
    scoped(dw, 'doc_types', doc_types=['nda'])
    command = Mock(return_value=dw.req.workflow)
    designated = [{'principal_email': DAN, 'delegate_login': BECKI}]
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION='Bearer ' + str(RefreshToken.for_user(dw.owner).access_token))
    path = PREFIX + '/envelopes/'
    with patch('dealroom_sign.views.command', command), patch('dealroom_sign.views.staff_room', return_value=dw.room), \
            patch('dealroom_sign.views.room_version', return_value=dw.version):
        ok = client.post(path, create_body(dw, doc_type='nda', designated_delegates=designated), format='json')
        assert ok.status_code == 201, ok.data
        assert command.call_args.kwargs['doc_type'] == 'nda' and command.call_args.kwargs['designated_delegates'] == designated
        command.reset_mock()
        bad = client.post(path, create_body(dw, doc_type='contract', designated_delegates=designated), format='json')
        assert bad.status_code == 422 and bad.data['code'] == 'designated_delegate_invalid' and "doesn't cover" in bad.data['reason']
        assert client.post(path, create_body(dw, doc_type='spa'), format='json').status_code == 400
        without_board = lambda **extra: {k: v for k, v in create_body(dw, **extra).items() if k != 'board_id'}
        assert client.post(path, without_board(doc_type='nda'), format='json').status_code == 400
        assert client.post(path, without_board(designated_delegates=designated), format='json').status_code == 400
        assert not command.called


def new_workflow(dw):
    n = uuid.uuid4().hex[:8]
    return models.Workflow.objects.create(owner=dw.owner, room=dw.room, idempotency_key='k' + n, request_sha256='a' * 64,
        purpose='room_document', source_version=dw.version, source_sha256='b' * 64, recipients=recipients(DAN, OUTSIDE),
        title='New', external_id='e' + n, envelope_id='v' + n, item_ids=['item'], state='awaiting_signature')


def test_legacy_request_sets_doc_type_once_and_refuses_changes(dw):
    from rest_framework.exceptions import ValidationError

    from dealroom_sign.legacy import legacy_request
    work = new_workflow(dw)
    designated = [{'principal_email': DAN, 'delegate_login': BECKI}]
    row = legacy_request(work, 'fixture', None, doc_type='nda', designated_delegates=designated)
    assert row.doc_type == 'nda' and row.source_context['designated_delegates'] == designated
    assert legacy_request(work, 'fixture', None, doc_type='nda', designated_delegates=designated).pk == row.pk
    assert legacy_request(work, 'fixture', None).pk == row.pk                                    # an unspecified replay changes nothing
    for kwargs in ({'doc_type': 'contract'}, {'designated_delegates': [{'principal_email': DAN, 'delegate_login': IVY}]}):
        with pytest.raises(ValidationError):
            legacy_request(work, 'fixture', None, **kwargs)
    again = SignatureRequest.objects.get(pk=row.pk)
    assert again.doc_type == 'nda' and again.source_context['designated_delegates'] == designated


def real_command(dw, pdf, **extra):
    """The real `workflows.command` (only the stored PDF is faked): the idempotency digest, the request row and the replay path."""
    from dealroom_sign.workflows import command
    recipients = [{'email': e, 'name': n, 'fields': [{'type': 'SIGNATURE', 'page': 1, 'positionX': 10, 'positionY': 70, 'width': 30, 'height': 10}]}
                  for e, n in ((DAN, 'Dan'), (OUTSIDE, 'Outside'))]
    with patch('dealroom_sign.workflows.source_bytes', return_value=pdf):
        return command(owner=dw.owner, room=dw.room, version=dw.version, recipients=recipients, idempotency_key=extra.pop('key', 'k-d5'),
                       board_id='fixture', **extra)


@pytest.fixture
def pdf():
    import io
    from pypdf import PdfWriter
    out = io.BytesIO()
    writer = PdfWriter()
    writer.add_blank_page(width=600, height=800)
    writer.write(out)
    return out.getvalue()


def test_command_stores_doc_type_and_replays_only_identical_inputs(dw, pdf):
    from rest_framework.exceptions import ValidationError
    pick = [{'principal_email': DAN, 'delegate_login': BECKI}]
    work = real_command(dw, pdf, doc_type='nda', designated_delegates=pick)
    row = SignatureRequest.objects.get(workflow=work)
    assert row.doc_type == 'nda' and row.source_context['designated_delegates'] == pick
    assert real_command(dw, pdf, doc_type='nda', designated_delegates=pick).pk == work.pk                     # identical replay
    assert real_command(dw, pdf, doc_type='nda', designated_delegates=[{'principal_email': DAN.upper(), 'delegate_login': BECKI.upper()}]).pk == work.pk
    for changed in ({'doc_type': 'contract', 'designated_delegates': pick}, {'designated_delegates': pick}, {'doc_type': 'nda'}, {},
                    {'doc_type': 'nda', 'designated_delegates': [{'principal_email': DAN, 'delegate_login': IVY}]}):
        with pytest.raises(ValidationError):
            real_command(dw, pdf, **changed)
    assert SignatureRequest.objects.get(workflow=work).doc_type == 'nda' and models.Workflow.objects.filter(idempotency_key='k-d5').count() == 1
    with pytest.raises(ValidationError):                                                                        # not without a board request
        from dealroom_sign.workflows import command
        with patch('dealroom_sign.workflows.source_bytes', return_value=pdf):
            command(owner=dw.owner, room=dw.room, version=dw.version, recipients=[], idempotency_key='no-board', doc_type='nda')


def test_a_lost_response_then_a_revocation_still_replays_the_created_request(dw, pdf):
    """The board replays an identical create when Send's answer was lost; the grant may have been revoked in between."""
    grant = scoped(dw, 'doc_types', doc_types=['nda'])
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION='Bearer ' + str(RefreshToken.for_user(dw.owner).access_token))
    body = create_body(dw, doc_type='nda', designated_delegates=[{'principal_email': DAN, 'delegate_login': BECKI}], idempotency_key='lost-1')
    body['recipients'] = [dict(r, fields=[{'type': 'SIGNATURE', 'page': 1, 'positionX': 10, 'positionY': 70, 'width': 30, 'height': 10}]) for r in body['recipients']]
    with patch('dealroom_sign.workflows.source_bytes', return_value=pdf), patch('dealroom_sign.views.staff_room', return_value=dw.room), \
            patch('dealroom_sign.views.room_version', return_value=dw.version):
        first = client.post(PREFIX + '/envelopes/', body, format='json')
        assert first.status_code == 201, first.data
        assert post(f'{GRANTS}/{grant.pk}/revoke', {}, login=DAN).status_code == 200
        again = client.post(PREFIX + '/envelopes/', body, format='json')                                       # identical replay after the revocation
        assert again.status_code == 201 and again.data['id'] == first.data['id']
        fresh = client.post(PREFIX + '/envelopes/', dict(body, idempotency_key='lost-2'), format='json')       # a new request is admitted afresh
        assert fresh.status_code == 422 and fresh.data['code'] == 'designated_delegate_invalid'
    assert models.Workflow.objects.filter(idempotency_key__in=['lost-1', 'lost-2']).count() == 1


def test_designation_grants_nothing_at_signing(dw):
    """A designated delegate without a live covering grant at sign time is refused like anyone else."""
    SignatureRequest.objects.filter(pk=dw.req.pk).update(doc_type='nda',
        source_context={'designated_delegates': [{'principal_email': DAN, 'delegate_login': BECKI}]})
    r = sign(dw, hash_='f' * 64)
    assert r.status_code == 409 and r.data['code'] == 'no_grant'
    assert get(f'{PREFIX}/requests/{dw.req.pk}', login=BECKI).data['sign_for'] == []
    assert DelegatedSigning.objects.count() == 0 and dw.fake.writes == []


# ================================================================ structure

def test_grant_covers_is_the_only_interpreter_of_scope():
    mods = {n: (PACKAGE / n).read_text() for n in ('sign_for.py', 'views.py', 'delegation_mail.py', 'requests.py')}
    for name, text in mods.items():
        if name != 'views.py':                                                      # views.py checks only the create-time shape of a one-off
            assert 'scope_kind ==' not in text and 'scope_kind==' not in text, name
        assert "scope['doc_types']" not in text and '.scope.get(' not in text, name
    assert 'delegation.grant_covers' in mods['sign_for.py']
    deleg = (PACKAGE / 'delegation.py').read_text()
    assert deleg.count('grant_covers(') >= 2 and deleg.count('scope_covers(') >= 4          # grant_covers, pick_for and candidates share scope_covers
    tree = ast.parse(deleg)
    users = {f.name for f in ast.walk(tree) if isinstance(f, ast.FunctionDef)
             and any(isinstance(n, ast.Constant) and n.value in ('doc_types', 'counterparties') for n in ast.walk(f))}
    assert users <= {'scope_covers', 'create_grant', 'renew_grant', 'normalise_scope', 'scope_label', 'serialize', '_same_request',
                     'grant_scope', 'candidates', 'check_designations', 'request_facts', 'out_of_scope_reason', 'stored_scope'}, users
    assert sign_for.matching_grant.__code__.co_names.count('grant_covers') == 1


def test_migration_0007_adds_only_doc_type_and_scope_choices():
    text = (PACKAGE / 'migrations/0007_scoped_grants.py').read_text()
    assert text.count('migrations.AddField') == 1 and "name='doc_type'" in text and 'migrations.AlterField' in text
    assert 'RunSQL' not in text and 'RunPython' not in text
