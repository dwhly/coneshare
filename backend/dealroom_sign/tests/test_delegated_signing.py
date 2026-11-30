"""Slice D3 (PRD R9): sign for someone. Fictional data only; the Sign engine is an in-memory fake.

Nothing here talks to a real Sign: `FakeNative` implements the slot rules Send relies on (read, create marks,
insert, complete, audit) and can lose or refuse any single call, so every recovery rule is exercised.
"""
import io
import json
import re
import uuid
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

import pytest
from django.test import RequestFactory
from django.utils import timezone
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import RefreshToken

from core.authentication import generate_raw_api_key
from core.models import APIKey
from dealroom.models import Activity
from dealroom.registry import registry
from dealroom_sign import delegation, delegation_mail, exports, models, recipient_proxy, sign_for, workflows
from dealroom_sign.client import SignError
from dealroom_sign.models import DelegatedSigning, DelegationEffect, ObservedSignEvent, SigningGrant
from dealroom_sign.tests.test_delegation_grants import PREFIX, GRANTS, get, give, post, world  # noqa: F401

pytestmark = pytest.mark.django_db
DAN, BECKI, IVY = 'dan@example.test', 'becki@example.test', 'ivy@example.test'
PACKAGE = Path(__file__).resolve().parents[1]
CERT_SETTING = {'include_signing_certificate': True, 'playwright_pdf': False}


class Crash(BaseException):
    """The worker process dies here (not an Exception, so nothing in the code under test can catch it)."""


class FakeNative:
    """The principal's slot in Sign. `fail` maps an operation name to a failure mode:
    lose (not applied, response lost) | commit_lose (applied, response lost) | refuse (definite refusal) |
    date_refuse (Finish auto-inserts DATE, then refuses)."""

    def __init__(self, dw):
        self.dw, self.access = dw, dw.slots[DAN]
        self.work = self.access.workflow
        self.status = 'PENDING'
        self.recipient_status = 'NOT_SIGNED'
        self.name = 'Dan'
        self.typed = True
        self.audit_rows, self.writes, self.reads, self.fail, self.seq = [], [], 0, {}, 0
        self.fields = [
            self.field('f-sig', 'SIGNATURE', 10, 50, 30, 5),
            self.field('f-title', 'TEXT', 10, 70, 30, 4, meta={'type': 'text', 'label': 'Title', 'required': True}),
            self.field('f-date', 'DATE', 60, 50, 20, 4),
            self.field('f-other', 'SIGNATURE', 10, 20, 30, 5, recipient=101)]
        self.work.item_ids = ['item']

    def field(self, fid, kind, x, y, w, h, *, recipient=100, meta=None):
        return {'id': fid, 'secondaryId': 'sec-' + fid, 'recipientId': recipient, 'envelopeItemId': 'item', 'type': kind, 'page': 1, 'positionX': x,
                'positionY': y, 'width': w, 'height': h, 'inserted': False, 'customText': '', 'fieldMeta': meta or {'type': kind.lower()}}

    def envelope(self):
        return {'id': self.work.envelope_id, 'externalId': self.work.external_id, 'status': self.status, 'teamId': 3,
                'secondaryId': 'document_7', 'envelopeItems': [{'id': 'item'}],
                'documentMeta': {'typedSignatureEnabled': self.typed, 'signingOrder': 'PARALLEL'},
                'recipients': [{'id': 100, 'email': DAN, 'name': self.name, 'role': 'SIGNER', 'token': 'tok',
                                'signingStatus': self.recipient_status, 'signingOrder': 1},
                               {'id': 101, 'email': 'outside@example.test', 'name': 'Outside', 'role': 'SIGNER', 'token': 'o',
                                'signingStatus': 'NOT_SIGNED', 'signingOrder': 2}],
                'fields': [dict(f, fieldMeta=dict(f['fieldMeta'])) for f in self.fields]}

    # ---- gateway ----
    def _tick(self, name):
        assert not sign_for.holding_lock(), 'HTTP call while a database lock is held: ' + name
        self.seq += 1

    def read(self):
        self._tick('read')
        self.reads += 1
        return self.envelope()

    def audit(self):
        self._tick('audit')
        return list(self.audit_rows)

    def _mode(self, key):
        return self.fail.pop(key, None) or self.fail.pop(key.split(':')[0], None)

    def _row(self, kind, **data):
        self.audit_rows.append({'id': f'a{len(self.audit_rows)}', 'type': kind, 'createdAt': timezone.now().isoformat(), 'data': data})

    def create_marks(self, specs):
        self._tick('create_marks')
        self.writes.append(('create_marks', len(specs)))
        mode = self._mode('create_marks')
        if mode in ('lose', 'refuse'):
            if mode == 'refuse':
                raise SignError('sign_http_400')
            raise SignError('sign_transport_error', uncertain=True)
        ids = []
        for spec in specs:
            fid = f'm{len(self.fields)}'
            self.fields.append(dict(spec, id=fid, secondaryId='sec-' + fid, inserted=False, customText='', fieldMeta=dict(spec['fieldMeta'])))
            ids.append(fid)
        if mode == 'commit_lose':
            raise SignError('sign_transport_error', uncertain=True)
        return ids

    def _find(self, fid):
        return next(f for f in self.fields if f['id'] == fid)

    def sign_field(self, fid, kind, value):
        self._tick('sign_field')
        self.writes.append(('sign_field', fid, value))
        mode = self._mode('sign_field:' + fid)
        if mode == 'refuse':
            raise SignError('sign_http_400')
        if mode == 'lose':
            raise SignError('sign_transport_error', uncertain=True)
        field = self._find(fid)
        field['inserted'] = value not in (None, False)
        field['customText'] = '' if kind == 'SIGNATURE' or not field['inserted'] else str(value)
        if field['inserted']:      # the native audit row: data.fieldId is the field's secondaryId, data.field = {type, data}
            self._row('DOCUMENT_FIELD_INSERTED', recipientId=field['recipientId'], fieldId=field['secondaryId'],
                      field={'type': field['type'], 'data': value})
        if mode == 'commit_lose':
            raise SignError('sign_transport_error', uncertain=True)

    def uninsert(self, fid, kind):
        self._tick('uninsert')
        self.writes.append(('uninsert', fid))
        field = self._find(fid)
        field['inserted'], field['customText'] = False, ''

    def delete_field(self, fid):
        self._tick('delete_field')
        self.writes.append(('delete_field', fid))
        self.fields = [f for f in self.fields if f['id'] != fid]

    def complete(self, document_id):
        self._tick('complete')
        self.writes.append(('complete', document_id))
        mode = self._mode('complete')
        required = [f for f in self.fields if f['recipientId'] == 100 and f['fieldMeta'].get('required') and not f['inserted']]
        if mode == 'date_refuse':
            self._find('f-date')['inserted'] = True
            raise SignError('sign_http_400')
        if mode == 'refuse' or required:
            raise SignError('sign_http_400')
        if mode == 'lose':
            raise SignError('sign_transport_error', uncertain=True)
        if mode == 'crash_before':
            raise Crash()
        self._finish()
        if mode == 'commit_lose':
            raise SignError('sign_transport_error', uncertain=True)
        if mode == 'crash_after':
            raise Crash()

    def _finish(self):
        self._find('f-date')['inserted'] = True
        self.recipient_status = 'SIGNED'
        self._row('DOCUMENT_RECIPIENT_COMPLETED', recipientId=100)

    def writes_of(self, kind):
        return [w for w in self.writes if w[0] == kind]


@pytest.fixture
def dw(world, monkeypatch):  # noqa: F811
    world.settings.BOARD_SIGN_BOARDS['fixture']['delegation_enabled'] = True
    world.settings.SIGN_DELEGATION_CERTIFICATE = CERT_SETTING
    world.settings.SIGN_FROM_EMAIL = 'sign@example.test'
    world.settings.EMAIL_BACKEND = 'django.core.mail.backends.locmem.EmailBackend'
    world.settings.FLEET_PROXY_KEY_FILE = '/nonexistent'
    world.fake = FakeNative(world)
    monkeypatch.setattr(sign_for, 'fetch_snapshot', lambda access: (assert_unlocked(), world.fake.envelope())[1])
    monkeypatch.setattr(sign_for, 'page_size', lambda workflow, page: (assert_unlocked(), (612.0, 792.0))[1])
    monkeypatch.setattr(sign_for, 'source_page_count', lambda workflow: 2)
    return world


def assert_unlocked():
    assert not sign_for.holding_lock(), 'native read while a database lock is held'


def url(dw, slot=DAN, request=None):
    request = request or dw.req
    return f'{PREFIX}/requests/{request.pk}/signers/{dw.slots[slot].pk}/sign-for'


def panel(dw, login=BECKI):
    return get(url(dw), login=login)


def sign(dw, login=BECKI, values=None, key=None, hash_=None, **over):
    hash_ = hash_ or (panel(dw, login).data.get('disclosure') or {}).get('hash') or 'f' * 64
    body = {'values': values if values is not None else {'f-title': 'Head of Ops'}, 'disclosure_hash': hash_,
            'pages_viewed': [1, 2], 'client': {'ip': '100.64.0.7', 'user_agent': 'Fixture/1'},
            'idempotency_key': key or uuid.uuid4().hex, **over}
    return post(url(dw), body, login=login)


def grant_to_becki(dw, **body):
    r = give(delegate=BECKI, login=DAN, **body)
    assert r.status_code == 201, r.data
    return SigningGrant.objects.get(public_id=r.data['public_id'])


def run(dw, op=None):
    op = op or DelegatedSigning.objects.get()
    for _ in range(12):
        op = sign_for.advance(op, dw.fake)
        if op.state in ('signed', 'failed', 'terminal', 'paused', 'fenced'):
            break
    return op


def signed_op(dw):
    grant_to_becki(dw)
    assert sign(dw).status_code == 202
    return run(dw)


# ================================================================ authority

@pytest.mark.parametrize('via', ['service:fixture-agent', 'dev', 'cloudflare_access', ''])
def test_agent_and_service_cannot_call_sign_for(dw, via):
    grant_to_becki(dw)
    hash_ = panel(dw).data['disclosure']['hash']
    body = {'values': {}, 'disclosure_hash': hash_, 'idempotency_key': 'k'}
    assert post(url(dw), body, login=BECKI, via=via).status_code == 403
    assert get(url(dw), login=BECKI, via=via).status_code == 403
    assert post(url(dw), body, login='visitor@example.test').status_code == 403      # no enabled binding
    jwt = str(RefreshToken.for_user(dw.users['becki']).access_token)
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION='Bearer ' + jwt)
    assert client.post(url(dw), body, format='json').status_code in (401, 403)
    raw, prefix, hashed = generate_raw_api_key()
    APIKey.objects.create(user=dw.users['becki'], name='Fixture agent', prefix=prefix, hashed_key=hashed, tier='full_access')
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION='Bearer ' + raw)
    assert client.post(url(dw), body, format='json').status_code in (401, 403)
    assert DelegatedSigning.objects.count() == 0 and dw.fake.writes == []


def test_grants_are_not_transitive(dw):
    grant_to_becki(dw)
    assert give(delegate=IVY, login=BECKI).status_code == 201          # becki can give her OWN authority only
    r = sign(dw, login=IVY, hash_='f' * 64)
    assert r.status_code == 409 and r.data['code'] == 'no_grant'
    assert panel(dw, IVY).data['blocked']['code'] == 'no_grant' and panel(dw, IVY).data['fields'] == []
    assert DelegatedSigning.objects.count() == 0 and dw.fake.writes == []


def test_principal_and_grant_are_never_request_inputs(dw):
    grant_to_becki(dw)
    for extra in ({'principal': IVY}, {'grant': 'DG-AAAAAAAA'}, {'delegate_login': IVY}):
        assert sign(dw, **extra).status_code == 422
    assert DelegatedSigning.objects.count() == 0


def test_delegate_signs_principals_typed_name_only(dw):
    grant_to_becki(dw)
    r = sign(dw, values={'f-sig': 'Becki Brown'})                       # a delegate cannot choose the signature
    assert r.status_code == 422 and r.data['reason'] == 'values_invalid'
    assert sign(dw).status_code == 202
    plan = DelegatedSigning.objects.get().plan
    sig = next(f for f in plan['fields'] if f['id'] == 'f-sig')
    assert sig['value'] == 'Dan' and plan['mark_text'] == 'Signed for Dan by Becki (authorized)'
    assert not any(f['type'] == 'DATE' for f in plan['fields'])


# ================================================================ decision and grant checks

def test_revoke_before_decision_denies_with_no_sign_write(dw):
    grant = grant_to_becki(dw)
    hash_ = panel(dw).data['disclosure']['hash']
    assert post(f'{GRANTS}/{grant.pk}/revoke', {}, login=DAN).status_code == 200
    r = sign(dw, hash_=hash_)
    assert r.status_code == 409 and r.data['code'] == 'revoked'
    assert DelegatedSigning.objects.count() == 0 and dw.fake.writes == []


def test_expired_and_binding_changed_grants_deny(dw):
    grant = grant_to_becki(dw)
    hash_ = panel(dw).data['disclosure']['hash']
    SigningGrant.objects.filter(pk=grant.pk).update(expires_at=timezone.now() - timedelta(seconds=1))
    assert sign(dw, hash_=hash_).data['code'] == 'expired'
    grant2 = grant_to_becki(dw)
    from dealroom_sign.bindings import update_binding
    update_binding('fixture', BECKI, enabled=False)
    update_binding('fixture', BECKI, enabled=True)                      # re-enabling never revives
    assert sign(dw, hash_=hash_).status_code in (403, 409)
    assert models.SigningGrant.objects.get(pk=grant2.pk).revoked_reason == 'binding_changed'
    assert dw.fake.writes == []


def test_revoke_after_decision_records_order_completion_stands(dw):
    grant = grant_to_becki(dw)
    assert sign(dw).status_code == 202
    op = DelegatedSigning.objects.get()
    assert post(f'{GRANTS}/{grant.pk}/revoke', {}, login=DAN).status_code == 200
    op = run(dw, op)
    assert op.state == 'signed'
    grant.refresh_from_db()
    assert timezone.datetime.fromisoformat(op.decision['decided_at']) < grant.revoked_at
    assert op.decision['allowed'] is True


def test_no_native_write_before_decision(dw):
    grant_to_becki(dw)
    assert sign(dw).status_code == 202
    op = DelegatedSigning.objects.get()
    assert op.state == 'decided' and dw.fake.writes == []               # the web request only decides
    assert op.decision['allowed'] and op.decision['grant_public_id'] == op.grant.public_id


def test_pinned_one_off_not_replaced_by_standing(dw):
    standing = grant_to_becki(dw)
    one_off = give(delegate=BECKI, login=DAN, scope_kind='request', request_id=str(dw.req.pk),
                   signer_id=str(dw.slots[DAN].pk))
    assert one_off.status_code == 201
    one_off = SigningGrant.objects.get(public_id=one_off.data['public_id'])
    assert sign(dw).status_code == 202
    op = DelegatedSigning.objects.get()
    assert op.grant == one_off                                            # most specific, pinned
    post(f'{GRANTS}/{one_off.pk}/revoke', {}, login=DAN)
    op = run(dw, op)
    assert op.state == 'signed' and op.grant == one_off and standing.revoked_at is None


def test_no_http_inside_db_lock(dw):
    grant_to_becki(dw)
    assert sign(dw).status_code == 202      # FakeNative and fetch_snapshot assert `not holding_lock()`
    run(dw)
    assert dw.fake.seq > 5


def test_idempotent_replay_returns_same_operation(dw):
    grant_to_becki(dw)
    hash_ = panel(dw).data['disclosure']['hash']
    first = sign(dw, key='same', hash_=hash_)
    second = sign(dw, key='same', hash_=hash_)
    assert first.status_code == second.status_code == 202 and first.data['op_id'] == second.data['op_id']
    assert DelegatedSigning.objects.count() == 1


def test_changed_disclosure_hash_is_refused(dw):
    grant_to_becki(dw)
    r = sign(dw, hash_='0' * 64)
    assert r.status_code == 422 and r.data['reason'] == 'disclosure_changed'


# ================================================================ principal and fence

def test_principal_write_blocked_while_op_active(dw):
    grant_to_becki(dw)
    sign(dw)
    access = dw.slots[DAN]
    with pytest.raises(sign_for.DelegationBusy) as busy:
        sign_for.guard_principal_write(access)
    assert busy.value.delegate_name == 'Becki'
    access.refresh_from_db()
    assert access.principal_write_at is None


def test_principal_recent_write_blocks_sign_for(dw):
    grant_to_becki(dw)
    access = dw.slots[DAN]
    sign_for.guard_principal_write(access)                               # the principal wrote just now
    r = sign(dw)
    assert r.status_code == 409 and r.data['code'] == 'principal_active'
    models.SignerAccess.objects.filter(pk=access.pk).update(principal_write_at=timezone.now() - timedelta(minutes=16))
    assert sign(dw).status_code == 202


def test_principal_inserted_field_blocks_and_is_never_cleared(dw):
    grant_to_becki(dw)
    dw.fake._find('f-title')['inserted'] = True
    r = sign(dw)
    assert r.status_code == 409 and r.data['code'] == 'principal_active'
    assert 'started signing this themselves' in r.data['reason']
    assert dw.fake.writes == [] and dw.fake._find('f-title')['inserted'] is True


def test_not_your_turn_and_busy_slot(dw):
    grant_to_becki(dw)
    sign(dw)
    r = sign(dw)
    assert r.status_code == 409 and r.data['code'] == 'slot_busy'


# ================================================================ native rules (name, types, geometry)

@pytest.mark.parametrize('change', ['name', 'typed', 'board_off', 'unprovisioned'])
def test_name_mismatch_or_typed_disabled_not_delegable(dw, change):
    grant_to_becki(dw)
    if change == 'name':
        dw.fake.name = 'Daniel Other'
    elif change == 'typed':
        dw.fake.typed = False
    elif change == 'board_off':
        dw.settings.BOARD_SIGN_BOARDS['fixture']['delegation_enabled'] = False
    else:
        dw.settings.SIGN_DELEGATION_CERTIFICATE = {'include_signing_certificate': True, 'playwright_pdf': True}
    blocked = panel(dw).data['blocked']
    assert blocked['code'] == 'not_delegable' and blocked['reason']
    r = sign(dw, hash_='f' * 64)
    assert r.status_code == 409 and r.data['code'] == 'not_delegable'
    assert dw.fake.writes == [] and DelegatedSigning.objects.count() == 0


def test_unsupported_field_types_not_delegable(dw):
    grant_to_becki(dw)
    dw.fake.fields.append(dw.fake.field('f-box', 'CHECKBOX', 10, 80, 5, 3))
    assert panel(dw).data['blocked']['code'] == 'not_delegable'
    assert sign(dw, hash_='f' * 64).data['code'] == 'not_delegable'


def test_mark_fits_at_8pt_or_blocked(dw):
    grant_to_becki(dw)
    assert panel(dw).data['blocked'] is None
    dw.fake.fields.append(dw.fake.field('f-near', 'TEXT', 10, 55.3, 30, 3))      # sits where the mark would go
    blocked = panel(dw).data['blocked']
    assert blocked['code'] == 'mark_no_room' and "leave a line under Dan's signature" in blocked['reason']
    assert sign(dw).data['code'] == 'mark_no_room' and dw.fake.writes == []
    dw.fake.fields.pop()
    dw.fake.name = 'Dan'
    dw.users['dan'].name = 'Dan ' + 'Verylongname ' * 10
    dw.users['dan'].save()
    assert panel(dw).data['blocked'] is None or panel(dw).data['blocked']['code'] in ('not_delegable', 'mark_no_room')
    assert sign(dw).status_code == 409


def test_mark_geometry_is_under_the_signature(dw):
    sig = dw.fake.fields[0]
    box = sign_for.mark_geometry(sig, dw.fake.fields, 'Signed for Dan by Becki (authorized)', {1: (612.0, 792.0)})
    assert box == [10.0, 55.3, 30.0, 2.0]


# ================================================================ the operation and its recovery

def test_signed_lifecycle_in_order_marks_first(dw):
    op = signed_op(dw)
    assert op.state == 'signed' and op.completion_audit_id
    names = [w[0] for w in dw.fake.writes]
    assert names[0] == 'create_marks' and names[-1] == 'complete'
    first_inserts = [w[1] for w in dw.fake.writes if w[0] == 'sign_field']
    mark_ids = [f['id'] for f in dw.fake.fields if f['id'].startswith('m')]
    assert first_inserts[0] in mark_ids                                     # the mark text goes in first
    assert next(f for f in dw.fake.fields if f['id'] == 'f-sig')['inserted']
    assert next(f for f in dw.fake.fields if f['id'] == 'f-title')['customText'] == 'Head of Ops'
    assert not next(f for f in dw.fake.fields if f['id'] == 'f-other')['inserted']
    assert GrantEventKinds(op) >= {'created', 'used'}
    assert {'signer.delegate_signed_for', 'signer.delegated_completed', 'signer.delegate_review_viewed'} <= set(
        ObservedSignEvent.objects.values_list('kind', flat=True))


def GrantEventKinds(op):
    return set(models.GrantEvent.objects.filter(grant=op.grant).values_list('kind', flat=True))


def test_lost_create_response_found_by_label(dw):
    grant_to_becki(dw)
    sign(dw)
    dw.fake.fail['create_marks'] = 'commit_lose'
    op = run(dw)
    assert op.state == 'signed' and len(dw.fake.writes_of('create_marks')) == 1


def test_absent_create_readback_never_resends_and_fences(dw):
    grant_to_becki(dw)
    sign(dw)
    dw.fake.fail['create_marks'] = 'lose'
    op = run(dw)
    assert op.state == 'fenced' and op.error == 'create_unconfirmed'
    for _ in range(3):                                                     # later cycles never re-send creation
        op = sign_for.advance(op, dw.fake)
    assert op.state == 'fenced' and len(dw.fake.writes_of('create_marks')) == 1


def test_ambiguous_field_write_never_resent_confirmed_by_audit_row(dw):
    grant_to_becki(dw)
    sign(dw)
    dw.fake.fail['sign_field:f-sig'] = 'commit_lose'                       # the typed signature is applied, reply lost
    op = run(dw)
    assert op.state == 'signed'
    assert len(dw.fake.writes_of('sign_field')) == len({w[1] for w in dw.fake.writes_of('sign_field')})


def test_ambiguous_field_write_without_evidence_fences(dw):
    grant_to_becki(dw)
    sign(dw)
    dw.fake.fail['sign_field:f-sig'] = 'lose'                              # not applied, and no way to know
    op = run(dw)
    assert op.state == 'fenced' and op.error == 'write_unconfirmed'
    before = len(dw.fake.writes)
    sign_for.advance(op, dw.fake)
    assert len(dw.fake.writes) == before and len([w for w in dw.fake.writes if w[:2] == ('sign_field', 'f-sig')]) == 1


def test_finish_refusal_after_date_autoinsert_compensates(dw):
    grant_to_becki(dw)
    sign(dw)
    dw.fake.fail['complete'] = 'date_refuse'
    op = run(dw)
    assert op.state == 'failed' and op.error == 'sign_http_400'
    assert not any(f['inserted'] for f in dw.fake.fields if f['recipientId'] == 100)       # DATE cleared too
    assert not any(f['fieldMeta'].get('label', '').startswith(sign_for.MARK_LABEL) for f in dw.fake.fields)
    assert dw.fake.recipient_status == 'NOT_SIGNED'
    assert sign(dw).status_code == 202                                     # the principal's slot is usable again


def test_ambiguous_completion_stays_fenced_until_signed(dw):
    grant_to_becki(dw)
    sign(dw)
    dw.fake.fail['complete'] = 'lose'
    op = run(dw)
    assert op.state == 'fenced' and op.error == 'completion_unconfirmed'
    assert sign_for.advance(op, dw.fake).state == 'fenced'
    assert len(dw.fake.writes_of('complete')) == 1                          # never re-sent


def test_crash_after_native_commit_resolves_signed(dw):
    grant_to_becki(dw)
    sign(dw)
    dw.fake.fail['complete'] = 'commit_lose'
    op = run(dw)
    assert op.state == 'signed' and len(dw.fake.writes_of('complete')) == 1
    # a crash between the native commit and the journal write: the row is stale, the slot is signed
    DelegatedSigning.objects.filter(pk=op.pk).update(state='completing', completion_audit_id='')
    assert sign_for.advance(DelegatedSigning.objects.get(pk=op.pk), dw.fake).state == 'signed'
    assert len(dw.fake.writes_of('complete')) == 1


def test_fenced_slot_exits_only_by_void(dw):
    grant_to_becki(dw)
    sign(dw)
    dw.fake.fail['complete'] = 'lose'
    op = run(dw)
    assert op.state == 'fenced'
    r = sign(dw)
    assert r.status_code == 409 and r.data['code'] == 'slot_busy'
    DelegatedSigning.objects.filter(pk=op.pk).update(fenced_at=timezone.now() - timedelta(minutes=16))
    assert sign_for.op_view(DelegatedSigning.objects.get(pk=op.pk))['needs_attention'] is True
    assert not hasattr(sign_for, 'release') and not hasattr(sign_for, 'release_fence')
    voided, reason = sign_for.void_workflow(dw.slots[DAN].workflow)
    assert voided is True and models.Workflow.objects.get(pk=dw.slots[DAN].workflow_id).voided_at


def test_expiry_after_mark_pauses_and_slot_stays_refused(dw):
    grant_to_becki(dw)
    sign(dw)
    dw.fake.fail['sign_field:f-sig'] = 'lose'
    assert run(dw).state == 'fenced'                                       # marks and some fields are staged
    models.SignerAccess.objects.filter(pk=dw.slots[DAN].pk).update(signing_expires_at=timezone.now() - timedelta(seconds=1))
    op = sign_for.advance(DelegatedSigning.objects.get(), dw.fake)
    assert op.state == 'paused'
    assert sign_for.advance(op, dw.fake).state == 'paused'
    with pytest.raises(sign_for.DelegationBusy):
        sign_for.guard_principal_write(models.SignerAccess.objects.get(pk=dw.slots[DAN].pk))


def test_decline_during_op_goes_terminal(dw):
    grant_to_becki(dw)
    sign(dw)
    dw.fake.status = 'REJECTED'
    op = sign_for.advance(DelegatedSigning.objects.get(), dw.fake)
    assert op.state == 'terminal' and not dw.fake.writes
    assert 'signer.delegation_terminal' in ObservedSignEvent.objects.values_list('kind', flat=True)


def test_single_dispatcher_no_web_and_sweep_race(dw):
    grant_to_becki(dw)
    sign(dw)
    assert dw.fake.writes == []                                             # the web request never writes natively
    src = lambda name: (PACKAGE / name).read_text()
    for name in ('views.py', 'workflows.py', 'recipient_proxy.py', 'webhooks.py', 'tasks.py'):
        assert 'sign_for.advance' not in src(name) and 'run_once' not in src(name) and 'NativeGateway' not in src(name)
    writers = [p.name for p in PACKAGE.glob('*.py') if re.search(r'DelegatedSigning\.objects\.(create|filter\([^)]*\)\.update)', p.read_text())]
    assert writers == ['sign_for.py']
    assert 'sign_for.run_once()' in (PACKAGE / 'management/commands/run_sign_for_dispatcher.py').read_text()


# ================================================================ fence on reads

def test_partial_and_interim_audit_exports_held_during_op(dw):
    grant_to_becki(dw)
    assert exports.delegation_marker(dw.req, 'partial') == (0, False)
    sign(dw)
    for kind in ('partial', 'audit'):
        with pytest.raises(exports.SnapshotChanged):
            exports.resolve_artifact(dw.req, kind, fresh=True)
    assert exports.delegation_marker(dw.req, 'original') is None
    run(dw)
    assert exports.delegation_marker(dw.req, 'partial') is not None         # signed: no longer fenced


class MidReadClient:
    """Stands in for Documenso during resolve_artifact; `during` runs inside the native read window."""
    def __init__(self, dw, during):
        self.dw, self.during = dw, during

    def __call__(self, credential):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def get(self, envelope_id):
        return self.dw.fake.envelope()

    def item_pdf(self, item_id, version):
        return PDF

    def audit(self, envelope_id):
        return {'data': []}

    def audit_pdf(self, envelope_id):
        self.during()
        return PDF


def make_pdf():
    from reportlab.pdfgen import canvas
    buf = io.BytesIO()
    c = canvas.Canvas(buf)
    c.drawString(72, 700, 'Fixture agreement')
    c.save()
    return buf.getvalue()


PDF = make_pdf()


def test_interim_export_and_page_paused_mid_read_rechecked(dw):
    from dealroom_sign.validation import digest
    models.Workflow.objects.filter(pk=dw.req.workflow_id).update(source_sha256=digest(PDF))
    dw.req.refresh_from_db()
    row = models.SignatureRequest.objects.select_related('workflow__source_version', 'workflow__owner').get(pk=dw.req.pk)
    # (a) a decision commits on this slot between the initial check and the native read
    grant_to_becki(dw)
    with patch.object(exports, 'Documenso', MidReadClient(dw, lambda: sign(dw))), pytest.raises(exports.SnapshotChanged):
        exports.resolve_artifact(row, 'audit', fresh=True)
    assert DelegatedSigning.objects.count() == 1
    DelegatedSigning.objects.all().delete()
    models.SignatureRequest.objects.filter(pk=row.pk).update(delegation_revision=0)
    # (b) an older-ID op on ANOTHER slot commits, stages and finishes inside the window: the counter is request-wide
    def other_slot():
        # a real DelegatedSigning on ANOTHER slot of this request is decided, staged and signed through the module's
        # own journal writer (each state change bumps the request-wide revision)
        op = DelegatedSigning.objects.create(access=dw.slots['outside@example.test'], grant=SigningGrant.objects.get(),
            delegate=dw.b['becki'], access_generation=1, state='decided', plan={'principal': 'Outside'},
            decision={'allowed': True}, idempotency_key='older-id-other-slot')
        sign_for._set(op, state='staging')
        sign_for._set(op, state='signed')
    with patch.object(exports, 'Documenso', MidReadClient(dw, other_slot)), pytest.raises(exports.SnapshotChanged):
        exports.resolve_artifact(row, 'audit', fresh=True)
    # (c) nothing changes: the read goes through to the save step (stops there only because no storage exists here)
    with patch.object(exports, 'Documenso', MidReadClient(dw, lambda: None)), \
            patch.object(exports, 'snapshot_version', side_effect=RuntimeError('reached save')), \
            pytest.raises(RuntimeError, match='reached save'):
        exports.resolve_artifact(row, 'audit', fresh=True)


# ================================================================ publication gate

def completed_envelope(dw):
    dw.fake.recipient_status = 'SIGNED'
    return dw.fake.envelope()


class GateClient:
    def __init__(self, dw):
        self.dw = dw

    def audit(self, envelope_id):
        return {'data': list(self.dw.fake.audit_rows)}

    def get(self, envelope_id):
        return self.dw.fake.envelope()


def test_completed_webhook_before_sign_response_holds_publication_until_resolved(dw):
    grant_to_becki(dw)
    sign(dw)
    dw.fake.fail['complete'] = 'lose'
    assert run(dw).state == 'fenced'                                       # the Finish response never arrived
    dw.fake._finish()                                                      # native COMPLETED lands first
    envelope = completed_envelope(dw)
    work = dw.slots[DAN].workflow
    facts = ObservedSignEvent.objects.count()
    with pytest.raises(SignError) as held:
        workflows.reconcile(work, GateClient(dw), envelope)
    assert held.value.code == 'delegation_unresolved'
    assert ObservedSignEvent.objects.count() == facts and models.Workflow.objects.get(pk=work.pk).state != 'done'
    assert sign_for.advance(DelegatedSigning.objects.get(), dw.fake).state == 'signed'
    sign_for.gate(work, completed_envelope(dw))                            # resolved: the gate opens


def test_done_fast_path_cannot_skip_gate(dw):
    grant_to_becki(dw)
    sign(dw)
    work = dw.slots[DAN].workflow
    models.Workflow.objects.filter(pk=work.pk).update(state='done')
    work.refresh_from_db()
    dw.fake._finish()
    with pytest.raises(SignError) as held:
        workflows.reconcile(work, GateClient(dw), completed_envelope(dw))
    assert held.value.code == 'delegation_unresolved'


def test_publication_first_then_void_returns_completed(dw):
    op = signed_op(dw)
    work = models.Workflow.objects.get(pk=op.access.workflow_id)
    models.Workflow.objects.filter(pk=work.pk).update(state='done')
    assert sign_for.void_workflow(work) == (False, 'already_signed')
    assert models.Workflow.objects.get(pk=work.pk).voided_at is None


def test_late_completion_after_void_never_published(dw):
    signed_op(dw)
    work = dw.slots[DAN].workflow
    assert sign_for.void_workflow(work) == (True, '')
    work.refresh_from_db()
    with pytest.raises(SignError) as held:
        sign_for.gate(work, completed_envelope(dw))
    assert held.value.code == 'completed_after_void'
    assert 'completed_after_void' in (PACKAGE / 'workflows.py').read_text()


def test_publication_transaction_rechecks_void_under_lock(dw):
    work = dw.slots[DAN].workflow
    text = (PACKAGE / 'workflows.py').read_text()
    final_tx = text[text.index("locked = Workflow.objects.select_for_update().get(pk=workflow.pk)\n        if locked.state == 'done':"):]
    assert "if staged and locked.voided_at" in final_tx.split('workflow.source_status = status')[0]


# ================================================================ marks and facts

def test_self_sign_slot_without_marks_passes(dw):
    sign_for.validate_marks(dw.slots[DAN].workflow, dw.fake.envelope())
    dw.fake._find('f-sig')['inserted'] = True
    sign_for.gate(dw.slots[DAN].workflow, dw.fake.envelope())          # ordinary self-signing: no delegation anywhere


def test_mark_moved_or_altered_quarantines(dw):
    op = signed_op(dw)
    work = dw.slots[DAN].workflow
    envelope = completed_envelope(dw)
    sign_for.gate(work, envelope)
    mark = next(f for f in envelope['fields'] if f['fieldMeta'].get('label', '').startswith(sign_for.MARK_LABEL))
    for mutate in (lambda f: f.update(positionY=f['positionY'] + 5), lambda f: f.update(customText='Signed for Dan by Mallory (authorized)'),
                   lambda f: f.update(recipientId=101), lambda f: f['fieldMeta'].update(label=f['fieldMeta']['label'].replace('Becki', 'Mallory'))):
        broken = json.loads(json.dumps(envelope))
        mutate(next(f for f in broken['fields'] if f['id'] == mark['id']))
        with pytest.raises(SignError) as err:
            sign_for.validate_marks(work, broken)
        assert err.value.code == 'delegation_mark_mismatch'
    stray = json.loads(json.dumps(envelope))
    stray['fields'].append(dict(mark, id='stray', fieldMeta=dict(mark['fieldMeta'], label=sign_for.MARK_LABEL + ' {"delegation":"nope"}')))
    with pytest.raises(SignError):
        sign_for.validate_marks(work, stray)
    assert 'delegation_mark_mismatch' in (PACKAGE / 'workflows.py').read_text()


def test_delegation_facts_absent_from_activity_api_two_boards(dw):
    before = list(Activity.objects.values_list('event_type', flat=True))
    signed_op(dw)
    kinds = set(Activity.objects.values_list('event_type', flat=True))
    assert not any('delegat' in k for k in kinds) and all('delegat' not in str(a.data) for a in Activity.objects.all())
    assert set(Activity.objects.values_list('event_type', flat=True)) - set(before) <= set()
    facts = ObservedSignEvent.objects.filter(workflow=dw.slots[DAN].workflow, kind__startswith='signer.deleg')
    assert facts.count() >= 3
    assert not ObservedSignEvent.objects.filter(workflow=dw.slots_other[DAN].workflow).exists()


def test_audit_endpoint_lists_delegated_signings_by_scope(dw):
    signed_op(dw)
    own = get(f'{PREFIX}/delegation/audit', login=DAN).data
    assert [s['state'] for s in own['delegated_signings']] == ['signed'] and own['delegated_signings'][0]['delegate'] == 'Becki'
    assert get(f'{PREFIX}/delegation/audit', login=IVY).data['delegated_signings'] == []
    assert len(get(f'{PREFIX}/delegation/audit', login='mgr@example.test').data['delegated_signings']) == 1


# ================================================================ reserved wording

def rpc(dw, value, field='f-title', name='envelope.field.sign'):
    body = json.dumps({'json': {'token': 'tok', 'fieldId': field, 'fieldValue': value}})
    request = RequestFactory().post('/api/trpc/' + name, data=body, content_type='application/json')
    return recipient_proxy.authorize_rpc(request, dw.slots[DAN], dw.fake.envelope())


@pytest.mark.parametrize('text', ['Signed for Dan Whaley by Becki Brown (authorized)', 'signed  FOR x by y ( Authorised )',
                                  'fleet-delegation-v1 {}', 'SIGNED FOR Dan\nby Ivy (authorized)', 'Ｓigned for A by B (authorized)'])
@pytest.mark.parametrize('kind', ['text', 'name', 'initials', 'signature'])
def test_outside_signer_cannot_type_mark_wording(dw, text, kind):
    with pytest.raises(SignError) as err:
        rpc(dw, {'type': kind, 'value': text})
    assert err.value.code == 'reserved_wording'


def test_ordinary_values_and_unmanaged_requests_are_unaffected(dw):
    assert rpc(dw, {'type': 'text', 'value': 'Head of Ops'}) == ['envelope.field.sign']
    assert rpc(dw, {'type': 'signature', 'value': 'data:image/png;base64,AAAA', 'isBase64': True}) == ['envelope.field.sign']
    models.SignatureRequest.objects.filter(pk=dw.req.pk).update(board_id='unmanaged')
    dw.slots[DAN].refresh_from_db()
    dw.slots[DAN].request.refresh_from_db()
    assert rpc(dw, {'type': 'text', 'value': 'Signed for A by B (authorized)'})


def test_browser_session_can_never_write_a_mark_field(dw):
    signed_op(dw)
    mark = next(f for f in dw.fake.fields if f['fieldMeta'].get('label', '').startswith(sign_for.MARK_LABEL))
    for name in ('envelope.field.sign', 'field.removeSignedFieldWithToken'):
        payload = {'type': 'text', 'value': 'x'} if name == 'envelope.field.sign' else None
        body = {'token': 'tok', 'fieldId': mark['id'], **({'fieldValue': payload} if payload else {})}
        request = RequestFactory().post('/api/trpc/' + name, data=json.dumps({'json': body}), content_type='application/json')
        with pytest.raises(SignError):
            recipient_proxy.authorize_rpc(request, dw.slots[DAN], dw.fake.envelope())


def test_delegate_text_values_reject_mark_wording(dw):
    grant_to_becki(dw)
    for text in ('Signed for Dan by Becki (authorized)', 'x fleet-delegation-v1'):
        r = sign(dw, values={'f-title': text})
        assert r.status_code == 422 and r.data['reason'] == 'reserved_wording'
    assert sign(dw, values={}).data['reason'] == 'value_required'
    assert DelegatedSigning.objects.count() == 0


def test_signature_styles_use_the_same_reserved_wording_check():
    # The Sign fork's first-party style code (packages/fleet-ui, an excluded directory) carries the same rule;
    # this test pins the shared vectors so both sides agree.
    vectors = json.loads((PACKAGE / 'tests/fixtures/reserved_wording_vectors.json').read_text())
    for text in vectors['reserved']:
        assert sign_for.reserved_wording(text), text
    for text in vectors['ordinary']:
        assert not sign_for.reserved_wording(text), text


# ================================================================ certificate checks

def pdf_pages(pages):
    """pages: [((width, height), [(x, y, text), ...]), ...]"""
    from reportlab.pdfgen import canvas
    buf = io.BytesIO()
    c = canvas.Canvas(buf)
    for size, items in pages:
        c.setPageSize(size)
        c.setFont('Helvetica', 8)
        for x, y, text in items:
            c.drawString(x, y, text)
        c.showPage()
    c.save()
    return buf.getvalue()


WIDE = (2400, 400)


def cert_items(dw, op, sha=None, email=DAN):
    return [(10, 380, 'Certificate of Completion'), (10, 360, f'Dan {email}'), (10, 340, sign_for.certificate_line(op)),
            (10, 320, sign_for.hash_line(sha or dw.slots[DAN].workflow.source_sha256))]


def mark_item(op, *, page_h=792.0, page_w=612.0, dx=0.0, dy=0.0):
    x, y, w, h = op.plan['marks'][0]['box']
    return (page_w * x / 100 + 2 + dx, page_h * (1 - (y + h / 2) / 100) + dy, op.plan['mark_text'])


def sealed_pdf(dw, op, **over):
    return pdf_pages([((612, 792), [mark_item(op, **over)]), ((612, 792), [(72, 700, 'page two')]),
                      (WIDE, cert_items(dw, op))])


def test_certificate_checked_standalone_and_embedded(dw):
    op = signed_op(dw)
    work = dw.slots[DAN].workflow
    good = pdf_pages([(WIDE, cert_items(dw, op))])
    sign_for.check_certificate(work, good, sealed_pdf(dw, op))
    sign_for.check_certificate(work, good)                                   # standalone only
    with pytest.raises(SignError) as err:                                  # embedded certificate pages are missing
        sign_for.check_certificate(work, good, pdf_pages([((612, 792), [mark_item(op)]), ((612, 792), [(72, 700, 'two')])]))
    assert err.value.code == 'delegation_certificate_mismatch'
    with pytest.raises(SignError):                                          # no delegate line at all
        sign_for.check_certificate(work, pdf_pages([(WIDE, [(10, 380, sign_for.hash_line(work.source_sha256))])]), sealed_pdf(dw, op))
    with pytest.raises(SignError):                                          # standalone lacks the hash line
        sign_for.check_certificate(work, pdf_pages([(WIDE, cert_items(dw, op)[:3])]))


def test_post_seal_check_binds_mark_position_and_recipient_row(dw):
    op = signed_op(dw)
    work = dw.slots[DAN].workflow
    good = pdf_pages([(WIDE, cert_items(dw, op))])
    for bad in (sealed_pdf(dw, op, dy=60.0),                                # mark text outside its journaled box
                sealed_pdf(dw, op, dx=250.0),
                pdf_pages([((612, 792), [(72, 700, 'no mark')]), ((612, 792), [mark_item(op)]), (WIDE, cert_items(dw, op))]),   # on page 2
                pdf_pages([((612, 792), [mark_item(op)]), ((612, 792), []),
                           (WIDE, cert_items(dw, op, email='someone.else@example.test'))])):                                   # wrong recipient row
        with pytest.raises(SignError) as err:
            sign_for.check_certificate(work, good, bad)
        assert err.value.code == 'delegation_certificate_mismatch'
    # the delegate line printed on a source page does not count as an embedded certificate page
    on_source = pdf_pages([((612, 792), [mark_item(op)] + [(10, 700 - 14 * i, text) for i, (_, _, text) in enumerate(cert_items(dw, op))]),
                           ((612, 792), []), (WIDE, [(10, 380, 'Certificate of Completion')])])
    with pytest.raises(SignError):
        sign_for.check_certificate(work, good, on_source)


def test_document_hash_matches_source(dw):
    op = signed_op(dw)
    work = dw.slots[DAN].workflow
    with pytest.raises(SignError) as err:
        sign_for.check_certificate(work, pdf_pages([(WIDE, cert_items(dw, op, sha='0' * 64))]))
    assert err.value.code == 'delegation_certificate_mismatch'


def test_certificate_line_text(dw):
    op = signed_op(dw)
    line = sign_for.certificate_line(op)
    assert line.startswith('Signed by Becki (becki@example.test) for Dan — authorized delegate, grant DG-')
    assert '(All requests; granted ' in line and line.endswith(' by Dan)')
    assert sign_for.AUTH_LABEL == 'Board sign-in (Tailscale), authorized delegate'


# ================================================================ mail

def test_delegate_invite_and_copy_mime_have_no_slot_url_or_code(dw, mailoutbox):
    dw.settings.BOARD_SIGN_BOARDS['fixture']['public_url'] = 'https://board.example.test'
    grant_to_becki(dw)
    delegation_mail.on_slot_open(dw.slots[DAN], dw.req, dw.b['dan'], [dw.b['becki']])
    op = None
    delegation_mail.enqueue('delegate_copy', BECKI, 'k', {'principal': 'Dan', 'title': 'Mutual NDA', 'board': 'fixture',
                            'access': str(dw.slots[DAN].pk)})
    with patch('dealroom_sign.counterparty_mail.final_files', return_value=[('Mutual NDA — signed.pdf', PDF), ('Signing certificate.pdf', PDF)]):
        assert delegation_mail.drain() >= 3
    assert len(mailoutbox) >= 3
    from dealroom_sign.counterparty import alternate_code, capability
    world_settings = dw.settings
    world_settings.SIGN_CAPABILITY_KEY = 'fixture-capability-key'
    secrets = [capability(dw.slots[DAN]), alternate_code(dw.slots[DAN]), dw.slots[DAN].native_token]
    for message in mailoutbox:
        raw = message.message().as_string()
        assert 'https://board.example.test' in raw
        assert not any(s in raw for s in secrets) and '/s/' not in raw.replace('https://board.example.test', '')
    copies = [m for m in mailoutbox if m.attachments]
    assert len(copies) == 1 and [a[0] for a in copies[0].attachments][0].endswith('signed.pdf')


def test_grant_mail_is_deduplicated_and_copies_the_principal(dw, mailoutbox):
    grant = grant_to_becki(dw)
    assert DelegationEffect.objects.filter(kind='grant_created', target_email=BECKI).count() == 1
    delegation_mail.on_grant(grant, 'grant_created')
    assert DelegationEffect.objects.filter(kind='grant_created').count() == 1
    delegation_mail.drain()
    assert mailoutbox[0].to == [BECKI] and mailoutbox[0].cc == [DAN]


def test_completion_mail_to_principal_only_when_asked(dw):
    grant_to_becki(dw, notify_principal=False)
    run_after = sign(dw)
    run(dw)
    assert not DelegationEffect.objects.filter(kind='delegated_signed').exists()
    DelegatedSigning.objects.all().delete()
    SigningGrant.objects.all().update(notify_principal=True)
    models.SignerAccess.objects.filter(pk=dw.slots[DAN].pk).update(principal_write_at=None)
    for f in dw.fake.fields:
        f['inserted'] = False
    dw.fake.recipient_status = 'NOT_SIGNED'
    dw.fake.fields = [f for f in dw.fake.fields if not f['id'].startswith('m')]
    sign(dw)
    run(dw)
    assert DelegationEffect.objects.filter(kind='delegated_signed', target_email=DAN).count() == 1


# ================================================================ registry

def test_registry_tool_parity_sign_for():
    ops = {'dealroom_sign_DelegationSignForView_endpoint_get', 'dealroom_sign_DelegationSignForView_endpoint_post'}
    entries = json.loads((PACKAGE.parents[0] / 'dealroom/operations.json').read_text())
    tool_map = json.loads((PACKAGE / 'tool_map.json').read_text())
    for op in ops:
        assert entries[op]['human_only'] is True and tool_map[op] == 'human-only:not-agent-callable'
    mcp = json.loads((PACKAGE.parents[1] / 'mcp-server/coneshare_mcp/dealroom_tools.json').read_text())
    assert not any(t['operation_id'] in ops for t in mcp) and not any('sign-for' in json.dumps(t).lower() for t in mcp)


def test_only_sign_for_writes_delegated_signing_and_never_activity():
    text = (PACKAGE / 'sign_for.py').read_text()
    assert 'dealroom.activity' not in text and 'record_fact' not in text
    assert 'dealroom.activity' not in (PACKAGE / 'delegation_mail.py').read_text()


def test_requests_offer_sign_for_only_to_a_delegate_with_a_grant(dw):
    path = f'{PREFIX}/requests/{dw.req.pk}'
    assert get(path, login=BECKI).data['sign_for'] == []
    grant = grant_to_becki(dw)
    offer = get(path, login=BECKI).data['sign_for']
    assert offer == [{'signer_id': str(dw.slots[DAN].pk), 'principal': 'Dan', 'grant': grant.public_id}]
    assert get(path, login=IVY).data['sign_for'] == [] and get(path, login=DAN).data['sign_for'] == []
    assert get(path, login=BECKI, via='service:fixture-agent').status_code in (200, 403)
    listed = get(f'{PREFIX}/requests?board=fixture', login=BECKI).data
    rows = listed.get('items') or listed.get('results') or listed
    assert any(r['sign_for'] for r in rows if r['id'] == str(dw.req.pk))
    post(f'{GRANTS}/{grant.pk}/revoke', {}, login=DAN)
    assert get(path, login=BECKI).data['sign_for'] == []


def test_sign_for_view_checks_the_human_board_context_in_its_own_code():
    """Defence in depth: the registry's human-only gate and the view's own check are separate layers."""
    source = (PACKAGE / 'views.py').read_text()
    body = source[source.index('class DelegationSignForView'):]
    assert body.count('delegation.require_human_board(request)') >= 1
    assert "authentication_classes = [BoardProxyAuthentication]" in source[source.index('class DelegationView'):source.index('class DelegationGrantListView')]


def test_operation_total_deadline_fences_instead_of_continuing(dw):
    grant_to_becki(dw)
    sign(dw)
    dw.fake.fail['sign_field:f-sig'] = 'lose'
    assert run(dw).state == 'fenced'
    DelegatedSigning.objects.filter().update(state='staging', step='fields', error='',
                                             dispatched_at=timezone.now() - timedelta(seconds=sign_for.DEADLINE_SECONDS + 5))
    before = len(dw.fake.writes)
    op = sign_for.advance(DelegatedSigning.objects.get(), dw.fake)
    assert op.state == 'fenced' and op.error == 'deadline_exceeded' and len(dw.fake.writes) == before


def test_people_show_who_signed_for_whom_and_self_signing_shows_nothing(dw):
    path = f'{PREFIX}/requests/{dw.req.pk}'
    for login in (DAN, BECKI):
        assert not any('signed_by' in p for p in get(path, login=login).data['people'])
    signed_op(dw)
    models.Workflow.objects.filter(pk=dw.req.workflow_id).update(signer_projection=[
        {'id': '100', 'email': DAN, 'role': 'SIGNER', 'signingStatus': 'SIGNED', 'signedAt': timezone.now().isoformat()}])
    human = next(p for p in get(path, login=BECKI).data['people'] if p['email'] == DAN)
    assert human['signed_by'] == {'name': 'Becki', 'for': 'Dan', 'grant': DelegatedSigning.objects.get().decision['grant_public_id']}
    outsider = next(p for p in get(path, login=BECKI).data['people'] if p['email'] == 'outside@example.test')
    assert 'signed_by' not in outsider


# ================================================================ Gate 3 r1 regressions

def test_native_request_shapes_match_signs_schemas(dw):
    """`envelope.field.sign` takes a numeric fieldId and an upper-case FieldType (sign-envelope-field.types.ts);
    delete takes a numeric fieldId. The fake bypasses the gateway, so the serialized requests are checked here."""
    access = dw.slots[DAN]
    sent = []
    gateway = sign_for.NativeGateway(access)
    gateway._trpc = lambda name, payload: sent.append((name, payload))
    gateway.sign_field('12', 'SIGNATURE', 'Dan')
    gateway.sign_field('13', 'TEXT', 'Head of Ops')
    gateway.uninsert('14', 'DATE')
    gateway.uninsert('15', 'TEXT')
    gateway.complete(7)
    assert sent[0] == ('envelope.field.sign', {'token': 'tok', 'fieldId': 12, 'fieldValue': {'type': 'SIGNATURE', 'value': 'Dan'}})
    assert sent[1][1]['fieldValue'] == {'type': 'TEXT', 'value': 'Head of Ops'} and isinstance(sent[1][1]['fieldId'], int)
    assert sent[2][1]['fieldValue'] == {'type': 'DATE', 'value': False}
    assert sent[3][1]['fieldValue'] == {'type': 'TEXT', 'value': None}
    assert sent[4] == ('recipient.completeDocumentWithToken', {'token': 'tok', 'documentId': 7})
    posted = []

    class Client:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def request(self, method, path, **kw):
            posted.append((path, kw['json'])); return type('R', (), {'json': lambda s: {'data': [{'id': 5}]}})()
    gateway._client = lambda: Client()
    gateway.delete_field('21')
    gateway.create_marks([{'type': 'TEXT'}])
    assert posted[0] == ('envelope/field/delete', {'fieldId': 21}) and posted[1][0] == 'envelope/field/create-many'


@pytest.mark.parametrize('mode', ['crash_before', 'crash_after'])
def test_restart_after_finish_dispatch_reads_back_only(dw, mode):
    grant_to_becki(dw)
    sign(dw)
    dw.fake.fail['complete'] = mode
    with pytest.raises(Crash):
        sign_for.advance(DelegatedSigning.objects.get(), dw.fake)
    op = DelegatedSigning.objects.get()
    assert op.state == 'completing' and op.step == 'complete:dispatched'
    op = sign_for.advance(op, dw.fake)                                    # the restarted worker
    assert len(dw.fake.writes_of('complete')) == 1                          # Finish is never sent twice
    assert op.state == ('signed' if mode == 'crash_after' else 'fenced')


def test_restart_during_compensation_never_repeats_a_dispatched_native_call(dw):
    grant_to_becki(dw)
    sign(dw)
    dw.fake.fail['complete'] = 'date_refuse'
    original_delete = dw.fake.delete_field
    def crash_on_first_delete(fid):
        dw.fake.delete_field = original_delete
        raise Crash()
    dw.fake.delete_field = crash_on_first_delete
    with pytest.raises(Crash):
        sign_for.advance(DelegatedSigning.objects.get(), dw.fake)
    op = DelegatedSigning.objects.get()
    assert op.step == 'compensating' and op.error == 'sign_http_400'
    op = sign_for.advance(op, dw.fake)             # the delete was dispatched but its effect is not visible: never resent
    assert op.state == 'fenced' and op.error == 'compensation_unconfirmed'
    assert dw.fake.writes_of('delete_field') == []              # the restarted worker sent no second delete


def test_verification_checks_every_planned_value_not_just_which_fields(dw):
    grant_to_becki(dw)
    sign(dw)
    real = dw.fake.sign_field
    def tampered(fid, kind, value):
        real(fid, kind, value)
        if fid == 'f-title':                                                # a late principal write lands before verification
            dw.fake._find('f-title')['customText'] = 'Chief Wizard'
    dw.fake.sign_field = tampered
    op = run(dw)
    assert op.state == 'fenced' and op.error == 'verify_mismatch' and not dw.fake.writes_of('complete')


def test_signature_value_needs_its_bound_audit_row(dw):
    grant_to_becki(dw)
    sign(dw)
    real = dw.fake.sign_field
    def silent(fid, kind, value):
        real(fid, kind, value)
        if fid == 'f-sig':                                                  # an insert whose audit row names another recipient
            dw.fake.audit_rows[-1]['data']['recipientId'] = 101
    dw.fake.sign_field = silent
    assert run(dw).state == 'fenced'
    assert not dw.fake.writes_of('complete')


def test_late_visible_creation_resumes_without_resending(dw):
    grant_to_becki(dw)
    sign(dw)
    dw.fake.fail['create_marks'] = 'lose'
    op = run(dw)
    assert op.state == 'fenced' and op.error == 'create_unconfirmed'
    dw.fake.create_marks(sign_for._mark_specs(op))                          # the lost create committed after the recovery read
    for index, mark in enumerate(m for m in dw.fake.fields if m['id'].startswith('m')):
        mark['fieldMeta']['label'] = op.plan['marks'][index]['label']
    op = run(dw, DelegatedSigning.objects.get())
    assert op.state == 'signed' and len(dw.fake.writes_of('create_marks')) == 2   # 1 lost + 1 test-made; the worker sent only 1


def test_late_visible_insertion_resumes_without_resending(dw):
    grant_to_becki(dw)
    sign(dw)
    dw.fake.fail['sign_field:f-sig'] = 'lose'
    op = run(dw)
    assert op.state == 'fenced' and op.error == 'write_unconfirmed'
    sent = len(dw.fake.writes_of('sign_field'))
    field = dw.fake._find('f-sig'); field['inserted'] = True                  # it had committed after all
    dw.fake._row('DOCUMENT_FIELD_INSERTED', recipientId=100, fieldId=field['secondaryId'], field={'type': 'SIGNATURE', 'data': 'Dan'})
    op = run(dw, DelegatedSigning.objects.get())
    assert op.state == 'signed'
    assert [w for w in dw.fake.writes_of('sign_field') if w[1] == 'f-sig'] == [('sign_field', 'f-sig', 'Dan')]
    assert len(dw.fake.writes_of('sign_field')) >= sent


def test_one_fenced_operation_does_not_starve_the_dispatcher(dw):
    from dealroom_sign.tests.test_delegation_grants import make_request
    grant_to_becki(dw)
    sign(dw)
    dw.fake.fail['complete'] = 'lose'
    fenced = run(dw)
    assert fenced.state == 'fenced'
    req2, slots2 = make_request(dw, 'fixture', 'Second NDA', [DAN, 'outside@example.test'])
    other = FakeNative(dw)
    other.access, other.work = slots2[DAN], slots2[DAN].workflow
    other.work.item_ids = ['item']
    dw.slots_second = slots2
    original = sign_for.fetch_snapshot
    sign_for.fetch_snapshot = lambda access: (other if access.pk == slots2[DAN].pk else dw.fake).envelope()
    try:
        r = post(f'{PREFIX}/requests/{req2.pk}/signers/{slots2[DAN].pk}/sign-for', {
            'values': {'f-title': 'Head of Ops'}, 'disclosure_hash': get(f'{PREFIX}/requests/{req2.pk}/signers/{slots2[DAN].pk}/sign-for', login=BECKI).data['disclosure']['hash'],
            'client': {}, 'idempotency_key': 'second'}, login=BECKI)
        assert r.status_code == 202, r.data
    finally:
        sign_for.fetch_snapshot = original
    factory = lambda op: other if op.access_id == slots2[DAN].pk else dw.fake
    for _ in range(6):
        sign_for.run_once(factory)
    states = {str(op.access_id): op.state for op in DelegatedSigning.objects.all()}
    assert states[str(slots2[DAN].pk)] == 'signed' and states[str(dw.slots[DAN].pk)] == 'fenced'


def test_void_is_the_human_exit_for_a_fenced_slot_and_the_dispatcher_cancels(dw):
    grant_to_becki(dw)
    sign(dw)
    dw.fake.fail['complete'] = 'lose'
    assert run(dw).state == 'fenced'
    path = f'{PREFIX}/requests/{dw.req.pk}/delegation/void'
    assert post(path, {}, login=IVY).status_code == 403                          # unrelated board user
    assert post(path, {}, login=BECKI, via='service:fixture-agent').status_code == 403
    assert post(path, {'x': 1}, login=DAN).status_code == 403
    dw.b['ivy'].role = 'writer'; dw.b['ivy'].save()
    assert post(path, {}, login=IVY).status_code == 403                          # an unrelated WRITER cannot cancel it either
    assert models.Workflow.objects.get(pk=dw.req.workflow_id).voided_at is None
    r = post(path, {}, login=DAN)
    assert r.status_code == 200 and r.data == {'voided': True}
    work = models.Workflow.objects.get(pk=dw.req.workflow_id)
    assert work.voided_at and work.state != 'cancelled'                       # the native cancel waits for the dispatcher
    cancelled = []
    assert sign_for.cancel_voided(cancelled.append).pk == work.pk
    work.refresh_from_db()
    assert work.state == 'cancelled' and cancelled == [work]
    assert DelegatedSigning.objects.get().state == 'terminal'
    assert post(path, {}, login='mgr@example.test').status_code == 409          # nothing left to void


def test_void_refused_without_a_fence_and_after_publication(dw):
    path = f'{PREFIX}/requests/{dw.req.pk}/delegation/void'
    r = post(path, {}, login='mgr@example.test')
    assert r.status_code == 409 and r.data['code'] == 'not_voidable'
    grant_to_becki(dw)
    sign(dw)
    dw.fake.fail['complete'] = 'lose'
    run(dw)
    models.Workflow.objects.filter(pk=dw.req.workflow_id).update(state='done')
    r = post(path, {}, login=DAN)                                           # the principal may ask; it is already published
    assert r.status_code == 409 and r.data['code'] == 'already_signed'
    assert not models.Workflow.objects.get(pk=dw.req.workflow_id).voided_at


def test_panel_keeps_showing_the_operation_after_the_one_off_grant_ends(dw):
    one_off = give(delegate=BECKI, login=DAN, scope_kind='request', request_id=str(dw.req.pk), signer_id=str(dw.slots[DAN].pk))
    assert one_off.status_code == 201
    assert sign(dw).status_code == 202
    run(dw)
    shown = panel(dw).data                                                  # the slot is signed: the one-off has ended
    assert shown['principal']['name'] == 'Dan' and shown['blocked'] is None or shown['blocked']['code'] == 'not_your_turn'
    assert shown['operation']['state'] == 'signed'
    post(f'{GRANTS}/{SigningGrant.objects.get().pk}/revoke', {}, login=DAN)
    assert panel(dw).data['operation']['state'] == 'signed'                  # and after a revocation


def test_stalled_and_paused_operations_offer_void_to_the_operations_people(dw):
    grant_to_becki(dw)
    sign(dw)
    dw.fake.fail['complete'] = 'lose'
    op = run(dw)
    assert 'needs_attention' not in panel(dw).data['operation']
    DelegatedSigning.objects.filter(pk=op.pk).update(fenced_at=timezone.now() - timedelta(minutes=16))
    shown = panel(dw).data['operation']
    assert shown['needs_attention'] is True and shown['can_void'] is True
    dw.b['becki'].role = 'reader'; dw.b['becki'].save()
    assert panel(dw).data['operation']['can_void'] is True                  # the operation's own delegate, whatever their role
    from dealroom_sign.tests.test_delegation_grants import get as plain_get
    assert 'needs_attention' not in (panel(dw, IVY).data.get('operation') or {})


def test_reserved_wording_is_not_bypassed_by_an_image_prefix(dw):
    assert sign_for.reserved_wording('data:image/png;Signed for Dan by Becki (authorized)')
    assert sign_for.reserved_wording('data:image/png;base64,AAAA Signed for A by B (authorized)')
    assert not sign_for.reserved_wording('data:image/png;base64,AAAAAAAA==')
    with pytest.raises(SignError):
        rpc(dw, {'type': 'text', 'value': 'data:image/png;Signed for Dan by Becki (authorized)'})
    grant_to_becki(dw)
    r = sign(dw, values={'f-title': 'data:image/png;Signed for Dan by Becki (authorized)'})
    assert r.status_code == 422 and r.data['reason'] == 'reserved_wording'


def test_one_delegate_two_slots_gets_one_copy_per_completion(dw):
    workflow = dw.slots[DAN].workflow
    op = signed_op(dw)
    models.DelegatedSigning.objects.create(access=dw.slots['outside@example.test'], grant=op.grant, delegate=op.delegate,
        access_generation=1, state='signed', plan={'principal': 'Outside'}, decision={'allowed': True}, idempotency_key='second')
    delegation_mail.enqueue_copies(workflow, 'completion-1')
    delegation_mail.enqueue_copies(workflow, 'completion-1')
    assert DelegationEffect.objects.filter(kind='delegate_copy').count() == 1


def test_page_response_is_rechecked_after_the_stored_page_is_read(dw):
    from types import SimpleNamespace
    from dealroom_sign import views
    grant_to_becki(dw)
    path = f'{PREFIX}/requests/{dw.req.pk}/pages/1?kind=partial&snapshot_id=s1'
    artifact = SimpleNamespace(snapshot_id='s1', version=dw.version)
    page = SimpleNamespace(page_number=1)
    def paused_read(rendered):
        sign(dw)                                                            # a decision commits while the page is being read
        return PDF_PNG
    with patch.object(views, 'page_artifact', return_value=(artifact, None)), \
            patch.object(views, 'get_object_or_404', return_value=page), \
            patch.object(views.product_storage, 'page_bytes', side_effect=paused_read):
        r = get(path, login=DAN)
    assert r.status_code == 409 and r.data == {'code': 'snapshot_changed'}


PDF_PNG = b'\x89PNG\r\n\x1a\n' + b'0' * 16


def test_decision_reads_the_source_pdf_before_locking_and_locks_only_its_own_rows(dw):
    source = (PACKAGE / 'sign_for.py').read_text()
    assert "select_related('workflow').select_for_update(of=('self',))" in source
    body = source[source.index('def decide('):source.index('# ------------------------------------------------------------------ worker')]
    assert body.index('signature_page_sizes(access, snapshot)') < body.index('with transaction.atomic(), locks_held()')
    grant_to_becki(dw)
    assert sign(dw).status_code == 202                                       # the fixture's page_size asserts no lock is held


def test_compensation_calls_are_journaled_and_a_dispatched_call_is_never_resent(dw):
    grant_to_becki(dw)
    sign(dw)
    dw.fake.fail['complete'] = 'date_refuse'
    real = dw.fake.uninsert
    calls = []
    def lost_first(fid, kind):
        calls.append(fid)
        if len(calls) == 1:
            raise Crash()                                                   # the process dies after dispatching the DATE uninsert
        real(fid, kind)
    dw.fake.uninsert = lost_first
    with pytest.raises(Crash):
        sign_for.advance(DelegatedSigning.objects.get(), dw.fake)
    op = DelegatedSigning.objects.get()
    assert op.plan['comp_dispatched'] == ['uninsert', 'f-date', 'DATE'] and op.step == 'compensating'
    op = sign_for.advance(op, dw.fake)                                      # the effect is not visible: fence, never resend
    assert op.state == 'fenced' and op.error == 'compensation_unconfirmed' and calls == ['f-date']


def test_compensation_dispatched_call_with_visible_effect_continues(dw):
    grant_to_becki(dw)
    sign(dw)
    dw.fake.fail['complete'] = 'date_refuse'
    real = dw.fake.uninsert
    calls = []
    def applied_then_died(fid, kind):
        calls.append(fid)
        real(fid, kind)
        if len(calls) == 1:
            raise Crash()
    dw.fake.uninsert = applied_then_died
    with pytest.raises(Crash):
        sign_for.advance(DelegatedSigning.objects.get(), dw.fake)
    op = sign_for.advance(DelegatedSigning.objects.get(), dw.fake)
    assert op.state == 'failed' and calls.count('f-date') == 1
    assert not any(f['inserted'] for f in dw.fake.fields if f['recipientId'] == 100)


def test_a_later_principal_write_supersedes_the_planned_insertion(dw):
    grant_to_becki(dw)
    sign(dw)
    real = dw.fake.sign_field
    def then_principal_overwrites(fid, kind, value):
        real(fid, kind, value)
        if fid == 'f-sig':                                                  # a later, recipient-bound insertion of another name
            dw.fake._row('DOCUMENT_FIELD_INSERTED', recipientId=100, fieldId='sec-f-sig', field={'type': 'SIGNATURE', 'data': 'Different Name'})
    dw.fake.sign_field = then_principal_overwrites
    op = run(dw)
    assert op.state == 'fenced' and op.error == 'verify_mismatch' and not dw.fake.writes_of('complete')


def test_a_removal_after_the_planned_insertion_also_supersedes_it(dw):
    grant_to_becki(dw)
    sign(dw)
    real = dw.fake.sign_field
    def then_removed(fid, kind, value):
        real(fid, kind, value)
        if fid == 'f-sig':
            dw.fake._row('DOCUMENT_FIELD_UNINSERTED', recipientId=100, fieldId='sec-f-sig', field={'type': 'SIGNATURE', 'data': ''})
    dw.fake.sign_field = then_removed
    assert run(dw).state == 'fenced'


def test_certificate_line_must_sit_in_the_recipients_own_row(dw):
    op = signed_op(dw)
    work = dw.slots[DAN].workflow
    line = sign_for.certificate_line(op)
    other_row_between = [(10, 380, 'Certificate of Completion'), (10, 360, f'Dan {DAN}'), (10, 350, 'Outside outside@example.test'),
                         (10, 340, line), (10, 320, sign_for.hash_line(work.source_sha256))]
    for pages in ([(WIDE, other_row_between)],                              # another recipient's email sits between
                  [(WIDE, [(10, 380, line), (10, 360, f'Dan {DAN}'), (10, 320, sign_for.hash_line(work.source_sha256))])],   # line above the email
                  [(WIDE, [(1200, 340, line)] + cert_items(dw, op)[:2] + cert_items(dw, op)[3:])]):                        # a different column
        with pytest.raises(SignError):
            sign_for.check_certificate(work, pdf_pages(pages))
    sign_for.check_certificate(work, pdf_pages([(WIDE, cert_items(dw, op))]))


def test_a_failed_native_cancel_backs_off_and_never_stops_the_dispatcher(dw):
    grant_to_becki(dw)
    sign(dw)
    dw.fake.fail['complete'] = 'lose'
    assert run(dw).state == 'fenced'
    sign_for.void_workflow(dw.slots[DAN].workflow)
    def boom(work):
        raise SignError('sign_transport_error', uncertain=True)
    assert sign_for.cancel_voided(boom) is None
    work = models.Workflow.objects.get(pk=dw.req.workflow_id)
    assert work.last_error == 'sign_transport_error' and work.attempts == 1 and work.next_attempt_at > timezone.now()
    assert sign_for.cancel_voided(boom) is None and models.Workflow.objects.get(pk=work.pk).attempts == 1   # backing off
    command = (PACKAGE / 'management/commands/run_sign_for_dispatcher.py').read_text()
    assert 'except Exception' in command and 'run_once' in command


def test_void_authority_is_the_request_creator_manager_or_the_operations_own_people(dw):
    grant_to_becki(dw)
    sign(dw)
    dw.fake.fail['complete'] = 'lose'
    run(dw)
    path = f'{PREFIX}/requests/{dw.req.pk}/delegation/void'
    dw.b['ivy'].role = 'writer'; dw.b['ivy'].save()
    for login in (IVY, 'zed@example.test'):
        assert post(path, {}, login=login).status_code == 403
    detail = lambda login: get(f'{PREFIX}/requests/{dw.req.pk}', login=login).data['delegation']
    assert detail(IVY) is None
    assert detail('mgr@example.test')['principal'] == 'Dan' and detail(DAN)['delegate'] == 'Becki' and detail(BECKI) is not None
    assert models.Workflow.objects.get(pk=dw.req.workflow_id).voided_at is None
    assert post(path, {}, login=BECKI).status_code == 200                    # the delegate may withdraw their own operation


def test_recovery_after_the_deadline_never_authorises_new_writes(dw):
    grant_to_becki(dw)
    sign(dw)
    dw.fake.fail['create_marks'] = 'lose'
    op = run(dw)
    assert op.state == 'fenced' and op.error == 'create_unconfirmed'
    dw.fake.create_marks(sign_for._mark_specs(op))
    for index, mark in enumerate(m for m in dw.fake.fields if m['id'].startswith('m')):
        mark['fieldMeta']['label'] = op.plan['marks'][index]['label']
    DelegatedSigning.objects.filter(pk=op.pk).update(dispatched_at=timezone.now() - timedelta(hours=1))
    before = len(dw.fake.writes)
    op = sign_for.advance(DelegatedSigning.objects.get(), dw.fake)
    assert op.state == 'fenced' and len(dw.fake.writes) == before and not dw.fake.writes_of('sign_field')


def test_voided_operation_reports_voided_not_a_claim_about_signatures(dw):
    grant_to_becki(dw)
    sign(dw)
    dw.fake.fail['complete'] = 'lose'
    run(dw)
    sign_for.void_workflow(dw.slots[DAN].workflow)
    sign_for.cancel_voided(lambda work: None)
    shown = panel(dw).data['operation']
    assert shown == {'state': 'failed', 'op_id': str(DelegatedSigning.objects.get().pk), 'reason': 'voided'}


def second_request_op(dw):
    """A second, unrelated request with its own operation, signed through the real decide/advance path."""
    from dealroom_sign.tests.test_delegation_grants import make_request
    req2, slots2 = make_request(dw, 'fixture', 'Second NDA', [DAN, 'outside@example.test'])
    other = FakeNative(dw)
    other.access, other.work = slots2[DAN], slots2[DAN].workflow
    other.work.item_ids = ['item']
    original = sign_for.fetch_snapshot
    sign_for.fetch_snapshot = lambda access: (other if access.pk == slots2[DAN].pk else dw.fake).envelope()
    try:
        url2 = f'{PREFIX}/requests/{req2.pk}/signers/{slots2[DAN].pk}/sign-for'
        r = post(url2, {'values': {'f-title': 'Head of Ops'}, 'disclosure_hash': get(url2, login=BECKI).data['disclosure']['hash'],
                        'client': {}, 'idempotency_key': 'second'}, login=BECKI)
        assert r.status_code == 202, r.data
    finally:
        sign_for.fetch_snapshot = original
    return other, slots2


def test_committed_void_stops_forward_dispatch_but_not_other_requests(dw):
    grant_to_becki(dw)
    sign(dw)
    dw.fake.fail['create_marks'] = 'lose'
    first = run(dw)
    assert first.state == 'fenced' and first.error == 'create_unconfirmed'
    other, slots2 = second_request_op(dw)
    sign_for.void_workflow(dw.slots[DAN].workflow)
    dw.fake.create_marks(sign_for._mark_specs(first))                        # the lost create turns out to have committed
    for index, mark in enumerate(m for m in dw.fake.fields if m['id'].startswith('m')):
        mark['fieldMeta']['label'] = first.plan['marks'][index]['label']
    boom = lambda work: (_ for _ in ()).throw(SignError('sign_transport_error', uncertain=True))
    writes = len(dw.fake.writes)
    factory = lambda op: other if op.access_id == slots2[DAN].pk else dw.fake
    for _ in range(8):
        sign_for.cancel_voided(boom)
        sign_for.run_once(factory)
    states = {op.access_id: op.state for op in DelegatedSigning.objects.all()}
    assert states[slots2[DAN].pk] == 'signed'                                 # the unrelated request still completes
    assert states[dw.slots[DAN].pk] == 'fenced' and len(dw.fake.writes) == writes   # nothing new was written after Void
    assert not dw.fake.writes_of('complete') and not dw.fake.writes_of('sign_field')
    assert panel(dw).data['operation'] == {'state': 'failed', 'op_id': str(first.pk), 'reason': 'voided'}   # shown at once


def test_cancellation_seen_after_a_lost_response_keeps_the_void_reason(dw):
    grant_to_becki(dw)
    sign(dw)
    dw.fake.fail['complete'] = 'lose'
    op = run(dw)
    sign_for.void_workflow(dw.slots[DAN].workflow)
    dw.fake.status = 'CANCELLED'                                              # the cancel went through, its response was lost
    assert sign_for.advance(op, dw.fake).error == 'voided'
    assert panel(dw).data['operation']['reason'] == 'voided'


def test_a_voided_request_cannot_be_signed_for(dw):
    grant_to_becki(dw)
    hash_ = panel(dw).data['disclosure']['hash']
    sign_for.void_workflow(dw.slots[DAN].workflow)
    r = sign(dw, hash_=hash_)
    assert r.status_code == 409 and r.data['code'] == 'not_delegable' and dw.fake.writes == []


def test_deadline_is_rechecked_after_the_last_read_and_before_finish(dw):
    grant_to_becki(dw)
    sign(dw)
    real_read = dw.fake.read
    state = {'n': 0}
    def slow_read():
        state['n'] += 1
        out = real_read()
        if out and state['n'] == 99:
            pass
        return out
    dw.fake.read = slow_read
    original = sign_for._expired
    calls = []
    def expires_on_the_complete_check(op):
        calls.append(op.step)
        return op.step == 'complete'                                       # the check made after the secondaryId read
    sign_for._expired = expires_on_the_complete_check
    try:
        op = run(dw)
    finally:
        sign_for._expired = original
    assert op.state == 'fenced' and op.error == 'deadline_exceeded' and not dw.fake.writes_of('complete')


def test_equal_timestamp_conflicting_mutations_are_not_a_confirmation(dw):
    when = timezone.now().isoformat()
    field = {'secondaryId': 'sec-f-sig'}
    mine = {'type': 'DOCUMENT_FIELD_INSERTED', 'createdAt': when, 'data': {'fieldId': 'sec-f-sig', 'recipientId': 100, 'field': {'type': 'SIGNATURE', 'data': 'Dan'}}}
    theirs = {'type': 'DOCUMENT_FIELD_INSERTED', 'createdAt': when, 'data': {'fieldId': 'sec-f-sig', 'recipientId': 100, 'field': {'type': 'SIGNATURE', 'data': 'Other'}}}
    since = timezone.now() - timedelta(minutes=1)
    assert sign_for._insert_audit([mine], field, 'Dan', since, 100) is True
    assert sign_for._insert_audit([mine, theirs], field, 'Dan', since, 100) is False
    assert sign_for._insert_audit([theirs, mine], field, 'Dan', since, 100) is False        # order never decides


def test_certificate_attribution_is_bound_whole_to_the_recipients_row(dw):
    op = signed_op(dw)
    work = dw.slots[DAN].workflow
    line = sign_for.certificate_line(op)
    sha = sign_for.hash_line(work.source_sha256)
    impostor = line[:30] + ' someone else entirely'
    swapped = [(10, 380, 'Certificate of Completion'), (10, 360, f'Dan {DAN}'), (10, 340, impostor),
               (10, 330, 'Outside outside@example.test'), (10, 310, line), (10, 290, sha)]
    with pytest.raises(SignError):
        sign_for.check_certificate(work, pdf_pages([(WIDE, swapped)]))            # exact line sits under Outside, a lookalike under Dan
    split = [(10, 380, 'Certificate of Completion'), (10, 360, f'Dan {DAN}'), (10, 346, line[:60]), (10, 334, line[60:]),
             (10, 320, 'Outside outside@example.test'), (10, 290, sha)]
    sign_for.check_certificate(work, pdf_pages([(WIDE, split)]))                   # a wrapped line is compared whole


def test_void_committed_during_the_native_read_stops_every_later_write(dw):
    grant_to_becki(dw)
    sign(dw)
    dw.fake.fail['create_marks'] = 'lose'
    first = run(dw)
    assert first.state == 'fenced' and first.error == 'create_unconfirmed'
    dw.fake.create_marks(sign_for._mark_specs(first))                       # the lost create turns out to have committed
    for index, mark in enumerate(m for m in dw.fake.fields if m['id'].startswith('m')):
        mark['fieldMeta']['label'] = first.plan['marks'][index]['label']
    real_read = dw.fake.read
    def void_while_reading():
        out = real_read()
        sign_for.void_workflow(dw.slots[DAN].workflow)                       # committed after the object was cached, before dispatch
        return out
    dw.fake.read = void_while_reading
    before = len(dw.fake.writes)
    op = sign_for.advance(DelegatedSigning.objects.get(), dw.fake)
    assert len(dw.fake.writes) == before and not dw.fake.writes_of('sign_field') and not dw.fake.writes_of('complete')
    assert op.state != 'signed'


def test_each_native_call_is_clipped_to_what_is_left_of_the_budget(dw, monkeypatch):
    import time
    gateway = sign_for.NativeGateway(dw.slots[DAN])
    clock = {'t': 1000.0}
    monkeypatch.setattr(time, 'monotonic', lambda: clock['t'])
    gateway.set_budget(35)
    assert gateway._remaining() == 10.0
    clock['t'] += 30
    assert abs(gateway._remaining() - 5.0) < 1e-6                           # recomputed for THIS call, not fixed at the start
    clock['t'] += 4.99
    with pytest.raises(SignError) as spent:
        gateway._remaining()
    assert spent.value.code == 'deadline_exceeded' and spent.value.uncertain
    clock['t'] = 1000.0
    gateway.set_budget(35); clock['t'] += 33
    seen = []
    import asyncio

    def wait_for(coro, timeout):                                            # the wall-clock bound of the whole call
        seen.append(timeout)
        coro.close()
        raise TimeoutError
    monkeypatch.setattr(asyncio, 'wait_for', wait_for)
    key = PACKAGE / 'tests' / '__init__.py'                                 # any readable one-line file
    monkeypatch.setattr(sign_for.settings, 'FLEET_PROXY_KEY_FILE', str(key), raising=False)
    monkeypatch.setattr(sign_for.settings, 'SIGN_RECIPIENT_INTERNAL_URL', 'http://127.0.0.1:1', raising=False)
    from dealroom_sign import recipient_proxy
    monkeypatch.setattr(recipient_proxy, 'origin', lambda: 'https://sign.example.test')
    with pytest.raises(SignError) as late:
        gateway._trpc('x', {})
    assert late.value.code == 'deadline_exceeded' and late.value.uncertain
    assert seen and abs(seen[0] - 2.0) < 1e-6                               # the call's deadline is the remaining 2 s


def test_certificate_row_uses_only_the_first_rendered_column(dw):
    """A realistic 612-point certificate: three columns at 30/30/40 % of the table. Attribution wrapped inside the
    first column passes even with the second column's text interleaved; attribution sitting in the second column fails."""
    op = signed_op(dw)
    work = dw.slots[DAN].workflow
    line = sign_for.certificate_line(op)
    sha = sign_for.hash_line(work.source_sha256)
    width, ex = 612.0, 40.0
    col2 = ex + 0.30 * (width - 2 * ex) + 4
    first, second = line[:55], line[55:]
    good = [(ex, 380, 'Certificate of Completion'), (ex, 360, f'Dan {DAN}'), (col2, 360, 'Device: Chrome'),
            (ex, 346, first), (col2, 346, 'IP: 203.0.113.9'), (ex, 334, second), (col2, 334, 'Region: Example'),
            (ex, 300, 'Outside outside@example.test'), (ex, 280, sha)]
    sign_for.check_certificate(work, pdf_pages([((width, 400), good)]))
    bad = [(ex, 380, 'Certificate of Completion'), (ex, 360, f'Dan {DAN}'), (col2 + 8, 346, line), (ex, 300, 'Outside outside@example.test'), (ex, 280, sha)]
    with pytest.raises(SignError):
        sign_for.check_certificate(work, pdf_pages([((width, 400), bad)]))


def test_void_committed_during_the_first_read_stops_a_fresh_operation_before_any_write(dw):
    grant_to_becki(dw)
    sign(dw)
    real_read = dw.fake.read
    def void_while_reading():
        out = real_read()
        sign_for.void_workflow(dw.slots[DAN].workflow)
        return out
    dw.fake.read = void_while_reading
    op = sign_for.advance(DelegatedSigning.objects.get(), dw.fake)
    assert dw.fake.writes == [] and op.state != 'signed'


def test_void_committed_between_staged_fields_stops_the_next_field_and_finish(dw):
    grant_to_becki(dw)
    sign(dw)
    real = dw.fake.sign_field
    def void_after_first(fid, kind, value):
        real(fid, kind, value)
        sign_for.void_workflow(dw.slots[DAN].workflow)
    dw.fake.sign_field = void_after_first
    op = sign_for.advance(DelegatedSigning.objects.get(), dw.fake)
    assert len(dw.fake.writes_of('sign_field')) == 1 and not dw.fake.writes_of('complete') and op.state != 'signed'


def test_certificate_row_matches_the_whole_email_not_a_substring(dw):
    op = signed_op(dw)
    work = dw.slots[DAN].workflow
    line = sign_for.certificate_line(op)
    sha = sign_for.hash_line(work.source_sha256)
    width, ex = 612.0, 40.0
    other = f'not{DAN}'
    work.recipients = [*work.recipients, {'email': other, 'name': 'Not Dan'}]
    under_the_lookalike = [(ex, 380, 'Certificate of Completion'), (ex, 360, f'Not Dan {other}'), (ex, 346, line), (ex, 280, sha)]
    with pytest.raises(SignError):
        sign_for.check_certificate(work, pdf_pages([((width, 400), under_the_lookalike)]))
    right = [(ex, 380, 'Certificate of Completion'), (ex, 366, f'Not Dan {other}'), (ex, 340, f'Dan {DAN}'), (ex, 326, line), (ex, 280, sha)]
    sign_for.check_certificate(work, pdf_pages([((width, 400), right)]))
