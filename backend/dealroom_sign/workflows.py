"""Durable leased execution and serialized reconciliation/publication."""
import uuid
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.db.models import Case, IntegerField, Q, Value, When
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from .client import Documenso, SignError
from .evidence import ingest, snapshot_fields, instant
from .legacy import legacy_request
from .models import NdaAcceptance, ObservedSignEvent, SignCredential, SignatureRequest, Workflow
from .placement import place, to_native_fields, validate_result
from . import simple_placement, timestamps
from .presentation import clean_title, requester_snapshot
from .storage import publish, source_bytes, stage, verify_seal
from .validation import digest, request_digest, validate_recipients

TERMINAL = {'done', 'cancelled', 'declined', 'failed', 'quarantined'}
AUDIT_KINDS = {
    'DOCUMENT_SENT': 'envelope.sent', 'DOCUMENT_OPENED': 'envelope.viewed',
    'DOCUMENT_VIEWED': 'envelope.viewed', 'DOCUMENT_RECIPIENT_COMPLETED': 'envelope.signed',
    'DOCUMENT_COMPLETED': 'envelope.completed', 'DOCUMENT_REJECTED': 'envelope.declined',
    'DOCUMENT_CANCELLED': 'envelope.cancelled',
    'DOCUMENT_RECIPIENT_REJECTED': 'envelope.declined',
    'DOCUMENT_RECIPIENT_EXPIRED': 'envelope.expired',
    'EMAIL_SENT': 'native_email.alert',
}


def record_fact(workflow, kind, source_id, data=None, *, actor=None):
    from dealroom.activity import record
    local = kind.startswith(('signer.', 'mail.', 'signing_deadline.', 'native_email.', 'release.', 'placement.'))
    defaults = {'occurred_at': instant((data or {}).get('occurred_at')) or timezone.now(),
        'recipient_id': (data or {}).get('recipient_id'), 'payload': {'data': data or {}}} if local else {}
    _, created = ObservedSignEvent.objects.get_or_create(workflow=workflow, source_id=str(source_id), kind=kind, defaults=defaults)
    if created:
        recipient_event = kind in {'envelope.viewed', 'envelope.signed', 'nda.signed'}
        actor = (workflow.member_id or 'sign:' + digest(str((data or {}).get('email', '')).encode())[:50]) if recipient_event else (actor or workflow.owner)
        record(kind, organization=workflow.room.organization, actor=actor, actor_kind='recipient' if recipient_event else 'staff',
               room_id=workflow.room_id, target_id=workflow.envelope_id or str(workflow.pk),
               data={'workflow_id': str(workflow.pk), 'member_id': workflow.member_id, 'source': 'sign', 'source_record_id': str(source_id), **(data or {})})


def record_private_fact(workflow, kind, source_id, data=None):
    """Request-scoped fact; never mirrored to the organisation-wide Activity (EDD §3)."""
    from .sign_for import record_private_fact as write
    return write(workflow, kind, source_id, data)


def command(*, owner, room, version, recipients, idempotency_key, purpose='room_document',
            member=None, policy=None, board_id=None, task_ref=None, requester=None, title=None, placement=None, doc_type=None, designated_delegates=None, human=False):
    automatic = placement == 'auto' or (placement is None and isinstance(recipients, list) and all(not r.get('fields') for r in recipients))
    if automatic and purpose != 'room_document':
        raise ValidationError('Automatic placement is limited to document sends.')
    if not idempotency_key or len(idempotency_key) > 200:
        raise ValidationError('An idempotency key of at most 200 characters is required.')
    metadata = {'placement': 'auto'} if automatic else {}
    if requester is not None or title is not None:
        if not board_id or purpose != 'room_document':
            raise ValidationError('Sender metadata requires a board document request.')
        if requester is not None:
            requester = requester_snapshot(requester)
            metadata['requester'] = requester
        if title is not None:
            title = clean_title(title)
            metadata['title'] = title
    if doc_type is not None or designated_delegates:
        if not board_id or purpose != 'room_document':
            raise ValidationError('Delegation metadata requires a board document request.')
        if doc_type is not None:
            metadata['doc_type'] = doc_type
        if designated_delegates:
            metadata['designated_delegates'] = sorted(({'principal_email': d['principal_email'].strip().lower(), 'delegate_login': d['delegate_login'].strip().lower()}
                                                        for d in designated_delegates), key=lambda d: (d['principal_email'], d['delegate_login']))
    existing = Workflow.objects.filter(owner=owner, idempotency_key=idempotency_key).first()
    if existing:
        normalized = validate_recipients(recipients, None, page_count=500, automatic=automatic)
        data = {'room': str(room.pk), 'version': str(version.pk), 'sha256': existing.source_sha256,
                'recipients': normalized, 'purpose': purpose, 'member': str(member.pk) if member else '',
                'policy': str(policy.revision) if policy else ''}
        if board_id:
            data.update(board_id=board_id, task_ref=task_ref)
        data.update(metadata)
        if request_digest(data) != existing.request_sha256 or (member and existing.member_email != member.email.strip().lower()) or (policy and policy.source_sha256 != existing.source_sha256):
            raise ValidationError('Idempotency key already used with different inputs.')
        if board_id:
            with transaction.atomic():
                legacy_request(existing, board_id, task_ref, requester=requester, title=title,
                               doc_type=doc_type, designated_delegates=metadata.get('designated_delegates'))
        return existing
    pdf = source_bytes(version)
    recipients = validate_recipients(recipients, pdf, automatic=automatic)
    if purpose == 'nda':
        if not member or len(recipients) != 1 or recipients[0]['email'] != member.email.strip().lower():
            raise ValidationError('NDA signer must match the verified member.')
        if not policy or digest(pdf) != policy.source_sha256:
            raise ValidationError('NDA source revision changed.')
    data = {'room': str(room.pk), 'version': str(version.pk), 'sha256': digest(pdf),
            'recipients': recipients, 'purpose': purpose,
            'member': str(member.pk) if member else '', 'policy': str(policy.revision) if policy else ''}
    if board_id:
        data.update(board_id=board_id, task_ref=task_ref)
    data.update(metadata)
    fingerprint = request_digest(data)
    analysis = None
    if automatic:
        analysis = place(pdf, recipients)
        if analysis['status'] != 'placed':
            raise PlacementRequired(analysis)
        validator, converter = placement_handlers(analysis)
        if not validator(analysis, recipients):
            raise SignError('placement_evidence_changed')
        recipients = [dict(r, fields=converter(analysis, r['email'])) for r in recipients]
        recipients = validate_recipients(recipients, pdf, trusted_placement=True)
    command_id = uuid.uuid4()
    with transaction.atomic():
        workflow, created = Workflow.objects.get_or_create(owner=owner, idempotency_key=idempotency_key, defaults={
            'id': command_id, 'room': room, 'request_sha256': fingerprint, 'purpose': purpose,
            'member_id': str(member.pk) if member else '', 'member_email': member.email.strip().lower() if member else '',
            'policy_revision': str(policy.revision) if policy else '', 'source_version': version,
            'source_sha256': digest(pdf), 'recipients': recipients, 'title': title or version.document.name,
            'external_id': f'dealroom:{getattr(settings, "SIGN_DEPLOYMENT_ID", "chief")}:{"auto" if automatic else "manual"}:{command_id}',
        })
        if workflow.request_sha256 != fingerprint:
            raise ValidationError('Idempotency key already used with different inputs.')
        if created:
            # D1: stamped ONCE, here, at a human release that creates the workflow. An idempotent replay returns the
            # existing row above and never reaches this line.
            from . import mail_mode
            effective = (requester['email'] if requester and requester.get('email') else owner.email).strip().lower()
            destinations = [r['email'] for r in recipients] + [effective]
            try:
                workflow.external, workflow.external_epoch = mail_mode.stamp_for_release(
                    human=human, purpose=purpose, destinations=destinations)
            except mail_mode.ModeRefused as exc:
                raise ValidationError(exc.code)
            if workflow.external:
                workflow.external_requester = effective
                workflow.save(update_fields=['external', 'external_epoch', 'external_requester'])
        if board_id:
            legacy_request(workflow, board_id, task_ref, requester=requester, title=title,
                           doc_type=doc_type, designated_delegates=metadata.get('designated_delegates'))
        if created and analysis:
            record_fact(workflow, 'placement.resolved', 'placement:' + workflow.source_sha256,
                        {'source_sha256': workflow.source_sha256, 'recipients_sha256': request_digest(recipients),
                         'placement': analysis})
    return workflow


class PlacementRequired(Exception):
    def __init__(self, result):
        self.result = {'status': 'needs_sender', 'reason': result['reason'],
                       'suggestions': result['fields'], 'placement_status': result['status'],
                       'model': result['model'], 'reason_code': result.get('reason_code', 'placement_review'),
                       'analysis_version': result.get('analysis_version')}
        super().__init__(result['reason'])


def placement_handlers(analysis):
    schema = analysis.get('placement_schema')
    if schema == 'simple-v1':
        return simple_placement.validate_result, simple_placement.to_native_fields
    if schema is not None:
        raise SignError('placement_evidence_changed')
    return validate_result, to_native_fields


def check_placement(workflow):
    fact = ObservedSignEvent.objects.filter(workflow=workflow, kind='placement.resolved').first()
    if not fact and workflow.purpose == 'room_document' and workflow.external_id.startswith('dealroom:') and ':manual:' not in workflow.external_id:
        raise SignError('placement_evidence_missing')
    if fact:
        data = fact.payload.get('data', {})
        analysis = data.get('placement', {})
        validator, converter = placement_handlers(analysis)
        if (data.get('source_sha256') != workflow.source_sha256
                or data.get('recipients_sha256') != request_digest(workflow.recipients)
                or analysis.get('status') != 'placed'
                or not validator(analysis, workflow.recipients)
                or any(converter(analysis, r['email']) != r['fields'] for r in workflow.recipients)):
            raise SignError('placement_evidence_changed')


def return_url(workflow):
    from .recipient_proxy import origin
    return origin() + '/s/return/' + str(workflow.pk)


def envelope_meta(workflow):
    """Room context Sign can show (spec: dealroom-shell.md §4) and the Fleet Dealroom email subject.
    The signer's name is already the recipient name (the verified room member's name for NDAs)."""
    title = workflow.title[:-4] if workflow.title.lower().endswith('.pdf') else workflow.title
    meta = {'subject': f'Fleet Dealroom: please sign {title}'[:254], 'dateFormat': 'yyyy-MM-dd'}
    if return_url(workflow):
        meta['redirectUrl'] = return_url(workflow)
    return meta


def validate_envelope(workflow, envelope):
    if envelope.get('id') != workflow.envelope_id or envelope.get('externalId') != workflow.external_id:
        raise SignError('envelope_correlation_mismatch')
    expected = sorted((r['email'], r.get('role', 'SIGNER')) for r in workflow.recipients)
    actual = sorted((r.get('email', '').strip().lower(), r.get('role')) for r in envelope.get('recipients', []))
    if actual != expected:
        raise SignError('signer_identity_changed')
    items = [item['id'] for item in envelope.get('envelopeItems', [])]
    if not items or (workflow.item_ids and sorted(items) != sorted(workflow.item_ids)):
        raise SignError('envelope_items_changed')
    if envelope.get('status') not in {'DRAFT', 'PENDING', 'COMPLETED', 'REJECTED', 'CANCELLED'}:
        raise SignError('unknown_sign_status')
    return items


def adopt(workflow, client, envelope_id):
    workflow.envelope_id = envelope_id
    envelope = client.get(envelope_id)
    items = validate_envelope(workflow, envelope)
    if len(items) != 1:
        raise SignError('unexpected_source_item_count')
    original = client.pdf(f'envelope/item/{items[0]}/download', params={'version': 'original'})
    if digest(original) != workflow.source_sha256:
        raise SignError('source_hash_changed')
    workflow.item_ids = items
    workflow.state = 'draft'
    workflow.save(update_fields=['envelope_id', 'item_ids', 'state'])
    return envelope


def execute(workflow, client):
    check_placement(workflow)
    if not workflow.envelope_id:
        if workflow.state in {'creating', 'uncertain'}:
            matches = client.find(workflow.external_id)
            if len(matches) > 1:
                raise SignError('duplicate_external_id')
            if not matches:
                raise SignError('create_outcome_uncertain', uncertain=True)
            adopt(workflow, client, matches[0]['id'])
        elif workflow.state == 'queued':
            pdf = source_bytes(workflow.source_version)
            if digest(pdf) != workflow.source_sha256:
                raise SignError('source_hash_changed')
            workflow.state = 'creating'
            workflow.save(update_fields=['state'])
            envelope_id = client.create(workflow, pdf, meta=envelope_meta(workflow))
            # Persist response before any second remote request; ambiguous create is never replayed.
            workflow.envelope_id = envelope_id
            workflow.save(update_fields=['envelope_id'])
            adopt(workflow, client, envelope_id)
    envelope = client.get(workflow.envelope_id)
    if not workflow.item_ids:
        envelope = adopt(workflow, client, workflow.envelope_id)
    validate_envelope(workflow, envelope)
    if workflow.state == 'draft' and envelope['status'] == 'DRAFT':
        from .counterparty import keyed_hash, sender_snapshot
        keyed_hash('link', b'pre-distribute-check')
        sender_snapshot(workflow)
        def mark_attempted():
            workflow.state = 'distributing'
            workflow.save(update_fields=['state'])
        client.distribute(workflow.envelope_id, external_id=workflow.external_id,
            redirect_url=return_url(workflow), before_distribute=mark_attempted)
        envelope = client.get(workflow.envelope_id)
        validate_envelope(workflow, envelope)
    if envelope['status'] == 'DRAFT':
        raise SignError('distribution_outcome_uncertain', uncertain=True)
    if workflow.state == 'distributing':
        client.verify_release(envelope)
    return reconcile(workflow, client, envelope)


def reconcile(workflow, client, envelope=None):
    # No lock across the native reads, staging or certificate generation (a Void must be able to commit meanwhile);
    # the short publication transaction below takes the Workflow lock, revalidates and rechecks `voided_at`.
    workflow = Workflow.objects.select_related('owner', 'room__organization', 'source_version').get(pk=workflow.pk)
    return _reconcile_locked(workflow, client, envelope)


def observe_native_mail(workflow, rows):
    from .evidence import ingest
    mail = [fact for fact in rows if fact.get('type') == 'EMAIL_SENT' and fact.get('id')]
    for fact in mail:
        record_fact(workflow, 'native_email.alert', fact['id'])
    ingest(workflow, mail)  # keeps Sign's emailType/isResending, which record_fact does not


def evidence_of(proof):
    return {'tsa_time': proof['time'] if proof else None, 'tsa_serial': proof['serial'] if proof else ''}


def _reconcile_locked(workflow, client, envelope=None):
    audit = client.audit(workflow.envelope_id)
    audit_rows = audit if isinstance(audit, list) else audit.get('data', audit.get('logs', []))
    from . import sign_for
    delegated = sign_for.DelegatedSigning.objects.filter(access__workflow=workflow).exists()
    if workflow.state == 'done':
        if delegated:        # the done fast path cannot skip the delegation gate (EDD §6.5)
            done_envelope = envelope or client.get(workflow.envelope_id)
            validate_envelope(workflow, done_envelope)
            sign_for.gate(workflow, done_envelope, audit_rows)
        observe_native_mail(workflow, audit_rows)
        return workflow
    envelope = envelope or client.get(workflow.envelope_id)
    validate_envelope(workflow, envelope)
    # Before filing, History, copies or mail: every delegated slot must be resolved, and every mark must match.
    sign_for.gate(workflow, envelope, audit_rows)
    recipients = envelope['recipients']
    projection = [{k: r.get(k) for k in ('id', 'email', 'role', 'signingStatus', 'signedAt', 'readStatus', 'sentAt', 'sendStatus')} for r in recipients]
    status = envelope['status']
    if workflow.purpose == 'nda':
        if len(recipients) != 1 or recipients[0]['email'].strip().lower() != workflow.member_email:
            raise SignError('nda_identity_mismatch')
        workflow.signing_token = recipients[0].get('token', '')
    completion_id = next((f['id'] for f in audit_rows if f.get('type') == 'DOCUMENT_COMPLETED' and f.get('id')), None)
    staged = []
    certified = None
    seal = None
    if status == 'COMPLETED':
        for item_id in workflow.item_ids:
            original = client.pdf(f'envelope/item/{item_id}/download', params={'version': 'original'})
            if digest(original) != workflow.source_sha256:
                raise SignError('source_hash_changed')
        if not envelope.get('completedAt') or any(r.get('signingStatus') != 'SIGNED' for r in recipients if r.get('role') != 'CC'):
            raise SignError('completion_evidence_incomplete')
        if not completion_id:
            raise SignError('completion_audit_pending')
        for item_id in workflow.item_ids:
            pdf = client.signed_item(item_id)
            seal = verify_seal(pdf)
            proof = timestamps.verify_seal(pdf) if timestamps.enabled() else None       # Sign's seal timestamp, before anything is filed or mailed
            staged.append(dict(stage(workflow, item_id, 'sealed_pdf', pdf), **evidence_of(proof)))
        staged.append(stage(workflow, workflow.envelope_id, 'certificate', client.certificate(workflow.envelope_id)))
        staged.append(stage(workflow, workflow.envelope_id, 'audit', client.audit_pdf(workflow.envelope_id)))
        if delegated:        # Send's own record of the delegations, from its journal (no Sign PDF text is read)
            from . import delegation_certificate
            by_kind = {i['kind']: i['sha256'] for i in staged}
            hashes = {'sealed_pdf': [(i['item_id'], i['sha256']) for i in staged if i['kind'] == 'sealed_pdf'],
                      'certificate': by_kind['certificate'], 'audit': by_kind['audit']}
            try:
                data = delegation_certificate.build_data(workflow, hashes)
                pdf = delegation_certificate.render(data) if data else None
            except Exception:
                raise SignError('delegation_certificate_failed') from None
            if pdf:
                proof = None
                if timestamps.enabled():              # outside every lock: a Void may commit meanwhile and then vetoes publication
                    stamped = timestamps.stamp(pdf)
                    proof, pdf = timestamps.verify_document_timestamp(stamped, pdf), stamped
                elif not timestamps.preview_untimestamped():
                    raise SignError('tsa_not_configured')
                staged.append(dict(stage(workflow, workflow.envelope_id, 'delegation_certificate', pdf), **evidence_of(proof)))
                certified = (hashes, delegation_certificate.fingerprint(data))
    with transaction.atomic():
        locked = Workflow.objects.select_for_update().get(pk=workflow.pk)
        if locked.state == 'done':
            observe_native_mail(locked, audit_rows)
            return locked
        if locked.state == 'cancelled' and (locked.voided_at or status != 'CANCELLED'):   # a Void's cancel or an NDA reset landed while this ran: never overwrite it
            return locked
        if staged and locked.voided_at:          # Void committed first: nothing is published (EDD §3)
            raise SignError('completed_after_void')
        if certified:                            # the journal may have moved since the certificate was generated
            from . import delegation_certificate
            if delegation_certificate.fingerprint(delegation_certificate.build_data(locked, certified[0])) != certified[1]:
                raise SignError('delegation_certificate_stale')
        workflow.source_status = status
        workflow.signer_projection = projection
        workflow.reconciled_at = timezone.now()
        workflow.state = {'COMPLETED': 'done', 'REJECTED': 'declined', 'CANCELLED': 'cancelled'}.get(status, 'awaiting_signature')
        if status == 'PENDING' and all(r.get('signingStatus') == 'SIGNED' for r in recipients):
            workflow.state = 'awaiting_seal'
        for fact in audit_rows:
            kind = AUDIT_KINDS.get(fact.get('type', fact.get('event')))
            if kind and fact.get('id'):
                record_fact(workflow, kind, fact['id'], {'email': fact.get('email', ''), 'name': fact.get('name', ''), 'occurred_at': fact.get('createdAt')})
        ingest(workflow, audit_rows)
        SignatureRequest.objects.filter(workflow=workflow).update(audit_complete=True, audit_as_of=timezone.now(), state=workflow.state)
        if staged:
            publish(workflow, staged)
            if certified:
                filed = next(i for i in staged if i['kind'] == 'delegation_certificate')
                record_fact(workflow, 'signer.delegation_certificate', certified[1], {'sha256': filed['sha256'],
                    'tsa_time': filed['tsa_time'].isoformat() if filed['tsa_time'] else None, 'tsa_serial': filed['tsa_serial']})
                if not filed['tsa_time']:            # the preview switch is the only way here, and it is recorded, never silent
                    record_fact(workflow, 'signer.timestamp_off', certified[1], {'sha256': filed['sha256']})
            for item in staged:
                if item["kind"] == "sealed_pdf":
                    snapshot_fields(workflow, item["sha256"], item["item_id"], envelope)
            workflow.completed_at = timezone.now()
            if workflow.purpose == 'nda':
                NdaAcceptance.objects.get_or_create(room=workflow.room, member_id=workflow.member_id,
                    policy_revision=workflow.policy_revision, defaults={'member_email': workflow.member_email, 'workflow': workflow})
                record_fact(workflow, 'nda.signed', completion_id, {'email': workflow.member_email})
            record_fact(workflow, 'fileback.completed', completion_id, seal)
        elif status == 'PENDING':
            record_fact(workflow, 'nda.sent' if workflow.purpose == 'nda' else 'envelope.sent', f'sent:{workflow.pk}')
        workflow.save(update_fields=['source_status', 'signer_projection', 'reconciled_at',
            'state', 'signing_token', 'completed_at'])
        from .counterparty import provision
        from .counterparty_mail import enqueue, enqueue_requester
        from .recipient_proxy import eligible
        release_time = next((instant(f.get('createdAt')) for f in audit_rows if f.get('type') == 'DOCUMENT_SENT'), None)
        for access in provision(workflow, envelope, released_at=release_time):
            if status == 'PENDING' and eligible(access, envelope):
                enqueue(access, 'invitation', 'release:' + access.revision)
                sign_for.notify_slot_open(access, envelope)
            elif staged and access.completed_at:
                enqueue(access, 'fully_signed', completion_id)
        if staged:
            enqueue_requester(workflow, completion_id)
            from .delegation_mail import enqueue_copies
            enqueue_copies(workflow, completion_id)
    return workflow


def watchable_workflows(now):
    # Late native mail is watched for one day; active signing always takes priority.
    cutoff = now - timedelta(days=1)
    return Workflow.objects.exclude(state__in=TERMINAL - {'done'}).filter(
        ~Q(state='done') | Q(completed_at__gte=cutoff) |
        Q(completed_at__isnull=True, created_at__gte=cutoff))


def process(workflow_id):
    now = timezone.now()
    # Long enough for bounded remote calls; CAS prevents concurrent webhook/poll runners.
    claimed = watchable_workflows(now).filter(pk=workflow_id, next_attempt_at__lte=now).filter(
        Q(lease_until__isnull=True) | Q(lease_until__lt=now)).update(lease_until=now + timedelta(minutes=5))
    if not claimed:
        return
    workflow = Workflow.objects.select_related('owner', 'room__organization', 'source_version__document').get(pk=workflow_id)
    try:
        credential = SignCredential.objects.get(owner=workflow.owner, enabled=True)
        with Documenso(credential) as client:
            if workflow.state == 'done':
                observe_native_mail(workflow, client.audit(workflow.envelope_id).get('data', []))
            else:
                execute(workflow, client)
        workflow.refresh_from_db()
        Workflow.objects.filter(pk=workflow.pk).update(last_error='',
            next_attempt_at=timezone.now()+timedelta(seconds=900 if workflow.state == 'done' else 15))
    except SignError as exc:
        workflow.refresh_from_db()
        if exc.code in {'sealed_bytes_conflict', 'duplicate_external_id', 'signer_identity_changed', 'source_hash_changed', 'envelope_items_changed', 'envelope_correlation_mismatch', 'nda_identity_mismatch', 'sign_team_mismatch', 'release_mail_settings_mismatch', 'placement_evidence_changed', 'placement_evidence_missing', 'delegation_mark_mismatch', 'completed_after_void'}:
            workflow.state = 'quarantined'
        elif not workflow.envelope_id and workflow.state == 'creating':
            workflow.state = 'uncertain' if exc.uncertain else 'failed'
        if workflow.state != 'done':
            record_fact(workflow, 'release.error', uuid.uuid4(), {'error': exc.code})
        workflow.last_error = exc.code
        workflow.attempts += 1
        workflow.next_attempt_at = timezone.now() + timedelta(seconds=900 if workflow.state == 'done' else min(300, 15 * 2 ** min(workflow.attempts, 4)))
        workflow.save(update_fields=['state', 'last_error', 'attempts', 'next_attempt_at'])
    except Exception as exc:
        # Do not log exceptions containing remote credential or recipient tokens.
        workflow.refresh_from_db()
        if workflow.state != 'done':
            record_fact(workflow, 'release.error', uuid.uuid4(), {'error': 'integration_' + type(exc).__name__[:60]})
        workflow.attempts += 1
        Workflow.objects.filter(pk=workflow.pk).update(attempts=workflow.attempts,
            last_error='integration_' + type(exc).__name__[:60],
            next_attempt_at=timezone.now() + timedelta(seconds=900 if workflow.state == 'done' else min(300, 15 * 2 ** min(workflow.attempts, 4))))
    finally:
        Workflow.objects.filter(pk=workflow.pk).update(lease_until=None)


def sweep(limit=20):
    ids = watchable_workflows(timezone.now()).filter(next_attempt_at__lte=timezone.now()).annotate(
        watch_priority=Case(When(state='done', then=Value(1)), default=Value(0), output_field=IntegerField())
    ).order_by('watch_priority', 'next_attempt_at').values_list('pk', flat=True)[:limit]
    for workflow_id in list(ids):
        process(workflow_id)
    from .storage import recover_previews
    recover_previews()
    from .counterparty_mail import drain
    drain(limit)
    from .delegation_mail import drain as drain_delegation
    drain_delegation(limit)


def reset_nda(workflow):
    """Serialize reset with member start and leases; never replace a live signer token."""
    from .models import NdaPolicy
    from sharelinks.models import Viewer
    with transaction.atomic():
        policy = NdaPolicy.objects.select_for_update().get(room=workflow.room)
        work = Workflow.objects.select_for_update().get(pk=workflow.pk)
        latest = Workflow.objects.filter(room=work.room, purpose='nda', member_id=work.member_id,
            policy_revision=work.policy_revision).order_by('-created_at').first()
        if latest.pk != work.pk:
            return latest  # retry of a successful reset
        if work.state not in {'failed', 'quarantined', 'distributing', 'uncertain', 'awaiting_seal', 'cancelled', 'declined'}:
            raise ValidationError('Only failed or stuck NDA workflows can be reset.')
        if work.lease_until and work.lease_until > timezone.now():
            raise ValidationError('Workflow is being reconciled. Retry after its lease expires.')
        if str(policy.revision) != work.policy_revision:
            raise ValidationError('The NDA policy has changed; start its current revision.')
        member = Viewer.objects.get(pk=work.member_id, email=work.member_email)
        credential = SignCredential.objects.get(owner=work.owner, enabled=True)
        with Documenso(credential) as client:
            ids = [work.envelope_id] if work.envelope_id else [e['id'] for e in client.find(work.external_id)]
            if len(ids) > 1:
                raise SignError('duplicate_external_id')
            for envelope_id in ids:
                client.cancel(envelope_id, work.external_id)
        generation = Workflow.objects.filter(room=work.room, purpose='nda', member_id=work.member_id,
            policy_revision=work.policy_revision).count()
        replacement = command(owner=work.owner, room=work.room, version=policy.source_version,
            recipients=[{'email': member.email, 'name': member.name, 'fields': policy.fields}],
            idempotency_key=f'nda:{work.room_id}:{member.pk}:{policy.revision}:g{generation}',
            purpose='nda', member=member, policy=policy)
        work.state = 'cancelled'
        work.signing_token = ''
        work.save(update_fields=['state', 'signing_token'])
        record_fact(work, 'nda.reset', str(replacement.pk), {'replacement_id': str(replacement.pk)})
        return replacement
