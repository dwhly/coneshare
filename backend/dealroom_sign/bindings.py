"""The only writer of BoardStaffBinding authority fields.

Every change that can alter who a binding is (enabled, login, Send user, signer email) bumps
`authority_epoch` and voids every grant to or from that binding in the same transaction, so a
disable -> re-enable or remap -> restore never revives authority (EDD sign-delegated-signing, S3).
"""
from django.db import transaction
from django.db.models import F, Q
from django.utils import timezone

from .models import BoardStaffBinding, GrantEvent, SigningGrant

EPOCH_FIELDS = frozenset({'enabled', 'login', 'send_user_id', 'signer_email'})
PLAIN_FIELDS = frozenset({'role'})
SYSTEM_ACTOR = ('system', 'binding')


def create_binding(board_id, login, **fields):
    """Plain create for a new binding; epoch starts at 1."""
    if 'send_user' in fields:
        fields['send_user_id'] = fields.pop('send_user').pk
    return BoardStaffBinding.objects.create(board_id=board_id, login=login, **fields)


def void_grants(binding_ids, *, reason='binding_changed', actor=SYSTEM_ACTOR, now=None):
    """Revoke every unrevoked grant touching these bindings and write the event for each."""
    now = now or timezone.now()
    rows = list(SigningGrant.objects.filter(Q(principal_id__in=binding_ids) | Q(delegate_id__in=binding_ids),
        revoked_at__isnull=True).order_by('pk').select_for_update())
    for grant in rows:
        updated = SigningGrant.objects.filter(pk=grant.pk, revoked_at__isnull=True).update(
            revoked_at=now, revoked_login=actor[0], revoked_reason=reason)
        if updated:
            GrantEvent.objects.create(grant=grant, board_id=grant.board_id, kind='revoked',
                actor_login=actor[0], via=actor[1], at=now, data={'reason': reason})
    return len(rows)


def lock_board_bindings(board_id):
    """Take every binding lock of a board up front, in primary-key order. Writers that touch several bindings
    (the importer) call this first so they agree with grant writers on one lock order: bindings, then grants."""
    return list(BoardStaffBinding.objects.filter(board_id=board_id).order_by('pk').select_for_update())


def lock_board_grants(board_id):
    """After lock_board_bindings: lock every live grant of the board in one ordered statement, so the per-binding
    voids that follow run on rows already held and cannot interleave with another transaction's pk-ordered pass."""
    return list(SigningGrant.objects.filter(board_id=board_id, revoked_at__isnull=True).order_by('pk').select_for_update())


def update_binding(board_id, login, /, **changes):
    changes = dict(changes)
    if 'send_user' in changes:
        changes['send_user_id'] = changes.pop('send_user').pk
    unknown = set(changes) - EPOCH_FIELDS - PLAIN_FIELDS
    if unknown:
        raise ValueError(f'Unsupported binding change: {sorted(unknown)}')
    with transaction.atomic():
        binding = BoardStaffBinding.objects.filter(board_id=board_id, login=login).select_for_update().get()
        changed = {k: v for k, v in changes.items() if getattr(binding, k) != v}
        if not changed:
            return binding
        update = dict(changed)
        authority = bool(set(changed) & EPOCH_FIELDS)
        if authority:
            update['authority_epoch'] = F('authority_epoch') + 1
        BoardStaffBinding.objects.filter(pk=binding.pk).update(**update)
        if authority:
            void_grants([binding.pk])
        binding.refresh_from_db()
        return binding
