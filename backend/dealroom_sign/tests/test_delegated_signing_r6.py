"""Slice D3, Gate 3 r5 blockers: the native-call wall-clock deadline (#17) and Void against the dispatch
boundary (#18). Fictional data only. The deadline tests drive the real HTTPX stack against a local TCP server
that answers slowly; the Void tests use the in-memory `FakeNative` (the PostgreSQL interleavings are in
`test_delegated_signing_pg.py`)."""
import socket
import threading
import time

import pytest
from django.utils import timezone

from dealroom_sign import models, sign_for
from dealroom_sign.client import SignError
from dealroom_sign.models import DelegatedSigning, ObservedSignEvent
from dealroom_sign.tests.test_delegated_signing import (DAN, PREFIX, dw, grant_to_becki, panel, post,  # noqa: F401
                                                        run, sign, world)

pytestmark = pytest.mark.django_db


# ================================================================ #17: one wall-clock deadline per native call

class SlowServer:
    """A local HTTP/1.1 server. `first` seconds before the status line, then the body one byte every `drip`
    seconds (each byte well inside any per-phase timeout). `read_body=False` never reads the request body."""

    def __init__(self, body=b'{"ok": true}', first=0.05, drip=0.05, read_body=True, pages=None):
        self.body, self.first, self.drip, self.read_body, self.pages = body, first, drip, read_body, pages
        self.sock = socket.socket()
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(('127.0.0.1', 0))
        self.sock.listen(8)
        self.url = 'http://127.0.0.1:%d' % self.sock.getsockname()[1]
        self.received, self.requests, self.stop = [], 0, False
        self.thread = threading.Thread(target=self.serve, daemon=True)
        self.thread.start()

    def serve(self):
        self.sock.settimeout(0.2)
        while not self.stop:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                continue
            threading.Thread(target=self.handle, args=(conn,), daemon=True).start()

    def handle(self, conn):
        try:
            conn.settimeout(5)
            data = b''
            while b'\r\n\r\n' not in data:
                chunk = conn.recv(65536)
                if not chunk:
                    return
                data += chunk
            head, rest = data.split(b'\r\n\r\n', 1)
            length = next((int(line.split(b':', 1)[1]) for line in head.split(b'\r\n') if line.lower().startswith(b'content-length:')), 0)
            if not self.read_body:
                time.sleep(3)
                conn.settimeout(0.5)
                try:
                    while len(rest) < length:
                        chunk = conn.recv(1 << 20)
                        if not chunk:
                            break
                        rest += chunk
                except OSError:
                    pass
                self.received.append((length, len(rest)))
                return
            while len(rest) < length:
                chunk = conn.recv(65536)
                if not chunk:
                    break
                rest += chunk
            self.received.append((length, len(rest)))
            self.requests += 1
            body = self.pages(self.requests) if self.pages else self.body
            time.sleep(self.first)
            conn.sendall(b'HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: %d\r\n\r\n' % len(body))
            drip = self.drip
            if getattr(self, 'drip_from', 0):
                drip = 0.03 if self.requests >= self.drip_from else 0
            for i in range(len(body)):
                conn.sendall(body[i:i + 1])
                if drip:
                    time.sleep(drip)
        except OSError:
            pass
        finally:
            conn.close()

    def close(self):
        self.stop = True
        self.sock.close()


@pytest.fixture
def private(dw, monkeypatch, tmp_path):
    from dealroom_sign import recipient_proxy
    (tmp_path / 'key').write_text('fixture-proxy-key\n')
    monkeypatch.setattr(sign_for.settings, 'FLEET_PROXY_KEY_FILE', str(tmp_path / 'key'), raising=False)
    monkeypatch.setattr(recipient_proxy, 'origin', lambda: 'https://sign.example.test')
    servers = []

    def start(**kw):
        server = SlowServer(**kw)
        servers.append(server)
        monkeypatch.setattr(sign_for.settings, 'SIGN_RECIPIENT_INTERNAL_URL', server.url, raising=False)
        monkeypatch.setattr(sign_for.settings, 'SIGN_INTERNAL_URL', server.url, raising=False)
        return server
    yield start
    for server in servers:
        server.close()


def timed(call):
    started = time.monotonic()
    try:
        call()
    except SignError as exc:
        return time.monotonic() - started, exc
    return time.monotonic() - started, None


def test_private_listener_call_stops_at_the_deadline_even_when_every_phase_is_fast(dw, private):
    """r5 #17: a response trickling in one byte at a time never trips a per-phase timeout; the call must still end
    at the operation's deadline, as an ambiguous outcome."""
    private(body=b'{"result": {}}' + b' ' * 40, first=0.05, drip=0.03)          # ~1.7 s in total
    gateway = sign_for.NativeGateway(dw.slots[DAN])
    gateway.set_budget(0.4)
    elapsed, error = timed(lambda: gateway.sign_field('7', 'TEXT', 'x'))
    assert error is not None and error.code == 'deadline_exceeded' and error.uncertain, error
    assert elapsed < 0.4 + 0.25, elapsed


def test_owner_api_call_stops_at_the_deadline(dw, private):
    private(body=b'{"id": "e", "teamId": 3}' + b' ' * 40, first=0.05, drip=0.03)
    gateway = sign_for.NativeGateway(dw.slots[DAN])
    gateway.set_budget(0.4)
    elapsed, error = timed(gateway.read)
    assert error is not None and error.code == 'deadline_exceeded' and error.uncertain, error
    assert elapsed < 0.4 + 0.25, elapsed


def test_owner_api_pagination_shares_one_deadline(dw, private):
    """Four pages answer at once; the fifth trickles past the budget. No later call exists to catch the spent
    budget, so only a deadline across the whole exchange of that page can end it in time."""
    import json as _json
    page = lambda n: _json.dumps({'data': [{'id': f'a{n}'}], 'count': 5}).encode() + (b' ' * 40 if n == 5 else b'')
    server = private(pages=page, first=0.02, drip=0)
    server.drip_from = 5
    gateway = sign_for.NativeGateway(dw.slots[DAN])
    gateway.set_budget(0.4)
    elapsed, error = timed(gateway.audit)
    assert error is not None and error.code == 'deadline_exceeded', error
    assert elapsed < 0.4 + 0.25, elapsed


def test_upload_is_cancelled_at_the_deadline_and_never_completes(dw, private):
    server = private(read_body=False)
    gateway = sign_for.NativeGateway(dw.slots[DAN])
    gateway.set_budget(0.4)
    elapsed, error = timed(lambda: gateway._trpc('envelope.field.sign', {'blob': 'a' * (16 << 20)}))
    assert error is not None and error.code == 'deadline_exceeded' and error.uncertain, error
    assert elapsed < 0.4 + 0.25, elapsed
    deadline = time.monotonic() + 6
    while not server.received and time.monotonic() < deadline:
        time.sleep(0.1)
    assert server.received and all(got < length for length, got in server.received), server.received


def test_connection_set_up_including_name_resolution_is_inside_the_same_deadline(dw, private, monkeypatch):
    """A resolver that takes 1 s: the call ends at the deadline and nothing reaches the server (the same patch
    point, `socket.getaddrinfo`, serves the old synchronous transport and the new one)."""
    real_resolve = socket.getaddrinfo
    server = private()
    port = int(server.url.rsplit(':', 1)[1])

    def slow_resolver(host, *a, **k):
        if host in ('sign-host.test', b'sign-host.test'):              # the async stack passes IDNA bytes
            time.sleep(1.0)
            return real_resolve('127.0.0.1', port, *a[1:], **k)
        return real_resolve(host, *a, **k)
    monkeypatch.setattr(socket, 'getaddrinfo', slow_resolver)
    monkeypatch.setattr(sign_for.settings, 'SIGN_RECIPIENT_INTERNAL_URL', f'http://sign-host.test:{port}', raising=False)
    gateway = sign_for.NativeGateway(dw.slots[DAN])
    gateway.set_budget(0.3)
    elapsed, error = timed(lambda: gateway.sign_field('7', 'TEXT', 'x'))
    time.sleep(1.0)
    assert error is not None and error.code == 'deadline_exceeded' and error.uncertain, error
    assert elapsed < 0.3 + 0.25, elapsed
    assert server.requests == 0 and server.received == []


def test_a_spent_deadline_on_a_write_is_journaled_as_outcome_unknown_and_never_resent(dw):
    grant_to_becki(dw)
    sign(dw)
    real_sign, real_read, spent = dw.fake.sign_field, dw.fake.read, {}

    def expires(fid, kind, value):
        real_sign(fid, kind, value)                    # the write may have landed; the response never arrives in time
        spent['at'] = True
        raise SignError('deadline_exceeded', uncertain=True)

    def read():
        if spent:
            raise SignError('deadline_exceeded', uncertain=True)
        return real_read()
    dw.fake.sign_field, dw.fake.read = expires, read
    op = sign_for.advance(DelegatedSigning.objects.get(), dw.fake)
    assert op.state == 'fenced' and op.error == 'outcome_unknown' and op.step.endswith(':dispatched')
    stored = DelegatedSigning.objects.get()
    assert stored.state == 'fenced' and stored.error == 'outcome_unknown'
    assert ObservedSignEvent.objects.filter(kind='signer.delegation_fenced', payload__data__reason='outcome_unknown').exists()
    dw.fake.sign_field, dw.fake.read = real_sign, real_read
    before = len(dw.fake.writes)
    for _ in range(3):
        sign_for.advance(DelegatedSigning.objects.get(), dw.fake)
    assert len(dw.fake.writes) == before                                     # never retried blindly


# ================================================================ #18: Void against the dispatch boundary

def fenced_creation_made_visible(dw):
    """The reviewer's set-up: a lost creation fences the op; the creation turns out to have committed."""
    grant_to_becki(dw)
    sign(dw)
    dw.fake.fail['create_marks'] = 'lose'
    first = run(dw)
    assert first.state == 'fenced' and first.error == 'create_unconfirmed'
    dw.fake.create_marks(sign_for._mark_specs(first))
    for index, mark in enumerate(m for m in dw.fake.fields if m['id'].startswith('m')):
        mark['fieldMeta']['label'] = first.plan['marks'][index]['label']
    return first


def test_void_committed_while_a_journaled_write_is_in_flight_is_not_reported_clean(dw):
    """r5 #18: Void admitted while the op was fenced, recovery resumes, the dispatcher journals the next write, and
    Void commits before the write is sent. The write may land after the Void: Void must say so, and the operation
    must end as needing reconciliation, not as a clean void."""
    fenced_creation_made_visible(dw)
    real, outcomes = dw.fake.sign_field, []

    def void_then_send(fid, kind, value):
        if not outcomes:
            outcomes.append(sign_for.void_workflow(dw.slots[DAN].workflow))
        real(fid, kind, value)
    dw.fake.sign_field = void_then_send
    op = sign_for.advance(DelegatedSigning.objects.get(), dw.fake)
    assert outcomes == [(True, 'in_flight')]
    assert len(dw.fake.writes_of('sign_field')) == 1 and not dw.fake.writes_of('complete') and op.state != 'signed'
    assert ObservedSignEvent.objects.filter(kind='signer.delegation_void_in_flight').count() == 1
    assert panel(dw).data['operation']['reason'] == 'voided_in_flight'
    sign_for.cancel_voided(lambda work: None)
    stored = DelegatedSigning.objects.get()
    assert stored.state == 'terminal' and stored.error == 'voided_in_flight'
    assert panel(dw).data['operation'] == {'state': 'failed', 'op_id': str(stored.pk), 'reason': 'voided_in_flight'}


def test_void_endpoint_reports_reconciliation_when_recovery_resumed_after_its_check(dw, monkeypatch):
    first = fenced_creation_made_visible(dw)
    real = sign_for.void_workflow

    def recovery_resumed_meanwhile(workflow, *args, **kwargs):      # passes the endpoint's arguments through unchanged
        DelegatedSigning.objects.filter(pk=first.pk).update(state='staging', error='', step=f'field:{first.plan["fields"][0]["id"]}:dispatched')
        return real(workflow, *args, **kwargs)
    monkeypatch.setattr(sign_for, 'void_workflow', recovery_resumed_meanwhile)
    r = post(f'{PREFIX}/requests/{dw.req.pk}/delegation/void', {}, login=DAN)
    assert r.status_code == 200 and r.data == {'voided': True, 'reconciliation': 'pending'}


def test_clean_void_of_a_fenced_op_still_reports_clean(dw):
    """The control: a fence with no dispatched-but-unresolved call (the boundary fenced on the deadline before
    sending anything) is a clean Void."""
    grant_to_becki(dw)
    sign(dw)
    DelegatedSigning.objects.update(state='fenced', step='fields', error='deadline_exceeded', fenced_at=timezone.now())
    r = post(f'{PREFIX}/requests/{dw.req.pk}/delegation/void', {}, login=DAN)
    assert r.status_code == 200 and r.data == {'voided': True}
    assert not ObservedSignEvent.objects.filter(kind='signer.delegation_void_in_flight').exists()


def test_compensation_calls_also_stop_at_a_committed_void(dw):
    grant_to_becki(dw)
    sign(dw)
    dw.fake.fail['complete'] = 'date_refuse'
    real = dw.fake.uninsert

    def void_after_first(fid, kind):
        real(fid, kind)
        if len(dw.fake.writes_of('uninsert')) == 1:
            sign_for.void_workflow(dw.slots[DAN].workflow)
    dw.fake.uninsert = void_after_first
    run(dw)
    assert len(dw.fake.writes_of('uninsert')) == 1 and not dw.fake.writes_of('delete_field')


def test_every_dispatch_boundary_takes_the_workflow_lock_with_the_void_check(dw, monkeypatch):
    """Lock-recording proof on SQLite (where FOR UPDATE is a no-op): each native write is authorised inside one
    transaction that locks the Workflow row, re-reads Void and journals the call; Void takes the same row lock."""
    from django.db import transaction
    events = []
    real_atomic, real_sfu = transaction.atomic, models.Workflow.objects.select_for_update

    def sfu(*a, **k):
        events.append(('lock', k.get('nowait', False), transaction.get_connection().in_atomic_block))
        return real_sfu(*a, **k)
    monkeypatch.setattr(models.Workflow.objects, 'select_for_update', sfu)
    for name in ('create_marks', 'sign_field', 'complete'):
        real = getattr(dw.fake, name)
        setattr(dw.fake, name, (lambda real, name: lambda *a: (events.append(('send', name, DelegatedSigning.objects.get().step)), real(*a))[1])(real, name))
    grant_to_becki(dw)
    sign(dw)
    assert run(dw).state == 'signed'
    sends = [i for i, e in enumerate(events) if e[0] == 'send']
    plan = DelegatedSigning.objects.get().plan
    assert len(sends) == 1 + len(plan['marks']) + len(plan['fields']) + 1       # marks, mark text(s), fields, Finish
    for i in sends:
        assert events[i - 1][0] == 'lock' and events[i - 1][2], events[:i + 1]   # the lock, inside a transaction, right before
        assert events[i][2].endswith(':dispatched'), events[i]                    # ... that journaled this very call
    events.clear()
    sign_for.void_workflow(dw.slots[DAN].workflow)
    assert events and events[0][0] == 'lock' and events[0][1] is False      # Void waits for the boundary's lock
