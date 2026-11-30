"""Delegated signing D3, amendment 1: the Dealroom delegation certificate, needs_review with human Resolve, the manifest.
Fictional data only; the Sign engine is the in-memory fake of `test_delegated_signing`."""
import hashlib
import io
import json
import re
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from django.utils import timezone

from dealroom_sign import delegation_certificate as cert, delegation_mail, exports, models, recipient_proxy, sign_for, workflows
from dealroom_sign.client import SignError
from dealroom_sign.counterparty_mail import compose as counterparty_compose, final_files
from dealroom_sign.models import DelegatedSigning, DelegationEffect, ExecutedArtifact, ObservedSignEvent
from dealroom_sign.tests.test_delegated_signing import (BECKI, DAN, IVY, PACKAGE, PDF, PREFIX, dw, get, grant_to_becki, make_pdf,  # noqa: F401
                                                        panel, post, run, sign, signed_op, world)
from dealroom_sign.validation import digest

pytestmark = pytest.mark.django_db
VOID = f'{PREFIX}/requests/{{}}/delegation/void'
RESOLVE = f'{PREFIX}/requests/{{}}/delegations/{{}}/resolve'
MGR = 'mgr@example.test'
REASON = 'Checked with Dan: the Finish never landed.'


def pdfs():
    return {kind: make_pdf() + kind.encode() for kind in ('sealed_pdf', 'certificate', 'audit')}


def publish(dw, *, patches=(), sealed=None, completed_at=None):
    """Run the real reconcile over a completed delegated request; returns the workflow and the uploaded bytes."""
    work = dw.slots[DAN].workflow
    fake, store = dw.fake, {}
    dw.settings.SIGN_RECIPIENT_ORIGIN, dw.settings.SIGN_MESSAGE_DOMAIN = 'https://sign.example.test', 'example.test'
    sealed = sealed or pdfs()
    models.Workflow.objects.filter(pk=work.pk).update(source_sha256=digest(PDF))
    work.refresh_from_db()
    models.SignerAccess.objects.filter(native_recipient_id='101').update(native_token='o')
    models.SignerAccess.objects.filter(workflow=work).update(context={'title': 'Mutual NDA', 'timezone': 'UTC', 'pages': 2, 'signatures': 1},
                                                                       sender={'name': 'Owner', 'email': 'owner@example.test', 'company': ''}, sending_staff={'name': 'Owner'})
    envelope = fake.envelope()
    envelope.update(status='COMPLETED', completedAt=(completed_at or timezone.now()).isoformat())
    for person in envelope['recipients']:
        person['signingStatus'] = 'SIGNED'
    client = Mock()
    client.audit.return_value = list(fake.audit_rows) + [{'id': 'audit-complete', 'type': 'DOCUMENT_COMPLETED', 'createdAt': timezone.now().isoformat()}]
    client.get.return_value = envelope
    client.pdf.return_value = PDF
    client.signed_item.return_value, client.certificate.return_value, client.audit_pdf.return_value = sealed['sealed_pdf'], sealed['certificate'], sealed['audit']
    upload = lambda key, content, *a, **k: store.__setitem__(key, content)
    read = lambda version: store[version.storage_key]
    with patch('dealroom_sign.workflows.verify_seal', return_value={'signature_valid': True, 'trusted': False}), \
            patch('dealroom_sign.storage.fileserver_client.upload_file', side_effect=upload), \
            patch('dealroom_sign.exports.source_bytes', side_effect=read), \
            patch('dealroom_sign.workflows.enqueue_requester', create=True), patch('dealroom_sign.counterparty_mail.enqueue_requester'):
        workflows.reconcile(work, client, envelope)
    dw.store = store
    dw.req = models.SignatureRequest.objects.select_related('workflow').get(pk=dw.req.pk)
    return models.Workflow.objects.get(pk=work.pk)


def served(dw):
    """The same patches the manifest readers need: bytes come from what publication uploaded."""
    read = lambda version: dw.store[version.storage_key]
    return patch('dealroom_sign.counterparty_mail.source_bytes', side_effect=read), patch('dealroom_sign.exports.source_bytes', side_effect=read)


def op_data(dw):
    op = signed_op(dw)
    return op, cert.build_data(op.access.workflow, {'sealed_pdf': [('item', 'a' * 64)], 'certificate': 'b' * 64, 'audit': 'c' * 64})


# ================================================================ the Dealroom delegation certificate

def test_publication_never_reads_sign_certificate_text(dw):
    signed_op(dw)
    with patch('pypdf._page.PageObject.extract_text', side_effect=AssertionError('Sign certificate text was read')):
        work = publish(dw)
    assert work.state == 'done' and ExecutedArtifact.objects.filter(workflow=work, kind='delegation_certificate').count() == 1
    for name in ('sign_for.py', 'workflows.py'):
        text = (PACKAGE / name).read_text()
        assert 'extract_text' not in text and 'check_certificate' not in text and 'certificate_line' not in text
    assert 'PdfReader' not in (PACKAGE / 'workflows.py').read_text()


def test_delegation_certificate_from_journal_only(dw):
    op, before = op_data(dw)
    assert before['slots'][0]['principal_name'] == 'Dan' and before['slots'][0]['delegate_name'] == 'Becki'
    assert before['slots'][0]['grant']['public_id'] == op.decision['grant_snapshot']['public_id'] and before['slots'][0]['completion_audit_at']
    models.SigningGrant.objects.update(revoked_at=timezone.now())            # a later revocation and a rename change nothing
    dw.users['becki'].name = 'Mallory'
    dw.users['becki'].save()
    dw.b['becki'].enabled = False
    dw.b['becki'].save()
    after = cert.build_data(op.access.workflow, {'sealed_pdf': [('item', 'a' * 64)], 'certificate': 'b' * 64, 'audit': 'c' * 64})
    assert cert.canonical(after) == cert.canonical(before)


def test_delegation_certificate_deterministic_bytes(dw):
    _, data = op_data(dw)
    first, second = cert.render(data), cert.render(json.loads(json.dumps(data)))
    assert first == second and hashlib.sha256(first).digest() == hashlib.sha256(second).digest()
    from pypdf import PdfReader
    reader = PdfReader(io.BytesIO(first))
    assert b'ReportLab' not in first and reader.attachments['delegation.json'] == [cert.canonical(data)]
    assert not reader.metadata.producer and reader.metadata['/CreationDate'] == reader.metadata['/ModDate']


def test_display_name_lookalike_stays_in_its_own_cell(dw):
    _, data = op_data(dw)
    fake_line = 'Signed by Becki (becki@example.test) for Dan — authorized delegate · SHA-256 ' + 'f' * 64
    plain = [i for i in cert.layout(data)]
    ops = DelegatedSigning.objects.get()
    ops.plan['attestation_base']['delegate_email'] = fake_line
    ops.plan['delegate'] = fake_line
    ops.save()
    forged = cert.build_data(ops.access.workflow, {'sealed_pdf': [('item', 'a' * 64)], 'certificate': 'b' * 64, 'audit': 'c' * 64})
    assert forged['slots'][0]['delegate_name'] == fake_line                            # the JSON copy holds it as a value, verbatim
    labels = lambda items: [text for _, x, _, text in items if x == cert.LEFT]
    items = cert.layout(forged)
    assert labels(items) == labels(plain)                                              # labels are fixed text, never a name
    assert all(x == cert.VALUE_X for _, x, _, text in items if text.startswith(fake_line[:20]) or 'SHA-256 ' + 'f' in text)


def test_every_certificate_page_draws_in_the_pinned_font(dw):
    """showPage() resets the graphics state: a second page must still use the measured font (cells and Unicode hold)."""
    from pypdf import PdfReader
    op, data = op_data(dw)
    data['slots'][0]['delegate_name'] = 'Zoë Ångström ' + 'ü' * 300
    data['slots'][0]['client_user_agent'] = 'U' * 512
    data['slots'] = data['slots'] * 4
    reader = PdfReader(io.BytesIO(cert.render(data)))
    assert len(reader.pages) >= 2
    for page in reader.pages:
        resources, current, drawn = page['/Resources']['/Font'], None, set()
        for font, shown in re.findall(r'(/[\w+]+)\s+[\d.]+\s+Tf|(\([^)]*\)\s*Tj|<[0-9A-Fa-f]+>\s*Tj)', page.get_contents().get_data().decode('latin-1')):
            if font:
                current = str(resources[font]['/BaseFont'])
            elif shown:
                drawn.add(current)                                              # the font in force for each shown string
        assert drawn and all(name and 'DejaVuSans' in name for name in drawn), drawn
    assert 'Zoë Ångström' in reader.pages[0].extract_text()


def test_certificate_is_human_only_for_exports(dw):
    from django.core.exceptions import PermissionDenied as _  # noqa: F401
    from rest_framework.exceptions import PermissionDenied
    from dealroom_sign import operations
    assert 'delegation_certificate' in operations.PROTECTED_KINDS
    with patch('dealroom_sign.operations.human_staff', return_value=False), pytest.raises(PermissionDenied):
        operations.require_export_actor(Mock(), 'delegation_certificate')
    with patch('dealroom_sign.operations.human_staff', return_value=True):
        operations.require_export_actor(Mock(), 'delegation_certificate')


def test_publication_never_overwrites_a_workflow_cancelled_meanwhile_without_a_void(dw):
    """An NDA reset cancels the old workflow without `voided_at`: a reconcile that was generating must not revive it."""
    signed_op(dw)
    work = dw.slots[DAN].workflow
    real = cert.render

    def reset_during_generation(data):
        models.Workflow.objects.filter(pk=work.pk).update(state='cancelled')
        return real(data)
    with patch('dealroom_sign.delegation_certificate.render', side_effect=reset_during_generation):
        result = publish(dw)
    assert result.state == 'cancelled' and not ExecutedArtifact.objects.exists()


def test_long_values_wrap_untruncated_and_json_is_lossless(dw):
    op, _ = op_data(dw)
    email, agent = 'x' * 240 + '@example.test', 'U' * 512
    DelegatedSigning.objects.filter(pk=op.pk).update(client_ua=agent)
    op.plan['attestation_base']['delegate_email'] = email
    DelegatedSigning.objects.filter(pk=op.pk).update(plan=op.plan)
    data = cert.build_data(op.access.workflow, {'sealed_pdf': [('item', 'a' * 64)], 'certificate': 'b' * 64, 'audit': 'c' * 64})
    from reportlab.pdfbase.pdfmetrics import stringWidth
    items = cert.layout(data)
    assert all(stringWidth(text, cert.FONT, cert.SIZE) <= (cert.VALUE_W if x == cert.VALUE_X else cert.LABEL_W) for _, x, _, text in items)
    assert ''.join(t for _, x, _, t in items if x == cert.VALUE_X).count('U') == 512      # every character is drawn
    assert email in ''.join(t for _, x, _, t in items if x == cert.VALUE_X).replace(' ', '')
    assert json.loads(cert.canonical(data))['slots'][0]['client_user_agent'] == agent
    assert len({page for page, *_ in items}) >= 1 and cert.render(data)


def test_certificate_failure_holds_publication(dw):
    signed_op(dw)
    with patch('dealroom_sign.delegation_certificate.render', side_effect=RuntimeError('boom')), pytest.raises(SignError) as held:
        publish(dw)
    assert held.value.code == 'delegation_certificate_failed'
    assert not ExecutedArtifact.objects.exists() and models.Workflow.objects.get(pk=dw.slots[DAN].workflow_id).state != 'done'


# ================================================================ delivery: one manifest

def test_every_party_copy_attaches_certificate_hash_matches_mime(dw):
    signed_op(dw)
    work = publish(dw)
    entry = ExecutedArtifact.objects.get(workflow=work, kind='delegation_certificate')
    with served(dw)[0]:
        access = models.SignerAccess.objects.get(pk=dw.slots[DAN].pk)
        names = [name for name, _ in final_files(access)]
        assert names[-1] == 'Delegation certificate.pdf'
        effect = Mock(access=access, kind='fully_signed', message_id='<m@example.test>')
        with patch('dealroom_sign.counterparty_mail.get_tenant_brand') as brand:
            brand.return_value = SimpleNamespace(logo_bytes=None, chrome='#111', name='Fleet')
            message = counterparty_compose(effect)
        attached = {a[0]: a[1] for a in message.attachments}
        assert hashlib.sha256(attached['Delegation certificate.pdf']).hexdigest() == entry.sha256
        assert entry.sha256 in message.body
        assert message.attachments[-1][2] == 'application/pdf'
        copy = delegation_mail.compose(delegation_mail.enqueue('delegate_copy', 'becki@example.test', 'c1', {
            'title': 'Mutual NDA', 'principal': 'Dan', 'board': 'fixture', 'access': str(access.pk)}))
        assert hashlib.sha256(dict((a[0], a[1]) for a in copy.attachments)['Delegation certificate.pdf']).hexdigest() == entry.sha256
        assert entry.sha256 in copy.body
    assert ObservedSignEvent.objects.filter(kind='signer.delegation_certificate', payload__data__sha256=entry.sha256).exists()   # History


def test_manifest_drives_board_room_and_every_composer(dw):
    signed_op(dw)
    work = publish(dw)
    entry = ExecutedArtifact.objects.get(workflow=work, kind='delegation_certificate')
    access = models.SignerAccess.objects.get(pk=dw.slots[DAN].pk)
    copy = lambda: delegation_mail.compose(DelegationEffect(kind='delegate_copy', target_email='b@example.test', payload={
        'title': 't', 'principal': 'Dan', 'board': 'fixture', 'access': str(access.pk)}))
    with served(dw)[0], served(dw)[1], patch('dealroom_sign.recipient_proxy.access_state', return_value='signed'), \
            patch('dealroom_sign.recipient_proxy.record_fact'):
        assert recipient_proxy.final_download(Mock(), Mock(access=access), 'delegation_certificate')['Content-Disposition']
        assert exports.existing_artifact(dw.req, 'delegation_certificate').sha256 == entry.sha256
        assert [a[0] for a in copy().attachments][-1] == 'Delegation certificate.pdf'
        entry.delete()                                         # the manifest is the only source: every reader loses the file together
        assert exports.existing_artifact_or_none(dw.req, 'delegation_certificate') is None
        for read in (lambda: final_files(access), copy, lambda: recipient_proxy.final_download(Mock(), Mock(access=access), 'final')):
            with pytest.raises(SignError) as gone:
                read()
            assert gone.value.code == 'copy_not_ready'


def test_over_cap_copy_is_link_only_with_every_hash(dw, settings):
    signed_op(dw)
    work = publish(dw)
    hashes = [a.sha256 for a in ExecutedArtifact.objects.filter(workflow=work, kind__in=['sealed_pdf', 'certificate', 'delegation_certificate', 'audit'])]
    assert ExecutedArtifact.objects.filter(workflow=work, kind='audit').exists() and len(hashes) == 4
    settings.SIGN_MAIL_MAX_BYTES = 50_000
    with served(dw)[0]:
        access = models.SignerAccess.objects.get(pk=dw.slots[DAN].pk)
        effect = Mock(access=access, kind='fully_signed', message_id='<m@example.test>')
        with patch('dealroom_sign.counterparty_mail.get_tenant_brand') as brand:
            brand.return_value = SimpleNamespace(logo_bytes=None, chrome='#111', name='Fleet')
            message = counterparty_compose(effect, force_link=True)
        copy = delegation_mail.compose(delegation_mail.enqueue('delegate_copy', 'becki@example.test', 'c2', {
            'title': 'Mutual NDA', 'principal': 'Dan', 'board': 'fixture', 'access': str(access.pk)}))
    assert not message.attachments and not copy.attachments
    for text in (message.body, copy.body):
        assert all(h in text for h in hashes), text


def test_recipient_room_serves_delegation_certificate(dw):
    signed_op(dw)
    work = publish(dw)
    entry = ExecutedArtifact.objects.get(workflow=work, kind='delegation_certificate')
    access = models.SignerAccess.objects.get(pk=dw.slots[DAN].pk)
    with served(dw)[0], patch('dealroom_sign.recipient_proxy.access_state', return_value='signed'), patch('dealroom_sign.recipient_proxy.record_fact'):
        response = recipient_proxy.final_download(Mock(), Mock(access=access), 'delegation_certificate')
    assert hashlib.sha256(response.content).hexdigest() == entry.sha256
    assert 'value="delegation_certificate"' in (PACKAGE / 'templates/dealroom_sign/recipient.html').read_text()


def test_delegation_disabled_on_untested_sign_image_digest(dw):
    grant_to_becki(dw)
    assert panel(dw).data['blocked'] is None
    dw.settings.SIGN_IMAGE_DIGEST = 'sha256:' + 'b' * 64                      # the running Sign image differs from the tested one
    assert panel(dw).data['blocked']['code'] == 'not_delegable'
    assert sign(dw).status_code == 409
    dw.settings.SIGN_IMAGE_DIGEST = ''
    assert sign_for.provisioned() is False


# ================================================================ needs_review: nothing settles by time or absence

def voided_review(dw, closure=True):
    """A lost Finish, a Void, the native cancel: the op is in needs_review (with correlated closure evidence by default)."""
    grant_to_becki(dw)
    sign(dw)
    dw.fake.fail['complete'] = 'lose'
    assert run(dw).state == 'fenced'
    assert post(VOID.format(dw.req.pk), {}, login=DAN).status_code == 200
    dw.fake.status = 'CANCELLED'
    sign_for.cancel_voided(lambda work: dw.fake.envelope() if closure else None)
    return DelegatedSigning.objects.get()


def read_once(dw):
    DelegatedSigning.objects.update(last_attempt_at=None)
    sign_for.run_once(lambda op: dw.fake)
    return DelegatedSigning.objects.get()


def resolve(dw, op, login=DAN, reason=REASON, seq=None, **context):
    seq = DelegatedSigning.objects.get(pk=op.pk).resolution['last_read']['seq'] if seq is None else seq
    return post(RESOLVE.format(dw.req.pk, op.pk), {'reason': reason, 'reviewed_read_id': seq}, login=login, **context)


def test_needs_review_survives_any_clock(dw):
    op = voided_review(dw)
    assert op.state == 'needs_review' and op.resolution['cause'] == 'finish_in_flight' and op.resolution['call'] == 'complete:dispatched'
    for days in (1, 30):
        with patch('django.utils.timezone.now', return_value=timezone.now() + timedelta(days=days)):
            assert read_once(dw).state == 'needs_review'
    assert sign_for.op_view(DelegatedSigning.objects.get())['reason'] == 'needs_review'


@pytest.mark.parametrize('how', ['404', 'cancelled', 'completed_unsigned', 'missing_recipient', 'rejected'])
def test_needs_review_survives_404_cancelled_completed_unsigned_missing_recipient(dw, monkeypatch, how):
    voided_review(dw)
    if how == '404':
        monkeypatch.setattr(dw.fake, 'read', Mock(side_effect=SignError('sign_http_404')))
    elif how == 'missing_recipient':
        real = dw.fake.envelope
        monkeypatch.setattr(dw.fake, 'envelope', lambda: {**real(), 'recipients': [r for r in real()['recipients'] if r['id'] != 100]})
    else:
        dw.fake.status = {'cancelled': 'CANCELLED', 'completed_unsigned': 'COMPLETED', 'rejected': 'REJECTED'}[how]
    for _ in range(3):
        op = read_once(dw)
        assert op.state == 'needs_review' and not op.completion_audit_id
    assert not ObservedSignEvent.objects.filter(kind='signer.delegation_completed_after_void').exists()


def test_signed_without_bound_row_stays_needs_review(dw):
    voided_review(dw)
    dw.fake.recipient_status = 'SIGNED'                       # SIGNED, but no DOCUMENT_RECIPIENT_COMPLETED row
    for _ in range(5):
        assert read_once(dw).state == 'needs_review'


@pytest.mark.parametrize('reads', [1, 50])
def test_bound_completion_row_moves_to_completed_after_void(dw, reads):
    voided_review(dw)
    for _ in range(reads - 1):
        assert read_once(dw).state == 'needs_review'
    dw.fake._finish()
    op = read_once(dw)
    assert op.state == 'terminal' and op.error == 'completed_after_void' and op.completion_audit_id and op.completion_audit_at.endswith('+00:00')
    assert not DelegationEffect.objects.filter(kind='delegated_signed').exists()


# ================================================================ Void

@pytest.mark.parametrize('call', ['marks:dispatched', 'field:f-title:dispatched', 'complete:dispatched', 'compensating', None])
def test_void_records_calls_once_and_cancel_moves_only_dispatched_finish_to_needs_review(dw, call):
    grant_to_becki(dw)
    sign(dw)
    plan = {**DelegatedSigning.objects.get().plan, 'comp_dispatched': ['uninsert', 'f-title', 'TEXT'] if call == 'compensating' else None}
    DelegatedSigning.objects.update(state='fenced', step=call if call and call != 'compensating' else 'fields', plan=plan)
    work = dw.slots[DAN].workflow
    assert sign_for.void_workflow(work) == (True, '')
    stored = DelegatedSigning.objects.get().resolution
    assert stored['call'] == call
    DelegatedSigning.objects.update(step='complete:dispatched')           # a later change to the journal never rewrites the record
    assert sign_for.void_workflow(work) == (True, '') and DelegatedSigning.objects.get().resolution == stored
    assert DelegatedSigning.objects.get().state == 'fenced'              # the fence holds until the cancel is confirmed
    sign_for.cancel_voided(lambda w: None)
    op = DelegatedSigning.objects.get()
    assert (op.state, op.error) == (('needs_review', 'finish_in_flight') if call == 'complete:dispatched' else ('terminal', 'voided'))
    assert bool(ObservedSignEvent.objects.filter(kind='signer.delegation_terminal', payload__data__unconfirmed_call=call).count()) == bool(
        call and call != 'complete:dispatched')


def test_no_finish_authorized_after_void(dw):
    grant_to_becki(dw)
    sign(dw)
    DelegatedSigning.objects.update(state='completing', step='complete', dispatched_at=timezone.now())
    sign_for.void_workflow(dw.slots[DAN].workflow)
    op = DelegatedSigning.objects.select_related('access__workflow').get()
    assert sign_for._authorize(op, step='complete:dispatched') is op            # stopped at the boundary: nothing journaled
    assert DelegatedSigning.objects.get().step == 'complete' and not dw.fake.writes_of('complete')
    assert sign(dw).status_code == 409                                          # and no new decision is admitted


def test_finish_journaled_before_void_may_still_be_sent(dw):
    grant_to_becki(dw)
    sign(dw)
    real, outcome = dw.fake.complete, []

    def void_then_land(document_id):
        outcome.append(sign_for.void_workflow(dw.slots[DAN].workflow))        # Void commits while the journaled Finish is on the wire
        real(document_id)
    dw.fake.complete = void_then_land
    op = run(dw)
    assert outcome == [(True, '')] and len(dw.fake.writes_of('complete')) == 1
    assert op.state == 'terminal' and op.error == 'completed_after_void' and op.resolution['call'] == 'complete:dispatched'


def test_void_retry_is_writefree_read_fixed_membership(dw):
    grant_to_becki(dw)
    sign(dw)
    dw.fake.fail['complete'] = 'lose'
    run(dw)
    first = post(VOID.format(dw.req.pk), {}, login=DAN).data
    ids = [i['op_id'] for i in first['review']]
    assert len(ids) == 1 and first['voided_at']

    def frozen():
        row = models.SignatureRequest.objects.get(pk=dw.req.pk)
        return (list(DelegatedSigning.objects.values_list('resolution', 'state', 'step')), row.delegation_revision,
                models.Workflow.objects.get(pk=row.workflow_id).voided_at)
    for stage in ('before the cancel', 'after the cancel', 'after the resolution'):
        if stage == 'after the cancel':
            dw.fake.status = 'CANCELLED'
            sign_for.cancel_voided(lambda work: dw.fake.envelope())
        if stage == 'after the resolution':
            assert resolve(dw, DelegatedSigning.objects.get()).status_code == 200
        before = frozen()
        bodies = {login: post(VOID.format(dw.req.pk), {}, login=login).data for login in (DAN, MGR, IVY)}
        assert frozen() == before, stage
        assert all([i['op_id'] for i in body['review']] == ids and body['voided_at'] == first['voided_at'] for body in bodies.values()), stage
        assert bodies[IVY]['review'][0]['can_resolve'] is False
        assert bodies[DAN]['review'][0]['can_resolve'] is (stage == 'after the cancel')       # live: closure evidence, not yet resolved
        assert bodies[MGR]['review'][0]['state'] == bodies[DAN]['review'][0]['state']


def test_every_viewer_sees_every_review_item(dw):
    voided_review(dw)
    seen = {}
    for login in (DAN, MGR, BECKI, IVY):
        note = get(f'{PREFIX}/requests/{dw.req.pk}', login=login).data['delegation']
        assert [i['state'] for i in note['review']] == ['needs_review'] and note['review'][0]['principal'] == 'Dan', login
        seen[login] = note['review'][0]['can_resolve']
    assert seen == {DAN: True, MGR: True, BECKI: False, IVY: False}


# ================================================================ a closed envelope never ends a Finish in flight

@pytest.mark.parametrize('how', ['rejected_no_void', 'cancel_completed', 'cancel_rejected', 'cancel_404'])
def test_closed_envelope_with_finish_in_flight_goes_to_needs_review_not_terminal(dw, how):
    grant_to_becki(dw)
    sign(dw)
    dw.fake.fail['complete'] = 'lose'
    assert run(dw).state == 'fenced'
    if how == 'rejected_no_void':
        dw.fake.status = 'REJECTED'
        op = sign_for.advance(DelegatedSigning.objects.get(), dw.fake)
        assert not models.Workflow.objects.get(pk=dw.req.workflow_id).voided_at
    else:
        post(VOID.format(dw.req.pk), {}, login=DAN)
        dw.fake.status = {'cancel_completed': 'COMPLETED', 'cancel_rejected': 'REJECTED', 'cancel_404': 'CANCELLED'}[how]
        sign_for.cancel_voided(lambda work: None if how == 'cancel_404' else dw.fake.envelope())
        op = DelegatedSigning.objects.get()
    assert op.state == 'needs_review' and op.resolution['cause'] == 'finish_in_flight' and op.resolution['call'] == 'complete:dispatched'
    assert bool(op.resolution.get('closed')) is (how != 'cancel_404')


def test_resolve_needs_correlated_closure_evidence_not_local_cancelled(dw):
    op = voided_review(dw, closure=False)
    assert models.Workflow.objects.get(pk=dw.req.workflow_id).state == 'cancelled' and not op.resolution.get('closed')
    refused = resolve(dw, op)
    assert refused.status_code == 409 and refused.data['code'] == 'not_resolvable'
    dw.fake.status = 'CANCELLED'
    real = dw.fake.envelope
    dw.fake.envelope = lambda: {**real(), 'externalId': 'someone-elses-envelope'}       # a read that is not this envelope
    assert not read_once(dw).resolution.get('closed') and resolve(dw, op).status_code == 409
    dw.fake.envelope = real
    assert read_once(dw).resolution['closed']['status'] == 'CANCELLED' and resolve(dw, op).status_code == 200


def test_rejection_without_void_reaches_human_resolution(dw):
    grant_to_becki(dw)
    sign(dw)
    dw.fake.fail['complete'] = 'lose'
    run(dw)
    dw.fake.status = 'REJECTED'
    op = sign_for.advance(DelegatedSigning.objects.get(), dw.fake)
    assert op.state == 'needs_review' and op.resolution['closed']['status'] == 'REJECTED'
    assert resolve(dw, op).status_code == 200 and DelegatedSigning.objects.get().error == 'resolved'


def test_initial_cancel_404_then_correlated_read_records_closure(dw):
    op = voided_review(dw, closure=False)
    assert op.resolution['last_read']['seq'] == 0 and not op.resolution.get('closed')
    op = read_once(dw)
    assert op.resolution['closed']['status'] == 'CANCELLED' and op.resolution['closed']['external_id'] == dw.slots[DAN].workflow.external_id
    assert op.resolution['last_read']['seq'] == 1 and op.state == 'needs_review'


def test_stale_review_refused_when_poll_lands_between_display_and_resolve(dw):
    voided_review(dw)
    shown = get(f'{PREFIX}/requests/{dw.req.pk}', login=DAN).data['delegation']['review'][0]['last_read']['seq']
    read_once(dw)                                               # a poll lands after the page was shown
    stale = resolve(dw, DelegatedSigning.objects.get(), seq=shown)
    assert stale.status_code == 409 and stale.data['code'] == 'stale_review' and stale.data['last_read']['seq'] == shown + 1
    assert DelegatedSigning.objects.get().state == 'needs_review'
    assert resolve(dw, DelegatedSigning.objects.get(), seq=shown + 1).status_code == 200


# ================================================================ resolution

def test_resolve_delegate_veto_first_then_principal_creator_manager_only(dw):
    op = voided_review(dw)
    row = models.SignatureRequest.objects.get(pk=dw.req.pk)
    dw.b['becki'].role = 'manager'                              # the delegate is also a manager: still never
    dw.b['becki'].save()
    dw.req.collaborator_ids = [str(dw.users['ivy'].pk)]
    dw.req.save()
    assert resolve(dw, op, login=BECKI).status_code == 403
    assert resolve(dw, op, login=IVY).status_code == 403          # a collaborator only
    assert resolve(dw, op, login='zed@example.test').status_code == 403
    op = DelegatedSigning.objects.select_related('grant').get()
    binding = lambda name: dw.b[name]
    assert [sign_for.can_resolve(dw.users[n], binding(n), row, op) for n in ('becki', 'ivy', 'dan', 'mgr')] == [False, False, True, True]
    assert sign_for.can_resolve(dw.owner, binding('ivy'), row, op) is True        # the request's creator, whatever else they are
    assert models.DelegatedSigning.objects.get().state == 'needs_review'
    assert resolve(dw, op, login=MGR).status_code == 200


def test_agent_and_service_cannot_resolve(dw):
    op = voided_review(dw)
    for via in ('service:fixture-agent', 'dev', 'cloudflare_access', ''):
        assert resolve(dw, op, via=via).status_code == 403, via            # the registry's human-only gate, in front of the view
    with patch('dealroom.hooks.human_staff', return_value=True):              # the dispatch gate bypassed: the view still refuses
        for via in ('service:fixture-agent', 'dev', 'cloudflare_access', ''):
            assert resolve(dw, op, via=via).status_code == 403, via
    from rest_framework.test import APIClient
    from rest_framework_simplejwt.tokens import RefreshToken
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION='Bearer ' + str(RefreshToken.for_user(dw.users['dan']).access_token))
    assert client.post(RESOLVE.format(dw.req.pk, op.pk), {'reason': REASON, 'reviewed_read_id': 1}, format='json').status_code in (401, 403)
    assert DelegatedSigning.objects.get().state == 'needs_review'
    entries = json.loads((PACKAGE.parent / 'dealroom/operations.json').read_text())
    oid = 'dealroom_sign_DelegationResolveView_endpoint_post'
    assert entries[oid]['human_only'] is True and json.loads((PACKAGE / 'tool_map.json').read_text())[oid] == 'human-only:not-agent-callable'
    assert 'DelegationResolve' not in (PACKAGE.parents[1] / 'mcp-server/coneshare_mcp/dealroom_tools.json').read_text()


def test_resolve_refused_before_cancel_confirmed(dw):
    grant_to_becki(dw)
    sign(dw)
    dw.fake.fail['complete'] = 'lose'
    run(dw)
    post(VOID.format(dw.req.pk), {}, login=DAN)
    r = resolve(dw, DelegatedSigning.objects.get(), seq=0)
    assert r.status_code == 409 and r.data['code'] == 'not_resolvable' and DelegatedSigning.objects.get().state == 'fenced'


def test_resolve_is_idempotent_and_never_overwritten(dw):
    op = voided_review(dw)
    first = resolve(dw, op)
    assert first.status_code == 200 and first.data['state'] == 'terminal'
    stored = DelegatedSigning.objects.get()
    text = stored.resolution['text']
    assert text.startswith('Resolved by Dan: ' + REASON) and "Dan's slot NOT_SIGNED at" in text and 'nothing was signed' not in text.lower()
    again = resolve(dw, op, login=MGR, reason='A different reason that must not replace the first.')
    assert again.status_code == 200 and again.data['resolution'] == first.data['resolution']
    assert DelegatedSigning.objects.get().resolution == stored.resolution


def test_resolve_reason_is_10_to_500_characters_after_cleaning(dw):
    op = voided_review(dw)
    for reason in ('too short', 'x' * 501, 'a\u0001b\u0007c      '):
        assert resolve(dw, op, reason=reason).status_code == 422, reason
    assert DelegatedSigning.objects.get().state == 'needs_review'
    assert resolve(dw, op, reason='Caf\u0065\u0301 owner confirmed\x07 it by phone').status_code == 200
    assert DelegatedSigning.objects.get().resolution['reason'] == 'Caf\u00e9 owner confirmed it by phone'


def test_evidence_in_hand_when_resolution_wins_is_appended(dw):
    op = voided_review(dw)
    op = DelegatedSigning.objects.select_related('access__workflow', 'grant', 'delegate__send_user').get(pk=op.pk)
    gateway = Mock()
    dw.fake._finish()

    def read_then_lose_the_race():
        assert resolve(dw, op).status_code == 200                # the human resolves while the dispatcher holds a bound row
        return dw.fake.envelope()
    gateway.read.side_effect, gateway.audit.side_effect = read_then_lose_the_race, lambda: list(dw.fake.audit_rows)
    sign_for._review(op, gateway)
    stored = DelegatedSigning.objects.get()
    assert stored.state == 'terminal' and stored.error == 'resolved' and stored.resolution['reason'] == REASON
    appended = ObservedSignEvent.objects.filter(kind='signer.delegation_completed_after_resolution')
    assert appended.count() == 1
    sign_for._review(DelegatedSigning.objects.select_related('access__workflow', 'grant', 'delegate__send_user').get(), gateway)
    assert appended.count() == 1 and DelegatedSigning.objects.get().resolution == stored.resolution


def test_webhook_evidence_path_runs_for_cancelled_workflow(dw, monkeypatch):
    op = voided_review(dw)
    assert resolve(dw, op).status_code == 200
    work = models.Workflow.objects.get(pk=dw.req.workflow_id)
    assert work.state == 'cancelled' and not workflows.watchable_workflows(timezone.now()).filter(pk=work.pk).exists()   # `process` skips it
    dw.fake._finish()
    monkeypatch.setattr(sign_for, 'gateway_for', lambda op: dw.fake)
    from dealroom_sign.tasks import reconcile_envelope
    reconcile_envelope(work.envelope_id)
    assert ObservedSignEvent.objects.filter(kind='signer.delegation_completed_after_resolution').count() == 1
    assert DelegatedSigning.objects.get().error == 'resolved'


def test_late_completion_after_resolution_appended_not_rewritten(dw, monkeypatch):
    op = voided_review(dw)
    assert resolve(dw, op).status_code == 200
    before = DelegatedSigning.objects.get()
    dw.fake._finish()
    monkeypatch.setattr(sign_for, 'gateway_for', lambda op: dw.fake)
    for _ in range(2):
        sign_for.delegation_evidence(models.Workflow.objects.get(pk=dw.req.workflow_id))
    after = DelegatedSigning.objects.get()
    assert after.resolution == before.resolution and (after.state, after.error) == ('terminal', 'resolved') and not after.completion_audit_id
    assert ObservedSignEvent.objects.filter(kind='signer.delegation_completed_after_resolution').count() == 1
    assert DelegationEffect.objects.filter(kind='review_evidence', target_email=DAN).count() == 1     # the resolver is told, once


def test_resolver_notice_is_scoped_to_the_operations_board(dw):
    """Bindings are unique by (board, login): a login that exists only on another board is never mailed."""
    op = voided_review(dw)
    op.resolution = {**op.resolution, 'resolved_by_login': 'zed@example.test'}           # zed is bound on board `other` only
    assert delegation_mail.on_evidence_after_resolution(op, 'a1') is None
    assert not DelegationEffect.objects.filter(kind='review_evidence').exists()
    op.resolution = {**op.resolution, 'resolved_by_login': DAN}
    assert delegation_mail.on_evidence_after_resolution(op, 'a2') is not None


class FakeSmtp:
    """A connection for `EmailMessage.send`: advertises SIZE, optionally refuses attachments with 552."""
    def __init__(self, size='', refuse=False):
        self.connection = SimpleNamespace(esmtp_features={'size': size} if size else {}, ehlo_or_helo_if_needed=lambda: None)
        self.refuse, self.sent, self.closed = refuse, [], False

    def open(self):
        return True

    def close(self):
        self.closed = True

    def send_messages(self, messages):
        import smtplib
        for message in messages:
            if self.refuse and message.attachments:
                raise smtplib.SMTPDataError(552, b'too large')
            self.sent.append(message)
        return len(messages)


@pytest.mark.parametrize('how', ['advertised_size', 'definite_552'])
def test_delegate_copy_falls_back_to_link_only_for_a_smaller_smtp_limit(dw, how):
    signed_op(dw)
    work = publish(dw)
    hashes = [a.sha256 for a in ExecutedArtifact.objects.filter(workflow=work, kind__in=['sealed_pdf', 'certificate', 'delegation_certificate', 'audit'])]
    assert len(hashes) == 4
    access = models.SignerAccess.objects.get(pk=dw.slots[DAN].pk)
    effect = delegation_mail.enqueue('delegate_copy', 'becki@example.test', 'smtp-' + how, {
        'title': 'Mutual NDA', 'principal': 'Dan', 'board': 'fixture', 'access': str(access.pk)})
    smtp = FakeSmtp(size='40000') if how == 'advertised_size' else FakeSmtp(refuse=True)
    with served(dw)[0], patch('dealroom_sign.delegation_mail.get_connection', return_value=smtp):
        assert delegation_mail.send(effect.pk)
    effect.refresh_from_db()
    assert effect.state == 'succeeded' and len(smtp.sent) == 1 and not smtp.sent[0].attachments and smtp.closed
    assert all(h in smtp.sent[0].body for h in hashes)
    # and a server that accepts the package gets the attachments
    again = delegation_mail.enqueue('delegate_copy', 'becki@example.test', 'smtp-ok-' + how, {
        'title': 'Mutual NDA', 'principal': 'Dan', 'board': 'fixture', 'access': str(access.pk)})
    open_smtp = FakeSmtp(size='50000000')
    with served(dw)[0], patch('dealroom_sign.delegation_mail.get_connection', return_value=open_smtp):
        assert delegation_mail.send(again.pk)
    assert [a[0] for a in open_smtp.sent[0].attachments][-1] == 'Delegation certificate.pdf'


def test_review_items_carry_the_outcome_so_a_cancelled_item_is_not_called_completed(dw):
    grant_to_becki(dw)
    sign(dw)
    dw.fake.fail['sign_field:f-sig'] = 'lose'                  # a field write is lost: fenced, but no Finish was ever sent
    assert run(dw).state == 'fenced'
    voided = post(VOID.format(dw.req.pk), {}, login=DAN)
    assert voided.status_code == 200 and [i['outcome'] for i in voided.data['review']] == ['cancelling']
    dw.fake.status = 'CANCELLED'
    sign_for.cancel_voided(lambda work: dw.fake.envelope())
    item = [i for i in post(VOID.format(dw.req.pk), {}, login=DAN).data['review']]
    assert [(i['state'], i['outcome']) for i in item] == [('terminal', 'voided')] and item[0]['call'].endswith(':dispatched')


# ---------------------------------------------------------------- completion evidence is persisted, then applied once

def _completing(dw):
    grant_to_becki(dw)
    sign(dw)
    DelegatedSigning.objects.update(state='completing', step='complete:dispatched', dispatched_at=timezone.now())
    return DelegatedSigning.objects.select_related('access__workflow', 'grant', 'delegate__send_user').get()


def test_evidence_is_persisted_before_the_lock_and_applied_once_by_a_later_pass(dw):
    op = _completing(dw)
    row = {'id': 'audit-1', 'createdAt': '2026-11-30T10:00:00+00:00'}
    with patch.object(sign_for, '_under_void_lock', return_value=False):          # the Workflow row is busy
        sign_for._signed(op, row)
    evidence = models.DelegationEvidence.objects.get()
    assert (evidence.op_id, evidence.audit_id, evidence.applied_at) == (op.pk, 'audit-1', None)
    assert DelegatedSigning.objects.get().state == 'completing'
    sign_for.run_once()                                                          # the next dispatcher pass
    stored = DelegatedSigning.objects.get()
    assert (stored.state, stored.completion_audit_id) == ('signed', 'audit-1') and models.DelegationEvidence.objects.get().applied_at
    for _ in range(2):                                                           # never applied twice
        sign_for.run_once()
        sign_for._signed(DelegatedSigning.objects.select_related('access__workflow', 'grant', 'delegate__send_user').get(), row)
    assert models.DelegationEvidence.objects.count() == 1
    assert ObservedSignEvent.objects.filter(kind='signer.delegated_completed').count() == 1
    assert DelegationEffect.objects.filter(kind='delegated_signed').count() == 1


def test_persisted_evidence_survives_a_resolve_that_commits_first_and_shows_in_history(dw):
    op = voided_review(dw)
    dw.fake._finish()
    gateway = Mock()
    gateway.read.side_effect, gateway.audit.side_effect = dw.fake.envelope, lambda: list(dw.fake.audit_rows)
    with patch.object(sign_for, '_under_void_lock', return_value=False):          # Resolve holds the lock for longer than any wait
        sign_for._review(DelegatedSigning.objects.select_related('access__workflow', 'grant', 'delegate__send_user').get(), gateway)
    assert models.DelegationEvidence.objects.filter(applied_at__isnull=True).count() == 1
    assert resolve(dw, op).status_code == 200                                    # Resolve commits first
    assert not ObservedSignEvent.objects.filter(kind='signer.delegation_completed_after_resolution').exists()
    for _ in range(3):
        sign_for.run_once()
    stored = DelegatedSigning.objects.get()
    assert (stored.state, stored.error) == ('terminal', 'resolved') and stored.resolution['reason'] == REASON and not stored.completion_audit_id
    assert ObservedSignEvent.objects.filter(kind='signer.delegation_completed_after_resolution').count() == 1
    assert models.DelegationEvidence.objects.get().applied_at is not None
    assert DelegationEffect.objects.filter(kind='review_evidence', target_email=DAN).count() == 1


def test_evidence_for_an_op_that_ended_without_it_is_kept_and_shown(dw):
    """An op already `failed` or voided-terminal when the row arrives: the evidence is appended to its history, not dropped."""
    op = _completing(dw)
    DelegatedSigning.objects.update(state='terminal', error='voided')
    sign_for._signed(DelegatedSigning.objects.select_related('access__workflow', 'grant', 'delegate__send_user').get(), {'id': 'audit-9'})
    assert ObservedSignEvent.objects.filter(kind='signer.delegation_completed_after_resolution').count() == 1
    assert models.DelegationEvidence.objects.get().applied_at is not None and DelegatedSigning.objects.get().state == 'terminal'
