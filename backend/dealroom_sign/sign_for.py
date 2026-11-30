"""Delegated signing (PRD R9, EDD sign-delegated-signing slice D3).

A delegate signs for a principal on the board. This module is the only writer of `DelegatedSigning`.

* `decide` is the web half: it checks everything under the EDD lock order, then journals one immutable
  decision and returns. Nothing is written to Sign before that decision commits, and no HTTP call is made
  while a database lock is held.
* `advance` is the worker half (one dispatcher process, `run_sign_for_dispatcher`): create marks, insert the
  mark text first, apply the principal's typed fields, verify, complete. A write is never re-sent after an
  ambiguous dispatch; recovery is by positive read-back only, otherwise the slot stays `fenced`.
* `gate` / `validate_marks` / `check_certificate` are the publication-side integrity checks.
"""
import hashlib
import json
import re
import threading
import unicodedata
import uuid
from contextlib import contextmanager
from datetime import timedelta

from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import F
from django.utils import timezone
from rest_framework import status
from rest_framework.exceptions import APIException

from . import delegation
from .client import Documenso, SignError
from .counterparty import access_state
from .models import (BoardStaffBinding, DelegatedSigning, SignatureRequest, SignCredential,
                     SignerAccess, SigningGrant, Workflow)
from .requests import board_config

MARK_LABEL = 'fleet-delegation-v1'
SUPPORTED_TYPES = {'SIGNATURE', 'INITIALS', 'NAME', 'EMAIL', 'DATE', 'TEXT'}
QUIET = timedelta(minutes=15)                 # a principal write this recent blocks sign-for
FENCE_ATTENTION = timedelta(minutes=15)       # a fenced op this old is Needs attention (Void is the only exit)
MAX_NAME = 60
MAX_ATTESTATION = 1024
DEADLINE_SECONDS = 35
SIGNIN_LABEL = {'tailscale': 'Board sign-in (Tailscale)', 'cloudflare': 'Board sign-in (Cloudflare Access)'}
AUTH_LABEL = 'Board sign-in (Tailscale), authorized delegate'

_state = threading.local()


@contextmanager
def locks_held():
    """Marks a database-lock section so tests (and a guard) can prove no HTTP call happens inside one."""
    _state.depth = getattr(_state, 'depth', 0) + 1
    try:
        yield
    finally:
        _state.depth -= 1


def holding_lock():
    return getattr(_state, 'depth', 0) > 0


class SignForError(APIException):
    """409 (or 422) with the `{code, reason}` body the board passes through."""
    status_code = status.HTTP_409_CONFLICT

    def __init__(self, code, reason='', status_code=None):
        super().__init__(code)
        self.code, self.reason = code, reason or code
        if status_code:
            self.status_code = status_code


# ------------------------------------------------------------------ wording and text

def clean_name(value):
    text = unicodedata.normalize('NFC', value or '')
    text = ''.join(ch for ch in text if unicodedata.category(ch)[0] != 'C')
    return re.sub(r'\s+', ' ', text).strip()[:MAX_NAME]


def _norm(text):
    return re.sub(r'\s+', ' ', unicodedata.normalize('NFKC', text or '')).casefold()


_RESERVED = re.compile(r'signed\s*for\b.*\bby\b.*\(\s*authori[sz]ed\s*\)', re.S)


def reserved_wording(text):
    """True for text that mimics the delegation mark or carries its label (EDD §7.1, r4 #34, r5 #38)."""
    if not isinstance(text, str) or text.startswith('data:image/'):
        return False
    flat = _norm(text)
    return 'fleet-delegation' in flat or bool(_RESERVED.search(flat))


def reserved_in_value(value):
    if isinstance(value, str):
        return reserved_wording(value)
    if isinstance(value, dict):
        return any(reserved_in_value(v) for v in value.values())
    if isinstance(value, (list, tuple)):
        return any(reserved_in_value(v) for v in value)
    return False


def display_name(binding):
    user = binding.send_user
    return clean_name(getattr(user, 'name', '') or '') or clean_name(binding.login)


def initials(name):
    return ''.join(part[0] for part in name.split()[:3]).upper()


def mark_text(principal_name, delegate_name):
    return f'Signed for {principal_name} by {delegate_name} (authorized)'


def disclosure(principal_name, public_id):
    text = (f'I have reviewed this document and sign it for {principal_name} under the authority they gave me '
            f'(grant {public_id}). My name, sign-in and device are recorded.')
    return {'text': text, 'hash': hashlib.sha256(text.encode()).hexdigest()}


def certificate_line(op):
    a = op.plan['attestation_base']
    return (f"Signed by {a['delegate']} ({a['delegate_email']}) for {a['principal']} — authorized delegate, "
            f"grant {a['grant']} ({a['scope']}; granted {a['granted_at']} by {a['principal']})")


def hash_line(sha256):
    return f'Document as sent · SHA-256 {sha256}'


# ------------------------------------------------------------------ delegability

def managed(access):
    """A board-managed request (delegation wording rules apply only there)."""
    row = access.request
    return bool(row is not None and board_config(row.board_id))


def enabled_board(board):
    return board_config(board).get('delegation_enabled') is True


def provisioned():
    """Send's record that Sign is configured for the certificate line (EDD §7.2 'one renderer')."""
    record = getattr(settings, 'SIGN_DELEGATION_CERTIFICATE', None) or {}
    return bool(record.get('include_signing_certificate') is True and record.get('playwright_pdf') is False)


def principal_binding(access, board):
    rows = list(BoardStaffBinding.objects.select_related('send_user').filter(board_id=board, enabled=True,
        signer_email__iexact=(access.email or '').strip()))
    return rows[0] if len(rows) == 1 else None


def _recipient(envelope, access):
    return next((r for r in envelope.get('recipients', []) if str(r.get('id')) == str(access.native_recipient_id)), None)


def principal_fields(envelope, access):
    return [f for f in envelope.get('fields', []) if str(f.get('recipientId')) == str(access.native_recipient_id)]


def delegable(access, row, envelope):
    """-> (principal binding | None, reason code | None, human reason)."""
    board = row.board_id
    if (not row.workflow_id or row.workflow.purpose != 'room_document' or not board_config(board)
            or str(row.workflow.owner_id) not in {str(i) for i in board_config(board).get('owner_ids', [])}):
        return None, 'not_delegable', 'This request is not managed on a board.'
    if not enabled_board(board):
        return None, 'not_delegable', 'Delegated signing is not turned on for this board.'
    if not provisioned():
        return None, 'not_delegable', 'Signing for someone is waiting for the certificate setup.'
    principal = principal_binding(access, board)
    if principal is None:
        return None, 'not_delegable', 'No single board person is the signer on this slot.'
    person = _recipient(envelope, access)
    if person is None:
        return None, 'not_delegable', 'This signer is not on the request.'
    expected = unicodedata.normalize('NFC', (getattr(principal.send_user, 'name', '') or '')).strip()
    actual = unicodedata.normalize('NFC', (person.get('name') or '')).strip()
    if not expected or expected != actual:
        return None, 'not_delegable', f"The name on this request doesn't match {expected or 'the signer'}'s board name."
    if (envelope.get('documentMeta') or {}).get('typedSignatureEnabled') is False:
        return None, 'not_delegable', 'Typed signatures are turned off on this request.'
    fields = principal_fields(envelope, access)
    if not any(f.get('type') == 'SIGNATURE' for f in fields):
        return None, 'not_delegable', 'This slot has no signature field.'
    if any(f.get('type') not in SUPPORTED_TYPES for f in fields):
        return None, 'not_delegable', 'This slot has field types that only the signer can complete.'
    return principal, None, ''


# ------------------------------------------------------------------ geometry

def page_size(workflow, page):
    """(width pt, height pt) of the source page; patched in tests."""
    from pypdf import PdfReader
    from .storage import source_bytes
    import io
    reader = PdfReader(io.BytesIO(source_bytes(workflow.source_version)))
    box = reader.pages[page - 1].mediabox
    return float(box.width), float(box.height)


def _overlap(a, b):
    return a[0] < b[0] + b[2] and b[0] < a[0] + a[2] and a[1] < b[1] + b[3] and b[1] < a[1] + a[3]


def text_fits(text, width_pct, page_width_pt):
    from reportlab.pdfbase.pdfmetrics import stringWidth
    return stringWidth(text, 'Helvetica', 8) <= page_width_pt * width_pct / 100 - 4


def mark_geometry(sig, others, text, workflow):
    """EDD §7.1: under the signature, never overlapping a field, fitting at 8 pt. -> box or None."""
    x = float(sig['positionX'])
    w = min(max(float(sig['width']), 28.0), 98.0 - x)
    h = 2.0
    y = float(sig['positionY']) + float(sig['height']) + 0.3
    if w <= 0 or y + h > 98.0:
        return None
    box = [round(x, 4), round(y, 4), round(w, 4), h]
    for other in others:
        if other.get('page') == sig['page'] and _overlap(box, [float(other['positionX']), float(other['positionY']),
                                                              float(other['width']), float(other['height'])]):
            return None
    width_pt, height_pt = page_size(workflow, sig['page'])
    if h * height_pt / 100 < 9.6 or not text_fits(text, w, width_pt):
        return None
    return box


# ------------------------------------------------------------------ plan

def _scope_label(grant):
    return delegation.SCOPE_LABELS.get(grant.scope_kind, grant.scope_kind)


def build_plan(*, op_id, access, row, envelope, principal, delegate, grant, values, via, preview=False):
    """Everything the worker will write, fixed before the decision. Raises SignForError on a block."""
    principal_name, delegate_name = display_name(principal), display_name(delegate)
    fields = principal_fields(envelope, access)
    editable = {str(f['id']): f for f in fields if f['type'] == 'TEXT'}
    if not isinstance(values, dict) or set(values) - set(editable):
        raise SignForError('invalid_sign_for', 'values_invalid', 422)
    planned = []
    for f in fields:
        fid, kind = str(f['id']), f['type']
        if kind == 'DATE':
            continue                                   # auto-inserted by native Finish
        if kind == 'SIGNATURE':
            value = principal_name
        elif kind == 'INITIALS':
            value = initials(principal_name)
        elif kind == 'NAME':
            value = principal_name
        elif kind == 'EMAIL':
            value = (access.email or '').strip().lower()
        else:
            value = values.get(fid, '')
            if not isinstance(value, str) or len(value) > 500 or any(unicodedata.category(c)[0] == 'C' for c in value):
                raise SignForError('invalid_sign_for', 'values_invalid', 422)
            if reserved_wording(value):
                raise SignForError('invalid_sign_for', 'reserved_wording', 422)
            if not value.strip() and (f.get('fieldMeta') or {}).get('required') and not preview:
                raise SignForError('invalid_sign_for', 'value_required', 422)
            if not value.strip():
                continue
        planned.append({'id': fid, 'type': kind, 'value': value, 'page': f.get('page')})
    base = {'principal': principal_name, 'delegate': delegate_name,
            'delegate_email': delegate.send_user.email or delegate.login, 'grant': grant.public_id,
            'scope': _scope_label(grant), 'granted_at': grant.created_at.date().isoformat()}
    text = mark_text(principal_name, delegate_name)
    others = [f for f in envelope.get('fields', []) if str(f.get('recipientId')) != '__none__']
    marks = []
    for f in fields:
        if f['type'] != 'SIGNATURE':
            continue
        box = mark_geometry(f, others + [{'page': m['page'], 'positionX': m['box'][0], 'positionY': m['box'][1],
                                           'width': m['box'][2], 'height': m['box'][3]} for m in marks], text, access.workflow)
        if box is None:
            raise SignForError('mark_no_room', f"Ask the sender to leave a line under {principal_name}'s signature")
        attestation = {'v': 1, 'delegation': op_id, 'envelope': access.workflow.envelope_id,
                       'item': access.workflow.item_ids[0], 'recipient': int(access.native_recipient_id)
                       if str(access.native_recipient_id).isdigit() else access.native_recipient_id,
                       'signature_field': str(f['id']), 'page': f['page'], 'box': box,
                       'delegate': delegate_name, 'delegate_email': base['delegate_email'],
                       'delegate_signin': SIGNIN_LABEL.get(via, 'Board sign-in'), 'principal': principal_name,
                       'grant': grant.public_id, 'scope': base['scope'], 'granted_at': base['granted_at'],
                       'granted_by': f'{principal_name}, verified board sign-in'}
        label = MARK_LABEL + ' ' + json.dumps(attestation, sort_keys=True, separators=(',', ':'), ensure_ascii=False)
        if len(label.encode()) > MAX_ATTESTATION + len(MARK_LABEL) + 1:
            raise SignForError('mark_no_room', 'The names are too long to record on the page')
        marks.append({'for_field': str(f['id']), 'page': f['page'], 'box': box, 'label': label, 'text': text,
                      'attestation': attestation})
    return {'v': 1, 'fields': planned, 'marks': marks, 'attestation_base': base, 'mark_text': text,
            'principal': principal_name, 'delegate': delegate_name, 'recipient': str(access.native_recipient_id),
            'envelope': access.workflow.envelope_id, 'item': access.workflow.item_ids[0], 'done': [], 'via': via}


# ------------------------------------------------------------------ native access

def fetch_snapshot(access):
    """The native envelope (one read, before any transaction). Patched in tests."""
    work = access.workflow
    credential = SignCredential.objects.get(owner=work.owner, enabled=True)
    with Documenso(credential) as client:
        envelope = client.get(work.envelope_id)
    from .workflows import validate_envelope
    validate_envelope(work, envelope)
    return envelope


class NativeGateway:
    """The principal's slot as the worker sees it: owner API for marks, the private listener for the slot."""

    def __init__(self, access, ip='', ua=''):
        self.access, self.ip, self.ua = access, ip, ua

    def _client(self):
        return Documenso(SignCredential.objects.get(owner=self.access.workflow.owner, enabled=True))

    def read(self):
        with self._client() as client:
            return client.get(self.access.workflow.envelope_id)

    def audit(self):
        with self._client() as client:
            return client.audit(self.access.workflow.envelope_id)['data']

    def create_marks(self, specs):
        with self._client() as client:
            result = client.request('POST', 'envelope/field/create-many', json={
                'envelopeId': self.access.workflow.envelope_id, 'data': specs}).json()
        return [str(f['id']) for f in result.get('data', result.get('fields', []))]

    def delete_field(self, field_id):
        with self._client() as client:
            client.request('POST', 'envelope/field/delete', json={'fieldId': field_id})

    def _trpc(self, name, payload):
        import httpx
        from pathlib import Path
        from . import recipient_proxy as proxy
        key = Path(settings.FLEET_PROXY_KEY_FILE).read_text().strip()
        public = proxy.origin()
        headers = {'x-fleet-proxy-key': key, 'X-Forwarded-Host': public.split('://', 1)[1], 'X-Forwarded-Proto': 'https',
                   'Origin': public, 'Content-Type': 'application/json', 'User-Agent': (self.ua or 'fleet-sign-for')[:300]}
        if self.ip:
            headers['X-Forwarded-For'] = self.ip
        try:
            response = httpx.post(settings.SIGN_RECIPIENT_INTERNAL_URL.rstrip('/') + '/api/trpc/' + name,
                                  json={'json': payload}, headers=headers, timeout=10, follow_redirects=False)
        except httpx.TransportError:
            raise SignError('sign_transport_error', uncertain=True) from None
        if response.status_code >= 500:
            raise SignError(f'sign_http_{response.status_code}', uncertain=True)
        if response.status_code >= 300:
            text = response.text
            raise SignError('already_signed' if 'RECIPIENT_ALREADY_SIGNED' in text else f'sign_http_{response.status_code}')
        return response.json()

    def sign_field(self, field_id, field_type, value):
        kind = field_type.lower()
        body = {'type': kind, 'value': value}
        if kind == 'signature':
            body['isBase64'] = False
        self._trpc('envelope.field.sign', {'token': self.access.native_token, 'fieldId': field_id,
                                           'fieldValue': body})

    def uninsert(self, field_id, field_type):
        self.sign_field(field_id, field_type, False if field_type == 'DATE' else None)

    def complete(self, document_id):
        self._trpc('recipient.completeDocumentWithToken', {'token': self.access.native_token, 'documentId': document_id})


def gateway_for(op):
    return NativeGateway(op.access, op.client_ip if _valid_ip(op.client_ip) else '', op.client_ua)


def _valid_ip(value):
    import ipaddress
    try:
        ipaddress.ip_address(value or '')
        return True
    except ValueError:
        return False


# ------------------------------------------------------------------ facts and revision

def record_private_fact(workflow, kind, source_id, data=None):
    """A workflow-scoped fact. Never mirrored to the organisation-wide Activity (EDD §3, r3 #28)."""
    from .evidence import instant
    from .models import ObservedSignEvent
    data = data or {}
    ObservedSignEvent.objects.get_or_create(workflow=workflow, source_id=str(source_id), kind=kind, defaults={
        'occurred_at': instant(data.get('occurred_at')) or timezone.now(), 'recipient_id': data.get('recipient_id'),
        'actor_email': data.get('actor_email'), 'name': data.get('actor_name'), 'payload': {'data': data}})


def bump(request_row_id):
    SignatureRequest.objects.filter(pk=request_row_id).update(delegation_revision=F('delegation_revision') + 1)


def snapshot_marker(row):
    """(delegation_revision, fence active) captured before native reads and rechecked before save/serve."""
    revision = SignatureRequest.objects.filter(pk=row.pk).values_list('delegation_revision', flat=True).first()
    fenced = DelegatedSigning.objects.filter(access__workflow_id=row.workflow_id, state__in=DelegatedSigning.ACTIVE).exists()
    return revision, fenced


def fence_for(access):
    """The active op on a slot, or None."""
    return DelegatedSigning.objects.filter(access=access, state__in=DelegatedSigning.ACTIVE).select_related('delegate__send_user').first()


def guard_principal_write(access):
    """Called in the short transaction before the proxy forwards any principal-session native POST (EDD §3)."""
    with transaction.atomic():
        locked = SignerAccess.objects.select_for_update().get(pk=access.pk)
        op = fence_for(locked)
        if op is not None:
            raise DelegationBusy(display_name(op.delegate))
        SignerAccess.objects.filter(pk=locked.pk).update(principal_write_at=timezone.now())


class DelegationBusy(SignError):
    def __init__(self, delegate_name):
        super().__init__('delegation_in_progress')
        self.delegate_name = delegate_name


# ------------------------------------------------------------------ panel (GET) and decision (POST)

def op_view(op):
    if op is None:
        return None
    mapping = {'decided': 'signing', 'staging': 'signing', 'completing': 'signing', 'signed': 'signed',
               'failed': 'failed', 'fenced': 'finishing', 'paused': 'finishing', 'terminal': 'failed'}
    out = {'state': mapping[op.state], 'op_id': str(op.pk)}
    if op.state in ('failed', 'terminal'):
        out['reason'] = op.error or ('request_ended' if op.state == 'terminal' else 'failed')
    if op.state == 'fenced' and op.fenced_at and timezone.now() - op.fenced_at >= FENCE_ATTENTION:
        out['needs_attention'] = True
    return out


def matching_grant(principal, delegate, access, now, *, lock=False):
    """Most specific valid grant: this request's one-off, then standing `all`; newest first."""
    base = SigningGrant.objects.filter(principal=principal, delegate=delegate, revoked_at__isnull=True,
                                       expires_at__gt=now, board_id=principal.board_id)
    if lock:
        base = base.select_for_update(of=('self',))
    for grant in list(base.filter(scope_kind='request', access=access).order_by('-created_at', '-pk')) + \
            list(base.filter(scope_kind='all').order_by('-created_at', '-pk')):
        if delegation.grant_is_valid(grant, now):
            return grant
    return None


def panel(request, row, access, delegate):
    """GET sign-for. A caller with no grant learns only that."""
    now = timezone.now()
    latest = DelegatedSigning.objects.filter(access=access, delegate=delegate).order_by('-created_at').first()
    envelope = fetch_snapshot(access)
    principal, code, reason = delegable(access, row, envelope)
    grant = matching_grant(principal, delegate, access, now) if principal else None
    if principal is None and code:
        # The slot is not delegable at all: say why to anyone holding a grant on this board, else nothing.
        holder = SigningGrant.objects.filter(delegate=delegate, board_id=row.board_id, revoked_at__isnull=True,
                                             expires_at__gt=now).exists()
        return {'principal': None, 'grant': None, 'fields': [], 'mark_text': '', 'disclosure': None,
                'blocked': {'code': code, 'reason': reason if holder else 'no_grant'} if holder else {'code': 'no_grant', 'reason': 'no_grant'},
                **({'operation': op_view(latest)} if latest else {})}
    if grant is None:
        return {'principal': None, 'grant': None, 'fields': [], 'mark_text': '', 'disclosure': None,
                'blocked': {'code': 'no_grant', 'reason': 'no_grant'}, **({'operation': op_view(latest)} if latest else {})}
    pname = display_name(principal)
    blocked = None
    if latest is not None and latest.state in DelegatedSigning.ACTIVE:
        blocked = {'code': 'slot_busy', 'reason': 'slot_busy'}
    elif access_state(access) != 'welcome':
        blocked = {'code': 'not_your_turn', 'reason': 'not_your_turn'}
    else:
        from .recipient_proxy import eligible
        if not eligible(access, envelope):
            blocked = {'code': 'not_your_turn', 'reason': 'not_your_turn'}
        elif any(f.get('inserted') for f in principal_fields(envelope, access)):
            blocked = {'code': 'principal_active', 'reason': f'{pname} has started signing this themselves'}
        elif access.principal_write_at and now - access.principal_write_at < QUIET:
            blocked = {'code': 'principal_active', 'reason': f'{pname} has started signing this themselves'}
        else:
            try:
                build_plan(op_id='preview', access=access, row=row, envelope=envelope, principal=principal,
                           delegate=delegate, grant=grant, values={}, via='tailscale', preview=True)
            except SignForError as exc:
                if exc.code == 'mark_no_room':
                    blocked = {'code': exc.code, 'reason': exc.reason}
    fields = []
    for f in principal_fields(envelope, access):
        kind = f['type']
        prefill = {'SIGNATURE': pname, 'NAME': pname, 'INITIALS': initials(pname),
                   'EMAIL': (access.email or '').strip().lower()}.get(kind)
        fields.append({'id': str(f['id']), 'type': kind, 'page': f.get('page'),
                       'label': (f.get('fieldMeta') or {}).get('label') or kind.title(),
                       'required': bool((f.get('fieldMeta') or {}).get('required')), 'prefill': prefill,
                       'editable': kind == 'TEXT'})
    record_review_view(access, delegate)
    return {'principal': {'name': pname, 'login': principal.login},
            'grant': {'public_id': grant.public_id, 'scope_label': _scope_label(grant), 'expires_at': grant.expires_at,
                      'granted_at': grant.created_at},
            'fields': fields, 'mark_text': mark_text(pname, display_name(delegate)),
            'disclosure': disclosure(pname, grant.public_id), 'blocked': blocked,
            **({'operation': op_view(latest)} if latest else {})}


def record_review_view(access, delegate):
    record_private_fact(access.workflow, 'signer.delegate_review_viewed',
                        f'review:{access.pk}:{delegate.pk}:{timezone.now().date().isoformat()}',
                        {'recipient_id': access.native_recipient_id, 'actor_email': delegate.send_user.email,
                         'actor_name': display_name(delegate)})


def _denial(principal, delegate, now):
    """Why no grant applies: revoked (including voided by a binding change), expired, or never given."""
    ever = SigningGrant.objects.filter(principal=principal, delegate=delegate, board_id=principal.board_id)
    if ever.filter(revoked_at__isnull=False).exists() or ever.filter(expires_at__gt=now).exists():
        return SignForError('revoked', 'revoked')
    if ever.exists():
        return SignForError('expired', 'expired')
    return SignForError('no_grant', 'no_grant')


def _lock_all(access_id, principal_id, delegate_id):
    """EDD lock order: SignerAccess, both bindings (pk order), both Send users, then the grant."""
    access = SignerAccess.objects.select_for_update().select_related('workflow').get(pk=access_id)
    bindings = {b.pk: b for b in BoardStaffBinding.objects.select_related('send_user')
                .filter(pk__in=[principal_id, delegate_id]).order_by('pk').select_for_update(of=('self',))}
    from core.models import User
    list(User.objects.filter(pk__in=[b.send_user_id for b in bindings.values()]).order_by('pk').select_for_update(of=('self',), no_key=True))
    return access, bindings


def decide(row, access, delegate_binding, *, values, disclosure_hash, pages_viewed, client, idempotency_key, via, snapshot):
    """Step 0. One transaction; returns (op, created). `snapshot` was fetched before any lock."""
    now0 = timezone.now()
    principal0, code, reason = delegable(access, row, snapshot)
    if principal0 is None:
        raise SignForError(code, reason)
    if matching_grant(principal0, delegate_binding, access, now0) is None:
        raise _denial(principal0, delegate_binding, now0)
    snapshot_generation = access.generation
    op_id = str(uuid.uuid4())
    with transaction.atomic(), locks_held():
        locked_access, bindings = _lock_all(access.pk, principal0.pk, delegate_binding.pk)
        principal, delegate = bindings.get(principal0.pk), bindings.get(delegate_binding.pk)
        replay = DelegatedSigning.objects.filter(access=locked_access, idempotency_key=idempotency_key).first()
        if replay is not None:
            if replay.delegate_id != delegate_binding.pk:
                raise SignForError('slot_busy', 'idempotency_conflict')
            return replay, False
        now = timezone.now()                                  # a fresh clock, after the locks
        if principal is None or delegate is None or locked_access.generation != snapshot_generation \
                or locked_access.native_token != access.native_token:
            raise SignForError('snapshot_changed', 'snapshot_changed')
        grant = matching_grant(principal, delegate, locked_access, now, lock=True)
        if grant is None:
            raise _denial(principal, delegate, now)
        if fence_for(locked_access) is not None:
            raise SignForError('slot_busy', 'slot_busy')
        if access_state(locked_access) != 'welcome':
            raise SignForError('not_your_turn', 'not_your_turn')
        from .recipient_proxy import eligible
        if not eligible(locked_access, snapshot):
            raise SignForError('not_your_turn', 'not_your_turn')
        pname = display_name(principal)
        if any(f.get('inserted') for f in principal_fields(snapshot, locked_access)):
            raise SignForError('principal_active', f'{pname} has started signing this themselves')
        if locked_access.principal_write_at and now - locked_access.principal_write_at < QUIET:
            raise SignForError('principal_active', f'{pname} has started signing this themselves')
        if disclosure_hash != disclosure(pname, grant.public_id)['hash']:
            raise SignForError('invalid_sign_for', 'disclosure_changed', 422)
        plan = build_plan(op_id=op_id, access=locked_access, row=row, envelope=snapshot, principal=principal,
                          delegate=delegate, grant=grant, values=values, via=via)
        decision = {'allowed': True, 'decided_at': now.isoformat(), 'grant_id': str(grant.pk), 'grant_public_id': grant.public_id,
                    'grant_revoked_at_seen': grant.revoked_at.isoformat() if grant.revoked_at else None,
                    'principal_epoch': principal.authority_epoch, 'delegate_epoch': delegate.authority_epoch,
                    'check': 'grant_is_valid+delegable+eligible'}
        try:
            with transaction.atomic():
                op = DelegatedSigning.objects.create(
                    pk=op_id, access=locked_access, grant=grant, delegate=delegate, access_generation=locked_access.generation,
                    state='decided', plan=plan, decision=decision,
                    review={'pages_viewed': sorted({int(p) for p in pages_viewed if isinstance(p, int)})[:500],
                            'disclosure_hash': disclosure_hash, 'consented_at': now.isoformat()},
                    client_ip=(client.get('ip') or '')[:64], client_ua=(client.get('user_agent') or '')[:300],
                    idempotency_key=idempotency_key, created_at=now)
        except IntegrityError:
            raise SignForError('slot_busy', 'slot_busy') from None
        bump(row.pk)
        delegation._event(grant, 'used', delegate.login, via, {'delegation': op_id, 'request_id': str(row.pk)}, now)
        record_private_fact(locked_access.workflow, 'signer.delegate_signed_for', 'decided:' + op_id,
                            {'recipient_id': locked_access.native_recipient_id, 'actor_email': delegate.send_user.email,
                             'actor_name': display_name(delegate), 'grant': grant.public_id, 'principal': pname,
                             'delegation': op_id, 'occurred_at': now.isoformat()})
        return op, True


# ------------------------------------------------------------------ worker

def _set(op, **changes):
    """One atomic state write; always bumps the request-wide revision."""
    with transaction.atomic():
        DelegatedSigning.objects.filter(pk=op.pk).update(**changes)
        row = SignatureRequest.objects.filter(workflow_id=op.access.workflow_id).first()
        if row:
            bump(row.pk)
    for key, value in changes.items():
        setattr(op, key, value)


def _fact(op, kind, extra=None):
    record_private_fact(op.access.workflow, kind, f'{kind}:{op.pk}',
                        {'recipient_id': op.access.native_recipient_id, 'delegation': str(op.pk),
                         'actor_email': op.delegate.send_user.email, 'actor_name': display_name(op.delegate),
                         'principal': op.plan.get('principal'), 'grant': op.decision.get('grant_public_id'), **(extra or {})})


def _fence(op, reason):
    _set(op, state='fenced', error=reason[:200], fenced_at=op.fenced_at or timezone.now())
    _fact(op, 'signer.delegation_fenced', {'reason': reason})
    return op


def _fail(op, reason):
    _set(op, state='failed', error=reason[:200], completed_at=timezone.now())
    _fact(op, 'signer.delegation_failed', {'reason': reason})
    return op


def _marks_in(envelope, op):
    return [f for f in envelope.get('fields', []) if str((f.get('fieldMeta') or {}).get('label', '')).startswith(MARK_LABEL)
            and f'"delegation":"{op.pk}"' in (f.get('fieldMeta') or {}).get('label', '')]


def _inserted(envelope, field_id):
    f = next((f for f in envelope.get('fields', []) if str(f['id']) == str(field_id)), None)
    return f if f and f.get('inserted') else None


def _insert_audit(audit, field_id, value, since):
    """Positive evidence that exactly the planned value was inserted after the dispatch."""
    from .evidence import instant
    for row in audit:
        if row.get('type') != 'DOCUMENT_FIELD_INSERTED':
            continue
        data = row.get('data') or {}
        field = data.get('field') or {}
        at = instant(row.get('createdAt'))
        if str(field.get('fieldId', field.get('id'))) == str(field_id) and field.get('data') == value and (since is None or at is None or at >= since):
            return True
    return False


def _completed_audit(audit, recipient_id, since):
    from .evidence import instant
    for row in audit:
        if row.get('type') == 'DOCUMENT_RECIPIENT_COMPLETED' and str((row.get('data') or {}).get('recipientId', row.get('recipientId', ''))) in {str(recipient_id), ''}:
            at = instant(row.get('createdAt'))
            if since is None or at is None or at >= since:
                return row.get('id')
    return None


def _mark_specs(op):
    specs = []
    for m in op.plan['marks']:
        x, y, w, h = m['box']
        specs.append({'recipientId': int(op.plan['recipient']) if str(op.plan['recipient']).isdigit() else op.plan['recipient'],
                      'envelopeItemId': op.plan['item'], 'type': 'TEXT', 'page': m['page'], 'positionX': x, 'positionY': y,
                      'width': w, 'height': h,
                      'fieldMeta': {'type': 'text', 'label': m['label'], 'fontSize': 8, 'textAlign': 'left', 'required': True}})
    return specs


def advance(op, gateway=None):
    """Advance one op by as many confirmed steps as possible. Safe to call again after any crash."""
    op = DelegatedSigning.objects.select_related('access__workflow', 'delegate__send_user', 'grant').get(pk=op.pk)
    gateway = gateway or gateway_for(op)
    if op.state in ('signed', 'failed', 'terminal'):
        return op
    now = timezone.now()
    try:
        envelope = gateway.read()
    except SignError:
        return op                                      # nothing to learn; try again next cycle
    if envelope.get('status') in ('REJECTED', 'CANCELLED'):
        _set(op, state='terminal', error='request_ended', completed_at=now)
        _fact(op, 'signer.delegation_terminal', {'status': envelope.get('status')})
        return op
    recipient = _recipient(envelope, op.access) or {}
    audit = None
    if recipient.get('signingStatus') == 'SIGNED':
        audit = gateway.audit()
        done = _completed_audit(audit, op.access.native_recipient_id, op.dispatched_at)
        if done and op.dispatched_at:
            return _signed(op, done)
    if op.state == 'paused':
        return op
    if op.access.signing_expires_at <= now:
        if op.state == 'decided':                       # nothing was written yet: a clean failure
            return _fail(op, 'slot_expired')
        _set(op, state='paused', error='slot_expired')  # staged writes can no longer be undone natively
        _fact(op, 'signer.delegation_fenced', {'reason': 'slot_expired'})
        return op
    if op.state == 'fenced':
        return _recover_fenced(op, gateway, envelope)
    if op.dispatched_at and now - op.dispatched_at > timedelta(seconds=DEADLINE_SECONDS) and op.state in ('staging', 'completing'):
        return _fence(op, 'deadline_exceeded')       # the op's total budget is spent: positive evidence or Void only
    if op.state == 'decided':
        _set(op, state='staging', step='marks', dispatched_at=now)
    return _stage(op, gateway, envelope)


def _recover_fenced(op, gateway, envelope):
    """A fenced op moves only on positive evidence (a completed recipient with its audit row, handled in
    `advance`) or a rejected/cancelled request. It never re-sends a write; the human exit is Void."""
    return op


def _planned_values(op, marks):
    """[(field id, {'type','value'})] for the marks' text, then the principal's fields, in write order."""
    out = []
    by_for = {m['for_field']: m for m in op.plan['marks']}
    for field in sorted(marks, key=lambda f: str(f['id'])):
        label = (field.get('fieldMeta') or {}).get('label', '')
        try:
            attestation = json.loads(label[len(MARK_LABEL) + 1:])
        except ValueError:
            continue
        out.append((str(field['id']), {'type': 'TEXT', 'value': by_for[attestation['signature_field']]['text']}))
    out.extend((p['id'], p) for p in op.plan['fields'])
    return out


def _stage(op, gateway, envelope):
    # --- step 1: create marks (never re-sent after an ambiguous dispatch) ---
    if op.step == 'marks':
        _set(op, step='marks:dispatched')
        try:
            ids = gateway.create_marks(_mark_specs(op))
        except SignError as exc:
            if not exc.uncertain:
                return _fail(op, exc.code)                 # definite refusal, nothing was written
            return _readback_marks(op, gateway)
        _set(op, mark_field_ids=ids, step='fields')
        envelope = gateway.read()
    elif op.step == 'marks:dispatched':
        return _readback_marks(op, gateway)
    if op.step.startswith('field:') and op.step.endswith(':dispatched'):
        return _confirm_field(op, gateway)
    # --- step 2: mark text first, then the principal's fields; every value is fixed in the plan ---
    marks = _marks_in(envelope, op)
    if len(marks) != len(op.plan['marks']):
        return _fence(op, 'marks_not_confirmed')
    for fid, planned in _planned_values(op, marks):
        if fid in op.plan['done']:
            continue
        _set(op, step=f'field:{fid}:dispatched')
        try:
            gateway.sign_field(fid, planned['type'], planned['value'])
        except SignError as exc:
            if not exc.uncertain:
                return _compensate(op, gateway, exc.code)
            return _confirm_field(op, gateway)
        _mark_done(op, fid)
    # --- step 3: verify by read ---
    _set(op, step='verify')
    envelope = gateway.read()
    if not _verified(op, envelope, gateway):
        return _fence(op, 'verify_mismatch')
    return _complete(op, gateway)


def _mark_done(op, fid):
    plan = dict(op.plan)
    plan['done'] = list(plan['done']) + [fid]
    _set(op, plan=plan, step='fields')


def _readback_marks(op, gateway):
    envelope = gateway.read()
    found = _marks_in(envelope, op)
    if len(found) == len(op.plan['marks']):
        _set(op, mark_field_ids=[str(f['id']) for f in found], step='fields')
        return _stage(op, gateway, envelope)
    return _fence(op, 'create_unconfirmed')


def _confirm_field(op, gateway):
    fid = op.step.split(':')[1]
    envelope = gateway.read()
    marks = _marks_in(envelope, op)
    planned = dict(_planned_values(op, marks)).get(fid)
    audit = gateway.audit()
    if planned and _inserted(envelope, fid) and _insert_audit(audit, fid, planned['value'], op.dispatched_at):
        _mark_done(op, fid)
        return _stage(op, gateway, envelope)
    return _fence(op, 'write_unconfirmed')


def _verified(op, envelope, gateway):
    marks = _marks_in(envelope, op)
    planned = _planned_values(op, marks)
    expected = {fid for fid, _ in planned}
    inserted = {str(f['id']) for f in principal_fields(envelope, op.access) if f.get('inserted')} | \
        {str(f['id']) for f in marks if f.get('inserted')}
    date_fields = {str(f['id']) for f in principal_fields(envelope, op.access) if f['type'] == 'DATE'}
    if len(marks) != len(op.plan['marks']) or (inserted - date_fields) != expected:
        return False
    for f in marks:
        if f.get('customText') != op.plan['mark_text']:
            return False
    return True


def _complete(op, gateway):
    _set(op, state='completing', step='complete')
    secondary = (gateway.read().get('secondaryId') or '')
    document_id = int(secondary.removeprefix('document_')) if re.fullmatch(r'document_[0-9]+', secondary) else None
    try:
        gateway.complete(document_id)
    except SignError as exc:
        if exc.code == 'already_signed':
            return _after_complete(op, gateway)
        if exc.uncertain:
            return _after_complete(op, gateway, ambiguous=True)
        return _compensate(op, gateway, exc.code)
    return _after_complete(op, gateway)


def _after_complete(op, gateway, ambiguous=False):
    envelope = gateway.read()
    recipient = _recipient(envelope, op.access) or {}
    done = _completed_audit(gateway.audit(), op.access.native_recipient_id, op.dispatched_at) \
        if recipient.get('signingStatus') == 'SIGNED' else None
    if done:
        return _signed(op, done)
    return _fence(op, "completion_unconfirmed")


def _signed(op, audit_id):
    _set(op, state='signed', completion_audit_id=str(audit_id), completed_at=timezone.now(), error='')
    _fact(op, 'signer.delegated_completed', {'audit_id': str(audit_id)})
    from . import delegation_mail
    delegation_mail.on_signed(op)
    return op


def _compensate(op, gateway, reason):
    """Definite refusal: clear Finish-inserted DATE fields, uninsert planned fields, delete marks, re-read."""
    try:
        envelope = gateway.read()
        for f in principal_fields(envelope, op.access):
            if f['type'] == 'DATE' and f.get('inserted'):
                gateway.uninsert(str(f['id']), 'DATE')
        for fid, planned in _planned_values(op, _marks_in(envelope, op)):
            if _inserted(envelope, fid):
                gateway.uninsert(fid, planned['type'])
        for f in _marks_in(envelope, op):
            gateway.delete_field(str(f['id']))
        after = gateway.read()
        clean = not _marks_in(after, op) and not any(f.get('inserted') for f in principal_fields(after, op.access))
    except SignError:
        clean = False
    if not clean:
        return _fence(op, 'compensation_unconfirmed')
    return _fail(op, reason)


def next_op():
    return DelegatedSigning.objects.filter(state__in=('decided', 'staging', 'completing', 'fenced')).order_by('created_at', 'pk').first()


def run_once(gateway_factory=None):
    """The dispatcher body: one op, one cycle. The command loops over this."""
    op = next_op()
    if op is None:
        return None
    gateway = gateway_factory(op) if gateway_factory else None
    return advance(op, gateway)


# ------------------------------------------------------------------ void and publication gate

def void_workflow(workflow, client=None):
    """Void: commit `voided_at` under the Workflow lock first, then cancel. Returns (voided, reason)."""
    with transaction.atomic():
        locked = Workflow.objects.select_for_update().get(pk=workflow.pk)
        if locked.state == 'done':
            return False, 'already_signed'
        Workflow.objects.filter(pk=locked.pk).update(voided_at=timezone.now())
        row = SignatureRequest.objects.filter(workflow=locked).first()
        if row:
            bump(row.pk)
    if client is not None:
        client.cancel(workflow.envelope_id, workflow.external_id)
    return True, ''


def validate_marks(workflow, envelope):
    """Every `fleet-delegation-v1` field must belong to a DelegatedSigning of its slot and match the journal."""
    ops = {str(op.pk): op for op in DelegatedSigning.objects.filter(access__workflow=workflow).select_related('access')}
    for field in envelope.get('fields', []):
        meta = field.get('fieldMeta') or {}
        label = str(meta.get('label', ''))
        if not label.startswith(MARK_LABEL):
            continue
        try:
            attestation = json.loads(label[len(MARK_LABEL) + 1:])
        except ValueError:
            raise SignError('delegation_mark_mismatch') from None
        op = ops.get(str(attestation.get('delegation')))
        planned = next((m for m in (op.plan.get('marks', []) if op else []) if m['label'] == label), None)
        if (op is None or planned is None or str(field.get('recipientId')) != str(op.access.native_recipient_id)
                or op.state == 'failed' or field.get('page') != planned['page']
                or [round(float(field.get(k, 0)), 4) for k in ('positionX', 'positionY', 'width', 'height')] != [round(v, 4) for v in planned['box']]
                or (field.get('inserted') and field.get('customText') != planned['text'])):
            raise SignError('delegation_mark_mismatch')


def gate(workflow, envelope, audit_rows=()):
    """EDD §6.5: before any filing, History or mail, every SIGNED recipient with a non-failed op must resolve."""
    if workflow.voided_at and DelegatedSigning.objects.filter(access__workflow=workflow).exists():
        raise SignError('completed_after_void')
    validate_marks(workflow, envelope)
    signed = {str(r['id']) for r in envelope.get('recipients', []) if r.get('signingStatus') == 'SIGNED'}
    for access in SignerAccess.objects.filter(workflow=workflow, native_recipient_id__in=signed):
        ops = [o for o in DelegatedSigning.objects.filter(access=access).order_by('created_at') if o.state != 'failed']
        for op in ops:
            if op.state != 'signed' or not op.decision.get('allowed') or not op.completion_audit_id:
                raise SignError('delegation_unresolved')
            marks = _marks_in(envelope, op)
            if len(marks) != len(op.plan['marks']) or not all(f.get('inserted') for f in marks):
                raise SignError('delegation_mark_mismatch')


def check_certificate(workflow, certificate_pdf, sealed_pdf=None):
    """Post-seal check on the standalone certificate and the sealed PDF's embedded certificate pages."""
    import io
    from pypdf import PdfReader
    ops = list(DelegatedSigning.objects.filter(access__workflow=workflow, state='signed').select_related('access', 'delegate__send_user'))
    if not ops:
        return
    for name, pdf in (('certificate', certificate_pdf), ('sealed', sealed_pdf)):
        if pdf is None:
            continue
        text = re.sub(r'\s+', ' ', ' '.join(p.extract_text() or '' for p in PdfReader(io.BytesIO(pdf)).pages))
        if hash_line(workflow.source_sha256) not in text:
            raise SignError('delegation_certificate_mismatch')
        for op in ops:
            if re.sub(r'\s+', ' ', certificate_line(op)) not in text:
                raise SignError('delegation_certificate_mismatch')
            if name == 'sealed' and any(m['text'] not in text for m in op.plan['marks']):
                raise SignError('delegation_certificate_mismatch')


def signing_rows(board, binding, manager):
    """Delegated signings for the audit endpoint (own rows as principal/delegate; the whole board for a manager)."""
    rows = DelegatedSigning.objects.select_related('grant', 'delegate__send_user', 'access__workflow') \
        .filter(grant__board_id=board)
    if not manager:
        rows = rows.filter(grant__principal=binding) | rows.filter(delegate=binding)
    return [{'id': str(op.pk), 'grant': op.grant.public_id, 'state': op.state, 'delegate': display_name(op.delegate),
             'principal': op.plan.get('principal'), 'decided_at': op.decision.get('decided_at'),
             'completed_at': op.completed_at, 'error': op.error or None}
            for op in rows.order_by('-created_at')[:delegation.AUDIT_LIMIT]]


def notify_slot_open(access, envelope):
    """A delegable slot opened: tell the delegates who hold a matching standing or one-off grant (board link only)."""
    row = access.request
    if row is None or not enabled_board(row.board_id):
        return
    principal, code, _ = delegable(access, row, envelope)
    if principal is None:
        return
    now = timezone.now()
    grants = SigningGrant.objects.select_related('delegate__send_user').filter(
        principal=principal, revoked_at__isnull=True, expires_at__gt=now, board_id=row.board_id)
    delegates = {g.delegate_id: g.delegate for g in grants if g.scope_kind == 'all' or g.access_id == access.pk}
    from . import delegation_mail
    delegation_mail.on_slot_open(access, row, principal, list(delegates.values()))
