"""Slice D1 (PRD R9.2/R9.8): signing grants. No signing change, no mail. Fictional data only."""
import ast
import hashlib
import hmac
import json
import re
import time
import uuid
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import IntegrityError, transaction
from django.utils import timezone
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import RefreshToken

from core.authentication import generate_raw_api_key
from core.models import APIKey, Organization, User
from datarooms.models import Dataroom, DataroomDocument
from dealroom.models import Activity
from dealroom.registry import registry
from dealroom_sign import models
from dealroom_sign.models import SignCredential, SignatureRequest, SignerAccess, Workflow
from documents.models import Document, DocumentVersion

pytestmark = pytest.mark.django_db
PREFIX = '/api/v1/dealroom-sign'
KEY = 'fixture-board-proxy-key'
GRANTS = PREFIX + '/delegation/grants'
AUDIT = PREFIX + '/delegation/audit'
OPS = {
    'dealroom_sign_DelegationGrantListView_endpoint_get': 'GET',
    'dealroom_sign_DelegationGrantListView_endpoint_post': 'POST',
    'dealroom_sign_DelegationGrantRevokeView_endpoint_post': 'POST',
    'dealroom_sign_DelegationGrantRenewView_endpoint_post': 'POST',
    'dealroom_sign_DelegationAuditView_endpoint_get': 'GET',
}


def sign_headers(method, path, body=b'', *, login, board='fixture', via='tailscale', stamp=None):
    context = json.dumps({'board': board, 'login': login, 'via': via}, sort_keys=True, separators=(',', ':'))
    stamp = str(int(time.time()) if stamp is None else stamp)
    fields = [method, path, hashlib.sha256(body).hexdigest(), stamp, context]
    message = b''.join(str(len(f.encode())).encode() + b':' + f.encode() for f in fields)
    signature = hmac.new(KEY.encode(), message, hashlib.sha256).hexdigest()
    return {'HTTP_X_BOARD_CONTEXT': context, 'HTTP_X_BOARD_TIMESTAMP': stamp, 'HTTP_X_BOARD_SIGNATURE': signature}


def get(path, login='dan@example.test', **context):
    return APIClient().get(path, **sign_headers('GET', path, login=login, **context))


def post(path, body=None, login='dan@example.test', **context):
    raw = json.dumps(body if body is not None else {}, separators=(',', ':')).encode()
    return APIClient().generic('POST', path, raw, content_type='application/json',
                               **sign_headers('POST', path, raw, login=login, **context))


def counts():
    return models.SigningGrant.objects.count(), models.GrantEvent.objects.count()


def new_user(org, name, **kw):
    return User.objects.create_user(username=name, email=name, password='x', organization=org,
                                    is_staff=True, name=name.split('@')[0].title(), **kw)


def make_request(world, board, title, signers):
    n = uuid.uuid4().hex[:8]
    work = Workflow.objects.create(owner=world.owner, room=world.room, idempotency_key='k' + n,
        request_sha256='a' * 64, purpose='room_document', source_version=world.version, source_sha256='b' * 64,
        recipients=[{'email': e, 'name': e.split('@')[0].title(), 'role': 'SIGNER'} for e in signers],
        title=title, external_id='ext' + n, envelope_id='env' + n, item_ids=['item'], state='awaiting_signature')
    req = SignatureRequest.objects.create(board_id=board, creator=world.owner, workflow=work, title=title,
                                          kind='out', state='awaiting_signature')
    slots = {}
    for i, email in enumerate(signers):
        slots[email] = SignerAccess.objects.create(workflow=work, request=req, revision='1',
            native_recipient_id=str(100 + i), native_token='tok', capability_hash=uuid.uuid4().hex * 2,
            alternate_hash=uuid.uuid4().hex * 2, email=email, name=email.split('@')[0].title(),
            released_at=timezone.now(), signing_expires_at=timezone.now() + timedelta(days=30))
    return req, slots


@pytest.fixture
def world(settings):
    settings.PASSWORD_HASHERS = ['django.contrib.auth.hashers.MD5PasswordHasher']
    settings.CACHES = {'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache'}}
    settings.BOARD_SIGN_PROXY_KEY = KEY
    org = Organization.objects.create(name='Fixture Organisation')
    owner = new_user(org, 'owner@example.test')
    room = Dataroom.objects.create(organization=org, created_by=owner, name='Fixture room')
    doc = Document.objects.create(organization=org, created_by=owner, name='Fixture agreement.pdf', type='pdf',
                                  content_type='application/pdf')
    version = DocumentVersion.objects.create(document=doc, version_number=1, type='pdf',
        content_type='application/pdf', original_storage_key='fixture.pdf', num_pages=2)
    DataroomDocument.objects.create(dataroom=room, document=doc)
    SignCredential.objects.create(owner=owner, team_id=3, token='fixture-token')
    cfg = {'owner_ids': [str(owner.pk)], 'team_ids': [3], 'room_ids': [str(room.pk)]}
    settings.BOARD_SIGN_BOARDS = {'fixture': cfg, 'other': dict(cfg)}
    w = SimpleNamespace(org=org, owner=owner, room=room, version=version, settings=settings)
    w.users = {n: new_user(org, f'{n}@example.test') for n in ['dan', 'becki', 'mgr', 'ivy', 'zed']}
    w.b = {}
    for name, role in [('dan', 'writer'), ('becki', 'writer'), ('mgr', 'manager'), ('ivy', 'reader')]:
        w.b[name] = models.BoardStaffBinding.objects.create(board_id='fixture', login=f'{name}@example.test',
            send_user=w.users[name], signer_email=f'{name}@example.test', role=role)
    w.b['dan_other'] = models.BoardStaffBinding.objects.create(board_id='other', login='dan@example.test',
        send_user=w.users['dan'], signer_email='dan@example.test', role='writer')
    w.b['zed_other'] = models.BoardStaffBinding.objects.create(board_id='other', login='zed@example.test',
        send_user=w.users['zed'], signer_email='zed@example.test', role='manager')
    w.req, w.slots = make_request(w, 'fixture', 'Mutual NDA', ['dan@example.test', 'outside@example.test'])
    w.req_other, w.slots_other = make_request(w, 'other', 'Other board NDA', ['dan@example.test', 'outside@example.test'])
    return w


def give(delegate='becki@example.test', login='dan@example.test', key=None, **body):
    body = {'delegate_login': delegate, 'scope_kind': 'all', 'notify_principal': True,
            'idempotency_key': key or uuid.uuid4().hex, **body}
    return post(GRANTS, body, login=login)


# ---------------------------------------------------------------- authority

@pytest.mark.parametrize('via', ['service:fixture-agent', 'dev', 'cloudflare_access', ''])
def test_grant_write_requires_human_board_context(world, via):
    before = counts()
    body = {'delegate_login': 'becki@example.test', 'scope_kind': 'all', 'idempotency_key': 'k1'}
    assert post(GRANTS, body, via=via).status_code == 403
    assert get(GRANTS, via=via).status_code == 403
    assert get(AUDIT, via=via).status_code == 403
    # domain-fallback-shaped: a verified-looking human with no enabled binding
    assert post(GRANTS, body, login='visitor@example.test').status_code == 403
    # a disabled binding is not a principal either
    world.b['dan'].enabled = False
    world.b['dan'].save()
    assert post(GRANTS, body).status_code == 403
    world.b['dan'].enabled = True
    world.b['dan'].save()
    # legacy shared JWT and API key never reach a grant write
    jwt = str(RefreshToken.for_user(world.users['dan']).access_token)
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION='Bearer ' + jwt)
    assert client.post(GRANTS, body, format='json').status_code in (401, 403)
    assert client.get(GRANTS).status_code in (401, 403)
    raw, prefix, hashed = generate_raw_api_key()
    APIKey.objects.create(user=world.users['dan'], name='Fixture agent', prefix=prefix, hashed_key=hashed, tier='full_access')
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION='Bearer ' + raw)
    assert client.post(GRANTS, body, format='json').status_code in (401, 403)
    assert client.post(GRANTS + f'/{uuid.uuid4()}/revoke', {}, format='json').status_code in (401, 403)
    assert before == counts() == (0, 0)


def test_principal_is_context_login_not_body(world):
    for extra in ({'principal_login': 'ivy@example.test'}, {'principal': 'ivy@example.test'}):
        r = give(**extra)
        assert r.status_code == 422 and r.data['code'] == 'invalid_grant' and r.data['reason'] == 'bad_request'
    assert counts() == (0, 0)
    r = give(login='becki@example.test', delegate='dan@example.test')
    assert r.status_code == 201
    assert r.data['principal']['login'] == 'becki@example.test'
    assert r.data['delegate']['login'] == 'dan@example.test'
    g = models.SigningGrant.objects.get()
    assert g.principal == world.b['becki'] and g.delegate == world.b['dan'] and g.board_id == 'fixture'
    assert (g.principal_epoch, g.delegate_epoch) == (1, 1)


def test_self_grant_rejected_by_db_and_api(world):
    r = give(delegate='dan@example.test')
    assert r.status_code == 422 and r.data['reason'] == 'self'
    assert counts() == (0, 0)
    for delegate, reason in [('zed@example.test', 'delegate_not_on_board'), ('nobody@example.test', 'delegate_not_on_board')]:
        r = give(delegate=delegate)
        assert r.status_code == 422 and r.data['reason'] == reason
    world.b['becki'].enabled = False
    world.b['becki'].save()
    r = give()
    assert r.status_code == 422 and r.data['reason'] == 'delegate_disabled'
    assert counts() == (0, 0)
    with pytest.raises(IntegrityError), transaction.atomic():
        models.SigningGrant.objects.create(board_id='fixture', principal=world.b['dan'], delegate=world.b['dan'],
            principal_epoch=1, delegate_epoch=1, scope_kind='all', expires_at=timezone.now() + timedelta(days=5),
            public_id='DG-AAAAAAAA', idempotency_key='x', created_login='dan@example.test', created_via='tailscale')


def test_foreign_board_request_or_slot_is_404(world):
    body = lambda req, slot: {'delegate_login': 'becki@example.test', 'scope_kind': 'request',
        'request_id': str(req.pk), 'signer_id': str(slot.pk), 'idempotency_key': uuid.uuid4().hex}
    other_dan = world.slots_other['dan@example.test']
    mine = world.slots['dan@example.test']
    # same login exists on both boards; the context board decides
    assert post(GRANTS, body(world.req_other, other_dan)).status_code == 404
    assert post(GRANTS, body(world.req, other_dan)).status_code == 404
    assert post(GRANTS, body(world.req_other, mine)).status_code == 404
    assert post(GRANTS, {**body(world.req, mine), 'request_id': str(uuid.uuid4())}).status_code == 404
    assert counts() == (0, 0)
    # and from the other board's context the fixture request is foreign
    assert post(GRANTS, body(world.req, mine), board='other').status_code == 404
    assert counts() == (0, 0)
    assert post(GRANTS, body(world.req, mine)).status_code == 201


def test_replayed_create_returns_same_grant(world):
    first = give(key='same-key')
    again = give(key='same-key')
    assert first.status_code == 201 and again.status_code == 200
    assert first.data['public_id'] == again.data['public_id'] and first.data['id'] == again.data['id']
    assert re.fullmatch(r'DG-[0-9A-HJKMNP-TV-Z]{8}', first.data['public_id'])
    assert counts() == (1, 1)
    clash = give(key='same-key', delegate='ivy@example.test')
    assert clash.status_code == 422 and clash.data['reason'] == 'idempotency_conflict'
    assert counts() == (1, 1)


def test_grant_rows_immutable_renew_supersedes(world):
    g = models.SigningGrant.objects.get(pk=give().data['id'])
    g.expires_at = g.expires_at + timedelta(days=30)
    with pytest.raises(Exception):
        g.save()
    g.refresh_from_db()
    renewed = post(GRANTS + f'/{g.pk}/renew', {'idempotency_key': 'renew-1'})
    assert renewed.status_code == 201
    new = models.SigningGrant.objects.get(pk=renewed.data['id'])
    g.refresh_from_db()
    assert new.pk != g.pk and new.supersedes_id == g.pk and new.public_id != g.public_id
    assert g.revoked_reason == 'superseded' and g.revoked_at and g.revoked_login == 'dan@example.test'
    assert new.revoked_at is None and new.scope_kind == g.scope_kind and new.delegate_id == g.delegate_id
    assert [e.kind for e in new.events.order_by('at', 'pk')] == ['renewed']
    assert sorted(e.kind for e in g.events.all()) == ['created', 'revoked']
    # renew is replay-safe and a superseded row cannot be renewed into a second successor
    again = post(GRANTS + f'/{g.pk}/renew', {'idempotency_key': 'renew-1'})
    assert again.status_code in (200, 201) and again.data['id'] == renewed.data['id']
    assert models.SigningGrant.objects.count() == 2
    # the list shows the live row only
    listed = get(GRANTS).data
    assert [x['public_id'] for x in listed['given']] == [new.public_id]
    # revoke is idempotent
    assert post(GRANTS + f'/{new.pk}/revoke').status_code == 200
    stamp = models.SigningGrant.objects.get(pk=new.pk).revoked_at
    assert post(GRANTS + f'/{new.pk}/revoke').status_code == 200
    again = models.SigningGrant.objects.get(pk=new.pk)
    assert again.revoked_at == stamp and again.revoked_reason == 'principal'
    assert models.GrantEvent.objects.filter(grant=new, kind='revoked').count() == 1
    # a revoked grant never comes back through renew
    r = post(GRANTS + f'/{new.pk}/renew', {})
    assert r.status_code == 422 and r.data['reason'] == 'not_renewable'


def test_standing_expiry_default_12_months_and_bound(world):
    now = timezone.now()
    g = models.SigningGrant.objects.get(pk=give().data['id'])
    assert timedelta(days=364) <= g.expires_at - now <= timedelta(days=366)
    ok = give(expires_at=(now + timedelta(days=30)).isoformat())
    assert ok.status_code == 201
    over = give(expires_at=(now + timedelta(days=367)).isoformat())
    assert over.status_code == 422 and over.data['reason'] == 'expiry_too_long'
    past = give(expires_at=(now - timedelta(days=1)).isoformat())
    assert past.status_code == 422 and past.data['reason'] == 'expiry_in_past'
    junk = give(expires_at='next year')
    assert junk.status_code == 422 and junk.data['reason'] == 'bad_request'
    for kind in ('doc_types', 'counterparties', 'bogus'):
        r = give(scope_kind=kind)
        assert r.status_code == 422 and r.data['reason'] in {'unsupported_scope', 'bad_request'}
    assert models.SigningGrant.objects.count() == 2
    # an expiry over the limit on renew is also refused
    r = post(GRANTS + f'/{g.pk}/renew', {'expires_at': (now + timedelta(days=400)).isoformat()})
    assert r.status_code == 422 and r.data['reason'] == 'expiry_too_long'


def test_one_off_grant_pins_slot_and_ends_with_request(world):
    from dealroom_sign.delegation import grant_is_valid
    mine, theirs = world.slots['dan@example.test'], world.slots['outside@example.test']
    base = {'delegate_login': 'becki@example.test', 'scope_kind': 'request', 'request_id': str(world.req.pk)}
    bad = post(GRANTS, {**base, 'signer_id': str(theirs.pk), 'idempotency_key': 'a'})
    assert bad.status_code == 422 and bad.data['reason'] == 'not_your_slot'
    for incomplete in ({}, {'signer_id': str(mine.pk), 'request_id': None}):
        r = post(GRANTS, {**base, 'idempotency_key': 'b', **incomplete})
        assert r.status_code == 422
    standing_with_slot = give(request_id=str(world.req.pk), signer_id=str(mine.pk))
    assert standing_with_slot.status_code == 422 and standing_with_slot.data['reason'] == 'bad_request'
    assert counts() == (0, 0)
    ok = post(GRANTS, {**base, 'signer_id': str(mine.pk), 'idempotency_key': 'c'})
    assert ok.status_code == 201
    assert ok.data['scope_kind'] == 'request' and ok.data['request_id'] == str(world.req.pk)
    assert ok.data['signer_id'] == str(mine.pk) and ok.data['scope_label'] == 'Only this request'
    g = models.SigningGrant.objects.get()
    assert (g.request_id, g.access_id) == (world.req.pk, mine.pk)
    assert grant_is_valid(g, timezone.now())
    assert get(GRANTS).data['given'][0]['status'] == 'active'
    # the slot completes -> the grant ends (and does not come back)
    mine.completed_at = timezone.now()
    mine.save()
    assert not grant_is_valid(models.SigningGrant.objects.get(), timezone.now())
    assert get(GRANTS).data['given'][0]['status'] == 'ended'
    mine.completed_at = None
    mine.save()
    assert grant_is_valid(models.SigningGrant.objects.get(), timezone.now())
    world.req.state = 'done'
    world.req.save()
    assert not grant_is_valid(models.SigningGrant.objects.get(), timezone.now())
    r = post(GRANTS + f'/{g.pk}/renew', {})
    assert r.status_code == 422 and r.data['reason'] == 'not_renewable'


# ---------------------------------------------------------------- bindings never revive grants

def manifest(tmp_path, world, bindings, board='fixture'):
    path = tmp_path / f'm-{uuid.uuid4().hex[:6]}.json'
    rows = [{'login': f'{n}@example.test', 'send_user_id': world.users[n].pk if send is None else send.pk,
             'signer_email': f'{n}@example.test', 'role': role, 'enabled': enabled}
            for n, role, enabled, send in bindings]
    path.write_text(json.dumps({'board_id': board, 'bindings': rows, 'requests': []}))
    return str(path)


FULL = [('dan', 'writer', True, None), ('becki', 'writer', True, None), ('mgr', 'manager', True, None), ('ivy', 'reader', True, None)]


def row(n, **kw):
    return tuple(kw.get(k, v) for k, v in zip(('n', 'role', 'enabled', 'send'), (n, 'writer', True, None)))


def active(grant_id):
    from dealroom_sign.delegation import grant_is_valid
    return grant_is_valid(models.SigningGrant.objects.get(pk=grant_id), timezone.now())


def test_importer_disable_reenable_and_remap_restore_void_grant_permanently(world, tmp_path):
    gid = give().data['id']
    # an unchanged re-import changes nothing and keeps the grant
    call_command('import_board_sign', manifest=manifest(tmp_path, world, FULL), apply=True)
    assert models.BoardStaffBinding.objects.get(pk=world.b['becki'].pk).authority_epoch == 1 and active(gid)
    # disable via the import voids it
    off = [('becki', 'writer', False, None) if x[0] == 'becki' else x for x in FULL]
    call_command('import_board_sign', manifest=manifest(tmp_path, world, off), apply=True)
    g = models.SigningGrant.objects.get(pk=gid)
    assert g.revoked_at and g.revoked_reason == 'binding_changed' and not active(gid)
    assert models.BoardStaffBinding.objects.get(pk=world.b['becki'].pk).authority_epoch == 2
    # re-enable restores the binding but not the grant
    call_command('import_board_sign', manifest=manifest(tmp_path, world, FULL), apply=True)
    assert models.BoardStaffBinding.objects.get(pk=world.b['becki'].pk).enabled
    assert models.BoardStaffBinding.objects.get(pk=world.b['becki'].pk).authority_epoch == 3
    assert not active(gid)
    assert models.SigningGrant.objects.get(pk=gid).revoked_at == g.revoked_at
    # a new grant is voided by a remap of either side, and restoring the mapping does not revive it
    gid2 = give(delegate='ivy@example.test').data['id']
    elsewhere = [('dan', 'writer', True, world.users['zed']) if x[0] == 'dan' else x for x in FULL]
    call_command('import_board_sign', manifest=manifest(tmp_path, world, elsewhere), apply=True)
    assert models.SigningGrant.objects.get(pk=gid2).revoked_reason == 'binding_changed' and not active(gid2)
    call_command('import_board_sign', manifest=manifest(tmp_path, world, FULL), apply=True)
    assert not active(gid2)
    # a signer_email change counts as an authority change; a role change does not
    gid3 = give(delegate='mgr@example.test').data['id']
    roles = [('dan', 'manager', True, None) if x[0] == 'dan' else x for x in FULL]
    call_command('import_board_sign', manifest=manifest(tmp_path, world, roles), apply=True)
    assert active(gid3)
    assert models.GrantEvent.objects.filter(grant_id=gid, kind='revoked', data__reason='binding_changed').count() == 1
    # new logins get a plain create at epoch 1
    plus = FULL + [('zed', 'reader', True, None)]
    call_command('import_board_sign', manifest=manifest(tmp_path, world, plus), apply=True)
    assert models.BoardStaffBinding.objects.get(board_id='fixture', login='zed@example.test').authority_epoch == 1


def test_manifest_omission_and_disable_command_void_grants_then_reenable_does_not_revive(world, tmp_path, capsys):
    gid = give().data['id']
    omit_becki = [x for x in FULL if x[0] != 'becki']
    path = manifest(tmp_path, world, omit_becki)
    from io import StringIO
    out = StringIO()
    call_command('import_board_sign', manifest=path, stdout=out)
    assert 'becki@example.test' in out.getvalue()                 # the dry run reports it
    assert models.BoardStaffBinding.objects.get(pk=world.b['becki'].pk).enabled and active(gid)
    call_command('import_board_sign', manifest=path, apply=True)
    assert not models.BoardStaffBinding.objects.get(pk=world.b['becki'].pk).enabled
    assert models.SigningGrant.objects.get(pk=gid).revoked_reason == 'binding_changed'
    # other boards are untouched by this manifest
    assert models.BoardStaffBinding.objects.get(pk=world.b['dan_other'].pk).enabled
    call_command('import_board_sign', manifest=manifest(tmp_path, world, FULL), apply=True)
    assert models.BoardStaffBinding.objects.get(pk=world.b['becki'].pk).enabled and not active(gid)
    # the operator command
    gid2 = give().data['id']
    call_command('disable_board_binding', 'fixture', 'becki@example.test')
    assert not models.BoardStaffBinding.objects.get(pk=world.b['becki'].pk).enabled
    assert models.SigningGrant.objects.get(pk=gid2).revoked_reason == 'binding_changed'
    with pytest.raises(CommandError):
        call_command('disable_board_binding', 'fixture', 'ghost@example.test')
    with pytest.raises(CommandError):
        call_command('disable_board_binding', 'other', 'becki@example.test')
    call_command('import_board_sign', manifest=manifest(tmp_path, world, FULL), apply=True)
    assert not active(gid2)
    # a principal who is disabled can no longer create or revoke
    call_command('disable_board_binding', 'fixture', 'dan@example.test')
    assert give().status_code == 403


def test_update_binding_epoch_and_role_change(world):
    from dealroom_sign.bindings import update_binding
    gid = give().data['id']
    update_binding('fixture', 'dan@example.test', role='manager')
    b = models.BoardStaffBinding.objects.get(pk=world.b['dan'].pk)
    assert b.role == 'manager' and b.authority_epoch == 1 and active(gid)
    update_binding('fixture', 'dan@example.test', enabled=False)
    b.refresh_from_db()
    assert b.authority_epoch == 2 and not b.enabled and not active(gid)
    with pytest.raises(Exception):
        update_binding('fixture', 'dan@example.test', authority_epoch=99)
    with pytest.raises(models.BoardStaffBinding.DoesNotExist):
        update_binding('fixture', 'ghost@example.test', enabled=False)


def test_epoch_mismatch_voids_grant_even_without_update_binding(world):
    """If some other writer ever changed a binding, the first predicate check revokes for good."""
    gid = give().data['id']
    models.BoardStaffBinding.objects.filter(pk=world.b['becki'].pk).update(authority_epoch=7)  # test-only direct write
    assert not active(gid)
    assert models.SigningGrant.objects.get(pk=gid).revoked_reason == 'binding_changed'
    models.BoardStaffBinding.objects.filter(pk=world.b['becki'].pk).update(authority_epoch=1)
    assert not active(gid)


def test_only_update_binding_writes_bindings():
    root = Path(__file__).resolve().parents[1]
    offenders = []
    for path in sorted(root.rglob('*.py')):
        rel = path.relative_to(root)
        if rel.parts[0] in {'tests', 'migrations', 'e2e'} or rel.name == 'bindings.py':
            continue
        text = path.read_text()
        if 'BoardStaffBinding' not in text and 'board_binding' not in text and 'binding' not in text:
            continue
        tree = ast.parse(text)
        tainted = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign) and any(isinstance(n, ast.Name) and n.id == 'BoardStaffBinding'
                                                    or isinstance(n, ast.Attribute) and n.attr == 'board_binding'
                                                    for n in ast.walk(node.value)):
                for target in node.targets:
                    for n in ast.walk(target):
                        if isinstance(n, ast.Name):
                            tainted.add(n.id)
            if isinstance(node, (ast.For, ast.comprehension)) and any(isinstance(n, ast.Name) and n.id == 'BoardStaffBinding'
                                                                      for n in ast.walk(node.iter)):
                for n in ast.walk(node.target):
                    if isinstance(n, ast.Name):
                        tainted.add(n.id)
        for node in ast.walk(tree):
            if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
                continue
            attr, recv = node.func.attr, node.func.value
            names = {n.id for n in ast.walk(recv) if isinstance(n, ast.Name)} | {n.attr for n in ast.walk(recv) if isinstance(n, ast.Attribute)}
            on_model = 'BoardStaffBinding' in names
            if attr in {'update', 'update_or_create', 'bulk_update', 'delete'} and on_model:
                offenders.append(f'{rel}:{node.lineno} {attr}')
            if attr == 'save' and (names & tainted or 'board_binding' in names or any('binding' in n.lower() for n in names)):
                offenders.append(f'{rel}:{node.lineno} save')
    assert not offenders, offenders
    assert (root / 'bindings.py').exists()


def test_deactivated_send_user_fails_grant_predicate(world):
    # dan (principal) -> becki (delegate); each side deactivated on its own, then reactivated
    for who in ('becki', 'dan'):
        gid = give().data['id']
        assert active(gid)
        user = world.users[who]
        user.is_active = False
        user.save()
        assert not active(gid), who
        assert models.SigningGrant.objects.get(pk=gid).revoked_reason == 'binding_changed'
        user.is_active = True
        user.save()
        assert not active(gid), who                               # and it does not come back
        assert models.SigningGrant.objects.get(pk=gid).revoked_at
        models.SigningGrant.objects.filter(pk=gid).update(idempotency_key='retired-' + who)   # test-only: free the slot
    # Send staff status is part of the predicate too, for either side
    for who in ('ivy', 'dan'):
        gid = give(delegate='ivy@example.test') .data['id'] if who == 'ivy' else give(delegate='becki@example.test').data['id']
        user = world.users[who]
        user.is_staff = False
        user.save()
        assert not active(gid), who


def test_expired_grant_fails_predicate_without_revoking(world):
    from dealroom_sign.delegation import grant_is_valid
    gid = give(expires_at=(timezone.now() + timedelta(days=2)).isoformat()).data['id']
    g = models.SigningGrant.objects.get(pk=gid)
    assert grant_is_valid(g, timezone.now())
    assert not grant_is_valid(g, timezone.now() + timedelta(days=3))
    assert models.SigningGrant.objects.get(pk=gid).revoked_at is None
    assert get(GRANTS).data['given'][0]['status'] == 'active'


def test_delegate_cannot_modify_principal_grant(world):
    gid = give().data['id']
    snapshot = list(models.SigningGrant.objects.values())
    events = models.GrantEvent.objects.count()
    for who in ('becki@example.test', 'ivy@example.test', 'mgr@example.test'):
        assert post(GRANTS + f'/{gid}/revoke', login=who).status_code == 404
        assert post(GRANTS + f'/{gid}/renew', {}, login=who).status_code == 404
    assert post(GRANTS + f'/{gid}/revoke', login='zed@example.test', board='other').status_code == 404
    assert post(GRANTS + f'/{uuid.uuid4()}/revoke').status_code == 404
    assert post(GRANTS + '/not-a-uuid/revoke').status_code == 404
    assert list(models.SigningGrant.objects.values()) == snapshot and models.GrantEvent.objects.count() == events
    # the delegate cannot create a grant in the principal's name either, and sees it as received
    received = get(GRANTS, login='becki@example.test').data
    assert [g['id'] for g in received['received']] == [gid] and received['given'] == []


def test_grant_events_not_in_activity_api_two_boards_one_org(world):
    before = Activity.objects.count()
    a = give()
    assert a.status_code == 201
    b = post(GRANTS, {'delegate_login': 'zed@example.test', 'scope_kind': 'all', 'idempotency_key': 'zz'}, board='other')
    assert b.status_code == 201, b.data
    assert post(GRANTS + f"/{a.data['id']}/renew", {}).status_code == 201
    assert post(GRANTS + f"/{b.data['id']}/revoke", board='other').status_code == 200
    assert models.GrantEvent.objects.count() >= 5
    assert Activity.objects.count() == before
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION='Bearer ' + str(RefreshToken.for_user(world.users['mgr']).access_token))
    listing = client.get('/api/v1/dealroom/activity/')
    assert listing.status_code == 200
    text = listing.content.decode()
    assert 'DG-' not in text and 'delegat' not in text.lower() and 'grant' not in text.lower().replace('grants', '')
    for ev in models.GrantEvent.objects.all():
        assert client.get(f'/api/v1/dealroom/activity/{ev.pk}/').status_code == 404
    for act in Activity.objects.all()[:5]:
        assert 'DG-' not in json.dumps(act.data)


def test_audit_list_principal_vs_manager_scope(world):
    a = give(delegate='becki@example.test').data            # dan -> becki, fixture
    b = give(login='ivy@example.test', delegate='mgr@example.test').data   # ivy -> mgr, fixture
    c = post(GRANTS, {'delegate_login': 'zed@example.test', 'scope_kind': 'all', 'idempotency_key': 'o'}, board='other').data
    post(GRANTS + f"/{a['id']}/revoke")

    def ids(r):
        return {g['id'] for g in r.data['grants']}

    dan = get(AUDIT)
    assert dan.status_code == 200 and dan.data['scope'] == 'own' and ids(dan) == {a['id']}
    kinds = sorted(e['kind'] for e in dan.data['events'])
    assert kinds == ['created', 'revoked']
    assert all(e['grant'] == a['public_id'] and e['board'] == 'fixture' for e in dan.data['events'])
    delegate = get(AUDIT, login='becki@example.test')
    assert delegate.data['scope'] == 'own' and ids(delegate) == {a['id']}      # as delegate
    assert ids(get(AUDIT, login='mgr@example.test', board='fixture')) >= {a['id'], b['id']}
    mgr = get(AUDIT, login='mgr@example.test')
    assert mgr.data['scope'] == 'board' and ids(mgr) == {a['id'], b['id']} and c['id'] not in ids(mgr)
    assert {e['grant'] for e in mgr.data['events']} == {a['public_id'], b['public_id']}
    assert ids(get(AUDIT, login='ivy@example.test')) == {b['id']}               # a reader sees only own
    assert ids(get(AUDIT, login='zed@example.test', board='other')) == {c['id']}
    other_mgr = get(AUDIT + '?board=fixture', login='zed@example.test', board='other')
    assert other_mgr.status_code == 403                                           # context board wins
    assert get(AUDIT + '?bogus=1', login='dan@example.test').status_code == 400


def test_grant_list_shows_only_own_grants_given_and_received(world):
    a = give().data
    give(login='ivy@example.test', delegate='mgr@example.test')
    r = get(GRANTS).data
    assert [g['id'] for g in r['given']] == [a['id']] and r['received'] == []
    assert r['given'][0]['delegate']['name'] and r['given'][0]['scope_label'] == 'All requests'
    assert get(GRANTS, login='mgr@example.test').data['received'][0]['principal']['login'] == 'ivy@example.test'
    assert get(GRANTS, login='zed@example.test', board='other').data == {'given': [], 'received': []}


def test_registry_tool_parity_delegation():
    reg = registry()
    for oid, method in OPS.items():
        assert oid in reg, oid
        assert reg[oid]['boundary'] == 'staff' and reg[oid]['human_only'] is True and reg[oid]['method'] == method
        if method == 'POST':
            assert reg[oid]['widens_access'] is True or reg[oid]['widens_access'] == 'evaluate_change'
    root = Path(__file__).resolve().parents[3]
    tool_map = json.loads((root / 'backend/dealroom_sign/tool_map.json').read_text())
    tools = {x['operation_id']: x for x in json.loads((root / 'mcp-server/coneshare_mcp/dealroom_tools.json').read_text())}
    for oid in OPS:
        assert tool_map[oid].endswith('not-agent-callable'), oid
        assert oid not in tools, f'an MCP tool exists for the human-only operation {oid}'
    assert not [t for t in tools.values() if '/delegation/' in t['path']]
    # The registration step exposes nothing for them either (it only registers generated tools).
    source = root / 'mcp-server/coneshare_mcp/dealroom.py'
    register = next(n for n in ast.parse(source.read_text()).body if isinstance(n, ast.FunctionDef) and n.name == 'register')
    scope = {'json': json, 'Path': Path, '__file__': str(source), 'RegistryTool': lambda **kw: SimpleNamespace(**kw)}
    exec(compile(ast.Module(body=[register], type_ignores=[]), str(source), 'exec'), scope)
    mcp = Mock()
    scope['register'](mcp)
    exposed = {c.args[0].endpoint['operation_id'] for c in mcp.add_tool.call_args_list}
    assert not exposed & set(OPS) and not [o for o in exposed if 'Delegation' in o]
    # no delegation operation is open to the agent tier by registry classification
    # D3 adds the two sign-for operations; they are checked human-only in test_delegated_signing.py.
    assert not [o for o in reg if 'Delegation' in o and o not in OPS and 'SignFor' not in o and 'Void' not in o and 'Resolve' not in o]
    assert all(reg[o]['human_only'] for o in reg if 'SignFor' in o or 'DelegationVoid' in o)


def test_request_detail_offers_only_the_callers_own_open_slot(world):
    path = PREFIX + f'/requests/{world.req.pk}'
    mine = world.slots['dan@example.test']
    detail = get(path)
    assert detail.status_code == 200, detail.content
    assert detail.data['own_slot'] == {'signer_id': str(mine.pk), 'email': 'dan@example.test'}
    assert str(world.slots['outside@example.test'].pk) not in detail.content.decode()
    assert get(path, login='becki@example.test').data['own_slot'] is None          # no slot of theirs
    assert get(path, via='service:fixture-agent').data['own_slot'] is None          # never for a non-human context
    mine.completed_at = timezone.now()
    mine.save()
    assert get(path).data['own_slot'] is None                                        # a signed slot cannot be delegated


def test_renew_after_deactivation_voids_durably_and_answers_200(world):
    gid = give().data['id']
    becki = world.users['becki']
    becki.is_active = False
    becki.save()
    r = post(GRANTS + f'/{gid}/renew', {})
    assert r.status_code == 200 and r.data['status'] == 'revoked' and r.data['revoked_reason'] == 'binding_changed'
    becki.is_active = True
    becki.save()
    assert not active(gid)                                         # the void was committed, not rolled back
    assert models.SigningGrant.objects.count() == 1
    assert get(GRANTS).data['given'][0]['status'] == 'revoked'


def test_revoking_a_renewed_grant_revokes_the_authority_it_became(world):
    old = give().data
    new = post(GRANTS + f"/{old['id']}/renew", {}).data
    r = post(GRANTS + f"/{old['id']}/revoke")                        # a stale Revoke click on the superseded row
    assert r.status_code == 200 and r.data['id'] == new['id'] and r.data['status'] == 'revoked'
    assert not active(new['id'])
    assert models.SigningGrant.objects.get(pk=new['id']).revoked_reason == 'principal'
    assert post(GRANTS + f"/{old['id']}/revoke").status_code == 200   # still idempotent


def test_replay_must_repeat_the_complete_terms(world):
    now = timezone.now()
    first = give(key='terms', expires_at=(now + timedelta(days=300)).isoformat(), notify_principal=True)
    assert first.status_code == 201
    same = give(key='terms', expires_at=(now + timedelta(days=300)).isoformat(), notify_principal=True)
    assert same.status_code == 200 and same.data['id'] == first.data['id']
    for changed in ({'expires_at': (now + timedelta(days=1)).isoformat()}, {'notify_principal': False}, {'expires_at': None}):
        clash = give(key='terms', **{'expires_at': (now + timedelta(days=300)).isoformat(), 'notify_principal': True, **changed})
        assert clash.status_code == 422 and clash.data['reason'] == 'idempotency_conflict', changed
    assert models.SigningGrant.objects.count() == 1


def test_one_off_follows_slot_liveness_and_never_outlives_the_slot(world):
    from dealroom_sign.delegation import grant_is_valid
    mine = world.slots['dan@example.test']
    base = {'delegate_login': 'becki@example.test', 'scope_kind': 'request', 'request_id': str(world.req.pk), 'signer_id': str(mine.pk)}
    mine.signing_expires_at = timezone.now() + timedelta(days=3)
    mine.save()
    ok = post(GRANTS, {**base, 'idempotency_key': 'a'})
    assert ok.status_code == 201
    assert models.SigningGrant.objects.get().expires_at <= mine.signing_expires_at          # capped at the slot deadline
    assert get(PREFIX + f'/requests/{world.req.pk}').data['own_slot']['signer_id'] == str(mine.pk)
    # the slot link expires: the grant is no longer valid, listed as ended, and nothing new can be made for it
    mine.signing_expires_at = timezone.now() - timedelta(seconds=1)
    mine.save()
    assert not grant_is_valid(models.SigningGrant.objects.get(), timezone.now())
    assert get(GRANTS).data['given'][0]['status'] == 'ended'
    assert get(PREFIX + f'/requests/{world.req.pk}').data['own_slot'] is None
    r = post(GRANTS, {**base, 'idempotency_key': 'b'})
    assert r.status_code == 422 and r.data['reason'] == 'slot_closed'
    assert post(GRANTS + f"/{models.SigningGrant.objects.get().pk}/renew", {}).data['reason'] == 'not_renewable'
    # a newer request revision obsoletes the old slot as well
    mine.signing_expires_at = timezone.now() + timedelta(days=3)
    mine.revision = 'old'
    mine.save()
    assert get(GRANTS).data['given'][0]['status'] == 'ended'
    assert post(GRANTS, {**base, 'idempotency_key': 'c'}).data['reason'] == 'slot_closed'


def test_update_binding_can_rename_a_login_and_grants_stay_void(world):
    from dealroom_sign.bindings import update_binding
    gid = give().data['id']
    update_binding('fixture', 'becki@example.test', login='becki.new@example.test')
    b = models.BoardStaffBinding.objects.get(pk=world.b['becki'].pk)
    assert b.login == 'becki.new@example.test' and b.authority_epoch == 2 and not active(gid)
    update_binding('fixture', 'becki.new@example.test', login='becki@example.test')
    assert not active(gid)


def test_lock_order_is_bindings_then_grants_and_grant_locks_skip_nullable_joins(world, tmp_path):
    """SQLite ignores row locks, so record the lock requests: one global order (bindings by pk, then grants),
    and a grant lock never covers the nullable request/access joins (PostgreSQL refuses FOR UPDATE there)."""
    from django.db.models.query import QuerySet
    log = []
    original = QuerySet.select_for_update

    def spy(self, *args, **kwargs):
        log.append((self.model.__name__, kwargs.get('of'), str(self.query)))
        return original(self, *args, **kwargs)

    one_off = post(GRANTS, {'delegate_login': 'becki@example.test', 'scope_kind': 'request', 'request_id': str(world.req.pk),
                            'signer_id': str(world.slots['dan@example.test'].pk), 'idempotency_key': 'oo'}).data
    standing = give(delegate='ivy@example.test').data

    def sequence(action):
        log.clear()
        with patch.object(QuerySet, 'select_for_update', spy):
            action()
        return list(log)

    def check(seq, what, relock=False):
        models_ = [m for m, _, _ in seq]
        if 'SigningGrant' in models_ and 'BoardStaffBinding' in models_:
            assert models_.index('BoardStaffBinding') < models_.index('SigningGrant'), (what, models_)
            if not relock:                                         # nothing re-takes a binding after a grant lock
                assert max(i for i, m in enumerate(models_) if m == 'BoardStaffBinding') < models_.index('SigningGrant'), (what, models_)
        for model, of, sql in seq:
            if model == 'BoardStaffBinding' and '"login" =' not in sql:        # a multi-row lock must be ordered
                assert 'ORDER BY' in sql, (what, sql)
            if 'JOIN' in sql:                                          # a joined lock covers the locked model's row only
                assert of == ('self',), (what, model, of)

    seq = sequence(lambda: post(GRANTS + f"/{one_off['id']}/renew", {}))
    check(seq, 'renew one-off'); assert [m for m, _, _ in seq][0] == 'BoardStaffBinding'
    seq = sequence(lambda: post(GRANTS + f"/{standing['id']}/revoke"))
    check(seq, 'revoke standing'); assert [m for m, _, _ in seq] == ['BoardStaffBinding', 'SigningGrant']
    seq = sequence(lambda: give(delegate='mgr@example.test'))
    check(seq, 'create'); assert [m for m, _, _ in seq] == ['BoardStaffBinding']
    path = tmp_path / 'm.json'
    path.write_text(json.dumps({'board_id': 'fixture', 'requests': [], 'bindings': [
        {'login': f'{n}@example.test', 'send_user_id': world.users[n].pk, 'signer_email': f'{n}@example.test', 'role': r, 'enabled': n != 'ivy'}
        for n, r in [('dan', 'writer'), ('becki', 'writer'), ('mgr', 'manager'), ('ivy', 'reader')]]}))
    seq = sequence(lambda: call_command('import_board_sign', manifest=str(path), apply=True))
    check(seq, 'import', relock=True); first = seq[0]
    assert first[0] == 'BoardStaffBinding' and 'board_id' in first[2] and 'ORDER BY' in first[2], first      # whole board, up front
    second = seq[1]
    assert second[0] == 'SigningGrant' and 'board_id' in second[2] and 'ORDER BY' in second[2], second       # then its live grants, one ordered pass


def test_stale_authentication_or_slot_ownership_cannot_create_a_grant(world):
    """The caller authenticated before the binding changed: creation under the lock must notice."""
    from dealroom_sign.bindings import update_binding
    from dealroom_sign.delegation import create_grant, resolve_one_off
    stale = models.BoardStaffBinding.objects.get(pk=world.b['dan'].pk)               # what authentication loaded
    update_binding('fixture', 'dan@example.test', signer_email='someone.else@example.test')
    with pytest.raises(Exception) as caught:
        create_grant(stale, via='tailscale', delegate_login='becki@example.test', scope_kind='all', expires_at=None,
                     notify_principal=True, idempotency_key='stale-1')
    assert getattr(caught.value, 'status_code', None) == 403
    assert models.SigningGrant.objects.count() == 0
    # one-off: ownership is re-checked against the locked binding, not the earlier resolution
    update_binding('fixture', 'dan@example.test', signer_email='dan@example.test')   # restore (epoch moves again)
    fresh = models.BoardStaffBinding.objects.get(pk=world.b['dan'].pk)
    slot = world.slots['dan@example.test']
    models.SignerAccess.objects.filter(pk=slot.pk).update(email='moved@example.test')
    slot.refresh_from_db()
    with pytest.raises(Exception) as caught:
        create_grant(fresh, via='tailscale', delegate_login='becki@example.test', scope_kind='request', expires_at=None,
                     notify_principal=True, idempotency_key='stale-2', request_row=world.req, access=slot)
    assert getattr(caught.value, 'reason', None) == 'not_your_slot'
    assert models.SigningGrant.objects.count() == 0


def test_renewal_replay_must_repeat_the_terms_and_key(world):
    now = timezone.now()
    gid = give().data['id']
    first = post(GRANTS + f'/{gid}/renew', {'expires_at': (now + timedelta(days=40)).isoformat(), 'idempotency_key': 'r-1'})
    assert first.status_code == 201
    same = post(GRANTS + f'/{gid}/renew', {'expires_at': (now + timedelta(days=40)).isoformat(), 'idempotency_key': 'r-1'})
    assert same.status_code == 200 and same.data['id'] == first.data['id']
    for body in ({'expires_at': (now + timedelta(days=200)).isoformat(), 'idempotency_key': 'r-1'},
                 {'expires_at': (now + timedelta(days=40)).isoformat(), 'idempotency_key': 'r-other'},
                 {'idempotency_key': 'r-1'}):
        clash = post(GRANTS + f'/{gid}/renew', body)
        assert clash.status_code == 422 and clash.data['reason'] == 'idempotency_conflict', body
    assert models.SigningGrant.objects.count() == 2


def test_lazy_invalidation_takes_row_locks_in_primary_key_order(world):
    import dealroom_sign.delegation as delegation
    ids = [give(delegate=d).data['id'] for d in ('becki@example.test', 'ivy@example.test', 'mgr@example.test')]
    user = world.users['dan']
    user.is_active = False                                  # the principal goes: all three grants fall at once
    user.save()
    order = []
    original = delegation._void
    def spy(grant, *a, **kw):
        order.append(grant.pk)
        return original(grant, *a, **kw)
    with patch.object(delegation, '_void', spy):
        r = get(GRANTS, login='becki@example.test')                         # the delegate's read triggers the settling
    assert r.status_code == 200
    assert len(order) == 1
    with patch.object(delegation, '_void', spy):
        order.clear()
        mgr = get(AUDIT, login='mgr@example.test')                          # the manager's read settles the other two
    assert mgr.status_code == 200 and len(order) == 2 and order == sorted(order)
    assert all(models.SigningGrant.objects.get(pk=i).revoked_reason == 'binding_changed' for i in ids)


def test_revoking_locks_the_whole_renewal_chain_in_pk_order(world):
    from django.db.models.query import QuerySet
    first = give().data
    second = post(GRANTS + f"/{first['id']}/renew", {}).data
    third = post(GRANTS + f"/{second['id']}/renew", {}).data
    log, original = [], QuerySet.select_for_update
    def spy(self, *a, **kw):
        log.append((self.model.__name__, kw.get('of'), str(self.query)))
        return original(self, *a, **kw)
    with patch.object(QuerySet, 'select_for_update', spy):
        r = post(GRANTS + f"/{first['id']}/revoke")
    assert r.status_code == 200 and r.data['id'] == third['id'] and r.data['status'] == 'revoked'
    assert [m for m, _, _ in log] == ['BoardStaffBinding', 'SigningGrant'], log          # bindings first, then the chain once
    assert log[1][1] == ('self',) and 'ORDER BY' in log[1][2] and 'ORDER BY' in log[0][2]
    assert all(models.SigningGrant.objects.get(pk=x['id']).revoked_at for x in (first, second, third))


def test_settle_processes_grants_in_pk_order_whatever_the_list_order(world):
    import dealroom_sign.delegation as delegation
    ids = [give(delegate=d).data['id'] for d in ('becki@example.test', 'ivy@example.test', 'mgr@example.test')]
    rows = list(models.SigningGrant.objects.select_related('principal__send_user', 'delegate__send_user').filter(pk__in=ids))
    rows.sort(key=lambda g: g.pk, reverse=True)
    user = world.users['dan']
    user.is_active = False
    user.save()
    seen, original = [], delegation._void
    with patch.object(delegation, '_void', lambda g, *a, **k: (seen.append(g.pk), original(g, *a, **k))[1]):
        delegation.settle(rows)
    assert seen == sorted(seen) and len(seen) == 3


def test_delegate_changed_between_lookup_and_lock_cannot_be_granted(world):
    """The delegate is looked up before the lock; a rename/remap in between must not let the grant snapshot the new identity."""
    import dealroom_sign.delegation as delegation
    from dealroom_sign.bindings import update_binding
    original, done = delegation._lock, []

    def racing(*pks):
        if not done:
            done.append(1)
            update_binding('fixture', 'becki@example.test', login='ivy.moved@example.test')    # rename after the lookup
        return original(*pks)

    with patch.object(delegation, '_lock', racing):
        r = give(delegate='becki@example.test')
    assert r.status_code == 422 and r.data['reason'] == 'delegate_not_on_board'
    assert models.SigningGrant.objects.count() == 0
    done.clear()

    def remapping(*pks):
        if not done:
            done.append(1)
            update_binding('fixture', 'ivy@example.test', send_user=world.users['zed'])        # remap after the lookup
        return original(*pks)

    with patch.object(delegation, '_lock', remapping):
        r = give(delegate='ivy@example.test')
    assert r.status_code == 422 and r.data['reason'] == 'delegate_disabled'
    assert models.SigningGrant.objects.count() == 0


def test_listing_settles_given_and_received_in_one_global_pk_order(world):
    import dealroom_sign.delegation as delegation
    others = ('becki', 'ivy', 'mgr')
    for other in others:
        assert give(login='dan@example.test', delegate=f'{other}@example.test').status_code == 201      # dan gives
        assert give(login=f'{other}@example.test', delegate='dan@example.test').status_code == 201      # dan receives
    for other in others:                                  # everyone else leaves: all six grants fall in one read
        world.users[other].is_active = False
        world.users[other].save()
    order, original = [], delegation._void
    with patch.object(delegation, '_void', lambda g, *a, **k: (order.append(g.pk), original(g, *a, **k))[1]):
        r = get(GRANTS, login='dan@example.test')
    assert r.status_code == 200 and len(order) == 6 and order == sorted(order), order          # given + received, one pass
    assert {g['status'] for g in r.data['given'] + r.data['received']} == {'revoked'}
    order.clear()                                         # and a second read, or the audit view, writes nothing more
    with patch.object(delegation, '_void', lambda g, *a, **k: (order.append(g.pk), original(g, *a, **k))[1]):
        assert get(GRANTS, login='dan@example.test').status_code == 200
        assert get(AUDIT, login='dan@example.test').status_code == 200
    assert order == []


def test_revoke_sees_a_renewal_that_commits_while_it_waits_for_the_binding_locks(world):
    import dealroom_sign.delegation as delegation
    first = give().data
    original, done = delegation._lock, []

    def racing(*pks):
        if not done:
            done.append(1)
            with transaction.atomic():
                delegation.renew_grant(world.b['dan'], first['id'], via='tailscale')            # a renewal slips in first
        return original(*pks)

    with patch.object(delegation, '_lock', racing):
        r = post(GRANTS + f"/{first['id']}/revoke")
    assert r.status_code == 200
    rows = list(models.SigningGrant.objects.all())
    assert len(rows) == 2 and all(g.revoked_at for g in rows)                                    # the new authority is gone too
    assert r.data['id'] == str(next(g.pk for g in rows if g.supersedes_id))
