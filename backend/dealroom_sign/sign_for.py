"""Delegated signing (PRD R9, EDD sign-delegated-signing slice D3).

A delegate signs for a principal on the board. This module is the only writer of `DelegatedSigning`.

* `decide` is the web half: it checks everything under the EDD lock order, then journals one immutable
  decision and returns. Nothing is written to Sign before that decision commits, and no HTTP call is made
  while a database lock is held.
* `advance` is the worker half (one dispatcher process, `run_sign_for_dispatcher`): create marks, insert the
  mark text first, apply the principal's typed fields, verify, complete. A write is never re-sent after an
  ambiguous dispatch; recovery is by positive read-back only, otherwise the slot stays `fenced`.
* `gate` / `validate_marks` are the publication-side integrity checks. Nothing here reads Sign's rendered PDF text:
  the proof of delegation is Send's own journal (`delegation_certificate.py`).
* A Finish that a Void or a closed envelope overtook goes to `needs_review` and leaves it only on a bound completion
  row or a recorded human resolution: no state moves by time or by the absence of evidence (amendment 1).
"""
import hashlib
import json
import re
import threading
import unicodedata
import uuid
from contextlib import contextmanager
import datetime
from datetime import timedelta

import httpx
from django.conf import settings
from django.db import IntegrityError, OperationalError, connection, transaction
from django.db.models import F
from django.utils import timezone
from rest_framework import status
from rest_framework.exceptions import APIException, NotFound, PermissionDenied

from . import delegation
from .client import Documenso, SignError
from .counterparty import access_state
from .models import (BoardStaffBinding, DelegatedSigning, DelegationEvidence, SignatureRequest, SignCredential,
                     SignerAccess, SigningGrant, Workflow)
from .requests import board_config

MARK_LABEL = 'fleet-delegation-v1'
SUPPORTED_TYPES = {'SIGNATURE', 'INITIALS', 'NAME', 'EMAIL', 'DATE', 'TEXT'}
QUIET = timedelta(minutes=15)                 # a principal write this recent blocks sign-for
FENCE_ATTENTION = timedelta(minutes=15)       # a fenced op this old is Needs attention (Void is the only exit)
MAX_NAME = 60
MAX_ATTESTATION = 1024
DEADLINE_SECONDS = 35
REVIEW_CADENCE_MAX = 60                       # minutes: a needs_review op is read at 1, 2, 4 ... 60 min (scheduling only)
LOCK_TIMEOUT = '3s'
CLOSED = ('CANCELLED', 'REJECTED', 'COMPLETED')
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
    """409 (or 422) with the `{code, reason}` body the board passes through (plus `extra`)."""
    status_code = status.HTTP_409_CONFLICT

    def __init__(self, code, reason='', status_code=None, extra=None):
        super().__init__(code)
        self.code, self.reason, self.extra = code, reason or code, extra or {}
        if status_code:
            self.status_code = status_code


# ------------------------------------------------------------------ wording and text

def clean_name(value):
    text = unicodedata.normalize('NFC', value or '')
    text = ''.join(ch for ch in text if unicodedata.category(ch)[0] != 'C')
    return re.sub(r'\s+', ' ', text).strip()[:MAX_NAME]


def _norm(text):
    return re.sub(r'\s+', ' ', unicodedata.normalize('NFKC', text or '')).casefold()


_IMAGE_URL = re.compile(r'data:image/(?:png|jpeg|webp);base64,[A-Za-z0-9+/=]{1,2000000}')
_RESERVED = re.compile(r'signed\s*for\b.*\bby\b.*\(\s*authori[sz]ed\s*\)', re.S)


def reserved_wording(text):
    """True for text that mimics the delegation mark or carries its label (EDD §7.1, r4 #34, r5 #38)."""
    if not isinstance(text, str) or _IMAGE_URL.fullmatch(text):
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


# ------------------------------------------------------------------ delegability

def managed(access):
    """A board-managed request (delegation wording rules apply only there)."""
    row = access.request
    return bool(row is not None and board_config(row.board_id))


def enabled_board(board):
    return board_config(board).get('delegation_enabled') is True


def provisioned():
    """Send's record that Sign is configured for the certificate line (EDD §7.2 'one renderer') and that THIS Sign image
    passed the pinned-image e2e test (`test_sign_for_lifecycle_against_pinned_image`): the record stores the tested digest."""
    record = getattr(settings, 'SIGN_DELEGATION_CERTIFICATE', None) or {}
    digest = record.get('tested_image_digest')
    from . import timestamps       # Q9: delegation outside the fictional preview needs the independent timestamp (D4)
    return bool(record.get('include_signing_certificate') is True and record.get('playwright_pdf') is False
                and digest and digest == getattr(settings, 'SIGN_IMAGE_DIGEST', None) and timestamps.ready())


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


def mark_geometry(sig, others, text, sizes):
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
    width_pt, height_pt = sizes[sig['page']]
    if h * height_pt / 100 < 9.6 or not text_fits(text, w, width_pt):
        return None
    return box


# ------------------------------------------------------------------ plan

def signature_page_sizes(access, envelope):
    """{page: (w pt, h pt)} for the principal's signature pages. Reads the source PDF, so it must run before any lock."""
    assert not holding_lock(), 'page sizes read while a database lock is held'
    pages = {f['page'] for f in principal_fields(envelope, access) if f['type'] == 'SIGNATURE'}
    return {page: page_size(access.workflow, page) for page in pages}


def _scope_label(grant):
    return delegation.scope_label(grant)


def build_plan(*, op_id, access, row, envelope, principal, delegate, grant, values, via, sizes, preview=False):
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
                                           'width': m['box'][2], 'height': m['box'][3]} for m in marks], text, sizes)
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
            'principal_email': (access.email or '').strip().lower(), 'principal': principal_name, 'delegate': delegate_name, 'recipient': str(access.native_recipient_id),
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


class _WriteGuard:
    """httpcore network backend wrapper: every write to the socket (request line, headers, each body chunk) is
    checked against the call's end first, so no request byte leaves after it, whatever stalled before."""

    def __init__(self, inner, end, late):
        self.inner, self.end, self.late = inner, end, late

    def _wrap(self, stream):
        return _GuardedStream(stream, self.end, self.late)

    async def connect_tcp(self, *args, **kwargs):
        return self._wrap(await self.inner.connect_tcp(*args, **kwargs))

    async def connect_unix_socket(self, *args, **kwargs):
        return self._wrap(await self.inner.connect_unix_socket(*args, **kwargs))

    async def sleep(self, seconds):
        await self.inner.sleep(seconds)


class _GuardedStream:
    def __init__(self, inner, end, late):
        self.inner, self.end, self.late = inner, end, late

    async def write(self, buffer, timeout=None):
        import time
        if time.monotonic() >= self.end:
            raise self.late()
        await self.inner.write(buffer, timeout)

    async def read(self, max_bytes, timeout=None):
        return await self.inner.read(max_bytes, timeout)

    async def aclose(self):
        await self.inner.aclose()

    async def start_tls(self, *args, **kwargs):
        return _GuardedStream(await self.inner.start_tls(*args, **kwargs), self.end, self.late)

    def get_extra_info(self, info):
        return self.inner.get_extra_info(info)


def _guard_writes(client, end, late):
    """Install `_WriteGuard` on every connection pool the client may use (its transport and proxy mounts). HTTPX
    exposes no public hook at the socket-write boundary, so this reaches into `httpcore` pools; if that shape is
    ever missing, the call is refused before anything is sent (fail closed)."""
    transports = [client._transport, *client._mounts.values()]
    for transport in transports:
        if transport is None:                           # a None mount falls back to the (guarded) default transport
            continue
        if not isinstance(transport, httpx.AsyncHTTPTransport):
            raise SignError('sign_transport_unguarded')
        pool = getattr(transport, '_pool', None)
        if pool is None or not hasattr(pool, '_network_backend'):
            raise SignError('sign_transport_unguarded')
        pool._network_backend = _WriteGuard(pool._network_backend, end, late)


class DeadlineTransport(httpx.BaseTransport):
    """An HTTPX transport that bounds ONE native call by an absolute wall-clock end (`NativeGateway._limit`).

    HTTPX timeouts are per phase (connect, each write, each read), so a slow-but-steady peer can keep a call alive
    long past the budget, and name resolution is not covered at all. Here the whole exchange (resolution,
    connection set-up, upload, response headers and body) runs as one asyncio task under `asyncio.timeout_at(end)`
    on the monotonic clock the end was computed on, so any stall before the task starts counts too. The end is
    checked again right before the request goes to the connection (an HTTPX request hook) and after the answer:
    an answer that arrives after the end is no answer. On expiry the connection is closed mid-flight and the call
    raises an uncertain error: `deadline_exceeded` when the end was the operation's deadline, `sign_call_timeout`
    when it was the per-call cap with budget left. The event loop is closed without waiting for its resolver
    threads. Every request of a paginated read comes through here. `inner` is an async transport (tests); None
    means HTTPX's own, with the environment's proxy rules."""

    def __init__(self, gateway):
        self.gateway, self.inner = gateway, None

    def handle_request(self, request):
        import asyncio
        import time
        end, is_deadline = self.gateway._limit(request.method != 'GET')   # a write past the deadline raises here
        late = lambda: SignError('deadline_exceeded' if is_deadline else 'sign_call_timeout', uncertain=True)
        body = request.read()

        async def last_check(_outgoing):
            if time.monotonic() >= end:
                raise late()

        async def exchange():
            async with asyncio.timeout_at(end):
                # HTTPX's own phase timeouts sit beyond the end, so the end is what stops the call
                async with httpx.AsyncClient(transport=self.inner, timeout=httpx.Timeout(self.gateway.CALL_SECONDS + 1.0),
                                             follow_redirects=False, trust_env=self.inner is None,
                                             event_hooks={'request': [last_check]}) as client:
                    if self.inner is None:
                        _guard_writes(client, end, late)
                    outgoing = client.build_request(request.method, request.url, headers=request.headers, content=body)
                    response = await client.send(outgoing, stream=True)
                    try:
                        raw = b''.join([chunk async for chunk in response.aiter_raw()])
                    finally:
                        await response.aclose()
                    return response.status_code, response.headers.multi_items(), raw, response.extensions.get('http_version')

        loop = asyncio.new_event_loop()
        try:
            status_code, headers, raw, version = loop.run_until_complete(exchange())
        except TimeoutError:
            raise late() from None
        finally:
            try:
                pending = asyncio.all_tasks(loop)
                for task in pending:
                    task.cancel()
                if pending:
                    loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
                loop.run_until_complete(loop.shutdown_asyncgens())
            finally:
                loop.close()                              # executor.shutdown(wait=False): a slow resolver is not waited for
        if time.monotonic() > end:
            raise late()
        extensions = {'http_version': version} if version else {}
        return httpx.Response(status_code, headers=headers, stream=httpx.ByteStream(raw), request=request, extensions=extensions)


class NativeGateway:
    """The principal's slot as the worker sees it: owner API for marks, the private listener for the slot.
    Every call, on both transports, is bounded by an absolute wall-clock end (`DeadlineTransport`): the
    operation's deadline, or the per-call cap if that comes first. After the deadline only reads go out (read-only
    recovery, each with its own cap); a write is refused before anything is sent."""
    CALL_SECONDS = 10.0

    def __init__(self, access, ip='', ua=''):
        self.access, self.ip, self.ua = access, ip, ua
        self.deadline = None
        self.transport = DeadlineTransport(self)

    def set_budget(self, seconds):
        """The operation's remaining total budget (may be negative: spent), as an absolute monotonic deadline."""
        import time
        self.deadline = time.monotonic() + float(seconds)

    def set_deadline(self, wall):
        """The operation's deadline as persisted wall time (dispatch + 35 s), converted with a fresh clock pair, so no
        clock sampled earlier can move the cutoff."""
        import time
        mono, now = time.monotonic(), timezone.now()
        self.deadline = mono + (wall - now).total_seconds()

    def _limit(self, write):
        """(absolute monotonic end of the next call, whether that end is the operation's deadline)."""
        import time
        now = time.monotonic()
        own = now + self.CALL_SECONDS
        if self.deadline is None:
            return own, False
        if self.deadline - now <= 0.05:
            if write:
                raise SignError('deadline_exceeded', uncertain=True)
            return own, False                             # read-only recovery after the deadline
        return (self.deadline, True) if self.deadline <= own else (own, False)

    def _remaining(self):
        """Seconds a write may take right now: at most the per-call cap, never more than what is left of the budget."""
        import time
        end, _ = self._limit(True)
        return min(self.CALL_SECONDS, end - time.monotonic())

    def _client(self):
        client = Documenso(SignCredential.objects.get(owner=self.access.workflow.owner, enabled=True), transport=self.transport)
        client.http.timeout = httpx.Timeout(self.CALL_SECONDS + 1.0)   # the transport's absolute end is what bounds it
        return client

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
            client.request('POST', 'envelope/field/delete', json={'fieldId': int(field_id)})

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
            with httpx.Client(transport=self.transport, timeout=httpx.Timeout(self._remaining()), follow_redirects=False) as client:
                response = client.post(settings.SIGN_RECIPIENT_INTERNAL_URL.rstrip('/') + '/api/trpc/' + name,
                                       json={'json': payload}, headers=headers)
        except httpx.TransportError:
            raise SignError('sign_transport_error', uncertain=True) from None
        if response.status_code >= 500:
            raise SignError(f'sign_http_{response.status_code}', uncertain=True)
        if response.status_code >= 300:
            text = response.text
            raise SignError('already_signed' if 'RECIPIENT_ALREADY_SIGNED' in text else f'sign_http_{response.status_code}')
        return response.json()

    def sign_field(self, field_id, field_type, value):
        """`envelope.field.sign` (packages/trpc .../sign-envelope-field.types.ts): numeric fieldId, upper-case
        FieldType; SIGNATURE/TEXT/NAME/EMAIL/INITIALS take a string (or null to uninsert), DATE a boolean."""
        self._trpc('envelope.field.sign', {'token': self.access.native_token, 'fieldId': int(field_id),
                                           'fieldValue': {'type': field_type.upper(), 'value': value}})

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

def may_void(user, binding, row, ops):
    """Who may Void a request that holds a fenced or paused delegated signature: a board manager, the request's
    creator or a collaborator on it, or the principal or delegate of that very operation. Never an unrelated
    writer (the same ownership idea as revoking a signer's room access)."""
    if binding is None:
        return False
    if binding.role == 'manager' or row.creator_id == user.pk or str(user.pk) in {str(i) for i in (row.collaborator_ids or [])}:
        return True
    return any(op.delegate_id == binding.pk or op.grant.principal_id == binding.pk for op in ops)


def can_resolve(user, binding, row, op):
    """Who may close a review item (amendment 1 §4.1): never that op's own delegate (checked first, whatever else they
    are); then a manager, the request's creator or that op's principal. Collaborators and everyone else: no."""
    if binding is None or op.delegate_id == binding.pk:
        return False
    return binding.role == 'manager' or row.creator_id == user.pk or op.grant.principal_id == binding.pk


def resolvable(op, workflow):
    """The request can never be published as completed (voided, or positively REJECTED) and a correlated read
    showed the envelope closed. A local `cancelled` state is not evidence."""
    closed = (op.resolution or {}).get('closed') or {}
    return bool(op.state == 'needs_review' and closed and (workflow.voided_at is not None or closed.get('status') == 'REJECTED'))


def review_item(request, row, op, binding, detail=False):
    read = (op.resolution or {}).get('last_read') or {}
    item = {'op_id': str(op.pk), 'principal': op.plan.get('principal'), 'delegate': op.plan.get('delegate'), 'state': op.state,
            'call': (op.resolution or {}).get('call'), 'last_read_at': read.get('started_at'),
            'can_resolve': bool(can_resolve(request.user, binding, row, op) and resolvable(op, row.workflow)),
            'outcome': 'needs_review' if op.state == 'needs_review' else 'cancelling' if op.state in DelegatedSigning.ACTIVE
            else op.error if op.error in ('resolved', 'completed_after_void') else 'voided'}
    if detail:
        item.update(last_read=read, cause=op.resolution.get('cause'), resolution_text=op.resolution.get('text'), closed=op.resolution.get('closed'))
    return item


def review_items(request, row, binding, detail=False):
    """Every op whose call the Void recorded, shown to every human viewer. Membership is fixed at the Void."""
    ops = DelegatedSigning.objects.select_related('grant', 'delegate__send_user', 'access__workflow').filter(
        access__workflow=row.workflow, resolution__has_key='call').order_by('created_at', 'pk')
    return [review_item(request, row, op, binding, detail) for op in ops]


def recovery(request, row, human):
    """Request-level state for people who may Void (a stalled or paused delegated signature) and, once Void committed,
    every review item for every human viewer. None when there is nothing to show."""
    binding = getattr(request, 'board_binding', None)
    if not human or binding is None:
        return None
    stalled = [op for op in DelegatedSigning.objects.select_related('grant', 'delegate__send_user', 'access__workflow').filter(
        access__workflow=row.workflow, state__in=('fenced', 'paused')).order_by('-created_at')
        if row.workflow.voided_at is None and may_void(request.user, binding, row, [op])]
    review = review_items(request, row, binding, detail=True)
    if not stalled and not review:
        return None
    base = {**op_view(stalled[0], True), 'principal': stalled[0].plan.get('principal'), 'delegate': stalled[0].plan.get('delegate')} if stalled else {}
    return {**base, 'review': review}


def op_view(op, can_void=False):
    if op is None:
        return None
    mapping = {'decided': 'signing', 'staging': 'signing', 'completing': 'signing', 'signed': 'signed',
               'failed': 'failed', 'fenced': 'finishing', 'paused': 'finishing', 'needs_review': 'finishing', 'terminal': 'failed'}
    out = {'state': mapping[op.state], 'op_id': str(op.pk)}
    voided = op.state not in ('signed', 'failed') and op.access.workflow.voided_at is not None
    if op.state == 'needs_review':
        out.update(state='failed' if voided else 'finishing', reason='needs_review')
    elif voided:                                        # a committed Void is shown at once, before the native cancel lands
        out.update(state='failed', reason=op.error if op.error in ('resolved', 'completed_after_void') else 'voided')
    elif op.state in ('failed', 'terminal'):
        out['reason'] = op.error or ('request_ended' if op.state == 'terminal' else 'failed')
    stalled = not voided and op.state == 'fenced' and op.fenced_at and timezone.now() - op.fenced_at >= FENCE_ATTENTION
    if stalled or (op.state == 'paused' and not voided):
        out.update(needs_attention=True, paused=op.state == 'paused', can_void=can_void)
    return out


def matching_grant(principal, delegate, access, now, *, lock=False):
    """Most specific valid grant that covers this slot: its one-off, then a document-type or counterparty grant, then
    standing `all`; newest first. The request's facts are read fresh on every call."""
    base = SigningGrant.objects.filter(principal=principal, delegate=delegate, revoked_at__isnull=True,
                                       expires_at__gt=now, board_id=principal.board_id)
    if lock:
        base = base.select_for_update(of=('self',))
    facts = delegation.request_facts(access)
    newest = ('-created_at', '-pk')
    for grant in list(base.filter(scope_kind='request', access=access).order_by(*newest)) + \
            list(base.filter(scope_kind__in=delegation.SCOPED).order_by(*newest)) + list(base.filter(scope_kind='all').order_by(*newest)):
        if delegation.grant_is_valid(grant, now) and delegation.grant_covers(grant, access, facts):
            return grant
    return None


def panel(request, row, access, delegate):
    """GET sign-for. A caller with no grant learns only that."""
    now = timezone.now()
    latest = DelegatedSigning.objects.filter(access=access, delegate=delegate).order_by('-created_at').first()
    stub = {'name': latest.plan.get('principal'), 'login': None} if latest else None
    can_void = may_void(request.user, delegate, row, [latest] if latest else [])
    envelope = fetch_snapshot(access)
    principal, code, reason = delegable(access, row, envelope)
    grant = matching_grant(principal, delegate, access, now) if principal else None
    if principal is None and code:
        # The slot is not delegable at all: say why to anyone holding a grant on this board, else nothing.
        holder = SigningGrant.objects.filter(delegate=delegate, board_id=row.board_id, revoked_at__isnull=True,
                                             expires_at__gt=now).exists()
        return {'principal': stub, 'grant': None, 'fields': [], 'mark_text': '', 'disclosure': None,
                'blocked': None if latest else ({'code': code, 'reason': reason} if holder else {'code': 'no_grant', 'reason': 'no_grant'}),
                **({'operation': op_view(latest, can_void)} if latest else {})}
    if grant is None:
        scoped = delegation.live_scoped_kinds(principal, delegate, now)
        none = {'code': 'out_of_scope', 'reason': delegation.out_of_scope_reason(principal, delegate, scoped, to_you=True)} if scoped \
            else {'code': 'no_grant', 'reason': 'no_grant'}
        return {'principal': stub, 'grant': None, 'fields': [], 'mark_text': '', 'disclosure': None,
                'blocked': None if latest else none,
                **({'operation': op_view(latest, can_void)} if latest else {})}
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
                           delegate=delegate, grant=grant, values={}, via='tailscale', preview=True,
                           sizes=signature_page_sizes(access, envelope))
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
            **({'operation': op_view(latest, can_void)} if latest else {})}


def record_review_view(access, delegate):
    record_private_fact(access.workflow, 'signer.delegate_review_viewed',
                        f'review:{access.pk}:{delegate.pk}:{timezone.now().date().isoformat()}',
                        {'recipient_id': access.native_recipient_id, 'actor_email': delegate.send_user.email,
                         'actor_name': display_name(delegate)})


def _denial(principal, delegate, now):
    """Why no grant applies: it does not cover this request, revoked (including voided by a binding change), expired, or never given."""
    kinds = delegation.live_scoped_kinds(principal, delegate, now)
    if kinds:
        return SignForError('out_of_scope', delegation.out_of_scope_reason(principal, delegate, kinds, to_you=True))
    ever = SigningGrant.objects.filter(principal=principal, delegate=delegate, board_id=principal.board_id)
    if ever.filter(revoked_at__isnull=False).exists() or ever.filter(expires_at__gt=now).exists():
        return SignForError('revoked', 'revoked')
    if ever.exists():
        return SignForError('expired', 'expired')
    return SignForError('no_grant', 'no_grant')


def _lock_all(access_id, principal_id, delegate_id):
    """EDD lock order: SignerAccess, both bindings (pk order), both Send users, then the grant."""
    access = SignerAccess.objects.select_related('workflow').select_for_update(of=('self',)).get(pk=access_id)
    bindings = {b.pk: b for b in BoardStaffBinding.objects.select_related('send_user')
                .filter(pk__in=[principal_id, delegate_id]).order_by('pk').select_for_update(of=('self',))}
    from core.models import User
    list(User.objects.filter(pk__in=[b.send_user_id for b in bindings.values()]).order_by('pk').select_for_update(of=('self',), no_key=True))
    return access, bindings


@contextmanager
def _decision_tx(access):
    """The decision's transaction: `Workflow` is the FIRST lock (as for Void, `_authorize` and reconciliation); a lock not
    had within LOCK_TIMEOUT is a retryable 409 with nothing written."""
    try:
        with transaction.atomic(), locks_held():
            if connection.vendor == 'postgresql':
                with connection.cursor() as cursor:
                    cursor.execute(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'")
            Workflow.objects.select_for_update(no_key=True).get(pk=access.workflow_id)
            yield
    except OperationalError as exc:
        if getattr(exc.__cause__, 'sqlstate', None) != '55P03':
            raise
        raise SignForError('busy', 'Try again in a moment.') from None


def decide(row, access, delegate_binding, *, values, disclosure_hash, pages_viewed, client, idempotency_key, via, snapshot):
    """Step 0. One transaction; returns (op, created). `snapshot` was fetched before any lock."""
    now0 = timezone.now()
    principal0, code, reason = delegable(access, row, snapshot)
    if principal0 is None:
        raise SignForError(code, reason)
    if matching_grant(principal0, delegate_binding, access, now0) is None:
        raise _denial(principal0, delegate_binding, now0)
    snapshot_generation = access.generation
    sizes = signature_page_sizes(access, snapshot)           # storage read: before the transaction
    op_id = str(uuid.uuid4())
    with _decision_tx(access):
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
        if Workflow.objects.filter(pk=locked_access.workflow_id, voided_at__isnull=False).exists():
            raise SignForError('not_delegable', 'This request was voided.')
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
                          delegate=delegate, grant=grant, values=values, via=via, sizes=sizes)
        decision = {'allowed': True, 'decided_at': now.isoformat(), 'grant_id': str(grant.pk), 'grant_public_id': grant.public_id,
                    'grant_revoked_at_seen': grant.revoked_at.isoformat() if grant.revoked_at else None,
                    'principal_epoch': principal.authority_epoch, 'delegate_epoch': delegate.authority_epoch,
                    'grant_snapshot': {'public_id': grant.public_id, 'scope': _scope_label(grant), 'granted_at': grant.created_at.isoformat(),
                                       'granted_by': display_name(principal), 'expires_at': grant.expires_at.isoformat()},
                    'check': 'grant_is_valid+delegable+eligible'}
        try:
            with transaction.atomic():
                op = DelegatedSigning.objects.create(
                    pk=op_id, access=locked_access, grant=grant, delegate=delegate, access_generation=locked_access.generation,
                    state='decided', plan=plan, decision=decision,
                    review={'pages_viewed': sorted({int(p) for p in pages_viewed if isinstance(p, int)})[:500],
                            'disclosure_hash': disclosure_hash, 'consented_at': now.isoformat()},
                    client_ip=(client.get('ip') or '')[:64], client_ua=(client.get('user_agent') or '')[:512],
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
    """One atomic state write; always bumps the request-wide revision. The dispatcher (no Workflow lock held) never waits
    for an op row a web writer holds (Void records `resolution.call` on every active op): the cycle yields, and the
    journal's read-back recovers whatever was not recorded."""
    with transaction.atomic():
        if not holding_lock():
            if connection.vendor == 'postgresql':
                with connection.cursor() as cursor:
                    cursor.execute(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'")       # bounded: the revision row too
            list(DelegatedSigning.objects.select_for_update(nowait=True).filter(pk=op.pk).values_list('pk', flat=True))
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


def _insert_audit(audit, field, value, since, recipient_id):
    """Positive evidence that the field's LATEST effective mutation after the dispatch is exactly the planned
    insertion, bound to the recipient. A native `DOCUMENT_FIELD_INSERTED` row has `data.fieldId` = the field's
    secondaryId and `data.field.data` = the inserted value (the typed signature included; the envelope read omits
    it). A later insertion or removal by anyone else supersedes it."""
    from .evidence import instant
    secondary = (field or {}).get('secondaryId')
    if not secondary:
        return False
    latest = None
    for index, row in enumerate(audit):
        if row.get('type') not in ('DOCUMENT_FIELD_INSERTED', 'DOCUMENT_FIELD_UNINSERTED'):
            continue
        data = row.get('data') or {}
        at = instant(row.get('createdAt'))
        if str(data.get('fieldId')) != str(secondary) or (since is not None and (at is None or at < since)):
            continue
        if latest is None or at > latest[0]:
            latest = (at, [row])
        elif at == latest[0]:
            latest[1].append(row)                      # same instant: the native order is not authoritative
    if latest is None:
        return False
    outcomes = {(r.get('type'), json.dumps((r.get('data') or {}).get('field'), sort_keys=True), str((r.get('data') or {}).get('recipientId')))
                for r in latest[1]}
    if len(outcomes) != 1:
        return False                                   # conflicting mutations share the latest timestamp
    row = latest[1][0]
    data = row.get('data') or {}
    return (row.get('type') == 'DOCUMENT_FIELD_INSERTED' and (data.get('field') or {}).get('data') == value
            and str(data.get('recipientId')) == str(recipient_id))


def _completed_audit(audit, recipient_id, since):
    """The bound completion row (the audit row, as a dict) of this recipient at or after `since`, or None."""
    from .evidence import instant
    for row in audit:
        if row.get('type') == 'DOCUMENT_RECIPIENT_COMPLETED' and str((row.get('data') or {}).get('recipientId')) == str(recipient_id):
            at = instant(row.get('createdAt'))
            if since is None or (at is not None and at >= since):
                return row
    return None


def _audit_at(row):
    from .evidence import instant
    at = instant(row.get('createdAt'))
    return at.astimezone(datetime.timezone.utc).isoformat(timespec='microseconds') if at else ''


def _mark_specs(op):
    specs = []
    for m in op.plan['marks']:
        x, y, w, h = m['box']
        specs.append({'recipientId': int(op.plan['recipient']) if str(op.plan['recipient']).isdigit() else op.plan['recipient'],
                      'envelopeItemId': op.plan['item'], 'type': 'TEXT', 'page': m['page'], 'positionX': x, 'positionY': y,
                      'width': w, 'height': h,
                      'fieldMeta': {'type': 'text', 'label': m['label'], 'fontSize': 8, 'textAlign': 'left', 'required': True}})
    return specs


def _deadline(op):
    """The op's deadline in wall time: the persisted dispatch time + 35 s (from now, if nothing is dispatched yet)."""
    return (op.dispatched_at or timezone.now()) + timedelta(seconds=DEADLINE_SECONDS)


def _expired(op):
    return bool(op.dispatched_at and timezone.now() - op.dispatched_at > timedelta(seconds=DEADLINE_SECONDS))


def _under_void_lock(op, commit):
    """Run `commit(voided)` in one short transaction holding the Workflow row lock Void takes (NO KEY UPDATE,
    NOWAIT), with `voided` read fresh under it: an outcome and its facts and notices commit entirely before or
    entirely after a Void. Returns False (nothing written) if the row is busy; the next cycle re-derives it, and
    completion evidence is never waited for here: it is persisted first and `settle_evidence` applies it later."""
    from django.db import OperationalError
    try:
        with transaction.atomic(), locks_held():
            locked = Workflow.objects.select_for_update(nowait=True, no_key=True).get(pk=op.access.workflow_id)
            fresh = DelegatedSigning.objects.select_for_update().get(pk=op.pk)           # then the op row
            for name in ('state', 'step', 'error', 'resolution', 'plan', 'completed_at', 'completion_audit_id'):
                setattr(op, name, getattr(fresh, name))
            commit(locked.voided_at is not None)
        return True
    except OperationalError as exc:
        if getattr(exc.__cause__, 'sqlstate', None) != '55P03':
            raise
    return False


def _voided_now(op):
    """Fresh from the database (never the object cached before a native read): has a Void been committed?"""
    return Workflow.objects.filter(pk=op.access.workflow_id, voided_at__isnull=False).exists()


def _stop(op):
    """Checked at EVERY forward-dispatch boundary. Returns the op to hand back (stop here), or None to proceed.
    A spent budget fences; a Void committed meanwhile just stops (the dispatcher's cancel and read-back finish it)."""
    if _voided_now(op):
        return op
    if _expired(op):
        return _fence(op, 'deadline_exceeded')
    return None


def _call_of(op):
    """The unresolved dispatched native write, as the Void records it: the journal step, 'compensating', or None."""
    if op.step.endswith(':dispatched'):
        return op.step
    return 'compensating' if (op.plan or {}).get('comp_dispatched') else None


def _dispatch_pending(op):
    """The journal shows a native write dispatched whose outcome was never resolved (in any active state: a fenced
    or paused op's unconfirmed write may still land)."""
    return op.step.endswith(':dispatched') or bool((op.plan or {}).get('comp_dispatched'))


def _authorize(op, **journal):
    """The check-then-dispatch boundary of ONE native write, serialised with Void: `void_workflow` takes the same
    Workflow row lock. Under that lock a committed Void stops the write, a spent budget fences it, and otherwise the
    call is journaled as dispatched in the SAME transaction. The lock is released before the call is sent (no HTTP
    under a database lock), so a Void that commits from here on finds the journaled call and reports it in flight
    (`void_workflow`); it can never commit unseen in between. A row already locked (a Void committing, a
    reconcile) means: send nothing now, the next cycle comes back. Returns the op to hand back, or None to send."""
    from django.db import OperationalError
    expired = False
    try:
        with transaction.atomic(), locks_held():
            # NO KEY UPDATE: serialises with Void (same mode) and with reconcile/publication (FOR UPDATE), but not with
            # the FOR KEY SHARE that inserting a row referencing this Workflow takes (a decision on another slot)
            locked = Workflow.objects.select_for_update(nowait=True, no_key=True).get(pk=op.access.workflow_id)
            if locked.voided_at is not None:
                return op
            expired = _expired(op)
            if not expired:
                DelegatedSigning.objects.filter(pk=op.pk).update(**journal)
                row = SignatureRequest.objects.filter(workflow_id=op.access.workflow_id).first()
                if row:
                    bump(row.pk)
    except OperationalError as exc:
        if getattr(exc.__cause__, 'sqlstate', None) != '55P03':      # lock_not_available: yield; anything else is an error
            raise
        return op
    if expired:
        return _fence(op, 'deadline_exceeded')
    for key, value in journal.items():
        setattr(op, key, value)
    return None


def _spent(op):
    """The budget ran out inside a call or its read-back. A journaled write whose answer did not arrive in time is an
    unknown outcome: fenced as `outcome_unknown`, never re-sent (positive read-back of completion, or Void, only)."""
    if op.state not in ('staging', 'completing'):
        return op
    reason = 'outcome_unknown' if _dispatch_pending(op) else 'deadline_exceeded'
    _set(op, state='fenced', error=reason, fenced_at=op.fenced_at or timezone.now())
    _fact(op, 'signer.delegation_fenced', {'reason': reason, 'call': op.step, 'cause': 'deadline_exceeded'})
    return op


def _touch(op):
    """Fair scheduling: an op that was just looked at goes to the back of the queue (no revision bump)."""
    now = timezone.now()
    with transaction.atomic():
        if DelegatedSigning.objects.select_for_update(skip_locked=True).filter(pk=op.pk).exists():
            DelegatedSigning.objects.filter(pk=op.pk).update(last_attempt_at=now)
    op.last_attempt_at = now


def advance(op, gateway=None):
    """Advance one op by as many confirmed steps as possible. Safe to call again after any crash."""
    try:
        return _advance(op, gateway)
    except OperationalError as exc:
        if getattr(exc.__cause__, 'sqlstate', None) != '55P03':      # lock_not_available: a web writer holds the op row; yield
            raise
        return op


def _advance(op, gateway=None):
    op = DelegatedSigning.objects.select_related('access__workflow', 'delegate__send_user', 'grant').get(pk=op.pk)
    gateway = gateway or gateway_for(op)
    if op.state == 'needs_review':
        _touch(op)
        if hasattr(gateway, 'set_deadline'):
            gateway.set_deadline(timezone.now() - timedelta(seconds=1))   # read-only: every write is refused
        return _review(op, gateway)
    if op.state in ('signed', 'failed', 'terminal'):
        return op
    _touch(op)
    now = timezone.now()
    if _expired(op) and op.state in ('staging', 'completing'):
        _spent(op)            # journal the expiry before any read (a failing read must not leave it unrecorded)
    if hasattr(gateway, 'set_deadline'):  # spent budget: writes are refused, reads still run (read-only recovery)
        gateway.set_deadline(_deadline(op))
    try:
        envelope = gateway.read()
    except SignError as exc:
        if exc.code == 'deadline_exceeded':
            return _spent(op)
        return op                                      # nothing to learn; try again next cycle
    if envelope.get('status') in ('REJECTED', 'CANCELLED'):
        def ended(voided):                             # decided under the Void lock, from a fresh `voided_at`
            if op.state not in DelegatedSigning.ACTIVE or op.state == 'needs_review':
                return
            if op.step == 'complete:dispatched':       # a Finish in flight: a closed envelope does not prove it cannot land
                _open_review(op, 'finish_in_flight', envelope, now)
                return
            _set(op, state='terminal', error='voided' if voided else 'request_ended', completed_at=timezone.now())
            _fact(op, 'signer.delegation_terminal', {'status': envelope.get('status'), 'unconfirmed_call': _call_of(op)})
        _under_void_lock(op, ended)
        return op
    voided = op.access.workflow.voided_at is not None
    try:
        return _forward(op, gateway, envelope, voided, now)
    except SignError as exc:
        if exc.code != 'deadline_exceeded':
            raise
        return _spent(op)


def _forward(op, gateway, envelope, voided, now):
    recipient = _recipient(envelope, op.access) or {}
    if recipient.get('signingStatus') == 'SIGNED':
        done = _completed_audit(gateway.audit(), op.access.native_recipient_id, op.dispatched_at)
        if done and op.dispatched_at:
            return _signed(op, done)
    if op.access.signing_expires_at <= now:
        if op.state == 'decided':                       # nothing was written yet: a clean failure
            return _fail(op, 'slot_expired')
        if op.state != 'paused':
            _set(op, state='paused', error='slot_expired')  # staged writes can no longer be undone natively
            _fact(op, 'signer.delegation_fenced', {'reason': 'slot_expired'})
        return op
    if op.state == 'paused':
        return op
    if voided:                                          # a committed Void ends all forward dispatch (read-back above still runs)
        if op.state == 'decided':
            _set(op, state='terminal', error='voided', completed_at=now)
        return op
    if op.state == 'fenced':
        return _recover_fenced(op, gateway, envelope)
    if _expired(op) and op.state in ('staging', 'completing'):
        return _spent(op)                             # the op's total budget is spent: positive evidence or Void only
    if op.state == 'decided':
        _set(op, state='staging', step='marks', dispatched_at=timezone.now())
        if hasattr(gateway, 'set_deadline'):          # the cutoff is re-derived from the value just journaled
            gateway.set_deadline(_deadline(op))
    return _stage(op, gateway, envelope)


def _recover_fenced(op, gateway, envelope):
    """A fenced op moves only on positive evidence. Completion is handled in `advance` (a completed recipient with
    its audit row). A creation or an insertion that turns out to have committed after all resumes from there;
    nothing is ever re-sent. The human exit is Void."""
    if _expired(op) or _voided_now(op):
        return op                                   # read-back may resolve earlier writes, never authorise new ones
    if op.error == 'create_unconfirmed' and len(_marks_in(envelope, op)) == len(op.plan['marks']):
        _set(op, state='staging', error='', step='marks:dispatched')
        return _readback_marks(op, gateway)
    if op.error == 'write_unconfirmed' and op.step.startswith('field:') and _field_confirmed(op, gateway, envelope):
        _set(op, state='staging', error='')
        return _confirm_field(op, gateway)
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
    # a completion that was dispatched (or whose outcome is unknown) is only ever read back
    if op.step in ('complete:dispatched',):
        return _after_complete(op, gateway)
    if op.step == 'compensating':
        return _compensate(op, gateway, op.error or 'compensation')
    # --- step 1: create marks (never re-sent after an ambiguous dispatch) ---
    if op.step == 'marks':
        if (stopped := _authorize(op, step='marks:dispatched')) is not None:
            return stopped
        try:
            ids = gateway.create_marks(_mark_specs(op))
        except SignError as exc:
            if exc.code == 'deadline_exceeded':
                return _spent(op)                          # journaled first; read-back may resolve it later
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
        if (stopped := _authorize(op, step=f'field:{fid}:dispatched')) is not None:
            return stopped
        try:
            gateway.sign_field(fid, planned['type'], planned['value'])
        except SignError as exc:
            if exc.code == 'deadline_exceeded':
                return _spent(op)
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


def _field_confirmed(op, gateway, envelope=None):
    fid = op.step.split(':')[1]
    envelope = envelope or gateway.read()
    marks = _marks_in(envelope, op)
    planned = dict(_planned_values(op, marks)).get(fid)
    field = _inserted(envelope, fid)
    return bool(planned and field and _insert_audit(gateway.audit(), field, planned['value'], op.dispatched_at,
                                                    op.access.native_recipient_id))


def _confirm_field(op, gateway):
    if _field_confirmed(op, gateway):
        _mark_done(op, op.step.split(':')[1])
        return _stage(op, gateway, gateway.read())
    return _fence(op, 'write_unconfirmed')


def _verified(op, envelope, gateway):
    """Exactly the planned fields are inserted, every readable value equals the plan, and every value (the typed
    signature included) is confirmed by its bound insert audit row. A late principal write fails this."""
    marks = _marks_in(envelope, op)
    planned = _planned_values(op, marks)
    expected = {fid for fid, _ in planned}
    fields = {str(f['id']): f for f in envelope.get('fields', [])}
    principal = {str(f['id']): f for f in principal_fields(envelope, op.access)}
    inserted = {fid for fid, f in principal.items() if f.get('inserted')} | {str(f['id']) for f in marks if f.get('inserted')}
    date_fields = {fid for fid, f in principal.items() if f['type'] == 'DATE'}
    if len(marks) != len(op.plan['marks']) or (inserted - date_fields) != expected:
        return False
    audit = gateway.audit()
    for fid, want in planned:
        field = fields.get(fid)
        if field is None or not field.get('inserted'):
            return False
        if want['type'] != 'SIGNATURE' and field.get('customText') != want['value']:
            return False
        if not _insert_audit(audit, field, want['value'], op.dispatched_at, op.access.native_recipient_id):
            return False
    return True


def _complete(op, gateway):
    if (stopped := _stop(op)) is not None:
        return stopped
    _set(op, state='completing', step='complete')
    secondary = (gateway.read().get('secondaryId') or '')
    document_id = int(secondary.removeprefix('document_')) if re.fullmatch(r'document_[0-9]+', secondary) else None
    # the read above may have used the budget or raced a Void; journaled before the call: a restart only reads back
    if (stopped := _authorize(op, step='complete:dispatched')) is not None:
        return stopped
    try:
        gateway.complete(document_id)
    except SignError as exc:
        if exc.code == 'deadline_exceeded':
            return _spent(op)                              # completion evidence, if any, is read back next cycle
        if exc.code == 'already_signed':
            return _after_complete(op, gateway)
        if exc.uncertain:
            return _after_complete(op, gateway)
        return _compensate(op, gateway, exc.code)
    return _after_complete(op, gateway)


def _after_complete(op, gateway):
    envelope = gateway.read()
    recipient = _recipient(envelope, op.access) or {}
    done = _completed_audit(gateway.audit(), op.access.native_recipient_id, op.dispatched_at) \
        if recipient.get('signingStatus') == 'SIGNED' else None
    if done:
        return _signed(op, done)
    return _fence(op, 'completion_unconfirmed')


def _signed(op, row):
    """Record a native completion (`row`: its bound audit row). The evidence is persisted first, without the Workflow
    lock (append-only, idempotent on the audit row id); it is then applied under the Void lock if that is free now, else
    by `settle_evidence` on a later dispatcher pass. A Void commits entirely before (the evidence exit) or after."""
    row = row if isinstance(row, dict) else {'id': row}
    persist_evidence(op, row)
    _settle(op, row)
    return op


def persist_evidence(op, row):
    """Append-only, keyed by op, idempotent on the Sign audit row id. No Workflow or op lock is taken (no FK, so the
    insert never waits on a row Resolve holds), and it commits before any attempt to apply it."""
    DelegationEvidence.objects.bulk_create([DelegationEvidence(op_id=op.pk, audit_id=str(row['id']), audit_at=_audit_at(row))],
                                           ignore_conflicts=True)


def _settle(op, row):
    """Apply the persisted evidence under the normal lock order if the Workflow row is free now (one NOWAIT try)."""
    _under_void_lock(op, lambda voided: _apply_evidence(op, row, voided))


def _apply_evidence(op, row, voided):
    """Under the Workflow and op locks: apply the pending evidence exactly once (`applied_at` in the same transaction)."""
    evidence = DelegationEvidence.objects.filter(op_id=op.pk, audit_id=str(row['id']), applied_at__isnull=True).first()
    if evidence is None:
        return
    if op.state == 'terminal' and (op.resolution or {}).get('resolved_at') or op.state not in DelegatedSigning.ACTIVE:
        if op.completion_audit_id != str(row['id']):
            _append_after_resolution(op, row)               # a resolution or an ended op never loses it: it shows in the history
    elif voided or op.state == 'needs_review' or _voided_now(op):
        _completed_after_void(op, row)
    else:
        _set(op, state='signed', completion_audit_id=str(row['id']), completion_audit_at=_audit_at(row),
             completed_at=timezone.now(), error='')
        _fact(op, 'signer.delegated_completed', {'audit_id': str(row['id'])})
        from . import delegation_mail
        delegation_mail.on_signed(op)
    DelegationEvidence.objects.filter(pk=evidence.pk).update(applied_at=timezone.now())


def settle_evidence():
    """Dispatcher pass: apply persisted evidence that no earlier attempt could (the lock was busy). One NOWAIT try each."""
    for ev in list(DelegationEvidence.objects.filter(applied_at__isnull=True).order_by('recorded_at', 'pk')[:20]):
        op = DelegatedSigning.objects.select_related('access__workflow', 'grant', 'delegate__send_user').filter(pk=ev.op_id).first()
        if op is not None:
            _settle(op, {'id': ev.audit_id, 'createdAt': ev.audit_at})


def _completed_after_void(op, row):
    """The evidence exit from needs_review (or an op the Void overtook): a bound completion row. The native evidence
    is kept; this is not a delegated signing, and no completion notice goes out."""
    _set(op, state='terminal', completion_audit_id=str(row['id']), completion_audit_at=_audit_at(row),
         completed_at=op.completed_at or timezone.now(), error='completed_after_void', resolution=op.resolution)
    _fact(op, 'signer.delegation_completed_after_void', {'audit_id': str(row['id'])})


def _append_after_resolution(op, row):
    """Evidence in hand after a human resolution is appended once per audit row; the resolution is never rewritten."""
    from .models import ObservedSignEvent
    source = f"completed_after_resolution:{op.pk}:{row['id']}"
    if ObservedSignEvent.objects.filter(workflow_id=op.access.workflow_id, source_id=source).exists():
        return
    record_private_fact(op.access.workflow, 'signer.delegation_completed_after_resolution', source,
                        {'recipient_id': op.access.native_recipient_id, 'delegation': str(op.pk), 'audit_id': str(row['id'])})
    from . import delegation_mail
    delegation_mail.on_evidence_after_resolution(op, str(row['id']))


def record_closure(op, envelope, at):
    """`resolution.closed` from a correlated native read with a closed status (under the op lock; never after a resolution)."""
    work = op.access.workflow
    res = dict(op.resolution or {})
    if (envelope and envelope.get('id') == work.envelope_id and envelope.get('externalId') == work.external_id
            and envelope.get('status') in CLOSED and not res.get('resolved_at')
            and (not res.get('closed') or res['closed']['read_at'] < at.isoformat())):
        res['closed'] = {'read_at': at.isoformat(), 'status': envelope['status'], 'external_id': envelope['externalId']}
    op.resolution = res


def _note_read(op, envelope, at, row=None):
    res = dict(op.resolution or {})
    recipient = _recipient(envelope, op.access) or {} if envelope else {}
    res['last_read'] = {'seq': (res.get('last_read') or {}).get('seq', 0) + 1, 'started_at': at.isoformat(),
                        'envelope_status': (envelope or {}).get('status'), 'recipient_status': recipient.get('signingStatus'),
                        'completion_row': str(row['id']) if row else None}
    op.resolution = res


def _open_review(op, cause, envelope=None, at=None):
    """Op with a Finish in flight -> needs_review (caller holds the Workflow and op locks)."""
    at = at or timezone.now()
    op.resolution = {**(op.resolution or {}), 'cause': cause, 'call': (op.resolution or {}).get('call', _call_of(op)),
                     'opened_at': (op.resolution or {}).get('opened_at', at.isoformat())}
    _note_read(op, envelope, at) if envelope else op.resolution.setdefault('last_read', {'seq': 0})
    record_closure(op, envelope, at)
    _set(op, state='needs_review', error=cause, resolution=op.resolution)
    _fact(op, 'signer.delegation_needs_review', {'cause': cause, 'call': op.resolution.get('call')})


def _review(op, gateway):
    """One read of a needs_review op. It is recorded; it moves the op only if it shows the recipient's bound completion
    row. A read error, a 404, any envelope status, an unsigned or missing recipient: recorded, nothing else."""
    started = timezone.now()                            # a snapshot proves nothing about commits after it began
    envelope = row = None
    try:
        envelope = gateway.read()
        if (_recipient(envelope, op.access) or {}).get('signingStatus') == 'SIGNED':
            row = _completed_audit(gateway.audit(), op.access.native_recipient_id, op.dispatched_at)
    except SignError:
        pass

    if row:
        persist_evidence(op, row)                       # first, without the Workflow lock

    def commit(voided):
        if row and op.state == 'terminal' and (op.resolution or {}).get('resolved_at'):
            return _apply_evidence(op, row, voided)
        if op.state != 'needs_review':
            return
        record_closure(op, envelope, started)
        _note_read(op, envelope, started, row)
        if row:
            _apply_evidence(op, row, voided)
        else:
            _set(op, resolution=op.resolution)
    _under_void_lock(op, commit)
    return op


def _review_due(op, now):
    """Scheduling only: 1, 2, 4 ... 60 minutes between reads of one needs_review op."""
    reads = ((op.resolution or {}).get('last_read') or {}).get('seq', 0)
    return op.last_attempt_at is None or now - op.last_attempt_at >= timedelta(minutes=min(REVIEW_CADENCE_MAX, 2 ** max(reads - 1, 0)))


def _compensation_calls(op, envelope):
    calls = []
    for f in principal_fields(envelope, op.access):
        if f['type'] == 'DATE' and f.get('inserted'):
            calls.append(('uninsert', str(f['id']), 'DATE'))
    for fid, planned in _planned_values(op, _marks_in(envelope, op)):
        if _inserted(envelope, fid):
            calls.append(('uninsert', fid, planned['type']))
    calls.extend(('delete', str(f['id']), 'TEXT') for f in _marks_in(envelope, op))
    return calls


def _compensation_done(call, envelope, op):
    kind, fid, _ = call
    field = next((f for f in envelope.get('fields', []) if str(f['id']) == fid), None)
    return field is None if kind == 'delete' else (field is None or not field.get('inserted'))


def _compensate(op, gateway, reason):
    """Definite refusal: clear Finish-inserted DATE fields, uninsert planned fields, delete marks, re-read.
    Every native call is journaled (`plan.comp_dispatched`) before it is sent and confirmed (`plan.comp_done`)
    after. A restart re-reads first: a dispatched call whose effect is visible counts as done, one whose effect
    is not visible is NOT re-sent: the op is fenced (Void is the exit)."""
    _set(op, step='compensating', error=reason[:200])
    try:
        for _ in range(64):
            envelope = gateway.read()
            plan = dict(op.plan)
            pending = plan.get('comp_dispatched')
            if pending:
                call = tuple(pending)
                if _compensation_done(call, envelope, op):
                    plan['comp_done'] = list(plan.get('comp_done', [])) + [list(call)]
                    plan['comp_dispatched'] = None
                    _set(op, plan=plan)
                    continue
                return _fence(op, 'compensation_unconfirmed')
            calls = [c for c in _compensation_calls(op, envelope) if list(c) not in plan.get('comp_done', [])]
            if not calls:
                break
            call = calls[0]
            plan['comp_dispatched'] = list(call)
            if (stopped := _authorize(op, plan=plan)) is not None:   # journaled before the native call, Void-serialised
                return stopped
            kind, fid, field_type = call
            if kind == 'uninsert':
                gateway.uninsert(fid, field_type)
            else:
                gateway.delete_field(fid)
            plan = dict(op.plan)
            plan['comp_done'] = list(plan.get('comp_done', [])) + [list(call)]
            plan['comp_dispatched'] = None
            _set(op, plan=plan)
        after = gateway.read()
        clean = not _marks_in(after, op) and not any(f.get('inserted') for f in principal_fields(after, op.access))
    except SignError as exc:
        if exc.code == 'deadline_exceeded':
            return _spent(op)                             # the dispatched call stays journaled (`comp_dispatched`)
        clean = False
    if not clean:
        return _fence(op, 'compensation_unconfirmed')
    return _fail(op, reason)


def next_op():
    """Fair: the op looked at longest ago goes first, so one unresolved fenced op never starves the others. A needs_review
    op only competes when its read cadence is due."""
    now = timezone.now()
    first = DelegatedSigning.objects.filter(state__in=('decided', 'staging', 'completing', 'fenced')) \
        .order_by(F('last_attempt_at').asc(nulls_first=True), 'created_at', 'pk').first()
    review = [op for op in DelegatedSigning.objects.filter(state='needs_review').select_related('access__workflow')
              .order_by(F('last_attempt_at').asc(nulls_first=True), 'created_at', 'pk') if _review_due(op, now)][:1]
    epoch = datetime.datetime.min.replace(tzinfo=datetime.timezone.utc)
    return min([c for c in (first, *review) if c], key=lambda o: (o.last_attempt_at or epoch, o.created_at, o.pk), default=None)


def run_once(gateway_factory=None):
    """The dispatcher body: one op, one cycle. The command loops over this."""
    settle_evidence()
    cancel_voided()
    op = next_op()
    if op is None:
        return None
    gateway = gateway_factory(op) if gateway_factory else None
    return advance(op, gateway)


# ------------------------------------------------------------------ void and publication gate

def void_workflow(workflow):
    """Void: commit `voided_at` under the Workflow lock, and in the same transaction record `resolution.call` once for
    every active op (its unresolved dispatched write, or null). That list is fixed from here on. The native cancel is
    the dispatcher's job (`cancel_voided`), after this has committed. Returns (voided, reason)."""
    with transaction.atomic():
        locked = Workflow.objects.select_for_update(no_key=True).get(pk=workflow.pk)   # the boundary lock (`_authorize`)
        if locked.state == 'done':
            return False, 'already_signed'
        if locked.voided_at is None:
            now = timezone.now()
            Workflow.objects.filter(pk=locked.pk).update(voided_at=now)
            for op in DelegatedSigning.objects.select_for_update().filter(access__workflow_id=locked.pk, state__in=DelegatedSigning.ACTIVE).order_by('pk'):
                if 'call' not in (op.resolution or {}):
                    DelegatedSigning.objects.filter(pk=op.pk).update(resolution={**(op.resolution or {}), 'call': _call_of(op), 'opened_at': now.isoformat()})
            row = SignatureRequest.objects.filter(workflow=locked).first()
            if row:
                bump(row.pk)
    return True, ''


def void_body(request, row, binding):
    """Write-free, the same for every human who sees the request: membership fixed by `resolution.call`, state live."""
    voided_at = Workflow.objects.filter(pk=row.workflow_id).values_list('voided_at', flat=True).first()
    return {'voided': True, 'voided_at': voided_at, 'review': review_items(request, row, binding)}


def cancel_voided(cancel=None):
    """Dispatcher step: natively cancel one voided workflow and settle its delegation ops. Idempotent. A failed
    cancel is contained: it backs off (`next_attempt_at`) and never blocks other operations. `cancel` returns the
    envelope read it ended on (None for a 404): a correlated read is recorded as closure evidence."""
    work = Workflow.objects.select_related('owner').filter(voided_at__isnull=False, next_attempt_at__lte=timezone.now()) \
        .exclude(state__in=('cancelled', 'done')).order_by('next_attempt_at', 'pk').first()
    if work is None:
        return None
    read = None
    try:
        if cancel is None:
            with Documenso(SignCredential.objects.get(owner=work.owner, enabled=True)) as client:
                read = client.cancel(work.envelope_id, work.external_id)
        else:
            read = cancel(work)
    except Exception as exc:
        code = exc.code if isinstance(exc, SignError) else 'cancel_' + type(exc).__name__[:60]
        attempts = work.attempts + 1
        Workflow.objects.filter(pk=work.pk).update(last_error=code[:100], attempts=attempts,
            next_attempt_at=timezone.now() + timedelta(seconds=min(900, 15 * 2 ** min(attempts, 6))))
        return None
    now = timezone.now()
    with transaction.atomic(), locks_held():
        Workflow.objects.select_for_update(no_key=True).get(pk=work.pk)                  # Workflow -> op -> revision
        Workflow.objects.filter(pk=work.pk).update(state='cancelled', last_error='')
        for op in DelegatedSigning.objects.select_for_update(of=('self',)).select_related('access__workflow', 'delegate__send_user') \
                .filter(access__workflow=work, state__in=DelegatedSigning.ACTIVE).order_by('pk'):    # reread under the locks
            call = (op.resolution or {}).get('call')
            if op.state == 'needs_review':             # already in review (a rejection): the cancel read may add closure evidence
                record_closure(op, read, now)
                _set(op, resolution=op.resolution)
            elif call == 'complete:dispatched':        # only a Finish can produce a signature of record
                _open_review(op, 'finish_in_flight', read, now)
            else:
                _set(op, state='terminal', error='voided', completed_at=now)
                if call:
                    _fact(op, 'signer.delegation_terminal', {'status': 'voided', 'unconfirmed_call': call})
        row = SignatureRequest.objects.filter(workflow=work).first()          # the revision row last
        if row:
            SignatureRequest.objects.filter(pk=row.pk).update(state='cancelled')
            bump(row.pk)
    return work


def delegation_evidence(workflow):
    """Webhook-task read, outside `workflows.process` (it skips cancelled workflows): a bound completion row for a
    resolved op is appended as evidence. Best effort; the resolution is never rewritten."""
    for op in DelegatedSigning.objects.select_related('access__workflow', 'delegate__send_user', 'grant').filter(
            access__workflow=workflow, state='terminal', error='resolved'):
        try:
            gateway = gateway_for(op)
            if hasattr(gateway, 'set_deadline'):
                gateway.set_deadline(timezone.now() - timedelta(seconds=1))
            if (_recipient(gateway.read(), op.access) or {}).get('signingStatus') != 'SIGNED':
                continue
            row = _completed_audit(gateway.audit(), op.access.native_recipient_id, op.dispatched_at)
        except SignError:
            continue
        if row:
            persist_evidence(op, row)
            _settle(op, row)


def clean_reason(text):
    text = ''.join(ch for ch in unicodedata.normalize('NFC', text if isinstance(text, str) else '') if unicodedata.category(ch)[0] != 'C').strip()
    if not 10 <= len(text) <= 500:
        raise SignForError('invalid_sign_for', 'reason_length', 422)
    return text


def resolve(request, row, binding, op_id, reason, reviewed_read_id, via):
    """A human closes a review item with a recorded reason (Workflow, then op lock; no native call). -> (op, written)."""
    op = DelegatedSigning.objects.select_related('grant', 'delegate__send_user', 'access__workflow').filter(
        pk=op_id, access__workflow_id=row.workflow_id).first()
    if op is None:
        raise NotFound('not_found')
    if not can_resolve(request.user, binding, row, op):
        raise PermissionDenied('forbidden')
    reason = clean_reason(reason)
    with transaction.atomic(), locks_held():
        work = Workflow.objects.select_for_update(no_key=True).get(pk=row.workflow_id)
        locked = DelegatedSigning.objects.select_for_update().get(pk=op.pk)
        res = dict(locked.resolution or {})
        if res.get('resolved_at'):
            return locked, False                       # a repeat: the stored resolution, never overwritten
        if locked.state != 'needs_review':
            if locked.error == 'completed_after_void':
                raise SignForError('already_settled', 'already_settled', extra={'outcome': 'completed_after_void'})
            raise SignForError('not_resolvable', 'not_resolvable')
        if not resolvable(locked, work):
            raise SignForError('not_resolvable', 'not_resolvable')
        read = res.get('last_read') or {}
        if read.get('seq', 0) > reviewed_read_id:
            raise SignForError('stale_review', 'stale_review', extra={'last_read': read})
        now, name = timezone.now(), display_name(binding)
        res.update(resolved_by_login=binding.login, resolved_via=via, resolved_at=now.isoformat(), reason=reason,
                   text=f"Resolved by {name}: {reason}. Sign last showed {locked.plan.get('principal')}'s slot "
                        f"{read.get('recipient_status') or 'not read'} at {read.get('started_at') or 'never'}.")
        locked.access = op.access
        _set(locked, state='terminal', error='resolved', completed_at=now, resolution=res)
        _fact(locked, 'signer.delegation_resolved', {'resolved_by': binding.login, 'via': via})
        return locked, True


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
    facts = delegation.request_facts(access)
    delegates = {g.delegate_id: g.delegate for g in grants if delegation.grant_covers(g, access, facts)}
    from . import delegation_mail
    delegation_mail.on_slot_open(access, row, principal, list(delegates.values()))
