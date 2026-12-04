"""Pinned-image end-to-end test for delegated signing (EDD amendment 1, risk R4; the deploy precondition of
`provisioned()`): `test_sign_for_lifecycle_against_pinned_image`.

It runs ONLY inside a throwaway compose project (`fleet-e2e-*`, see docs/implementation/release-sign-delegation-2/e2e),
in the release Send image, against the REAL Sign image under test, its real database, the real recipient listener and
the real RFC 3161 TSA (through the same egress relay as the live worker). Fictional people and `.test` mail only.
`SIGN_E2E=1` and `SIGN_E2E_IMAGE_DIGEST=<the Sign image id under test>` must be set; otherwise everything skips.

The test writes to the e2e project's own Send database (not a test database): every row it makes carries a run tag.

Lifecycle: grant (principal Dan to delegate Becki) -> sign-for on request A through the board API -> the dispatcher
writes the marks and Finish natively -> Sign seals WITH its TSA -> Send verifies the seal and its document timestamp,
builds and timestamps the Dealroom delegation certificate -> both artifacts carry a verified RFC 3161 time and serial
(checked again here, independently) -> the rendered mark is on the sealed page and Sign's certificate carries its line
-> request B: a sign-for whose dispatch stalls past its budget is fenced -> the grant is revoked -> a new sign-for is
refused (no_grant) -> the principal Voids request B -> the dispatcher cancels it natively; nothing is published for B.
"""
import hashlib
import hmac
import io
import json
import os
import subprocess
import tempfile
import time
import uuid
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(os.environ.get('SIGN_E2E') != '1' or not os.environ.get('SIGN_E2E_IMAGE_DIGEST'),
                                reason='pinned-image e2e: runs only in a fleet-e2e-* compose project')

PREFIX = '/api/v1/dealroom-sign'
BOARD = 'e2e'
PRINCIPAL, DELEGATE = 'Dan Example', 'Becki Example'
OUT = Path(os.environ.get('SIGN_E2E_OUT', '/out'))


class WorkerDied(BaseException):
    """The dispatcher process dies here (not an Exception, so nothing in the code under test catches it)."""


def sign_env():
    values = {}
    for line in Path('/run/secrets/e2e-sign.env').read_text().splitlines():
        if '=' in line:
            k, v = line.split('=', 1)
            values[k.strip()] = v.strip()
    return values


@pytest.fixture
def real(settings, django_db_blocker):
    """The project's real settings (conftest's fictional overrides undone from the environment), real DB, real SMTP."""
    env = os.environ
    settings.SIGN_INTERNAL_URL = env['SIGN_INTERNAL_URL']
    settings.SIGN_CAPABILITY_KEY = env['SIGN_CAPABILITY_KEY']
    settings.SIGN_TSA_URL, settings.SIGN_TSA_ROOTS = env['SIGN_TSA_URL'], env['SIGN_TSA_ROOTS']
    settings.SIGN_TSA_TIMEOUT = int(env.get('SIGN_TSA_TIMEOUT', '20'))
    settings.SIGN_TSA_PREVIEW_UNTIMESTAMPED = False
    settings.EMAIL_BACKEND = env['EMAIL_BACKEND']
    with django_db_blocker.unblock():
        yield settings


def wait(what, check, timeout=240, every=3):
    end = time.monotonic() + timeout
    while True:
        value = check()
        if value:
            return value
        if time.monotonic() > end:
            raise AssertionError('timed out waiting for ' + what)
        time.sleep(every)


def board_call(settings, method, path, login, body=None):
    from rest_framework.test import APIClient
    raw = json.dumps(body if body is not None else {}, separators=(',', ':')).encode() if method == 'POST' else b''
    context = json.dumps({'board': BOARD, 'login': login, 'via': 'tailscale'}, sort_keys=True, separators=(',', ':'))
    stamp = str(int(time.time()))
    fields = [method, path, hashlib.sha256(raw).hexdigest(), stamp, context]
    message = b''.join(str(len(f.encode())).encode() + b':' + f.encode() for f in fields)
    headers = {'HTTP_X_BOARD_CONTEXT': context, 'HTTP_X_BOARD_TIMESTAMP': stamp,
               'HTTP_X_BOARD_SIGNATURE': hmac.new(settings.BOARD_SIGN_PROXY_KEY.encode(), message, hashlib.sha256).hexdigest()}
    client = APIClient()
    if method == 'POST':
        return client.generic('POST', path, raw, content_type='application/json', **headers)
    return client.get(path, **headers)


def letter(title):
    """A fictional one-page letter with a signature block for Dan and room under the line for the delegation mark."""
    from reportlab.lib.pagesizes import letter as size
    from reportlab.pdfgen import canvas
    out = io.BytesIO()
    page = canvas.Canvas(out, pagesize=size)
    page.setFont('Helvetica', 12)
    page.drawString(72, 720, title + ' (FICTIONAL e2e document, not a legal document)')
    page.drawString(72, 700, 'Harbor Light Analytics, Inc. and Example Holdings agree to nothing at all.')
    page.drawString(72, 360, 'By: ____________________________')
    page.drawString(72, 340, 'Name: ' + PRINCIPAL)
    page.drawString(72, 320, 'Date: ______________')
    page.showPage()
    page.save()
    return out.getvalue()


def seed(settings, tag):
    from core.models import Organization, User
    from datarooms.models import Dataroom, DataroomDocument
    from documents.fileserver import fileserver_client
    from documents.models import Document, DocumentVersion
    from dealroom_sign.models import BoardStaffBinding, SignCredential
    creds = sign_env()
    org = Organization.objects.create(name='E2E Organisation ' + tag)
    def user(email, name):
        return User.objects.create_user(username=email, email=email, password=uuid.uuid4().hex, organization=org, is_staff=True, name=name)
    people = {'owner': user(f'owner.{tag}@e2e.test', 'Owen Sender'), 'dan': user(f'dan.{tag}@e2e.test', PRINCIPAL),
              'becki': user(f'becki.{tag}@e2e.test', DELEGATE)}
    room = Dataroom.objects.create(organization=org, created_by=people['owner'], name='E2E room ' + tag)
    SignCredential.objects.create(owner=people['owner'], team_id=int(creds['SIGN_E2E_TEAM_ID']), token=creds['SIGN_E2E_TOKEN'])
    for name, role in (('owner', 'manager'), ('dan', 'writer'), ('becki', 'writer')):
        BoardStaffBinding.objects.create(board_id=BOARD, login=people[name].email, send_user=people[name],
                                         signer_email=people[name].email, role=role)
    settings.BOARD_SIGN_BOARDS = {BOARD: {'owner_ids': [str(people['owner'].pk)], 'room_ids': [str(room.pk)],
                                          'team_ids': [int(creds['SIGN_E2E_TEAM_ID'])], 'delegation_enabled': True,
                                          'public_url': settings.SITE_DOMAIN}}

    def document(title):
        pdf = letter(title)
        key = f'{org.pk}/e2e/{tag}/{uuid.uuid4().hex}.pdf'
        fileserver_client.upload_file(key, pdf, 'application/pdf', timeout=(10, 10))
        doc = Document.objects.create(organization=org, created_by=people['owner'], name=title + '.pdf', type='pdf',
                                      content_type='application/pdf', status='ready', storage_key=key, original_storage_key=key,
                                      file_size=len(pdf), num_pages=1, folder=room.vault_folder)
        version = DocumentVersion.objects.create(document=doc, version_number=1, is_primary=True, type='pdf',
            content_type='application/pdf', original_storage_key=key, storage_key=key, file_size=len(pdf), num_pages=1)
        DataroomDocument.objects.create(dataroom=room, document=doc, name=doc.name)
        return version
    return people, room, document


def request(people, room, version, tag, n):
    """A board request to Dan alone, with sender-placed fields (Signature on the By: line, a Date)."""
    from dealroom_sign.models import SignatureRequest
    from dealroom_sign.workflows import command
    recipients = [{'email': people['dan'].email, 'name': PRINCIPAL, 'role': 'SIGNER', 'fields': [
        {'type': 'SIGNATURE', 'page': 1, 'positionX': 13.0, 'positionY': 49.0, 'width': 45.0, 'height': 5.0},
        {'type': 'DATE', 'page': 1, 'positionX': 18.0, 'positionY': 58.0, 'width': 20.0, 'height': 3.0}]}]
    work = command(owner=people['owner'], room=room, version=version, recipients=recipients, idempotency_key=f'e2e-{tag}-{n}',
                   board_id=BOARD, title=f'E2E agreement {n} {tag}')
    return SignatureRequest.objects.get(workflow=work)


def drive(row, until, timeout=300):
    """The poller's own loop (`sweep`) plus the sign-for dispatcher (`run_once`), as send-poll runs them."""
    from dealroom_sign import sign_for
    from dealroom_sign.models import Workflow
    from dealroom_sign.workflows import sweep

    def step():
        Workflow.objects.filter(pk=row.workflow_id).update(next_attempt_at=time_now())
        sweep()
        sign_for.run_once()
        row.refresh_from_db()
        row.workflow.refresh_from_db()
        return until(row)
    wait('request ' + str(row.pk), step, timeout=timeout)
    return row


def settled(op_id, moving):
    """One dispatcher cycle (`run_once`, the poller's own call); the op once it has left the `moving` states, else None."""
    from dealroom_sign import sign_for
    from dealroom_sign.models import DelegatedSigning
    op = DelegatedSigning.objects.get(pk=op_id)
    if op.state not in moving:
        return op
    sign_for.run_once()
    op = DelegatedSigning.objects.get(pk=op_id)
    return op if op.state not in moving else None


def time_now():
    from django.utils import timezone
    return timezone.now()


def slot(row):
    return row.workflow.signer_accesses.order_by('released_at', 'pk').first()


def verify_independently(kind, pdf, roots):
    """pyHanko directly (not Send's verifier): every RFC 3161 token chains to the pinned root, with its own time."""
    from asn1crypto import pem, x509
    from pyhanko.pdf_utils.reader import PdfFileReader
    from pyhanko.sign.validation import validate_pdf_signature, validate_pdf_timestamp
    from pyhanko_certvalidator import ValidationContext
    trust = [x509.Certificate.load(der) for _, _, der in pem.unarmor(Path(roots).read_bytes(), multiple=True)]
    context = ValidationContext(trust_roots=trust, allow_fetching=False, revocation_mode='soft-fail')
    found = PdfFileReader(io.BytesIO(pdf)).embedded_signatures
    stamps = [s for s in found if str(s.sig_object.get('/Type')) == '/DocTimeStamp']
    assert stamps, kind + ' carries no RFC 3161 document timestamp'
    status = validate_pdf_timestamp(stamps[-1], validation_context=context)
    assert status.intact and status.valid and status.trusted, kind
    tokens = {'document_timestamp': (status.timestamp, token_serial(stamps[-1].signed_data))}
    if kind == 'sealed_pdf':
        seal = [s for s in found if str(s.sig_object.get('/Type')) != '/DocTimeStamp'][-1]
        sealed = validate_pdf_signature(seal, ts_validation_context=context)
        assert sealed.intact and sealed.valid and sealed.timestamp_validity and sealed.timestamp_validity.trusted
        token = [a for a in seal.signer_info['unsigned_attrs'] if a['type'].native == 'signature_time_stamp_token'][0]
        tokens['seal_signature_timestamp'] = (sealed.timestamp_validity.timestamp, token_serial(token['values'][0]['content']))
    return tokens                     # each token's OWN (time, serial) pair (review r1)


def token_serial(signed_data):
    """The RFC 3161 TSTInfo serial of a token (SignedData), lower-case hex."""
    info = signed_data['encap_content_info']['content'].parsed
    return format(info['serial_number'].native, 'x')


def text_of(pdf, mode='-layout'):
    with tempfile.NamedTemporaryFile(suffix='.pdf') as tmp:
        tmp.write(pdf)
        tmp.flush()
        return subprocess.run(['pdftotext', mode, tmp.name, '-'], capture_output=True, text=True, timeout=30).stdout


def squash(text):
    """All whitespace removed: a line wrapped by character reads the same however the wrap fell."""
    return ''.join(text.split())


def sign_certificate_line(certificate, delegate, delegate_email, principal, grant_id):
    """Sign's own certificate line (EDD amendment A1: display-only; Send's evidence is its own delegation certificate).
    Sign wraps the line by character in a narrow column, so `pdftotext -layout` (and poppler's default reading order)
    interleaves it with the adjacent Device column. `-raw` keeps the content-stream order Sign drew the line in, and the
    comparison ignores whitespace only: the delegate, their email, the principal and the grant id must all still appear,
    in this exact order, inside the one line."""
    text = squash(text_of(certificate, '-raw'))
    line = squash(f'Signed by {delegate} ({delegate_email}) for {principal}')
    at = text.find(line)
    rest = text[at + len(line):] if at >= 0 else ''
    return {'delegate_line': at >= 0,
            'grant_on_line': at >= 0 and squash(f'authorized delegate, grant {grant_id}') in rest[:len(squash(grant_id)) + 40],
            'hash_line': squash('Document as sent') in text}


def test_sign_for_lifecycle_against_pinned_image(real):
    from dealroom_sign import sign_for, storage, timestamps
    from dealroom_sign.client import Documenso
    from dealroom_sign.counterparty_mail import final_files
    from dealroom_sign.models import DelegatedSigning, ExecutedArtifact, SignCredential, SigningGrant, Workflow
    settings = real
    digest = os.environ['SIGN_E2E_IMAGE_DIGEST']
    report = {'sign_image': digest, 'send_revision': os.environ.get('SEND_REVISION', ''), 'steps': []}
    note = lambda step, **data: report['steps'].append({'step': step, **data})       # noqa: E731

    # ---- the provisioning record names THIS Sign image, and the TSA is ready
    assert settings.SIGN_IMAGE_DIGEST == digest and settings.SIGN_DELEGATION_CERTIFICATE['tested_image_digest'] == digest
    assert timestamps.ready() and sign_for.provisioned()
    tag = uuid.uuid4().hex[:8]
    people, room, document = seed(settings, tag)
    dan, becki = people['dan'].email, people['becki'].email

    # ---- request A reaches Dan's slot in real Sign
    row_a = request(people, room, document('Agreement A'), tag, 'a')
    row_a = drive(row_a, lambda r: r.workflow.state == 'awaiting_signature' and slot(r) is not None)
    access_a = slot(row_a)
    note('request_a_released', envelope=row_a.workflow.envelope_id)

    # ---- grant: Dan (principal) gives Becki authority, from a human board session
    given = board_call(settings, 'POST', PREFIX + '/delegation/grants', dan,
                       {'delegate_login': becki, 'scope_kind': 'all', 'notify_principal': True, 'idempotency_key': 'g-' + tag})
    assert given.status_code == 201, given.content
    grant = SigningGrant.objects.get(public_id=given.data['public_id'])
    note('grant', public_id=grant.public_id)

    # ---- sign-for on A: Becki's panel, then the decision, then the real dispatcher against real Sign
    url_a = f'{PREFIX}/requests/{row_a.pk}/signers/{access_a.pk}/sign-for'
    panel = board_call(settings, 'GET', url_a, becki)
    assert panel.status_code == 200 and panel.data['blocked'] is None, panel.data
    assert panel.data['mark_text'] and panel.data['disclosure']['hash']
    decided = board_call(settings, 'POST', url_a, becki, {'values': {}, 'disclosure_hash': panel.data['disclosure']['hash'],
        'pages_viewed': [1], 'client': {'ip': '100.64.0.9', 'user_agent': 'fleet-e2e/1'}, 'idempotency_key': 's-' + tag})
    assert decided.status_code == 202, decided.content
    op = DelegatedSigning.objects.get(pk=decided.data['op_id'])
    op = wait('sign-for dispatch', lambda: settled(op.pk, ('decided', 'staging', 'completing')), timeout=180, every=1)
    assert op.state == 'signed', (op.state, op.error)
    note('sign_for', op=str(op.pk), state=op.state)

    # ---- Sign seals with its TSA; Send verifies both seal checks, then files the evidence
    row_a = drive(row_a, lambda r: r.workflow.state == 'done', timeout=420)
    work_a = row_a.workflow
    artifacts = {a.kind: a for a in ExecutedArtifact.objects.filter(workflow=work_a)}
    assert {'sealed_pdf', 'certificate', 'audit', 'delegation_certificate'} <= set(artifacts), sorted(artifacts)
    for kind in ('sealed_pdf', 'delegation_certificate'):
        assert artifacts[kind].tsa_time and artifacts[kind].tsa_serial, kind          # timestamps on both artifacts
    files = dict(zip(['final', 'certificate', 'delegation_certificate'], [c for _, c in final_files(slot(row_a))]))
    sealed, delegation_pdf = files['final'], files['delegation_certificate']
    assert hashlib.sha256(sealed).hexdigest() == artifacts['sealed_pdf'].sha256
    assert hashlib.sha256(delegation_pdf).hexdigest() == artifacts['delegation_certificate'].sha256
    assert timestamps.has_document_timestamp(sealed)                       # Sign's B-LTA layout, accepted by both checks
    assert storage.verify_seal(sealed)['signature_valid'] and timestamps.verify_seal(sealed)['serial'] == artifacts['sealed_pdf'].tsa_serial
    sealed_tokens = verify_independently('sealed_pdf', sealed, settings.SIGN_TSA_ROOTS)
    cert_tokens = verify_independently('delegation_certificate', delegation_pdf, settings.SIGN_TSA_ROOTS)
    # The manifest's (time, serial) is ONE token's own pair: the one Send's seal check recorded.
    recorded = (artifacts['sealed_pdf'].tsa_time, artifacts['sealed_pdf'].tsa_serial)
    assert recorded in sealed_tokens.values(), (recorded, sealed_tokens)
    assert (artifacts['delegation_certificate'].tsa_time, artifacts['delegation_certificate'].tsa_serial) \
        == cert_tokens['document_timestamp'], cert_tokens
    note('timestamps', manifest_sealed={'time': recorded[0].isoformat(), 'serial': recorded[1]},
         sealed_pdf={k: {'time': t.isoformat(), 'serial': n} for k, (t, n) in sealed_tokens.items()},
         delegation_certificate={k: {'time': t.isoformat(), 'serial': n} for k, (t, n) in cert_tokens.items()})

    # ---- the certificate: the mark is rendered on the sealed page; Sign's certificate carries its delegation line;
    #      the Dealroom delegation certificate names the grant, both people and the sealed file's hash
    page = text_of(sealed)
    assert op.plan['mark_text'] in ' '.join(page.split()), 'delegation mark not rendered on the sealed PDF'
    # Sign's own certificate line (EDD §7.2, Sign fork `chief/certificate/extras-core.ts` `certificateLine`/`hashLine`):
    # checked here, asserted at the END so one run also proves every later step on this image.
    sign_line = sign_certificate_line(files['certificate'], DELEGATE, becki, PRINCIPAL, grant.public_id)
    note('sign_certificate_line', **sign_line)
    ours = ' '.join(text_of(delegation_pdf).split())
    assert grant.public_id in ours and PRINCIPAL in ours and DELEGATE in ours
    assert artifacts['sealed_pdf'].sha256[:16] in ours.replace(' ', '') or artifacts['sealed_pdf'].sha256 in ours.replace(' ', '')
    note('certificate', mark=op.plan['mark_text'])

    # ---- request B: a sign-for whose dispatch stalls past its budget is fenced (the case Void exists for)
    row_b = drive(request(people, room, document('Agreement B'), tag, 'b'),
                  lambda r: r.workflow.state == 'awaiting_signature' and slot(r) is not None)
    access_b = slot(row_b)
    url_b = f'{PREFIX}/requests/{row_b.pk}/signers/{access_b.pk}/sign-for'
    panel_b = board_call(settings, 'GET', url_b, becki)
    assert panel_b.status_code == 200 and panel_b.data['blocked'] is None, panel_b.data
    decided_b = board_call(settings, 'POST', url_b, becki, {'values': {}, 'disclosure_hash': panel_b.data['disclosure']['hash'],
        'pages_viewed': [1], 'client': {'ip': '100.64.0.9', 'user_agent': 'fleet-e2e/1'}, 'idempotency_key': 'sb-' + tag})
    assert decided_b.status_code == 202, decided_b.content
    op_b = DelegatedSigning.objects.get(pk=decided_b.data['op_id'])

    class Dies(sign_for.NativeGateway):
        """The worker process dies right after its first native write landed (the marks exist in Sign)."""
        def create_marks(self, specs):
            created = super().create_marks(specs)
            raise WorkerDied(created)
    with pytest.raises(WorkerDied):
        sign_for.advance(op_b, Dies(access_b, '100.64.0.9', 'fleet-e2e/1'))
    assert DelegatedSigning.objects.get(pk=op_b.pk).dispatched_at is not None
    time.sleep(sign_for.DEADLINE_SECONDS + 2)                                    # nobody picks it up within its budget
    op_b = wait('fence', lambda: settled(op_b.pk, ('decided', 'staging')), timeout=90, every=1)
    assert op_b.state == 'fenced', (op_b.state, op_b.error)
    note('fenced', op=str(op_b.pk), error=op_b.error)

    # ---- revoke, then refusal
    revoked = board_call(settings, 'POST', f'{PREFIX}/delegation/grants/{grant.pk}/revoke', dan, {})
    assert revoked.status_code == 200 and revoked.data.get('revoked_at'), revoked.content
    row_c = drive(request(people, room, document('Agreement C'), tag, 'c'),
                  lambda r: r.workflow.state == 'awaiting_signature' and slot(r) is not None)
    url_c = f'{PREFIX}/requests/{row_c.pk}/signers/{slot(row_c).pk}/sign-for'
    assert board_call(settings, 'GET', url_c, becki).data['blocked']['code'] == 'no_grant'
    refused = board_call(settings, 'POST', url_c, becki, {'values': {}, 'disclosure_hash': 'f' * 64, 'pages_viewed': [1],
        'client': {'ip': '100.64.0.9', 'user_agent': 'fleet-e2e/1'}, 'idempotency_key': 'sc-' + tag})
    assert refused.status_code == 409 and refused.data['code'] == 'revoked', refused.content
    assert not DelegatedSigning.objects.filter(access__workflow=row_c.workflow).exists()
    note('refused_after_revoke', code=refused.data['code'])

    # ---- Void B (the principal), then the dispatcher cancels it in real Sign; nothing is published for B
    voided = board_call(settings, 'POST', f'{PREFIX}/requests/{row_b.pk}/delegation/void', dan)
    assert voided.status_code == 200 and voided.data['voided'], voided.content
    wait('native cancel', lambda: (sign_for.run_once(), Workflow.objects.get(pk=row_b.workflow_id).state == 'cancelled')[1], timeout=120, every=2)
    with Documenso(SignCredential.objects.get(owner=people['owner'])) as client:
        native = client.get(row_b.workflow.envelope_id)
    assert native['status'] in ('CANCELLED', 'REJECTED') or native.get('deletedAt'), native.get('status')
    assert not ExecutedArtifact.objects.filter(workflow_id=row_b.workflow_id).exists()
    assert DelegatedSigning.objects.get(pk=op_b.pk).state == 'terminal'
    note('void', native_status=native['status'])

    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / f'e2e-{tag}.json').write_text(json.dumps(report, indent=2, default=str))
    (OUT / f'e2e-{tag}-sealed.pdf').write_bytes(sealed)
    (OUT / f'e2e-{tag}-delegation-certificate.pdf').write_bytes(delegation_pdf)
    (OUT / f'e2e-{tag}-sign-certificate.pdf').write_bytes(files['certificate'])
    # The provisioning record may name this Sign image only if Sign renders its delegation line (EDD amendment 1 R4).
    assert all(sign_line.values()), f'Sign certificate has no delegation line on this image: {sign_line}'
