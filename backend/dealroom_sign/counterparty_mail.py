"""Request-scoped mail, immutable copy bytes and durable SMTP outcomes."""
import hashlib
import smtplib
import uuid
from datetime import timedelta, timezone as tz
from email.mime.image import MIMEImage
from email.utils import formataddr, format_datetime
from urllib.parse import urlsplit

from django.conf import settings
from django.core.mail import EmailMultiAlternatives, get_connection
from django.core.mail.message import SafeMIMEMultipart
from django.core.validators import validate_email
from django.db import transaction
from django.db.models import Q
from django.template import Context
from django.template.loader import get_template, render_to_string
from django.utils import timezone

from .client import SignError
from .counterparty import (access_state, alternate_code, capability, display_time, observe_completion,
    revision, sender_snapshot, set_lookups)
from .models import CounterpartyEffect, ObservedSignEvent, SignerAccess
from .presentation import clean_title, display_name
from . import mail_mode, mail_relay, timestamps
from .storage import manifest, source_bytes
from .tenant_brand import get_tenant_brand


class StableMessage(EmailMultiAlternatives):
    # Django 5.2 private API: re-check the MIME structure test before upgrading to Django 6.
    inline_logo = None

    def _create_alternatives(self, message):
        message = super()._create_alternatives(message)
        if self.inline_logo:
            brand = self.inline_logo
            for index, part in enumerate(message.get_payload()):
                if part.get_content_type() == 'text/html':
                    related = SafeMIMEMultipart(_subtype='related', type='text/html')
                    related.attach(part)
                    image = MIMEImage(brand.logo_bytes, _subtype=brand.logo_mime.split('/')[1])
                    image.add_header('Content-ID', '<' + brand.logo_hash + '@fleet>')
                    image.add_header('Content-Disposition', 'inline')
                    related.attach(image)
                    message.get_payload()[index] = related
        return message

    def message(self):
        message = super().message()
        seed = hashlib.sha256(self.extra_headers['Message-ID'].encode()).hexdigest()
        for index, part in enumerate(message.walk()):
            if part.is_multipart():
                part.set_boundary('fleet-' + seed + '-' + str(index))
        return message


def header(value):
    if not isinstance(value, str) or '\r' in value or '\n' in value:
        raise SignError('invalid_mail_header')
    return value


def address(value):
    validate_email(header(value))
    return value


def personal_url(access):
    from .recipient_proxy import origin
    return origin() + '/s/' + capability(access)


def final_files(access):
    if access.workflow.state != 'done':
        raise SignError('copy_not_ready')
    from .models import DelegatedSigning
    artifacts = {a.kind: a for a in manifest(access.workflow) if a.kind != 'audit'}
    delegated = DelegatedSigning.objects.filter(access__workflow=access.workflow, state='signed').exists()
    if sorted(artifacts) != sorted(['certificate', 'sealed_pdf'] + (['delegation_certificate'] if delegated else [])):
        raise SignError('copy_not_ready')
    def verified(artifact):
        content = source_bytes(artifact.version)
        if len(content) != artifact.size or hashlib.sha256(content).hexdigest() != artifact.sha256:
            raise SignError('copy_hash_mismatch')
        return content
    files = [(clean_title(access.context['title']) + ' — signed.pdf', verified(artifacts['sealed_pdf'])),
             ('Signing certificate.pdf', verified(artifacts['certificate']))]
    if delegated:
        files.append(('Delegation certificate.pdf', verified(artifacts['delegation_certificate'])))
    return files


def _evidence_entry(artifact):
    return {'sha256': artifact.sha256, 'size': artifact.size, 'tsa_time': artifact.tsa_time, 'tsa_serial': artifact.tsa_serial}


def final_evidence(workflow):
    """The final hash and timestamp evidence, read only from the committed manifest (EDD §8; amendment A3)."""
    rows = {a.kind: a for a in manifest(workflow)}
    if 'sealed_pdf' not in rows:
        raise SignError('copy_not_ready')
    sealed, certificate = _evidence_entry(rows['sealed_pdf']), _evidence_entry(rows['delegation_certificate']) if 'delegation_certificate' in rows else None
    if timestamps.enabled() and not (sealed['tsa_time'] and (certificate is None or certificate['tsa_time'])):
        raise SignError('copy_not_ready')       # filed before timestamping was required (or without it): never mailed as if it met the rule
    return {'sealed_pdf': sealed, 'delegation_certificate': certificate,
            'timestamped': bool(sealed['tsa_time'] or (certificate and certificate['tsa_time']))}


def evidence_lines(evidence):
    """The same lines in every completion email, text and HTML: the final hash, its TSA time and serial."""
    def stamp(entry):
        return f"Independent timestamp (RFC 3161): {entry['tsa_time'].astimezone(tz.utc).strftime('%Y-%m-%d %H:%M:%S UTC')}, serial {entry['tsa_serial']}"
    lines = ['Final signed document SHA-256 ' + evidence['sealed_pdf']['sha256']]
    if evidence['sealed_pdf']['tsa_time']:
        lines.append(stamp(evidence['sealed_pdf']))
    certificate = evidence['delegation_certificate']
    if certificate:
        lines.append('Delegation certificate SHA-256 ' + certificate['sha256'])
        lines.append(stamp(certificate) if certificate['tsa_time'] else 'No independent timestamp (preview)')
    return lines


PARTY_STATES = {'attached': 'relay_accepted_attached', 'link_only': 'relay_accepted_link_only'}


def _state(state, delivery):
    if state == 'succeeded':
        return PARTY_STATES.get(delivery, 'uncertain')       # accepted, but how it was composed was not recorded: say so
    return {'delivery_uncertain': 'uncertain', 'failed': 'failed'}.get(state, 'pending')


def copy_status(workflow):
    """Per-party copy delivery (EDD §8.3): relay acceptance only, never "held outside Fleet" (a relay can still bounce)."""
    from .models import DelegationEffect
    latest = {}
    for effect in CounterpartyEffect.objects.filter(access__workflow=workflow, kind='fully_signed').select_related('access').order_by('updated_at', 'pk'):
        latest[effect.access_id] = effect
    parties = [{'party': e.access.name or e.access.email, 'email': e.access.email, 'effect_id': str(e.pk),
                'role': 'requester' if e.access.native_recipient_id == 'requester' else 'cc' if e.access.role == 'CC' else 'signer',
                'state': 'bounced' if e.provider_state == 'bounced' else _state(e.state, e.delivery),
                'provider': e.provider, 'provider_id': e.provider_id, 'provider_state': e.provider_state,
                'provider_detail': e.provider_detail} for e in latest.values()]
    for effect in DelegationEffect.objects.filter(kind='delegate_copy', payload__workflow=str(workflow.pk)).order_by('target_email', 'pk'):
        parties.append({'party': effect.payload.get('delegate') or effect.target_email, 'email': effect.target_email, 'effect_id': str(effect.pk),
                        'role': 'delegate', 'state': _state(effect.state, effect.payload.get('delivery', ''))})
    accepted = sum(p['state'] == 'relay_accepted_attached' for p in parties)
    return {'parties': parties, 'accepted_attached': accepted, 'total': len(parties),
            'summary': f'Copy attached and accepted by the mail relay: {accepted} of {len(parties)} parties'}


def audit_entry(access):
    """The audit log is in the manifest but never attached; a link-only message still lists its hash."""
    artifact = next((a for a in manifest(access.workflow) if a.kind == 'audit'), None)
    return {'name': 'Audit log.pdf', 'size': artifact.size, 'sha256': artifact.sha256} if artifact else None


def mail_cap(smtp_size=0):
    return min([settings.SIGN_MAIL_MAX_BYTES, *[v for v in (smtp_size, getattr(settings, 'SIGN_SMTP_SIZE', 0)) if v > 0]])


def compose(effect, *, files=None, force_link=False, smtp_size=0):
    access = effect.access
    title = clean_title(access.context['title'])
    invitation = effect.kind == 'invitation'
    sender = display_name(header(access.sender['name']))
    if not invitation and '@' in sender:
        sender = 'Requester'
    sender_email = address(access.sender['email'])
    to = address(access.email)
    url = personal_url(access)
    public = urlsplit(url)
    report = address(getattr(settings, 'SIGN_REPORT_EMAIL', 'support@fleet.test'))
    # The app is "Sign" while signing and "Dealroom" once signed (owner, 15 Nov 2026): the From name matches the header.
    tenant = get_tenant_brand()
    from_email = formataddr((sender + ' via ' + tenant.name + (' Sign' if invitation else ' Dealroom'), address(settings.SIGN_FROM_EMAIL)))
    subject = f'{sender} sent you “{title}” to sign' if invitation else f'“{title}” fully signed'
    projection = {p.get('email', '').lower(): p for p in access.workflow.signer_projection}
    parties = []
    for person in access.workflow.recipients:
        if person.get('role') == 'CC':
            continue
        signed = projection.get(person['email'].lower(), {}).get('signedAt')
        name = person.get('name') or ''
        company = person.get('company') or ''
        parties.append({'name': name if name.strip() and '@' not in name else f'Signer {len(parties) + 1}',
            'company': company if '@' not in company else '',
            'signed_at': display_time(signed, access.context['timezone']) if signed else 'Not recorded'})
    if not invitation:
        subject += ' — ' + ' and '.join(p['name'] for p in parties)
    data = {'tenant': tenant, 'access': access, 'title': title, 'sender': sender,
        'sending_staff': display_name(access.sending_staff.get('name')), 'url': url,
        'origin': public.scheme + '://' + public.netloc, 'report': report,
        'alternate': alternate_code(access), 'invitation': invitation,
        'estimated_minutes': max(1, (access.context.get('pages') or 1) // 3 + access.context.get('signatures', 1)),
        'parties': parties, 'files': [], 'link_only': False, 'evidence': []}
    if not invitation:
        if access_state(access) != 'signed':
            raise SignError('copy_link_unavailable')
        files = files if files is not None else final_files(access)
        data['files'] = [{'name': name, 'size': len(content), 'sha256': hashlib.sha256(content).hexdigest()} for name, content in files]
        data['evidence'] = evidence_lines(final_evidence(access.workflow))
    listed = list(data['files'])
    def build(attach):
        data['link_only'] = not invitation and not attach
        data['files'] = listed + [e for e in [audit_entry(access)] if e and data['link_only']]
        text = get_template('dealroom_sign/emails/mail.txt').template.render(Context(data, autoescape=False))
        html = render_to_string('dealroom_sign/emails/mail.html', data)
        if len(html.encode()) >= 102*1024:
            raise SignError('mail_html_too_large')
        message = StableMessage(header(subject), text, from_email, [to], reply_to=[sender_email],
            headers={'Message-ID': effect.message_id, 'Date': format_datetime(access.released_at if invitation else (access.workflow.completed_at or access.completed_at))})
        message.inline_logo = tenant if tenant.logo_bytes else None
        message.attach_alternative(html, 'text/html')
        if attach:
            for name, content in files:
                message.attach(name, content, 'application/pdf')
        message.delivery = 'attached' if attach else 'link_only'
        message.listed_files = [f['name'] for f in data['files']]
        return message
    attach = not invitation and not force_link and sum(len(b) for _, b in files) <= 10_000_000
    message = build(attach)
    cap = mail_cap(smtp_size)
    if len(message.message().as_bytes(linesep='\r\n')) > cap:
        if not attach:
            raise SignError('mail_size_exceeded')
        message = build(False)
        if len(message.message().as_bytes(linesep='\r\n')) > cap:
            raise SignError('mail_size_exceeded')
    return message


def enqueue(access, kind, source_id):
    source_id = str(source_id)
    key = hashlib.sha256(f'{access.pk}:{kind}:{source_id}'.encode()).hexdigest()
    effect, _ = CounterpartyEffect.objects.get_or_create(access=access, kind=kind, source_id=source_id,
        defaults={'message_id': f'<{key}@{settings.SIGN_MESSAGE_DOMAIN}>'})
    # Reconciliation calls enqueue only after eligibility; wake a waiting invitation now.
    if kind == 'invitation':
        if CounterpartyEffect.objects.filter(pk=effect.pk, state='pending', last_error='mail_waiting').update(
                last_error='', updated_at=timezone.now()):
            effect.refresh_from_db()
    return effect


def enqueue_requester(workflow, source_id):
    """A separate copy capability has no native token or signing authority."""
    if workflow.purpose == 'nda':
        return None
    row, staff, sender, _ = sender_snapshot(workflow)
    existing = workflow.signer_accesses.filter(revision=revision(workflow), email__iexact=sender['email']).exclude(
        native_recipient_id='requester').first()
    if existing:
        observe_completion(existing, workflow.completed_at)
        return enqueue(existing, 'fully_signed', source_id)
    template = workflow.signer_accesses.exclude(native_recipient_id='requester').first()
    if not template or not workflow.completed_at:
        raise SignError('copy_not_ready')
    with transaction.atomic():
        access = SignerAccess.objects.select_for_update().filter(workflow=workflow,
            revision=revision(workflow), native_recipient_id='requester').first()
        if access is None:
            access = SignerAccess(workflow=workflow, request=row, revision=revision(workflow),
                native_recipient_id='requester', native_token='', role='CC', email=sender['email'].lower(),
                name=sender['name'], sender=sender, sending_staff=staff, context=template.context,
                released_at=template.released_at, signing_expires_at=template.signing_expires_at)
            set_lookups(access)
            access.save()
        observe_completion(access, workflow.completed_at)
        return enqueue(access, 'fully_signed', source_id)


def attempt_history(effect):
    events = ObservedSignEvent.objects.filter(workflow=effect.access.workflow,
        payload__data__effect_id=str(effect.pk))
    reset = events.filter(kind='mail.retry').order_by('-occurred_at').first()
    attempts = events.filter(kind__in=['mail.attempt', 'mail.preparation_attempt'])
    refunded = events.filter(kind='mail.attempt_refunded')
    if reset:
        attempts = attempts.filter(pk__gt=reset.pk)
        refunded = refunded.filter(pk__gt=reset.pk)
    return max(0, attempts.count() - refunded.count())


NOT_SUBMITTED = {'relay_dry_run', 'relay_quiesced', 'external_mail_off'}


def ready_at(effect, attempts):
    if effect.last_error in NOT_SUBMITTED:
        return effect.updated_at + timedelta(minutes=2)          # nothing was submitted: a short, flat backoff that never exhausts
    if effect.last_error == 'mail_waiting':
        return effect.updated_at + timedelta(minutes=15)
    return effect.updated_at + timedelta(minutes=45 * 2 ** (min(attempts, 6)-1)) if attempts else effect.updated_at


def retry_email(effect, actor):
    from .workflows import record_fact
    with transaction.atomic():
        effect = CounterpartyEffect.objects.select_for_update().get(pk=effect.pk)
        if effect.state != 'failed':
            raise SignError('mail_retry_requires_failed')
        record_fact(effect.access.workflow, 'mail.retry', uuid.uuid4(),
            {'effect_id': str(effect.pk), 'actor_id': str(actor.pk), 'kind': effect.kind}, actor=actor)
        effect.state, effect.last_error = 'pending', ''
        effect.save(update_fields=['state', 'last_error', 'updated_at'])
        if effect.kind == 'invitation':
            effect.access.invite_state = 'pending'
            effect.access.save(update_fields=['invite_state'])
    return effect


EXTERNAL_KINDS = {'invitation', 'fully_signed'}


class _Held(Exception):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def is_external(effect):
    """The ONE decision whether an effect may use the relay (grep-tested: no other path reaches mail_relay.send).

    Only a standalone (non-NDA) workflow stamped at a human release under pilot/open, and only the two known kinds.
    Effects made before the switch, NDA effects and unknown kinds are never external.
    """
    workflow = effect.access.workflow
    return bool(workflow.external and workflow.purpose != 'nda' and effect.kind in EXTERNAL_KINDS)


def relay_ready():
    """send-poll alone dispatches external mail (SIGN_MAIL_DISPATCHER=1) and alone holds the relay credential."""
    return bool(getattr(settings, 'SIGN_MAIL_DISPATCHER', False) and getattr(settings, 'SIGN_RELAY_URL', '')
                and getattr(settings, 'SIGN_RELAY_TOKEN', ''))


def external_snapshot(effect):
    """-> (hold, epoch) from ONE mode read. hold '' means submit now, at exactly that epoch."""
    if effect.access.required_auth != 'link':
        return 'external_requires_link_auth', 0                  # link-only launch: no email-code issuer exists (D4)
    return mail_mode.snapshot_gate(stamp_epoch=effect.access.workflow.external_epoch, recipient=effect.access.email)


def external_hold(effect):
    return external_snapshot(effect)[0]


def send_effect(effect_id):
    from .recipient_proxy import eligible, reconcile_native
    from .workflows import record_fact
    with transaction.atomic():
        effect = CounterpartyEffect.objects.select_for_update().select_related('access__workflow').get(pk=effect_id)
        attempts = attempt_history(effect)
        if effect.state != 'pending' or ready_at(effect, attempts) > timezone.now():
            return
        external = is_external(effect)
        if external:
            if not relay_ready():
                return                      # not the dispatcher (worker sweep, web): never claims, leases or logs an attempt
            hold = external_hold(effect)
            if hold == 'external_mail_off':
                CounterpartyEffect.objects.filter(pk=effect.pk).exclude(last_error=hold).update(last_error=hold)
                return                      # stays pending; no lease, no attempt, no updated_at change
            if hold:
                effect.state, effect.last_error = 'held', hold
                effect.save(update_fields=['state', 'last_error', 'updated_at'])
                return
        effect.state = 'running'
        effect.save(update_fields=['state', 'updated_at'])
    connection = None
    counted = False
    def record_attempt(kind):
        nonlocal attempts, counted
        with transaction.atomic():
            current = CounterpartyEffect.objects.select_for_update().get(pk=effect.pk)
            if current.state != 'running':
                return False
            attempts += 1
            record_fact(effect.access.workflow, kind, uuid.uuid4(),
                {'effect_id': str(effect.pk), 'attempt': attempts, 'kind': effect.kind})
            counted = True
            return True
    try:
        access = effect.access
        envelope = reconcile_native(access)
        if effect.kind == 'invitation' and not eligible(access, envelope):
            with transaction.atomic():
                current = CounterpartyEffect.objects.select_for_update().get(pk=effect.pk)
                if current.state != 'running':
                    return False
                effect.state = 'pending' if access_state(access) == 'welcome' else 'cancelled'
                effect.last_error = 'mail_waiting' if effect.state == 'pending' else ''
                effect.save(update_fields=['state', 'last_error', 'updated_at'])
            return False
        if not record_attempt('mail.attempt'):
            return False
        smtp_size = 0
        if external:
            message = compose(effect)
            raw = message.message().as_bytes(linesep='\r\n')
            from .recipient_proxy import origin as recipient_origin
            mail_relay.validate_final(raw, origin=recipient_origin(), report=settings.SIGN_REPORT_EMAIL, recipient=access.email,
                                      personal=personal_url(access), filenames=message.listed_files)
        else:
            connection = get_connection(fail_silently=False)
            connection.open()
            smtp = getattr(connection, 'connection', None)
            if smtp:
                smtp.ehlo_or_helo_if_needed()
            advertised = (getattr(smtp, 'esmtp_features', {}) or {}).get('size', '')
            smtp_size = int(advertised) if str(advertised).isdigit() else 0
            message = compose(effect, smtp_size=smtp_size)
            message.connection = connection
        effect.payload_hash = hashlib.sha256(message.message().as_bytes(linesep='\r\n')).hexdigest()
        effect.delivery = getattr(message, 'delivery', '')
        effect.save(update_fields=['payload_hash', 'delivery', 'updated_at'])
        access.refresh_from_db()
        if access_state(access) not in {'welcome', 'signed'}:
            raise SignError('recipient_unavailable')
    except Exception as exc:
        if not counted and not record_attempt('mail.preparation_attempt'):
            return False
        effect.state = 'pending' if attempts < 6 else 'failed'
        effect.last_error = exc.code if isinstance(exc, SignError) else 'mail_preparation_' + type(exc).__name__[:60]
        if isinstance(exc, mail_relay.LinkRefused):
            effect.state, effect.last_error = 'failed', exc.code       # held for review; the board shows it
    else:
        try:
            if external:
                # Re-check immediately before submission: no new submission starts under a superseded mode.
                hold, snapshot_epoch = external_snapshot(effect)
                if hold:
                    raise _Held(hold)
                effect.provider, effect.provider_state, effect.provider_id = 'gmail', '', ''
                effect.save(update_fields=['provider', 'provider_state', 'provider_id', 'updated_at'])
                effect.provider_id = mail_relay.send(raw, message_id=effect.message_id, recipient=access.email,
                                                     mode_epoch=snapshot_epoch)
                effect.provider_state = 'accepted'
                accepted = 1
                effect.provider_checked_at = timezone.now()
            else:
                try:
                    accepted = message.send(fail_silently=False)
                except (smtplib.SMTPDataError, smtplib.SMTPSenderRefused) as exc:
                    if exc.smtp_code != 552 or not message.attachments:
                        raise
                    message = compose(effect, force_link=True, smtp_size=smtp_size)
                    message.connection = connection
                    effect.payload_hash = hashlib.sha256(message.message().as_bytes(linesep='\r\n')).hexdigest()
                    effect.delivery = message.delivery
                    effect.save(update_fields=['payload_hash', 'delivery', 'updated_at'])
                    accepted = message.send(fail_silently=False)
            if accepted != 1:
                raise smtplib.SMTPRecipientsRefused({access.email: (550, b'rejected')})
            effect.state, effect.last_error = 'succeeded', ''
        except _Held as exc:
            effect.state, effect.last_error = ('pending' if exc.code == 'external_mail_off' else 'held'), exc.code
        except mail_relay.RelayRefused as exc:
            effect.state, effect.last_error = 'failed', ('relay_' + exc.code)[:100]
        except mail_relay.RelayNotReached as exc:
            effect.state, effect.last_error = ('pending' if attempts < 6 or exc.code in NOT_SUBMITTED else 'failed'), exc.code
        except SignError as exc:
            effect.state = 'pending' if attempts < 6 else 'failed'
            effect.last_error = exc.code
        except (smtplib.SMTPRecipientsRefused, smtplib.SMTPSenderRefused, smtplib.SMTPDataError, ConnectionRefusedError) as exc:
            codes = [value[0] for value in exc.recipients.values()] if isinstance(exc, smtplib.SMTPRecipientsRefused) else [getattr(exc, 'smtp_code', 450)]
            temporary = all(400 <= code < 500 for code in codes)
            effect.state = 'pending' if temporary and attempts < 6 else 'failed'
            effect.last_error = 'mail_rejected'
        except Exception:
            effect.state, effect.last_error = 'delivery_uncertain', 'mail_acceptance_unknown'
    finally:
        if connection:
            try:
                connection.close()
            except Exception:
                pass
    with transaction.atomic():
        # A timed-out lease is held even if an old worker later returns.
        current = CounterpartyEffect.objects.select_for_update().get(pk=effect.pk)
        if current.state != 'running':
            return
        effect.save(update_fields=['state', 'last_error', 'updated_at', 'provider', 'provider_id', 'provider_state', 'provider_checked_at'])
        if effect.kind == 'invitation':
            effect.access.invite_state = effect.state
            effect.access.save(update_fields=['invite_state'])
        if counted and effect.state == 'pending' and effect.last_error in NOT_SUBMITTED:
            # Confirmed NO submission (dry run, quiescence, mode off): the audit keeps the attempt, the retry budget does not.
            record_fact(effect.access.workflow, 'mail.attempt_refunded', uuid.uuid4(),
                {'effect_id': str(effect.pk), 'kind': effect.kind, 'reason': effect.last_error})
        record_fact(effect.access.workflow, 'mail.' + effect.state, uuid.uuid4(),
            {'effect_id': str(effect.pk), 'kind': effect.kind, 'recipient_id': effect.access.native_recipient_id,
             'attempt': attempts, 'error': effect.last_error,
             'next_attempt_at': ready_at(effect, attempts).isoformat() if effect.state == 'pending' else None})

    return True


def drain(limit=20, waiting_limit=20):
    from .workflows import record_fact
    stale = CounterpartyEffect.objects.filter(state='running', updated_at__lt=timezone.now()-timedelta(minutes=5))
    for effect in stale:
        if CounterpartyEffect.objects.filter(pk=effect.pk, state='running').update(state='delivery_uncertain', last_error='worker_interrupted'):
            record_fact(effect.access.workflow, 'mail.delivery_uncertain', uuid.uuid4(),
                {'effect_id': str(effect.pk), 'kind': effect.kind, 'error': 'worker_interrupted'})
    sent = 0
    waiting = CounterpartyEffect.objects.filter(state='pending', last_error='mail_waiting',
        updated_at__lte=timezone.now()-timedelta(minutes=15)).order_by('updated_at', 'pk').values('pk')[:waiting_limit]
    pending = CounterpartyEffect.objects.filter(state='pending').filter(
        ~Q(last_error='mail_waiting') | Q(pk__in=waiting))
    for effect in pending.select_related('access__workflow').order_by('updated_at').iterator():
        if ready_at(effect, attempt_history(effect)) <= timezone.now():
            sent += bool(send_effect(effect.pk))
            if sent >= limit:
                break


def poll_delivery(limit=50, now=None):
    """Bounded evidence poll for relayed mail: every 2 min for 1 h, then hourly until 72 h.

    States are accepted | bounced(reason) | unknown. Gmail gives no positive delivery signal, so `delivered` does not
    exist and a lookup miss never changes a state. An attempt held `delivery_uncertain` is reconciled READ-ONLY: if
    the relay recorded a Gmail id for its Message-ID it becomes `succeeded`; otherwise it stays held. Nothing is resent.
    """
    now = now or timezone.now()
    oldest = now - timedelta(hours=72)
    from django.db.models import F
    rows, looked = [], 0
    candidates = CounterpartyEffect.objects.filter(provider='gmail', updated_at__gte=oldest).filter(
        Q(state='succeeded', provider_state__in=['accepted', 'unknown']) | Q(state='delivery_uncertain')
    ).order_by(F('provider_checked_at').asc(nulls_first=True), 'pk')
    for effect in candidates.iterator():                         # due rows are picked BEFORE the limit, never-checked rows first
        gap = timedelta(minutes=2) if now - effect.updated_at <= timedelta(hours=1) else timedelta(hours=1)
        if effect.provider_checked_at and now - effect.provider_checked_at < gap:
            continue
        rows.append(effect)
        if len(rows) >= limit:
            break
    for effect in rows:
        result = mail_relay.status(effect.message_id)
        if effect.state == 'delivery_uncertain':
            if result.get('gmail_id') and result['state'] in ('accepted', 'bounced'):
                with transaction.atomic():
                    current = CounterpartyEffect.objects.select_for_update().get(pk=effect.pk)
                    if current.state != 'delivery_uncertain':
                        continue
                    current.state, current.last_error = 'succeeded', ''
                    current.provider_id, current.provider_state = result['gmail_id'], result['state']
                    current.provider_detail = result['detail'] if result['state'] == 'bounced' else ''
                    current.provider_checked_at = now
                    current.save(update_fields=['state', 'last_error', 'provider_id', 'provider_state', 'provider_detail', 'provider_checked_at', 'updated_at'])
                    if current.kind == 'invitation':
                        current.access.invite_state = 'succeeded'
                        current.access.save(update_fields=['invite_state'])
            else:
                CounterpartyEffect.objects.filter(pk=effect.pk, state='delivery_uncertain').update(provider_checked_at=now)
            continue
        keep = effect.provider_state if result['state'] == 'unknown' and effect.provider_state == 'accepted' else result['state']
        CounterpartyEffect.objects.filter(pk=effect.pk, provider='gmail').update(
            provider_state=keep, provider_detail=result['detail'] if result['state'] != 'unknown' else effect.provider_detail,
            provider_checked_at=now)
