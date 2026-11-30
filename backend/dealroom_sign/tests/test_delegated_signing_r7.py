"""Slice D3, Gate 3 r6 findings 22-28. Fictional data only."""
import socket
import time
from datetime import timedelta

import httpx
import pytest
from django.utils import timezone

from dealroom_sign import models, sign_for
from dealroom_sign.client import SignError
from dealroom_sign.models import DelegatedSigning, DelegationEffect, ObservedSignEvent
from dealroom_sign.tests.test_delegated_signing import (DAN, PREFIX, dw, get, grant_to_becki, mark_item, panel,  # noqa: F401
                                                        pdf_pages, post, run, sign, signed_op, world)
from dealroom_sign.tests.test_delegated_signing_r6 import SlowServer, private, timed  # noqa: F401

pytestmark = pytest.mark.django_db
VOID = f'{PREFIX}/requests/{{}}/delegation/void'


# ================================================================ #22: no write leaves after the deadline

def test_a_pause_just_before_the_send_never_lets_a_write_out_after_the_deadline(dw, private, monkeypatch):
    """r6 #22: the process stalls between taking its budget and sending (scheduling, GC). The deadline is
    absolute, so the stalled write is not sent at all."""
    import asyncio
    server = private(first=0, drip=0)
    real_send, real_run, real_loop, stalls = httpx.Client.send, asyncio.run, asyncio.new_event_loop, []

    def stalled_send(self, *a, **k):                     # a short stall before the transport
        time.sleep(0.1)
        return real_send(self, *a, **k)

    def stall_once():                                    # and a long one inside it, after the budget was taken
        if not stalls:
            stalls.append(1)
            time.sleep(0.35)
    monkeypatch.setattr(httpx.Client, 'send', stalled_send)
    monkeypatch.setattr(asyncio, 'run', lambda *a, **k: (stall_once(), real_run(*a, **k))[1])
    monkeypatch.setattr(asyncio, 'new_event_loop', lambda: (stall_once(), real_loop())[1])
    gateway = sign_for.NativeGateway(dw.slots[DAN])
    gateway.set_budget(0.3)
    elapsed, error = timed(lambda: gateway.complete(7))
    time.sleep(0.3)
    assert error is not None and error.code == 'deadline_exceeded' and error.uncertain, error
    assert server.requests == 0 and server.received == [], server.received


def test_a_slow_resolver_cannot_hold_an_owner_api_read_past_the_deadline(dw, private, monkeypatch):
    real_resolve = socket.getaddrinfo
    server = private()
    port = int(server.url.rsplit(':', 1)[1])

    def slow_resolver(host, *a, **k):
        if host in ('sign-host.test', b'sign-host.test'):              # the async stack passes IDNA bytes
            time.sleep(1.0)
            return real_resolve('127.0.0.1', port, *a[1:], **k)
        return real_resolve(host, *a, **k)
    monkeypatch.setattr(socket, 'getaddrinfo', slow_resolver)
    monkeypatch.setattr(sign_for.settings, 'SIGN_INTERNAL_URL', f'http://sign-host.test:{port}', raising=False)
    gateway = sign_for.NativeGateway(dw.slots[DAN])
    gateway.set_budget(0.3)
    elapsed, error = timed(lambda: gateway.create_marks([{}]))
    assert error is not None and error.code == 'deadline_exceeded' and error.uncertain, error
    assert elapsed < 0.3 + 0.25, elapsed                                    # resolver teardown is not waited for


def test_an_answer_that_arrives_after_the_deadline_is_no_answer(dw, monkeypatch):
    """A transport that blocks the event loop (so no timer can fire) and answers late: the answer is discarded and
    the outcome is unknown."""
    class BlockingLate(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request):
            time.sleep(0.4)
            return httpx.Response(200, headers={'content-type': 'application/json'}, stream=httpx.ByteStream(b'{"data": []}'))
    monkeypatch.setattr(sign_for.settings, 'SIGN_INTERNAL_URL', 'http://sign.test', raising=False)
    gateway = sign_for.NativeGateway(dw.slots[DAN])
    gateway.transport.inner = BlockingLate()
    gateway.set_budget(0.25)
    elapsed, error = timed(lambda: gateway.create_marks([{}]))
    assert error is not None and error.code == 'deadline_exceeded' and error.uncertain, error


def test_the_end_is_checked_again_right_before_the_request_reaches_the_connection(dw, monkeypatch):
    reached = []

    class Records(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request):
            reached.append(request.url.path)
            return httpx.Response(200, stream=httpx.ByteStream(b'{}'))
    real_build = httpx.AsyncClient.build_request

    def stalled_build(self, *a, **k):                  # a blocking stall inside the exchange, before the send
        time.sleep(0.4)
        return real_build(self, *a, **k)
    monkeypatch.setattr(httpx.AsyncClient, 'build_request', stalled_build)
    monkeypatch.setattr(sign_for.settings, 'SIGN_INTERNAL_URL', 'http://sign.test', raising=False)
    gateway = sign_for.NativeGateway(dw.slots[DAN])
    gateway.transport.inner = Records()
    gateway.set_budget(0.25)
    elapsed, error = timed(lambda: gateway.create_marks([{}]))
    assert error is not None and error.code == 'deadline_exceeded' and reached == []


def test_only_a_lock_not_available_answer_makes_the_boundary_yield(dw, monkeypatch):
    """NOWAIT's 55P03 means: someone holds the row, come back next cycle. Any other database error is an error."""
    from django.db import OperationalError
    grant_to_becki(dw)
    sign(dw)

    def broken(*a, **k):
        raise OperationalError('server closed the connection unexpectedly')
    monkeypatch.setattr(models.Workflow.objects, 'select_for_update', broken)
    with pytest.raises(OperationalError):
        sign_for.advance(DelegatedSigning.objects.get(), dw.fake)
    assert dw.fake.writes == []


# ================================================================ #23: every expiry is journaled; reads still recover

def test_a_restart_after_the_deadline_journals_the_pending_finish_even_if_the_first_read_fails(dw):
    grant_to_becki(dw)
    sign(dw)
    DelegatedSigning.objects.update(state='completing', step='complete:dispatched', dispatched_at=timezone.now() - timedelta(hours=1))

    def down():
        raise SignError('sign_transport_error')
    dw.fake.read = down
    op = sign_for.advance(DelegatedSigning.objects.get(), dw.fake)
    stored = DelegatedSigning.objects.get()
    assert stored.state == 'fenced' and stored.error == 'outcome_unknown' and stored.step == 'complete:dispatched', (stored.state, stored.error)
    assert op.state == 'fenced' and dw.fake.writes == []


def test_reads_after_the_deadline_get_their_own_bound_and_writes_get_none(dw, private):
    """Read-only recovery (completion read-back) keeps working after the op's deadline; a write never goes out."""
    server = private(body=b'{"id": "e", "teamId": 3}', first=0, drip=0)
    gateway = sign_for.NativeGateway(dw.slots[DAN])
    gateway.set_budget(-5)
    assert gateway.read()['teamId'] == 3
    seen = server.requests
    elapsed, error = timed(lambda: gateway.sign_field('7', 'TEXT', 'x'))
    assert error is not None and error.code == 'deadline_exceeded' and server.requests == seen


def test_a_per_call_timeout_with_budget_left_is_not_reported_as_the_deadline(dw, private, monkeypatch):
    """Only the operation's deadline means `deadline_exceeded`; a single call hitting its own cap while budget
    remains is an ordinary ambiguous transport failure, so positive-evidence recovery still runs."""
    private(body=b'{"result": {}}' + b' ' * 40, first=0.05, drip=0.03)
    monkeypatch.setattr(sign_for.NativeGateway, 'CALL_SECONDS', 0.3, raising=False)
    gateway = sign_for.NativeGateway(dw.slots[DAN])
    gateway.set_budget(30)
    elapsed, error = timed(lambda: gateway.sign_field('7', 'TEXT', 'x'))
    assert error is not None and error.code == 'sign_call_timeout' and error.uncertain, error
    assert elapsed < 0.3 + 0.25, elapsed


def test_a_deadline_inside_compensation_is_journaled_as_outcome_unknown_with_the_call_kept(dw):
    grant_to_becki(dw)
    sign(dw)
    dw.fake.fail['complete'] = 'date_refuse'

    def expires(fid, kind):
        raise SignError('deadline_exceeded', uncertain=True)
    dw.fake.uninsert = expires
    op = run(dw)
    stored = DelegatedSigning.objects.get()
    assert stored.state == 'fenced' and stored.error == 'outcome_unknown', (stored.state, stored.error)
    assert stored.plan.get('comp_dispatched'), stored.plan
    assert op.state == 'fenced'


# ================================================================ #24: Void sees unresolved writes of fenced and paused ops

@pytest.mark.parametrize('state', ['fenced', 'paused'])
def test_void_of_an_op_with_an_unresolved_write_is_not_reported_clean(dw, state):
    """r6 #24: the Finish response was lost, the op fenced (or paused); the Finish may still land later."""
    grant_to_becki(dw)
    sign(dw)
    dw.fake.fail['complete'] = 'lose'
    assert run(dw).state == 'fenced'
    DelegatedSigning.objects.update(state=state)
    assert DelegatedSigning.objects.get().step == 'complete:dispatched'
    r = post(VOID.format(dw.req.pk), {}, login=DAN)
    assert r.status_code == 200 and r.data == {'voided': True, 'reconciliation': 'pending'}
    assert ObservedSignEvent.objects.filter(kind=sign_for.VOID_IN_FLIGHT).count() == 1
    sign_for.cancel_voided(lambda work: None)
    assert DelegatedSigning.objects.get().error == 'voided_in_flight'


# ================================================================ #25: a late Finish keeps the reconciliation outcome

def test_a_finish_that_lands_after_a_committed_void_is_not_a_normal_signing(dw):
    grant_to_becki(dw)
    sign(dw)
    real, outcome = dw.fake.complete, []

    def void_then_land(document_id):
        outcome.append(sign_for.void_workflow(dw.slots[DAN].workflow))   # Void commits while Finish is on the wire
        real(document_id)
    dw.fake.complete = void_then_land
    op = run(dw)
    assert outcome == [(True, 'in_flight')]
    stored = DelegatedSigning.objects.get()
    assert stored.state != 'signed' and stored.error == 'voided_in_flight', (stored.state, stored.error)
    assert stored.completion_audit_id                                       # the native completion is still recorded
    assert ObservedSignEvent.objects.filter(kind='signer.delegation_completed_after_void').count() == 1
    assert not ObservedSignEvent.objects.filter(kind='signer.delegated_completed').exists()
    assert not DelegationEffect.objects.filter(kind='delegated_signed').exists()
    assert panel(dw).data['operation']['reason'] == 'voided_in_flight'
    sign_for.cancel_voided(lambda work: None)
    for login in (DAN, 'mgr@example.test'):                                 # the request page keeps saying so
        note = get(f'{PREFIX}/requests/{dw.req.pk}', login=login).data['delegation']
        assert note and note['state'] == 'failed' and note['reason'] == 'voided_in_flight', note
    assert op.state != 'signed'


def test_request_page_keeps_the_in_flight_void_after_the_dispatcher_cancels(dw):
    grant_to_becki(dw)
    sign(dw)
    dw.fake.fail['complete'] = 'lose'
    run(dw)
    assert post(VOID.format(dw.req.pk), {}, login=DAN).data == {'voided': True, 'reconciliation': 'pending'}
    sign_for.cancel_voided(lambda work: None)
    note = get(f'{PREFIX}/requests/{dw.req.pk}', login=DAN).data['delegation']
    assert note and note['reason'] == 'voided_in_flight' and not note.get('can_void'), note
    assert get(f'{PREFIX}/requests/{dw.req.pk}', login='ivy@example.test').data['delegation'] is None


# ================================================================ #26: certificate rows bound to the complete address

def layouts(dw, op, lookalike):
    """Attribution placed under ANOTHER recipient's row, three ways."""
    line = sign_for.certificate_line(op)
    sha = sign_for.hash_line(dw.slots[DAN].workflow.source_sha256)
    ex = 40.0
    head = [(ex, 390, 'Certificate of Completion')]
    return {
        # a punctuation lookalike that is a valid address of another recipient
        'apostrophe': ([(ex, 370, f'Dan {DAN}'), (ex, 356, 'Other Signer', 'Helvetica-Bold'), (ex, 346, f"o'{DAN}"), (ex, 332, line), (ex, 280, sha)],
                       [f"o'{DAN}"]),
        # another recipient's address that starts with the principal's and wraps before `.evil`
        'wrapped_suffix': ([(ex, 370, f'Dan {DAN}'), (ex, 356, 'Evil Twin', 'Helvetica-Bold'), (ex, 346, DAN), (ex, 338, '.evil'), (ex, 324, line), (ex, 280, sha)],
                           [f'{DAN}.evil']),
        # a wrapped address of another recipient between the principal's row and the attribution
        'wrapped_other': ([(ex, 370, f'Dan {DAN}'), (ex, 356, 'Outside Party', 'Helvetica-Bold'), (ex, 346, 'outside@exam'), (ex, 338, 'ple.test'), (ex, 324, line),
                           (ex, 280, sha)], []),
    }[lookalike]


@pytest.mark.parametrize('lookalike', ['apostrophe', 'wrapped_suffix', 'wrapped_other', 'apostrophe_unlisted', 'wrapped_suffix_unlisted'])
def test_attribution_under_another_recipients_row_is_rejected_standalone_and_embedded(dw, lookalike):
    op = signed_op(dw)
    work = dw.slots[DAN].workflow
    items, extra = layouts(dw, op, lookalike.replace('_unlisted', ''))
    if lookalike.endswith('_unlisted'):                     # the lookalike is not even a listed recipient
        extra = []
    work.recipients = [*work.recipients, *({'email': e, 'name': 'Other'} for e in extra)]
    models.Workflow.objects.filter(pk=work.pk).update(recipients=work.recipients)
    bad = pdf_pages([((612.0, 400), items)])
    with pytest.raises(SignError):
        sign_for.check_certificate(work, bad)
    good = [(40.0, 390, 'Certificate of Completion'), (40.0, 370, f'Dan {DAN}'), (40.0, 356, sign_for.certificate_line(op)),
            (40.0, 340, 'Outside Party', 'Helvetica-Bold'), (40.0, 330, 'outside@example.test'), (40.0, 280, sign_for.hash_line(work.source_sha256))]
    standalone = pdf_pages([((612.0, 400), good)])
    sign_for.check_certificate(work, standalone)
    sealed_good = pdf_pages([((612, 792), [mark_item(op)]), ((612, 792), [(72, 700, 'page two')]), ((612.0, 400), good)])
    sign_for.check_certificate(work, standalone, sealed_good)
    sealed_bad = pdf_pages([((612, 792), [mark_item(op)]), ((612, 792), [(72, 700, 'page two')]), ((612.0, 400), items)])
    with pytest.raises(SignError):
        sign_for.check_certificate(work, standalone, sealed_bad)


def test_the_principals_address_twice_in_the_first_column_is_ambiguous(dw):
    op = signed_op(dw)
    work = dw.slots[DAN].workflow
    line = sign_for.certificate_line(op)
    items = [(40.0, 390, 'Certificate of Completion'), (40.0, 370, f'Dan {DAN}'), (40.0, 356, line),
             (40.0, 340, f'Dan {DAN}'), (40.0, 280, sign_for.hash_line(work.source_sha256))]   # which row is his?
    with pytest.raises(SignError):
        sign_for.check_certificate(work, pdf_pages([((612.0, 400), items)]))


def test_a_delegate_who_is_also_a_recipient_does_not_split_the_principals_row(dw):
    """The attribution line names the delegate's address; when the delegate is a recipient too, that address
    inside the line is not a row start."""
    op = signed_op(dw)
    work = dw.slots[DAN].workflow
    models.Workflow.objects.filter(pk=work.pk).update(recipients=[*work.recipients, {'email': 'becki@example.test', 'name': 'Becki'}])
    line = sign_for.certificate_line(op)
    items = [(40.0, 390, 'Certificate of Completion'), (40.0, 370, f'Dan {DAN}'), (40.0, 356, line[:50]), (40.0, 346, line[50:]),
             (40.0, 330, 'Becki becki@example.test'), (40.0, 280, sign_for.hash_line(work.source_sha256))]
    sign_for.check_certificate(work, pdf_pages([((612.0, 400), items)]))


def test_a_full_stop_after_the_principals_address_is_not_a_different_address(dw):
    op = signed_op(dw)
    work = dw.slots[DAN].workflow
    items = [(40.0, 390, 'Certificate of Completion'), (40.0, 370, f'Dan ({DAN}).'), (40.0, 356, sign_for.certificate_line(op)),
             (40.0, 340, 'Outside outside@example.test.'), (40.0, 280, sign_for.hash_line(work.source_sha256))]
    sign_for.check_certificate(work, pdf_pages([((612.0, 400), items)]))


def test_a_wrapped_longer_address_containing_the_principals_is_not_his_row(dw):
    """`notdan@...` wrapped as `not` / `dan@...` is another recipient: it must not count as a second principal row
    (which would reject a good certificate)."""
    op = signed_op(dw)
    work = dw.slots[DAN].workflow
    models.Workflow.objects.filter(pk=work.pk).update(recipients=[*work.recipients, {'email': f'not{DAN}', 'name': 'Not Dan'}])
    items = [(40.0, 390, 'Certificate of Completion'), (40.0, 370, 'Not Dan', 'Helvetica-Bold'), (40.0, 362, 'not'), (40.0, 354, DAN),
             (40.0, 340, f'Dan {DAN}'), (40.0, 326, sign_for.certificate_line(op)), (40.0, 280, sign_for.hash_line(work.source_sha256))]
    sign_for.check_certificate(work, pdf_pages([((612.0, 400), items)]))


def test_another_address_in_the_principals_own_run_fails_closed(dw):
    """Two addresses in the run that should hold only the principal's: whose row is it? Fail closed."""
    op = signed_op(dw)
    work = dw.slots[DAN].workflow
    items = [(40.0, 390, 'Certificate of Completion', 'Helvetica-Bold'), (40.0, 370, 'Dan', 'Helvetica-Bold'),
             (40.0, 362, f'{DAN} eve@example.test'), (40.0, 346, sign_for.certificate_line(op)),
             (40.0, 280, sign_for.hash_line(work.source_sha256))]
    with pytest.raises(SignError):
        sign_for.check_certificate(work, pdf_pages([((612.0, 400), items)]))
    items[2] = (40.0, 362, DAN)
    sign_for.check_certificate(work, pdf_pages([((612.0, 400), items)]))
