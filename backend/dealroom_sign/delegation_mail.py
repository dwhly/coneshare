"""Delegation mail (EDD §7.4): grant-keyed and signing-keyed effects, delivered with fail_silently=False.

Delegate mail carries a board link only: never the principal's slot URL, alternate code or any bearer value.
Each effect is unique per (kind, target_email, source_id); an ambiguous send is never repeated.
"""
import hashlib
import smtplib
from datetime import timedelta

from django.conf import settings
from django.core.mail import EmailMessage, get_connection
from django.db import IntegrityError, transaction
from django.utils import timezone

from .models import DelegatedSigning, DelegationEffect, SigningGrant
from .requests import board_config

ATTEMPTS = 6


def board_link(board):
    return (board_config(board).get('public_url') or '').rstrip('/')


def enqueue(kind, target_email, source_id, payload):
    target = (target_email or '').strip().lower()
    if not target:
        return None
    try:
        with transaction.atomic():
            effect, _ = DelegationEffect.objects.get_or_create(kind=kind, target_email=target, source_id=str(source_id),
                                                              defaults={'payload': payload})
    except IntegrityError:
        effect = DelegationEffect.objects.get(kind=kind, target_email=target, source_id=str(source_id))
    return effect


def _names(grant):
    from .sign_for import display_name
    return display_name(grant.principal), display_name(grant.delegate)


def on_grant(grant, kind):
    """`grant_created` | `grant_renewed` | `grant_revoked`: to the delegate, principal copied."""
    principal, delegate = _names(grant)
    payload = {'principal': principal, 'delegate': delegate, 'grant': grant.public_id, 'scope': grant.scope_kind,
               'board': grant.board_id, 'cc': grant.principal.send_user.email or grant.principal.login,
               'expires_at': grant.expires_at.date().isoformat()}
    return enqueue(kind, grant.delegate.send_user.email or grant.delegate.login, f'{grant.public_id}:{kind}', payload)


def on_slot_open(access, row, principal, delegates):
    """A delegable slot opened (or a grant was added while one is open): the matching delegates, board link only."""
    from .sign_for import display_name
    for delegate in delegates:
        enqueue('slot_open', delegate.send_user.email or delegate.login, f'{row.pk}:{access.pk}:{access.revision}',
                {'principal': display_name(principal), 'title': row.title, 'board': row.board_id, 'request': str(row.pk)})


def on_signed(op):
    """Delegated signature completed: the principal, if 'Tell me each time' is on."""
    grant = SigningGrant.objects.select_related('principal__send_user', 'delegate__send_user').get(pk=op.grant_id)
    if not grant.notify_principal:
        return None
    principal, delegate = _names(grant)
    row = op.access.request
    return enqueue('delegated_signed', grant.principal.send_user.email or grant.principal.login, str(op.pk),
                   {'principal': principal, 'delegate': delegate, 'grant': grant.public_id,
                    'title': row.title if row else '', 'board': grant.board_id, 'request': str(row.pk) if row else ''})


def on_evidence_after_resolution(op, audit_id):
    """Best-effort board notice to the person who resolved the item: Sign later showed a bound completion row."""
    from .models import BoardStaffBinding
    resolver = BoardStaffBinding.objects.select_related('send_user').filter(board_id=op.grant.board_id, login=(op.resolution or {}).get('resolved_by_login')).first()
    if resolver is None:
        return None
    return enqueue('review_evidence', resolver.send_user.email or resolver.login, f'{op.pk}:{audit_id}',
                   {'principal': op.plan.get('principal'), 'delegate': op.plan.get('delegate'), 'title': op.access.workflow.title,
                    'board': op.grant.board_id, 'request': str(op.access.request_id or '')})


def enqueue_copies(workflow, completion_id):
    """The delegate's copy of the fully signed document: PDF attached plus a board link. Dedup per
    (request, completion event, copy kind, recipient)."""
    for op in DelegatedSigning.objects.filter(access__workflow=workflow, state='signed').select_related(
            'delegate__send_user', 'access__request'):
        row = op.access.request
        enqueue('delegate_copy', op.delegate.send_user.email or op.delegate.login,
                f'{row.pk if row else workflow.pk}:{completion_id}:copy',
                {'principal': op.plan.get('principal'), 'title': row.title if row else workflow.title,
                 'board': row.board_id if row else '', 'request': str(row.pk) if row else '',
                 'delegate': op.plan.get('delegate'), 'workflow': str(workflow.pk), 'access': str(op.access_id)})


SUBJECTS = {
    'grant_created': '{principal} gave you authority to sign for them',
    'grant_renewed': '{principal} renewed your authority to sign for them',
    'grant_revoked': '{principal} ended your authority to sign for them',
    'slot_open': 'You can sign “{title}” for {principal}',
    'delegated_signed': '{delegate} signed “{title}” for you',
    'delegate_copy': '“{title}” is fully signed',
    'review_evidence': 'Sign later showed {delegate}\'s signature on “{title}” for {principal}',
}


def compose(effect, *, force_link=False, smtp_size=0):
    data = dict(effect.payload)
    link = board_link(data.get('board', ''))
    subject = SUBJECTS[effect.kind].format(title=data.get('title', ''), principal=data.get('principal', ''),
                                          delegate=data.get('delegate', ''))
    lines = [subject + '.', '']
    if effect.kind.startswith('grant_'):
        lines.append(f"Grant {data['grant']} ({data['scope']}); valid until {data['expires_at']}.")
    if effect.kind == 'delegated_signed':
        lines.append(f"Grant {data['grant']}. You can review it in the request's history.")
    if link:
        lines += ['', 'Open it on the board: ' + link]
    message = EmailMessage(subject[:200], '\n'.join(lines), settings.SIGN_FROM_EMAIL, [effect.target_email],
                           cc=[data['cc']] if data.get('cc') and data['cc'] != effect.target_email else None)
    if effect.kind == 'delegate_copy':
        from .counterparty_mail import audit_entry, evidence_lines, final_evidence, final_files, mail_cap
        from .models import SignerAccess
        access = SignerAccess.objects.select_related('workflow').get(pk=data['access'])
        files, audit = final_files(access), audit_entry(access)
        message.body += '\n\n' + '\n'.join(evidence_lines(final_evidence(access.workflow)) + [''] + [f'{name}: SHA-256 {hashlib.sha256(content).hexdigest()}' for name, content in files]
                                           + ([f"{audit['name']} (never attached): SHA-256 {audit['sha256']}"] if audit else []))
        message.delivery = 'link_only'
        if force_link or sum(len(content) for _, content in files) > 10_000_000:     # over the cap: link-only, every hash in the body above
            return message
        for name, content in files:
            message.attach(name, content, 'application/pdf')
        if len(message.message().as_bytes(linesep='\r\n')) > mail_cap(smtp_size):
            message.attachments = []
        else:
            message.delivery = 'attached'
    return message


def record_delivery(effect, message):
    """How this copy was composed (attached or link-only), stored before it is sent, so a failed or uncertain send still says what it was."""
    if effect.kind == 'delegate_copy':
        effect.payload = {**effect.payload, 'delivery': message.delivery}
        effect.save(update_fields=['payload', 'updated_at'])


def send(effect_id):
    with transaction.atomic():
        effect = DelegationEffect.objects.select_for_update().get(pk=effect_id)
        if effect.state != 'pending':
            return False
        effect.state = 'running'
        effect.save(update_fields=['state', 'updated_at'])
    try:
        connection = get_connection(fail_silently=False)
        smtp_size = 0
        if effect.kind == 'delegate_copy':               # the server's advertised SIZE caps the attachments (as for the counterparty copy)
            connection.open()
            smtp = getattr(connection, 'connection', None)
            if smtp:
                smtp.ehlo_or_helo_if_needed()
            advertised = (getattr(smtp, 'esmtp_features', {}) or {}).get('size', '')
            smtp_size = int(advertised) if str(advertised).isdigit() else 0
        message = compose(effect, smtp_size=smtp_size)
        message.connection = connection
        record_delivery(effect, message)
    except Exception as exc:
        effect.state, effect.last_error = 'pending', ('mail_preparation_' + type(exc).__name__)[:100]
        effect.save(update_fields=['state', 'last_error', 'updated_at'])
        return False
    try:
        try:
            accepted = message.send(fail_silently=False)
        except (smtplib.SMTPDataError, smtplib.SMTPSenderRefused) as exc:      # a definite "too large": the link-only copy, once
            if exc.smtp_code != 552 or not message.attachments:
                raise
            message = compose(effect, force_link=True, smtp_size=smtp_size)
            message.connection = connection
            record_delivery(effect, message)
            accepted = message.send(fail_silently=False)
        if accepted != 1:
            raise smtplib.SMTPRecipientsRefused({effect.target_email: (550, b'rejected')})
        effect.state, effect.last_error = 'succeeded', ''
    except (smtplib.SMTPRecipientsRefused, smtplib.SMTPSenderRefused, smtplib.SMTPDataError, ConnectionRefusedError):
        effect.state, effect.last_error = 'failed', 'mail_rejected'
    except Exception:
        # Acceptance is unknown: never send again blindly.
        effect.state, effect.last_error = 'delivery_uncertain', 'mail_acceptance_unknown'
    effect.save(update_fields=['state', 'last_error', 'updated_at'])
    try:
        connection.close()
    except Exception:
        pass
    return True


def drain(limit=20):
    stale = DelegationEffect.objects.filter(state='running', updated_at__lt=timezone.now() - timedelta(minutes=5))
    stale.update(state='delivery_uncertain', last_error='worker_interrupted')
    sent = 0
    for effect in DelegationEffect.objects.filter(state='pending').order_by('updated_at')[:limit]:
        sent += bool(send(effect.pk))
    return sent
