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

import httpx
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
RECONCILE_BACKOFF = timedelta(seconds=60)     # read-back of a write in flight at a Void: at most once a minute
RECONCILE_WINDOW = timedelta(minutes=15)      # ... and for this long after the cancel when nothing turns up
RECONCILE_LATE_BACKOFF = timedelta(minutes=15)  # unresolved after the window (read errors, 404, PENDING): slower, never settled
VOID_ELIGIBLE = 'signer.delegation_void_eligible'
COLUMN_ONE_PERCENT = 30      # render-certificate.ts: columnWidthPercentages = [30, 30, 40]
SIGNIN_LABEL = {'tailscale': 'Board sign-in (Tailscale)', 'cloudflare': 'Board sign-in (Cloudflare Access)'}
AUTH_LABEL = 'Board sign-in (Tailscale), authorized delegate'
VOID_IN_FLIGHT = 'signer.delegation_void_in_flight'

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
    return delegation.SCOPE_LABELS.get(grant.scope_kind, grant.scope_kind)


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


def recovery(request, row, human):
    """Request-level state for people who may Void, independent of any signing grant: a stalled or paused
    delegated signature on this request. None when there is nothing to recover."""
    binding = getattr(request, 'board_binding', None)
    if not human or binding is None:
        return None
    every = list(DelegatedSigning.objects.select_related('grant', 'delegate__send_user', 'access__workflow').filter(
        access__workflow=row.workflow).order_by('-created_at'))
    pending = [op for op in every if row.workflow.voided_at is not None and _void_in_flight(op)]   # a Void needing reconciliation
    stalled = [op for op in every if op.state in ('fenced', 'paused') and op not in pending]
    visible = [op for op in pending + stalled if may_void(request.user, binding, row, [op])]       # first: what this caller may see
    if not visible:
        return None
    view = op_view(visible[0], True)
    return {**view, 'principal': visible[0].plan.get('principal'), 'delegate': visible[0].plan.get('delegate')}


def op_view(op, can_void=False):
    if op is None:
        return None
    mapping = {'decided': 'signing', 'staging': 'signing', 'completing': 'signing', 'signed': 'signed',
               'failed': 'failed', 'fenced': 'finishing', 'paused': 'finishing', 'terminal': 'failed'}
    out = {'state': mapping[op.state], 'op_id': str(op.pk)}
    voided = op.state not in ('signed', 'failed') and op.access.workflow.voided_at is not None
    if op.access.workflow.voided_at is not None and _void_in_flight(op):
        voided = True                                   # Void committed while a write was in flight: needs reconciling
        out.update(state='failed', reason='voided_in_flight')
    elif voided:                                        # a committed Void is shown at once, before the native cancel lands
        out.update(state='failed', reason='voided')
    elif op.state in ('failed', 'terminal'):
        out['reason'] = op.error or ('request_ended' if op.state == 'terminal' else 'failed')
    stalled = not voided and op.state == 'fenced' and op.fenced_at and timezone.now() - op.fenced_at >= FENCE_ATTENTION
    if stalled or (op.state == 'paused' and not voided):
        out.update(needs_attention=True, paused=op.state == 'paused', can_void=can_void)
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
        return {'principal': stub, 'grant': None, 'fields': [], 'mark_text': '', 'disclosure': None,
                'blocked': None if latest else {'code': 'no_grant', 'reason': 'no_grant'},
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
    """Why no grant applies: revoked (including voided by a binding change), expired, or never given."""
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
    from .evidence import instant
    for row in audit:
        if row.get('type') == 'DOCUMENT_RECIPIENT_COMPLETED' and str((row.get('data') or {}).get('recipientId')) == str(recipient_id):
            at = instant(row.get('createdAt'))
            if since is None or (at is not None and at >= since):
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


def _deadline(op):
    """The op's deadline in wall time: the persisted dispatch time + 35 s (from now, if nothing is dispatched yet)."""
    return (op.dispatched_at or timezone.now()) + timedelta(seconds=DEADLINE_SECONDS)


def _expired(op):
    return bool(op.dispatched_at and timezone.now() - op.dispatched_at > timedelta(seconds=DEADLINE_SECONDS))


def _under_void_lock(op, commit):
    """Run `commit(voided)` in one short transaction holding the Workflow row lock Void takes (NO KEY UPDATE,
    NOWAIT), with `voided` read fresh under it: an outcome and its facts and notices commit entirely before or
    entirely after a Void. Returns False (nothing written) if the row is busy; the next cycle re-derives it."""
    from django.db import OperationalError
    try:
        with transaction.atomic(), locks_held():
            locked = Workflow.objects.select_for_update(nowait=True, no_key=True).get(pk=op.access.workflow_id)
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


def _dispatch_pending(op):
    """The journal shows a native write dispatched whose outcome was never resolved (in any active state: a fenced
    or paused op's unconfirmed write may still land)."""
    return op.step.endswith(':dispatched') or bool((op.plan or {}).get('comp_dispatched'))


def _in_flight(op):
    """A native write is journaled as dispatched and the dispatcher has not resolved it yet: it may be on the wire."""
    return op.state in ('staging', 'completing') and _dispatch_pending(op)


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
    DelegatedSigning.objects.filter(pk=op.pk).update(last_attempt_at=now)
    op.last_attempt_at = now


def advance(op, gateway=None):
    """Advance one op by as many confirmed steps as possible. Safe to call again after any crash."""
    op = DelegatedSigning.objects.select_related('access__workflow', 'delegate__send_user', 'grant').get(pk=op.pk)
    gateway = gateway or gateway_for(op)
    if op.state == 'terminal' and op.step == 'reconcile':
        _touch(op)
        if hasattr(gateway, 'set_deadline'):
            gateway.set_deadline(timezone.now() - timedelta(seconds=1))   # read-only: every write is refused
        return _reconcile(op, gateway)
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
            reason = ('voided_in_flight' if _void_in_flight(op) else 'voided') if voided else 'request_ended'
            _set(op, state='terminal', error=reason, completed_at=timezone.now(), step='reconcile' if reason == 'voided_in_flight' else op.step)
            _fact(op, 'signer.delegation_terminal', {'status': envelope.get('status')})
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


def _signed(op, audit_id):
    """Record a native completion. Decided and written under the Void lock: a Void commits entirely before (then
    this is the reconciliation outcome) or entirely after (then the signing was complete before it)."""
    def commit(voided):
        if voided or _voided_now(op):
            _completed_after_void(op, audit_id)
            return
        _set(op, state='signed', completion_audit_id=str(audit_id), completed_at=timezone.now(), error='')
        _fact(op, 'signer.delegated_completed', {'audit_id': str(audit_id)})
        from . import delegation_mail
        delegation_mail.on_signed(op)
    _under_void_lock(op, commit)
    return op


def _completed_after_void(op, audit_id):
    """A completion seen after a committed Void (it was in flight): keep the native evidence; this is the
    reconciliation outcome, not a delegated signing, and no completion notice goes out."""
    _set(op, state='terminal', completion_audit_id=str(audit_id), completed_at=op.completed_at or timezone.now(),
         error='voided_in_flight', step='reconciled')
    _fact(op, 'signer.delegation_completed_after_void', {'audit_id': str(audit_id)})
    record_private_fact(op.access.workflow, VOID_IN_FLIGHT, f'void_in_flight:{op.pk}',
                        {'recipient_id': op.access.native_recipient_id, 'delegation': str(op.pk), 'call': 'complete'})


def _reconcile(op, gateway):
    """Read-only, after the cancel: an op whose write was in flight at the Void is read back until nothing more can
    land. A completion found is recorded as evidence; nothing is ever written to Sign here."""
    started = timezone.now()                            # a snapshot proves nothing about commits after it began
    late = bool(op.completed_at) and started - op.completed_at > RECONCILE_WINDOW
    try:
        envelope = gateway.read()
    except SignError:
        # an error proves nothing; a 404 included (the current credential may no longer reach the original
        # envelope): it stays unresolved, at the slow rate once the window has passed
        return _reconcile_unresolved(op, late)
    recipient = _recipient(envelope, op.access) or {}
    if recipient.get('signingStatus') == 'SIGNED':
        try:
            done = _completed_audit(gateway.audit(), op.access.native_recipient_id, op.dispatched_at)
        except SignError:
            return _reconcile_unresolved(op, late)
        if done:
            _completed_after_void(op, done)
            return op
    # A closed envelope does not prove a dispatched Finish cannot still commit (Sign checks PENDING before its
    # completion transaction), so an unsigned recipient keeps being read back, at RECONCILE_BACKOFF, for
    # RECONCILE_WINDOW after the cancel; only a read that STARTED after the window settles it as `reconciled` with
    # nothing found (a read begun inside the window may predate a commit made inside it).
    closed = envelope.get('status') in ('CANCELLED', 'REJECTED', 'COMPLETED')
    if closed and late:
        _set(op, step='reconciled')
        return op
    return _reconcile_unresolved(op, late)


def _reconcile_unresolved(op, late):
    """Read-back found nothing conclusive. Past the window this is surfaced once (a private fact on the request) and
    read back at RECONCILE_LATE_BACKOFF from then on (`next_op`); it is never settled without a conclusive read."""
    if late:
        record_private_fact(op.access.workflow, 'signer.delegation_reconcile_unresolved', f'reconcile_unresolved:{op.pk}',
                            {'recipient_id': op.access.native_recipient_id, 'delegation': str(op.pk)})
    return op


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
    """Fair: the op looked at longest ago goes first, so one unresolved fenced op never starves the others."""
    from django.db.models import Q
    now = timezone.now()
    due = Q(last_attempt_at__isnull=True) | Q(last_attempt_at__lt=now - RECONCILE_LATE_BACKOFF) | \
        (Q(completed_at__gt=now - RECONCILE_WINDOW) & Q(last_attempt_at__lt=now - RECONCILE_BACKOFF))
    return DelegatedSigning.objects.filter(Q(state__in=('decided', 'staging', 'completing', 'fenced')) | (Q(state='terminal', step='reconcile') & due)) \
        .order_by(F('last_attempt_at').asc(nulls_first=True), 'created_at', 'pk').first()


def run_once(gateway_factory=None):
    """The dispatcher body: one op, one cycle. The command loops over this."""
    cancel_voided()
    op = next_op()
    if op is None:
        return None
    gateway = gateway_factory(op) if gateway_factory else None
    return advance(op, gateway)


# ------------------------------------------------------------------ void and publication gate

def void_workflow(workflow, eligible=()):
    """Void: commit `voided_at` under the Workflow lock; the native cancel is the dispatcher's job (`cancel_voided`),
    after this has committed. Returns (voided, reason). A request already published cannot be voided."""
    with transaction.atomic():
        locked = Workflow.objects.select_for_update(no_key=True).get(pk=workflow.pk)   # the boundary lock (`_authorize`)
        if locked.state == 'done':
            return False, 'already_signed'
        # a write journaled as dispatched and never resolved (on the wire now, or fenced/paused unconfirmed) may still
        # land: never report that Void as clean
        in_flight = [op for op in DelegatedSigning.objects.select_related('access').filter(
            access__workflow_id=locked.pk, state__in=DelegatedSigning.ACTIVE) if _dispatch_pending(op)]
        if locked.voided_at is None:
            Workflow.objects.filter(pk=locked.pk).update(voided_at=timezone.now())
        for op in eligible:                              # the fenced/paused ops that authorised this Void (retry auth)
            record_private_fact(locked, VOID_ELIGIBLE, f'void_eligible:{op.pk}', {'delegation': str(op.pk)})
        for op in in_flight:
            record_private_fact(locked, VOID_IN_FLIGHT, f'void_in_flight:{op.pk}',
                                {'recipient_id': op.access.native_recipient_id, 'delegation': str(op.pk), 'call': op.step})
        row = SignatureRequest.objects.filter(workflow=locked).first()
        if row:
            bump(row.pk)
        from .models import ObservedSignEvent
        pending = bool(in_flight) or ObservedSignEvent.objects.filter(workflow=locked, kind=VOID_IN_FLIGHT).exists()
    return True, 'in_flight' if pending else ''


def _void_in_flight(op):
    from .models import ObservedSignEvent
    return op.error == 'voided_in_flight' or ObservedSignEvent.objects.filter(workflow_id=op.access.workflow_id, kind=VOID_IN_FLIGHT,
                                            source_id=f'void_in_flight:{op.pk}').exists()


def cancel_voided(cancel=None):
    """Dispatcher step: natively cancel one voided workflow and end its delegation ops. Idempotent. A failed
    cancel is contained: it backs off (`next_attempt_at`) and never blocks other operations."""
    work = Workflow.objects.select_related('owner').filter(voided_at__isnull=False, next_attempt_at__lte=timezone.now()) \
        .exclude(state__in=('cancelled', 'done')).order_by('next_attempt_at', 'pk').first()
    if work is None:
        return None
    try:
        if cancel is None:
            with Documenso(SignCredential.objects.get(owner=work.owner, enabled=True)) as client:
                client.cancel(work.envelope_id, work.external_id)
        else:
            cancel(work)
    except Exception as exc:
        code = exc.code if isinstance(exc, SignError) else 'cancel_' + type(exc).__name__[:60]
        attempts = work.attempts + 1
        Workflow.objects.filter(pk=work.pk).update(last_error=code[:100], attempts=attempts,
            next_attempt_at=timezone.now() + timedelta(seconds=min(900, 15 * 2 ** min(attempts, 6))))
        return None
    with transaction.atomic():
        Workflow.objects.filter(pk=work.pk).update(state='cancelled', last_error='')
        row = SignatureRequest.objects.filter(workflow=work).first()
        if row:
            SignatureRequest.objects.filter(pk=row.pk).update(state='cancelled')
            bump(row.pk)
        from .models import ObservedSignEvent
        reconcile = [s.split(':', 1)[1] for s in ObservedSignEvent.objects.filter(workflow=work, kind=VOID_IN_FLIGHT)
                     .values_list('source_id', flat=True)]
        active = DelegatedSigning.objects.filter(access__workflow=work, state__in=DelegatedSigning.ACTIVE)
        active.filter(pk__in=reconcile).update(state='terminal', error='voided_in_flight', completed_at=timezone.now(),
                                               step='reconcile')      # still read back (`_reconcile`) after the cancel
        active.update(state='terminal', error='voided', completed_at=timezone.now())
    return work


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


def source_page_count(workflow):
    """Pages of the document as sent; the embedded certificate pages follow them in the sealed PDF."""
    from pypdf import PdfReader
    from .storage import source_bytes
    import io
    return len(PdfReader(io.BytesIO(source_bytes(workflow.source_version))).pages)


def _flat(text):
    return re.sub(r'\s+', ' ', text or '')


def _text_items(page):
    """[(text, x, y)] in page user space, from the content stream."""
    items = []

    def visit(text, cm, tm, font_dict, font_size):
        if text and text.strip():
            items.append((text, tm[4] * cm[0] + tm[5] * cm[2] + cm[4], tm[4] * cm[1] + tm[5] * cm[3] + cm[5]))
    page.extract_text(visitor_text=visit)
    return items


def _mark_at(page, mark):
    """The mark's text sits inside its journaled box on this page (PDF points, origin bottom-left)."""
    width, height = float(page.mediabox.width), float(page.mediabox.height)
    x, y, w, h = mark['box']
    x0, x1 = width * x / 100 - 4, width * (x + w) / 100 + 4
    y_low, y_high = height * (1 - (y + h) / 100) - 4, height * (1 - y / 100) + 4
    wanted = _flat(mark['text'])
    return any(wanted in _flat(text) and x0 <= px <= x1 and y_low <= py <= y_high for text, px, py in _text_items(page))


_ATEXT = frozenset("abcdefghijklmnopqrstuvwxyz0123456789!#$%&'*+/=?^_`{|}~-.")
_ADDRESS = re.compile(r"[a-z0-9!#$%&'*+/=?^_`{|}~.-]+@[a-z0-9.-]+")


def _styled_items(page):
    """[(text, x, y, font, size)] in page user space; size is the effective rendered size."""
    items = []

    def visit(text, cm, tm, font_dict, font_size):
        if text and text.strip():
            scale = abs(tm[0] * tm[3] - tm[1] * tm[2]) ** 0.5 * abs(cm[0] * cm[3] - cm[1] * cm[2]) ** 0.5
            font = str((font_dict or {}).get('/BaseFont', '')) if hasattr(font_dict, 'get') else ''
            items.append((text, tm[4] * cm[0] + tm[5] * cm[2] + cm[4], tm[4] * cm[1] + tm[5] * cm[3] + cm[5],
                          font, round(float(font_size or 0) * (scale or 1), 1)))
    page.extract_text(visitor_text=visit)
    return items


def _first_column_runs(page):
    """The renderer's first column as text runs. render-certificate.ts draws each recipient's name (medium
    weight), email, role, authentication level and attribution line as separate Konva texts, each wrapping by
    character onto further lines of the SAME style at one line height (1.2 x size). A fragment continues the
    current run only if it has the same font and size and sits on the same line or the next line at the same left
    edge; anything else starts a new run. Runs are never glued together, so a name can never complete an address.
    The column starts at the leftmost text holding an `@` and is COLUMN_ONE_PERCENT of the table content, which
    spans the page between symmetric margins: right edge = left + 30% of (page width - 2 x left)."""
    return [text for text, font, size in _first_column_styled_runs(page)]


def _first_column_styled_runs(page):
    """`_first_column_runs` with each run's style: [(text, font, size)]."""
    items = _styled_items(page)
    lefts = [x for text, x, y, font, size in items if '@' in text]
    if not lefts:
        return []
    left = min(lefts)
    right = left + COLUMN_ONE_PERCENT / 100 * (float(page.mediabox.width) - 2 * left)
    column = sorted((f for f in items if left - 6 <= f[1] < right - 2), key=lambda f: (-f[2], f[1]))
    runs, last = [], None
    for text, x, y, font, size in column:
        text = text.replace('\r', '').replace('\n', '')
        same_style = last is not None and font == last[3] and abs(size - last[4]) < 0.2
        same_line = same_style and abs(y - last[2]) < 0.5
        next_line = same_style and abs(x - last[1]) <= 2 and 0 < last[2] - y <= 1.5 * max(size, 1) + 0.5
        if same_line or next_line:
            runs[-1][0] += text
        else:
            runs.append([text, font, size])
        last = (text, x, y, font, size)
    return [(text.lower(), font, size) for text, font, size in runs]


def _anchors(runs, addresses, masked):
    """Row starts, as (run, start, end, address): every complete occurrence of a recipient address inside a run
    (not preceded by an address character, not continued by one), and every other address-shaped token (address
    None), so an unlisted address still ends the row. Runs holding an attribution line (`masked`) start no row."""
    def continues(text, j):
        c = text[j]
        return c.isalnum() or c in '-_' or (c == '.' and j + 1 < len(text) and text[j + 1].isalnum())
    found = []
    for index, text in enumerate(runs):
        if index in masked:
            continue
        for address in addresses:
            for i, j in _find_all(text, address):
                if (i == 0 or text[i - 1] not in _ATEXT) and (j == len(text) or not continues(text, j)):
                    found.append((index, i, j, address))
        for m in _ADDRESS.finditer(text):
            if not any(a[0] == index and a[1] == m.start() and a[2] == m.end() for a in found):
                found.append((index, m.start(), m.end(), None))
    return sorted(found)


def _find_all(text, needle):
    out, i = [], text.find(needle) if needle else -1
    while i >= 0:
        out.append((i, i + len(needle)))
        i = text.find(needle, i + 1)
    return out


def _line_in_row(page, op, ops=()):
    """The op's exact attribution line is a run inside the principal's own row: after the run holding the
    principal's (one, complete) address and before the next row start, in the first column. A name run equal to
    the address directly above the email run is the same row. Ambiguity (no row, two rows, another row start in
    the principal's own run) fails closed."""
    styled = _first_column_styled_runs(page)
    runs = [text for text, font, size in styled]
    squash = lambda text: re.sub(r'\s+', '', text).lower()
    wanted = squash(certificate_line(op))
    texts = {squash(certificate_line(other)) for other in {op, *ops}}
    email = (op.access.email or '').strip().lower()
    addresses = sorted(a for a in {(r.get('email') or '').strip().lower() for r in op.access.workflow.recipients} | {email} if a)

    def own_row(masked):
        anchors = _anchors(runs, addresses, masked)
        own = [a for a in anchors if a[3] == email]
        own = [a for k, a in enumerate(own) if not (k + 1 < len(own) and own[k + 1][0] == a[0] + 1)]   # name == email
        return anchors, own
    # An attribution run is exactly one line (the renderer draws it as its own text) in the attribution style: the
    # email's regular face, never larger (render-certificate.ts: email textBase, fleetLine textSm, both without
    # fontMedium; names are fontMedium). Text that merely contains a line, or a line drawn in another face (a
    # display name equal to a line, say), is not one and keeps its addresses as row starts.
    _, first = own_row({index for index, text in enumerate(runs) if squash(text) in texts})
    if len(first) != 1:
        return False
    _, font, size = styled[first[0][0]]
    attribution = lambda index: styled[index][1] == font and styled[index][2] <= size + 0.2
    masked = {index for index, text in enumerate(runs) if squash(text) in texts and attribution(index)}
    lines = [index for index, text in enumerate(runs) if squash(text) == wanted and attribution(index)]
    anchors, own = own_row(masked)
    if len(own) != 1 or own[0][0] != first[0][0]:
        return False
    start = own[0]
    stop = next((a[0] for a in anchors if (a[0], a[1]) > (start[0], start[1]) and a[0] > start[0]), len(runs))
    if any(a[0] == start[0] and a[1] > start[1] for a in anchors):
        return False                                       # another row start inside the principal's own run
    return any(start[0] < index < stop for index in lines)


def _certificate_pages_ok(pages, ops, source_sha256):
    """Each signed op's exact line sits on a certificate page, inside that recipient's own row, and the as-sent
    hash line is on a certificate page."""
    texts = [_flat(p.extract_text()) for p in pages]
    if not any(hash_line(source_sha256) in text for text in texts):
        return False
    return all(any(_line_in_row(page, op, ops) for page in pages) for op in ops)


def check_certificate(workflow, certificate_pdf, sealed_pdf=None):
    """Post-seal check, on the standalone certificate and on the sealed PDF's embedded certificate pages."""
    import io
    from pypdf import PdfReader
    ops = list(DelegatedSigning.objects.filter(access__workflow=workflow, state='signed').select_related('access', 'delegate__send_user'))
    if not ops:
        return
    standalone = list(PdfReader(io.BytesIO(certificate_pdf)).pages)
    if not _certificate_pages_ok(standalone, ops, workflow.source_sha256):
        raise SignError('delegation_certificate_mismatch')
    if sealed_pdf is None:
        return
    pages = list(PdfReader(io.BytesIO(sealed_pdf)).pages)
    source_pages = source_page_count(workflow)
    if len(pages) <= source_pages or not _certificate_pages_ok(pages[source_pages:], ops, workflow.source_sha256):
        raise SignError('delegation_certificate_mismatch')
    for op in ops:
        for mark in op.plan['marks']:
            if not 1 <= mark['page'] <= source_pages or not _mark_at(pages[mark['page'] - 1], mark):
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
