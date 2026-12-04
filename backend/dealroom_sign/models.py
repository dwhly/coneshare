"""Local integration state only. Signing evidence remains authoritative in Sign."""
import uuid

from django.conf import settings
from django.db import models
from django.utils import timezone
from django_cryptography.fields import encrypt


class SignCredential(models.Model):
    owner = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    team_id = models.PositiveIntegerField()
    token = encrypt(models.TextField())
    enabled = models.BooleanField(default=True)
    updated_at = models.DateTimeField(auto_now=True)


class NdaPolicy(models.Model):
    room = models.OneToOneField('datarooms.Dataroom', on_delete=models.CASCADE)
    revision = models.UUIDField(default=uuid.uuid4, editable=False)
    source_version = models.ForeignKey('documents.DocumentVersion', on_delete=models.PROTECT)
    source_sha256 = models.CharField(max_length=64)
    # Explicit sender-selected fields; never infer a position on the document.
    fields = models.JSONField(default=list)
    enabled = models.BooleanField(default=True)
    updated_at = models.DateTimeField(auto_now=True)


class Workflow(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    room = models.ForeignKey('datarooms.Dataroom', on_delete=models.PROTECT)
    idempotency_key = models.CharField(max_length=200)
    request_sha256 = models.CharField(max_length=64)
    purpose = models.CharField(max_length=24)  # nda | room_document
    member_id = models.CharField(max_length=64, blank=True)
    member_email = models.EmailField(blank=True)
    policy_revision = models.CharField(max_length=64, blank=True)
    source_version = models.ForeignKey('documents.DocumentVersion', on_delete=models.PROTECT)
    source_sha256 = models.CharField(max_length=64)
    recipients = models.JSONField(default=list)  # never tokens
    title = models.CharField(max_length=255)
    external_id = models.CharField(max_length=255, unique=True)
    envelope_id = models.CharField(max_length=100, unique=True, null=True, blank=True)
    item_ids = models.JSONField(default=list)
    state = models.CharField(max_length=24, default='queued', db_index=True)
    source_status = models.CharField(max_length=32, blank=True)
    signer_projection = models.JSONField(default=list)
    signing_token = encrypt(models.TextField(blank=True))
    attempts = models.PositiveIntegerField(default=0)
    next_attempt_at = models.DateTimeField(default=timezone.now, db_index=True)
    lease_until = models.DateTimeField(null=True, blank=True)
    last_error = models.CharField(max_length=100, blank=True)  # safe code, not upstream body
    created_at = models.DateTimeField(auto_now_add=True)
    reconciled_at = models.DateTimeField(null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    # D3: Void commits this before the native cancel; the publication transaction rechecks it under the same lock.
    voided_at = models.DateTimeField(null=True, blank=True)
    # Go-live D1: stamped ONCE at a human release that creates this workflow (never by migration, retry or replay).
    external = models.BooleanField(default=False)
    external_epoch = models.PositiveBigIntegerField(null=True, blank=True)
    # The requester-copy address checked at release; completion composes from THIS, not from the owner's later account email.
    external_requester = models.EmailField(blank=True, default='')

    class Meta:
        constraints = [models.UniqueConstraint(fields=['owner', 'idempotency_key'], name='sign_command_idempotency')]


class ExecutedArtifact(models.Model):
    workflow = models.ForeignKey(Workflow, on_delete=models.PROTECT, related_name='artifacts')
    item_id = models.CharField(max_length=100)
    kind = models.CharField(max_length=24)
    sha256 = models.CharField(max_length=64)
    size = models.PositiveBigIntegerField()
    # RFC 3161 evidence for this file (D4): the token time and serial, null when no timestamp applies.
    tsa_time = models.DateTimeField(null=True, blank=True)
    tsa_serial = models.CharField(max_length=80, blank=True)
    version = models.OneToOneField('documents.DocumentVersion', on_delete=models.PROTECT)
    fetched_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['workflow', 'item_id', 'kind'], name='sign_immutable_artifact')]


class NdaAcceptance(models.Model):
    room = models.ForeignKey('datarooms.Dataroom', on_delete=models.PROTECT)
    member_id = models.CharField(max_length=64)
    member_email = models.EmailField()
    policy_revision = models.CharField(max_length=64)
    workflow = models.OneToOneField(Workflow, on_delete=models.PROTECT)
    accepted_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['room', 'member_id', 'policy_revision'], name='sign_nda_revision_acceptance')]


class ObservedSignEvent(models.Model):
    """Dedup keys for authoritative Sign audit facts, not webhook payloads."""
    workflow = models.ForeignKey(Workflow, on_delete=models.CASCADE)
    source_id = models.CharField(max_length=200)
    kind = models.CharField(max_length=100)
    occurred_at = models.DateTimeField(null=True, default=None)
    actor_email = models.EmailField(null=True, default=None)
    name = models.CharField(max_length=255, null=True, default=None)
    recipient_id = models.CharField(max_length=100, null=True, default=None)
    ip_address = models.GenericIPAddressField(null=True, default=None)
    user_agent = models.TextField(null=True, default=None)
    payload = models.JSONField(default=dict)
    schema_version = models.PositiveIntegerField(default=1)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['workflow', 'source_id', 'kind'], name='sign_observed_fact')]


class BoardStaffBinding(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    board_id = models.CharField(max_length=100)
    login = models.CharField(max_length=254)
    send_user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    signer_email = models.EmailField()
    enabled = models.BooleanField(default=True)
    role = models.CharField(max_length=16, choices=[('reader', 'Reader'), ('writer', 'Writer'), ('manager', 'Manager')])
    # Bumped by bindings.update_binding() whenever enabled/login/send_user/signer_email change.
    authority_epoch = models.PositiveBigIntegerField(default=1)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['board_id', 'login'], name='sign_board_login')]


class SignatureRequest(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    board_id = models.CharField(max_length=100)
    creator = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    collaborator_ids = models.JSONField(default=list)
    workflow = models.OneToOneField(Workflow, null=True, on_delete=models.PROTECT, related_name='signature_request')
    title = models.CharField(max_length=255)
    kind = models.CharField(max_length=16, default='unknown', choices=[('in', 'Incoming'), ('out', 'Outgoing'), ('std', 'Standard'), ('unknown', 'Unknown')])
    task_ref = models.JSONField(null=True, default=None)
    room = models.ForeignKey('datarooms.Dataroom', null=True, on_delete=models.PROTECT)
    source_context = models.JSONField(default=dict)
    revision = models.PositiveIntegerField(default=1)
    state = models.CharField(max_length=24)
    previous_request = models.ForeignKey('self', null=True, on_delete=models.PROTECT)
    created_at = models.DateTimeField(auto_now_add=True)
    audit_complete = models.BooleanField(default=False)
    audit_as_of = models.DateTimeField(null=True, default=None)
    # D3: request-wide, monotonic; bumped with every delegation decision and op state change.
    delegation_revision = models.PositiveBigIntegerField(default=0)
    # D5: set once by the human sender; null matches only `all` and `request` grants.
    doc_type = models.CharField(max_length=16, null=True, blank=True, default=None,
        choices=[('nda', 'NDA'), ('order_form', 'Order form'), ('contract', 'Contract'), ('offer_letter', 'Offer letter'), ('other', 'Other')])

    class Meta:
        indexes = [models.Index(fields=['board_id', 'state', 'created_at'], name='sign_request_board_state')]


class RequestArtifact(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    request = models.ForeignKey(SignatureRequest, on_delete=models.PROTECT, related_name='snapshots')
    kind = models.CharField(max_length=24)
    snapshot_id = models.CharField(max_length=64)
    item_id = models.CharField(max_length=100)
    version = models.ForeignKey('documents.DocumentVersion', on_delete=models.PROTECT)
    sha256 = models.CharField(max_length=64)
    size = models.PositiveBigIntegerField()
    as_of = models.DateTimeField(default=timezone.now)
    source_sha256 = models.CharField(max_length=64)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['request', 'kind', 'snapshot_id'], name='sign_request_snapshot')]


class SignerAccess(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    workflow = models.ForeignKey(Workflow, on_delete=models.PROTECT, related_name='signer_accesses')
    request = models.ForeignKey(SignatureRequest, null=True, on_delete=models.PROTECT)
    revision = models.CharField(max_length=64)
    native_recipient_id = models.CharField(max_length=100)
    native_token = encrypt(models.TextField())
    generation = models.PositiveBigIntegerField(default=1)
    capability_hash = models.CharField(max_length=64, unique=True)
    alternate_hash = models.CharField(max_length=64, unique=True)
    email = models.EmailField()
    name = models.CharField(max_length=200, blank=True)
    role = models.CharField(max_length=16, default='SIGNER')
    sender = models.JSONField(default=dict)
    sending_staff = models.JSONField(default=dict)
    context = models.JSONField(default=dict)
    required_auth = models.CharField(max_length=16, default='link')
    released_at = models.DateTimeField()
    signing_expires_at = models.DateTimeField()
    completed_at = models.DateTimeField(null=True)
    room_expires_at = models.DateTimeField(null=True)
    revoked_at = models.DateTimeField(null=True)
    revocation_reason = models.CharField(max_length=500, blank=True)
    invite_state = models.CharField(max_length=24, default='pending')
    # D3: set in the short transaction that checks the delegation fence, before any principal-session native POST.
    principal_write_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['workflow', 'revision', 'native_recipient_id'],
            name='sign_access_recipient_revision')]


class SignerSession(models.Model):
    session_hash = models.CharField(max_length=64, primary_key=True)
    access = models.ForeignKey(SignerAccess, on_delete=models.CASCADE, related_name='sessions')
    generation = models.PositiveBigIntegerField()
    issued_at = models.DateTimeField(default=timezone.now)
    expires_at = models.DateTimeField()
    idle_expires_at = models.DateTimeField()
    code_verified_at = models.DateTimeField(null=True)
    disclosure_hash = models.CharField(max_length=64, blank=True)
    consented_at = models.DateTimeField(null=True)


class SignerHandoff(models.Model):
    token_hash = models.CharField(max_length=64, primary_key=True)
    access = models.ForeignKey(SignerAccess, on_delete=models.CASCADE)
    generation = models.PositiveBigIntegerField()
    viewer_id = models.CharField(max_length=64)
    workflow = models.ForeignKey(Workflow, on_delete=models.CASCADE)
    revision = models.CharField(max_length=64)
    native_recipient_id = models.CharField(max_length=100)
    expires_at = models.DateTimeField()
    used_at = models.DateTimeField(null=True)


class SignerChallenge(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    access = models.ForeignKey(SignerAccess, on_delete=models.CASCADE)
    session = models.ForeignKey(SignerSession, on_delete=models.CASCADE)
    code_hash = models.CharField(max_length=64)
    expires_at = models.DateTimeField()
    attempts = models.PositiveSmallIntegerField(default=0)
    used_at = models.DateTimeField(null=True)
    sent_at = models.DateTimeField(default=timezone.now)


class CounterpartyEffect(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    access = models.ForeignKey(SignerAccess, on_delete=models.PROTECT, related_name='effects')
    kind = models.CharField(max_length=24)
    source_id = models.CharField(max_length=200)
    state = models.CharField(max_length=24, default='pending', db_index=True)
    message_id = models.CharField(max_length=254)
    payload_hash = models.CharField(max_length=64, blank=True)
    last_error = models.CharField(max_length=100, blank=True)
    delivery = models.CharField(max_length=16, blank=True)      # 'attached' | 'link_only': how the copy was composed (D4)
    # Go-live G2: delivery evidence recorded AT the attempt (never looked up from the current config).
    provider = models.CharField(max_length=16, blank=True)      # '' (SMTP/Mailpit) | 'gmail'
    provider_id = models.CharField(max_length=64, blank=True)   # Gmail message id returned by the relay
    provider_state = models.CharField(max_length=16, blank=True)  # accepted | bounced | unknown
    provider_detail = models.CharField(max_length=200, blank=True)
    provider_checked_at = models.DateTimeField(null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['access', 'kind', 'source_id'], name='sign_counterparty_effect')]


class SigningGrant(models.Model):
    """Authority a principal gives another board user (PRD R9). Immutable except revocation."""
    REVOCATION_FIELDS = frozenset({'revoked_at', 'revoked_login', 'revoked_reason'})
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    public_id = models.CharField(max_length=11, unique=True)  # DG- + 8 Crockford base32
    board_id = models.CharField(max_length=100)
    principal = models.ForeignKey(BoardStaffBinding, on_delete=models.PROTECT, related_name='grants_given')
    delegate = models.ForeignKey(BoardStaffBinding, on_delete=models.PROTECT, related_name='grants_received')
    principal_epoch = models.PositiveBigIntegerField()
    delegate_epoch = models.PositiveBigIntegerField()
    # D5 adds 'doc_types' and 'counterparties'; their lists live in `scope` (v:1) and are as immutable as the row.
    scope_kind = models.CharField(max_length=24, choices=[('all', 'All requests'), ('request', 'Only this request'),
                                                          ('doc_types', 'Only these document types'), ('counterparties', 'Only these counterparties')])
    scope = models.JSONField(default=dict)
    request = models.ForeignKey(SignatureRequest, null=True, blank=True, on_delete=models.PROTECT, related_name='+')
    access = models.ForeignKey(SignerAccess, null=True, blank=True, on_delete=models.PROTECT, related_name='+')
    notify_principal = models.BooleanField(default=True)
    created_at = models.DateTimeField(default=timezone.now)
    created_login = models.CharField(max_length=254)
    created_via = models.CharField(max_length=32)
    expires_at = models.DateTimeField()
    revoked_at = models.DateTimeField(null=True, blank=True)
    revoked_login = models.CharField(max_length=254, blank=True)
    revoked_reason = models.CharField(max_length=24, blank=True,
        choices=[('principal', 'Principal'), ('superseded', 'Superseded'), ('binding_changed', 'Binding changed')])
    supersedes = models.ForeignKey('self', null=True, blank=True, on_delete=models.PROTECT, related_name='successors')
    idempotency_key = models.CharField(max_length=200)

    class Meta:
        constraints = [
            models.CheckConstraint(condition=~models.Q(principal=models.F('delegate')), name='sign_grant_not_self'),
            models.UniqueConstraint(fields=['principal', 'idempotency_key'], name='sign_grant_idempotency'),
        ]
        indexes = [models.Index(fields=['board_id', 'created_at'], name='sign_grant_board_created')]

    def save(self, *args, **kwargs):
        if not self._state.adding:
            fields = kwargs.get('update_fields')
            if fields is None or not set(fields) <= self.REVOCATION_FIELDS:
                raise ValueError('Signing grants are immutable; only revocation may be written.')
        super().save(*args, **kwargs)


class GrantEvent(models.Model):
    """Board-scoped, append-only. Never written to the organisation-wide Activity."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    grant = models.ForeignKey(SigningGrant, on_delete=models.PROTECT, related_name='events')
    board_id = models.CharField(max_length=100)
    kind = models.CharField(max_length=16,
        choices=[('created', 'Created'), ('renewed', 'Renewed'), ('revoked', 'Revoked'), ('used', 'Used'), ('denied', 'Denied')])
    actor_login = models.CharField(max_length=254)
    via = models.CharField(max_length=32)
    at = models.DateTimeField(default=timezone.now)
    data = models.JSONField(default=dict)

    class Meta:
        indexes = [models.Index(fields=['board_id', 'at'], name='sign_grantevent_board_at')]


class DelegatedSigning(models.Model):
    """D3: the journal and fence of one sign-for operation. `decision` is written once and never overwritten."""
    ACTIVE = ('decided', 'staging', 'completing', 'fenced', 'paused', 'needs_review')
    STATES = [(s, s) for s in ('decided', 'staging', 'completing', 'signed', 'failed', 'fenced', 'paused', 'terminal', 'needs_review')]
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    access = models.ForeignKey(SignerAccess, on_delete=models.PROTECT, related_name='delegated_signings')
    grant = models.ForeignKey(SigningGrant, on_delete=models.PROTECT, related_name='signings')
    delegate = models.ForeignKey(BoardStaffBinding, on_delete=models.PROTECT, related_name='+')
    access_generation = models.PositiveBigIntegerField()
    state = models.CharField(max_length=16, choices=STATES, default='decided', db_index=True)
    plan = models.JSONField(default=dict)
    step = models.CharField(max_length=24, blank=True)
    mark_field_ids = models.JSONField(default=list)
    decision = models.JSONField(default=dict)
    review = models.JSONField(default=dict)
    client_ip = models.CharField(max_length=64, blank=True)
    client_ua = models.CharField(max_length=512, blank=True)
    idempotency_key = models.CharField(max_length=200)
    created_at = models.DateTimeField(default=timezone.now)
    dispatched_at = models.DateTimeField(null=True, blank=True)
    fenced_at = models.DateTimeField(null=True, blank=True)
    last_attempt_at = models.DateTimeField(null=True, blank=True, db_index=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    completion_audit_id = models.CharField(max_length=100, blank=True)
    completion_audit_at = models.CharField(max_length=40, blank=True)      # the audit row's own createdAt, ISO-8601 UTC
    resolution = models.JSONField(default=dict)                            # needs_review journal (amendment 1 §4.1)
    error = models.CharField(max_length=200, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['access'], condition=models.Q(state__in=('decided', 'staging', 'completing', 'fenced', 'paused', 'needs_review')),
                                    name='sign_delegated_one_active'),
            models.UniqueConstraint(fields=['access', 'idempotency_key'], name='sign_delegated_idempotency'),
        ]


class DelegationEvidence(models.Model):
    """D3: a bound Sign completion row, persisted before anything is applied (append-only; `applied_at` is the only
    later write). No foreign keys: the insert takes no lock on the Workflow or op row, so Resolve cannot delay it."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    op_id = models.UUIDField(db_index=True)
    audit_id = models.CharField(max_length=100)
    audit_at = models.CharField(max_length=40, blank=True)
    recorded_at = models.DateTimeField(default=timezone.now)
    applied_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['op_id', 'audit_id'], name='sign_delegation_evidence_once')]


class DelegationEffect(models.Model):
    """D3: grant- or signing-keyed mail, delivered by the same worker code as CounterpartyEffect."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    kind = models.CharField(max_length=32)
    target_email = models.EmailField()
    source_id = models.CharField(max_length=200)
    state = models.CharField(max_length=24, default='pending', db_index=True)
    message_id = models.CharField(max_length=254, blank=True)
    payload = models.JSONField(default=dict)
    last_error = models.CharField(max_length=100, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['kind', 'target_email', 'source_id'], name='sign_delegation_effect')]


class SignMailMode(models.Model):
    """The ONE authoritative outside-mail switch (singleton, pk=1). A missing row means `off`."""
    id = models.PositiveSmallIntegerField(primary_key=True, default=1)
    mode = models.CharField(max_length=8, default='off', choices=[('off', 'off'), ('pilot', 'pilot'), ('open', 'open')])
    pilot = models.JSONField(default=list)
    epoch = models.PositiveBigIntegerField(default=0)
    last_off_epoch = models.PositiveBigIntegerField(default=0)
    changed_by = models.CharField(max_length=200, blank=True)
    changed_at = models.DateTimeField(default=timezone.now)


class SignMailModeEvent(models.Model):
    """Append-only history of every mode change."""
    epoch = models.PositiveBigIntegerField(unique=True)
    mode = models.CharField(max_length=8)
    pilot = models.JSONField(default=list)
    changed_by = models.CharField(max_length=200)
    note = models.CharField(max_length=200, blank=True)
    at = models.DateTimeField(default=timezone.now)
