"""walk_seed.py: for the bug-5 browser walk on the fleet-e2e-dg2 project ONLY. Run inside its send-web container:
`docker exec -i fleet-e2e-dg2-send-web-1 python manage.py shell < walk_seed.py > <runtime>/out/walk-links.txt`.
Makes one fictional two-signer request (Avery, Robin; not board-managed), releases it in the e2e Sign, and prints the two
personal recipient links (throwaway bearers of this e2e project; the file stays in the e2e runtime dir)."""
import io
import time
import uuid

from django.conf import settings
from django.utils import timezone

from core.models import Organization, User
from datarooms.models import Dataroom, DataroomDocument
from documents.fileserver import fileserver_client
from documents.models import Document, DocumentVersion
from dealroom_sign.counterparty import capability
from dealroom_sign.models import SignCredential, Workflow
from dealroom_sign.workflows import command, sweep
from reportlab.lib.pagesizes import letter
from reportlab.pdfgen import canvas

tag = uuid.uuid4().hex[:8]
source = SignCredential.objects.order_by('-pk').first()
org = Organization.objects.create(name='Walk org ' + tag)
owner = User.objects.create_user(username=f'walk.{tag}@e2e.test', email=f'walk.{tag}@e2e.test', password=uuid.uuid4().hex,
                                 organization=org, is_staff=True, name='Walk Sender')
SignCredential.objects.create(owner=owner, team_id=source.team_id, token=source.token)
room = Dataroom.objects.create(organization=org, created_by=owner, name='Walk room ' + tag)
out = io.BytesIO()
page = canvas.Canvas(out, pagesize=letter)
page.drawString(72, 720, 'Walk agreement (FICTIONAL e2e document)')
page.drawString(72, 360, 'By: ______________  Avery Example')
page.drawString(330, 360, 'By: ______________  Robin Example')
page.showPage()
page.save()
pdf = out.getvalue()
key = f'{org.pk}/walk/{tag}.pdf'
fileserver_client.upload_file(key, pdf, 'application/pdf', timeout=(10, 10))
doc = Document.objects.create(organization=org, created_by=owner, name='Walk agreement.pdf', type='pdf', content_type='application/pdf',
                              status='ready', storage_key=key, original_storage_key=key, file_size=len(pdf), num_pages=1, folder=room.vault_folder)
version = DocumentVersion.objects.create(document=doc, version_number=1, is_primary=True, type='pdf', content_type='application/pdf',
                                         original_storage_key=key, storage_key=key, file_size=len(pdf), num_pages=1)
DataroomDocument.objects.create(dataroom=room, document=doc, name=doc.name)
signers = [('Avery Example', f'avery.{tag}@e2e.test', 12.0), ('Robin Example', f'robin.{tag}@e2e.test', 54.0)]
work = command(owner=owner, room=room, version=version, idempotency_key='walk-' + tag, recipients=[
    {'email': e, 'name': n, 'role': 'SIGNER', 'fields': [{'type': 'SIGNATURE', 'page': 1, 'positionX': x, 'positionY': 49.0, 'width': 30.0, 'height': 5.0}]}
    for n, e, x in signers])
for _ in range(40):
    Workflow.objects.filter(pk=work.pk).update(next_attempt_at=timezone.now())
    sweep()
    work.refresh_from_db()
    if work.state == 'awaiting_signature' and work.signer_accesses.count() == 2:
        break
    time.sleep(3)
for access in work.signer_accesses.order_by('native_recipient_id'):
    print(access.name.split()[0].upper(), settings.SIGN_RECIPIENT_ORIGIN + '/s/' + capability(access))
print('WORKFLOW', work.pk, work.state)
