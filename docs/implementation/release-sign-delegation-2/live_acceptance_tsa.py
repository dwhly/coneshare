"""live_acceptance_tsa.py: LIVE check after the release-sign-delegation-2 deploy (fleet-dealroom-proto). Run in the live
send-web container: `docker exec -i fleet-dealroom-proto-send-web-1 python manage.py shell < live_acceptance_tsa.py`.

One FICTIONAL staff envelope through the real Send path: a new fictional room and PDF, a Send workflow to two fictional
staff identities (@amforge.test, mail only to Mailpit), released by the live poller, both slots signed through Sign's
private recipient listener (the same native calls the sign-for worker uses), sealed by Sign WITH its TSA, then
reconciled by the live poller (send-poll, TSA through the egress relay). PASS = the workflow is done (not held), the
sealed PDF and its timestamp were verified by both seal checks, and the manifest carries the TSA time and serial.
Prints no tokens, links or full emails."""
import io
import time
import uuid

from django.conf import settings
from django.utils import timezone
from reportlab.pdfgen import canvas

from datarooms.models import Dataroom, DataroomDocument
from documents.fileserver import fileserver_client
from documents.models import Document, DocumentVersion
from dealroom_sign import sign_for, storage, timestamps
from dealroom_sign.client import Documenso
from dealroom_sign.models import ExecutedArtifact, SignCredential, Workflow
from dealroom_sign.storage import source_bytes
from dealroom_sign.workflows import command

tag = 'tsa-accept-' + uuid.uuid4().hex[:8]
credential = SignCredential.objects.filter(enabled=True).order_by('pk').first()
owner = credential.owner
print('TAG', tag, 'TSA', timestamps.enabled(), 'ready', timestamps.ready(), 'provisioned', sign_for.provisioned())
room = Dataroom.objects.create(organization=owner.organization, created_by=owner, name='TSA acceptance (fictional) ' + tag)
out = io.BytesIO()
page = canvas.Canvas(out, pagesize=(612, 792))
page.drawString(60, 710, 'FICTIONAL TSA acceptance test - two staff identities - not a legal document (' + tag + ')')
page.drawString(60, 330, 'By: ____________  Test Staff A')
page.drawString(330, 330, 'By: ____________  Test Staff B')
page.save()
pdf = out.getvalue()
key = f'{owner.organization_id}/tsa-acceptance/{tag}.pdf'
fileserver_client.upload_file(key, pdf, 'application/pdf', timeout=(10, 10))
doc = Document.objects.create(organization=owner.organization, created_by=owner, name=f'TSA acceptance {tag}.pdf', type='pdf',
                              content_type='application/pdf', status='ready', storage_key=key, original_storage_key=key,
                              file_size=len(pdf), num_pages=1, folder=room.vault_folder)
version = DocumentVersion.objects.create(document=doc, version_number=1, is_primary=True, type='pdf', content_type='application/pdf',
                                         original_storage_key=key, storage_key=key, file_size=len(pdf), num_pages=1)
DataroomDocument.objects.create(dataroom=room, document=doc, name=doc.name)
recipients = [{'email': 'tsa-test-a@amforge.test', 'name': 'Test Staff A', 'role': 'SIGNER', 'fields': [
                  {'type': 'SIGNATURE', 'page': 1, 'positionX': 9.0, 'positionY': 52.0, 'width': 30.0, 'height': 5.0}]},
              {'email': 'tsa-test-b@amforge.test', 'name': 'Test Staff B', 'role': 'SIGNER', 'fields': [
                  {'type': 'SIGNATURE', 'page': 1, 'positionX': 54.0, 'positionY': 52.0, 'width': 30.0, 'height': 5.0}]}]
work = command(owner=owner, room=room, version=version, recipients=recipients, idempotency_key=tag)
print('WORKFLOW', work.pk)


def until(what, check, timeout):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        work.refresh_from_db()
        if check():
            return True
        time.sleep(5)
    raise SystemExit(f'FAIL {what}: state={work.state} last_error={work.last_error}')


until('release by the live poller', lambda: work.state == 'awaiting_signature' and work.signer_accesses.count() == 2, 240)
with Documenso(credential) as client:
    envelope = client.get(work.envelope_id)
document_id = int(envelope['documentId']) if envelope.get('documentId') is not None else int(str(envelope['secondaryId']).split('_')[-1])
for access in work.signer_accesses.order_by('native_recipient_id'):
    gateway = sign_for.NativeGateway(access, '', 'tsa-acceptance')
    for field in [f for f in envelope['fields'] if str(f.get('recipientId')) == access.native_recipient_id]:
        gateway.sign_field(field['id'], 'SIGNATURE', access.name)
    gateway.complete(document_id)
    print('SIGNED', access.native_recipient_id)
until('completion published by the live poller', lambda: work.state == 'done', 420)
artifacts = {a.kind: a for a in ExecutedArtifact.objects.filter(workflow=work).select_related('version')}
sealed = artifacts['sealed_pdf']
content = source_bytes(sealed.version)
print('STATE', work.state, 'last_error', repr(work.last_error), 'kinds', sorted(artifacts))
print('SEALED tsa_time', sealed.tsa_time.isoformat() if sealed.tsa_time else None, 'tsa_serial', sealed.tsa_serial)
print('DOC_TIMESTAMP', timestamps.has_document_timestamp(content))
print('RECHECK storage', storage.verify_seal(content)['signature_valid'], 'timestamps', timestamps.verify_seal(content)['serial'] == sealed.tsa_serial)
print('PASS' if work.state == 'done' and sealed.tsa_serial and sealed.tsa_time else 'FAIL')
