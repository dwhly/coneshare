"""Signing grants (PRD R9.2/R9.8, EDD sign-delegated-signing slice D1).

A principal, from their own verified board sign-in, lets another board user sign for them.
D1 only stores and shows grants: nothing here signs, sends mail or touches Sign.
Grant events are board-scoped (`GrantEvent`); they are never written to the organisation-wide
`dealroom.Activity`.
"""
import secrets
from datetime import timedelta, timezone as dt_timezone

from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone
from rest_framework import status
from rest_framework.exceptions import APIException, NotFound, PermissionDenied

from .board_auth import HUMAN_VIAS
from .counterparty import access_state
from .models import BoardStaffBinding, GrantEvent, SigningGrant
from .requests import scoped_request

CROCKFORD = '0123456789ABCDEFGHJKMNPQRSTVWXYZ'
DEFAULT_TERM = timedelta(days=365)       # "12 months"
MAX_TERM = timedelta(days=366)
ENDED_REQUEST_STATES = {'done', 'cancelled', 'declined', 'failed', 'quarantined'}
SCOPE_LABELS = {'all': 'All requests', 'request': 'Only this request'}
D1_SCOPES = {'all', 'request'}
LATER_SCOPES = {'doc_types', 'counterparties'}
AUDIT_LIMIT = 500


class GrantError(APIException):
    """422 with the `{code, reason}` body the board passes through."""
    status_code = status.HTTP_422_UNPROCESSABLE_ENTITY

    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


def require_human_board(request):
    """Grant routes accept only a verified human board context; never JWT, API keys, service or dev."""
    binding = getattr(request, 'board_binding', None)
    context = getattr(request, 'board_context', None)
    if not binding or not context or not binding.enabled or context.get('via') not in HUMAN_VIAS:
        raise PermissionDenied('forbidden')
    return binding


def new_public_id():
    return 'DG-' + ''.join(secrets.choice(CROCKFORD) for _ in range(8))


def _display(binding):
    user = binding.send_user
    return {'login': binding.login, 'name': (getattr(user, 'name', '') or '').strip() or binding.login}


def _event(grant, kind, actor_login, via, data=None, at=None):
    return GrantEvent.objects.create(grant=grant, board_id=grant.board_id, kind=kind, actor_login=actor_login,
                                     via=via, at=at or timezone.now(), data=data or {})


def slot_is_open(access, request_row):
    """The one liveness rule for a one-off's slot: the signing link is still usable (not signed, withdrawn,
    expired, superseded by a newer revision or declined) and the request has not ended."""
    return bool(access is not None and request_row is not None and request_row.state not in ENDED_REQUEST_STATES
                and access_state(access) == 'welcome')


def _usable(binding):
    user = binding.send_user
    return bool(binding.enabled and user.is_active and user.is_staff)


def _void(grant, reason, now, actor=('system', 'binding')):
    """Permanent revocation; returns True if this call revoked it."""
    updated = SigningGrant.objects.filter(pk=grant.pk, revoked_at__isnull=True).update(
        revoked_at=now, revoked_login=actor[0], revoked_reason=reason)
    grant.revoked_at, grant.revoked_login, grant.revoked_reason = now, actor[0], reason
    if updated:
        _event(grant, 'revoked', actor[0], actor[1], {'reason': reason}, now)
    return bool(updated)


def grant_is_valid(grant, now=None):
    """EDD S3: unrevoked, unexpired, both bindings enabled at the snapshot epochs, both Send users active staff.

    The first check that sees a binding or user mismatch revokes the grant for good (`binding_changed`),
    so restoring the binding never revives it. Callers that run inside an error response will see this
    write rolled back; the next successful check repeats it.
    """
    now = now or timezone.now()
    if grant.revoked_at:
        return False
    bindings = {b.pk: b for b in BoardStaffBinding.objects.select_related('send_user').filter(
        pk__in=[grant.principal_id, grant.delegate_id])}
    principal, delegate = bindings.get(grant.principal_id), bindings.get(grant.delegate_id)
    sound = (principal is not None and delegate is not None
             and principal.board_id == delegate.board_id == grant.board_id
             and principal.authority_epoch == grant.principal_epoch
             and delegate.authority_epoch == grant.delegate_epoch
             and _usable(principal) and _usable(delegate))
    if not sound:
        _void(grant, 'binding_changed', now)
        return False
    if now >= grant.expires_at:
        return False
    if grant.scope_kind == 'request' and not slot_is_open(grant.access, grant.request):
        return False
    return True


def status_of(grant, now=None):
    now = now or timezone.now()
    if grant.revoked_at:
        return 'revoked'
    if grant.scope_kind == 'request' and not slot_is_open(grant.access, grant.request):
        return 'ended'
    return 'expired' if now >= grant.expires_at else 'active'


def serialize(grant, now=None, valid=None):
    """Plain read. Pass `valid` from settle() so listing never writes in display order; with no `valid`
    (a single grant just written by this request) the check runs here."""
    grant_now = now or timezone.now()
    if valid is None:
        valid = grant_is_valid(grant, grant_now)
    out = {
        'id': str(grant.pk), 'public_id': grant.public_id, 'board': grant.board_id,
        'principal': _display(grant.principal), 'delegate': _display(grant.delegate),
        'scope_kind': grant.scope_kind, 'scope_label': SCOPE_LABELS.get(grant.scope_kind, grant.scope_kind),
        'request_id': str(grant.request_id) if grant.request_id else None,
        'signer_id': str(grant.access_id) if grant.access_id else None,
        'request_title': grant.request.title if grant.request_id else None,
        'notify_principal': grant.notify_principal,
        'created_at': grant.created_at, 'expires_at': grant.expires_at,
        'status': status_of(grant, grant_now), 'valid': valid,
        'revoked_at': grant.revoked_at, 'revoked_reason': grant.revoked_reason or None,
        'supersedes': grant.supersedes.public_id if grant.supersedes_id else None,
    }
    return out


def _resolve_expiry(expires_at, now):
    if expires_at is None:
        return now + DEFAULT_TERM
    if expires_at <= now:
        raise GrantError('expiry_in_past')
    if expires_at > now + MAX_TERM:
        raise GrantError('expiry_too_long')
    return expires_at


def _lock(*pks):
    # One global lock order: bindings by primary key first, grants afterwards (bindings.update_binding agrees).
    # of=('self',): lock the binding rows only, never the joined Send user rows (two boards can share a user).
    rows = BoardStaffBinding.objects.select_related('send_user').filter(pk__in=pks).order_by('pk') \
        .select_for_update(of=('self',))
    return {b.pk: b for b in rows}


def _terms(expires_at):
    """The requested expiry exactly as asked (None = the default), normalised to UTC for comparison."""
    return expires_at.astimezone(dt_timezone.utc).isoformat() if expires_at else None


def _same_request(existing, delegate, scope_kind, request_row, access, expires_at, notify):
    """An idempotent replay must repeat the complete request, consent terms included."""
    return (existing.delegate_id == delegate.pk and existing.scope_kind == scope_kind
            and existing.request_id == (request_row.pk if request_row else None)
            and existing.access_id == (access.pk if access else None)
            and existing.notify_principal == notify
            and existing.scope.get('requested_expires_at') == _terms(expires_at))


def resolve_one_off(request, principal, request_id, signer_id):
    """IDs resolve through scoped_request and that request's own slots; anything foreign is 404."""
    row = scoped_request(request, request_id)
    access = row.workflow.signer_accesses.filter(pk=signer_id).first()
    if access is None:
        raise NotFound('not_found')
    if (access.email or '').strip().lower() != (principal.signer_email or '').strip().lower():
        raise GrantError('not_your_slot')
    if not slot_is_open(access, row):
        raise GrantError('slot_closed')
    return row, access


def own_slot(request, row, human):
    """The caller's own open signer slot on this request, so the board can offer "Let … sign this one".

    Only a verified human board context ever sees an id, and only for the slot whose email is the
    caller's own binding email; other signers' slot ids are never exposed."""
    binding = getattr(request, 'board_binding', None)
    if not human or binding is None or row.state in ENDED_REQUEST_STATES:
        return None
    mine = (binding.signer_email or '').strip().lower()
    access = next((a for a in row.workflow.signer_accesses.all()
                   if (a.email or '').strip().lower() == mine and slot_is_open(a, row)), None)
    return {'signer_id': str(access.pk), 'email': access.email} if access and mine else None


def create_grant(principal, *, via, delegate_login, scope_kind, expires_at, notify_principal, idempotency_key,
                 request_row=None, access=None):
    """Create one grant for `principal` (always the verified context binding). Returns (grant, created)."""
    now = timezone.now()
    if scope_kind not in D1_SCOPES:
        raise GrantError('unsupported_scope' if scope_kind in LATER_SCOPES else 'bad_request')
    delegate_login = (delegate_login or '').strip().lower()
    with transaction.atomic():
        dgt = BoardStaffBinding.objects.filter(board_id=principal.board_id, login=delegate_login).first()
        locked = _lock(principal.pk, *([dgt.pk] if dgt else []))
        me = locked.get(principal.pk)
        if me is None or not _usable(me):
            raise PermissionDenied('forbidden')
        # The caller was authenticated before this lock. If the binding changed in between (epoch, login, Send
        # user), that authentication is stale: a grant must never snapshot an identity nobody signed in as.
        if (me.authority_epoch, me.login, me.send_user_id) != (principal.authority_epoch, principal.login, principal.send_user_id):
            raise PermissionDenied('forbidden')
        if access is not None:                                  # one-off ownership and liveness, under the lock
            if (access.email or '').strip().lower() != (me.signer_email or '').strip().lower():
                raise GrantError('not_your_slot')
            if not slot_is_open(access, request_row):
                raise GrantError('slot_closed')
        if dgt is not None:                                     # the delegate is looked up before the lock: recheck it
            locked_delegate = locked.get(dgt.pk)
            if locked_delegate is None or locked_delegate.login != dgt.login:
                raise GrantError('delegate_not_on_board')
            if (locked_delegate.send_user_id, locked_delegate.authority_epoch) != (dgt.send_user_id, dgt.authority_epoch):
                raise GrantError('delegate_disabled')
        existing = SigningGrant.objects.filter(principal=me, idempotency_key=idempotency_key).first()
        if existing:
            if not (dgt and _same_request(existing, dgt, scope_kind, request_row, access, expires_at, notify_principal)):
                raise GrantError('idempotency_conflict')
            return existing, False
        if delegate_login == me.login or (dgt and dgt.pk == me.pk):
            raise GrantError('self')
        if dgt is None:
            raise GrantError('delegate_not_on_board')
        delegate = locked[dgt.pk]
        if not _usable(delegate):
            raise GrantError('delegate_disabled')
        expires = _resolve_expiry(expires_at, now)
        if access is not None:
            expires = min(expires, access.signing_expires_at)        # a one-off never outlives its slot
        scope = {'v': 1, 'requested_expires_at': _terms(expires_at)}
        try:
            with transaction.atomic():
                grant = _insert(me, delegate, via, scope_kind, scope, request_row, access, expires,
                                notify_principal, idempotency_key, now)
        except IntegrityError:
            existing = SigningGrant.objects.filter(principal=me, idempotency_key=idempotency_key).first()
            if existing and _same_request(existing, delegate, scope_kind, request_row, access, expires_at, notify_principal):
                return existing, False
            raise
        _event(grant, 'created', me.login, via, {'delegate': delegate.login, 'scope_kind': scope_kind,
               'expires_at': expires.isoformat(), 'request_id': str(request_row.pk) if request_row else None}, now)
        return grant, True


def _insert(principal, delegate, via, scope_kind, scope, request_row, access, expires, notify, key, now, supersedes=None):
    for _ in range(8):
        public_id = new_public_id()
        if SigningGrant.objects.filter(public_id=public_id).exists():
            continue
        return SigningGrant.objects.create(
            public_id=public_id, board_id=principal.board_id, principal=principal, delegate=delegate,
            principal_epoch=principal.authority_epoch, delegate_epoch=delegate.authority_epoch,
            scope_kind=scope_kind, scope=scope, request=request_row, access=access, notify_principal=notify,
            created_at=now, created_login=principal.login, created_via=via, expires_at=expires,
            supersedes=supersedes, idempotency_key=key)
    raise GrantError('bad_request')


def _own_grant(principal, grant_id, *, lock_bindings=False, lock=True):
    """The principal's own grant, locked. With `lock_bindings`, both bindings are locked first (pk order)
    so every writer takes bindings before grants. The grant lock covers only the grant row: a FOR UPDATE
    over the nullable request/access joins is rejected by PostgreSQL."""
    try:
        probe = SigningGrant.objects.only('pk', 'principal_id', 'delegate_id').get(
            pk=grant_id, principal_id=principal.pk, board_id=principal.board_id)
    except (SigningGrant.DoesNotExist, DjangoValidationError, ValueError, TypeError):
        raise NotFound('not_found')
    if lock_bindings:
        _lock(probe.principal_id, probe.delegate_id)
    if not lock:
        return probe
    return SigningGrant.objects.select_related('principal__send_user', 'delegate__send_user', 'request', 'access',
        'supersedes').filter(pk=probe.pk).select_for_update(of=('self',)).get()


def _chain_ids(grant_id):
    ids, head = [grant_id], grant_id
    while True:
        nxt = SigningGrant.objects.filter(supersedes_id=head).values_list('pk', flat=True).first()
        if nxt is None:
            return ids
        ids.append(nxt)
        head = nxt


def revoke_grant(principal, grant_id, *, via):
    """Only the grant's principal; idempotent. Anyone else gets 404.

    A renewed grant is superseded, so revoking it revokes the authority it became. A renewal needs the grant's
    two binding locks, so taking them first (pk order, as renew does) freezes the chain; the whole chain is then
    locked once, in primary-key order (the order bindings.void_grants uses), and every live row is revoked."""
    with transaction.atomic():
        probe = _own_grant(principal, grant_id, lock_bindings=True, lock=False)
        ids = _chain_ids(probe.pk)
        rows = {g.pk: g for g in SigningGrant.objects.select_related('principal__send_user', 'delegate__send_user',
            'request', 'access', 'supersedes').filter(pk__in=ids).order_by('pk').select_for_update(of=('self',))}
        now = timezone.now()
        for pk in ids:
            if not rows[pk].revoked_at:
                _void(rows[pk], 'principal', now, actor=(principal.login, via))
        return rows[ids[-1]]


def renew_grant(principal, grant_id, *, via, expires_at=None, idempotency_key=None):
    """A new row; the old one is revoked `superseded` in the same transaction. Returns (grant, created)."""
    with transaction.atomic():
        old = _own_grant(principal, grant_id, lock_bindings=True)
        successor = SigningGrant.objects.filter(supersedes=old).first()
        if successor:
            same = (successor.scope.get('requested_expires_at') == _terms(expires_at)
                    and (idempotency_key is None or successor.idempotency_key == idempotency_key))
            if not same:
                raise GrantError('idempotency_conflict')
            return successor, False
        now = timezone.now()
        if old.revoked_at:
            raise GrantError('not_renewable')
        # Observing a changed binding or user voids the grant for good. That write must commit, so this is
        # answered with the (now revoked) grant and a 200, never an error: Dealroom rolls back error responses.
        if not grant_is_valid(old, now) and old.revoked_at:
            return old, False
        me, delegate = old.principal, old.delegate
        if not _usable(me) or not _usable(delegate):
            raise PermissionDenied('forbidden')
        if old.scope_kind == 'request' and status_of(old, now) == 'ended':
            raise GrantError('not_renewable')
        expires = _resolve_expiry(expires_at, now)
        if old.access is not None:
            expires = min(expires, old.access.signing_expires_at)
        key = idempotency_key or f'renew:{old.public_id}'
        if SigningGrant.objects.filter(principal=me, idempotency_key=key).exists():
            raise GrantError('idempotency_conflict')
        _void(old, 'superseded', now, actor=(me.login, via))
        grant = _insert(me, delegate, via, old.scope_kind, {'v': 1, 'requested_expires_at': _terms(expires_at)}, old.request, old.access, expires,
                        old.notify_principal, key, now, supersedes=old)
        _event(grant, 'renewed', me.login, via, {'supersedes': old.public_id, 'expires_at': expires.isoformat()}, now)
        return grant, True


def settle(grants):
    """Run the validity check over a list of grants in primary-key order, so lazy invalidation writes take their
    row locks in the same order as bindings.void_grants (one order, no deadlock between a read and an offboarding)."""
    now = timezone.now()
    return {grant.pk: grant_is_valid(grant, now) for grant in sorted(grants, key=lambda g: g.pk)}


def own_grants(binding):
    """Grants the caller gave and received (never superseded rows), newest first."""
    base = SigningGrant.objects.select_related('principal__send_user', 'delegate__send_user', 'request', 'supersedes') \
        .filter(board_id=binding.board_id).exclude(revoked_reason='superseded').order_by('-created_at', '-pk')
    given, received = list(base.filter(principal=binding)), list(base.filter(delegate=binding))
    valid = settle(given + received)                    # one pass over both lists, in global primary-key order
    now = timezone.now()
    return ([serialize(g, now, valid[g.pk]) for g in given], [serialize(g, now, valid[g.pk]) for g in received])


def audit_rows(request, board):
    """The caller's own rows as principal or delegate; every row of the board for a manager binding."""
    binding = request.board_binding
    manager = binding.role == 'manager'
    now = timezone.now()
    grants = SigningGrant.objects.select_related('principal__send_user', 'delegate__send_user', 'request', 'supersedes') \
        .filter(board_id=board)
    if not manager:
        grants = grants.filter(Q(principal=binding) | Q(delegate=binding))
    grants = list(grants.order_by('-created_at', '-pk')[:AUDIT_LIMIT])
    valid = settle(grants)
    events = list(GrantEvent.objects.select_related('grant').filter(board_id=board, grant__in=grants)
                  .order_by('-at', '-pk')[:AUDIT_LIMIT])
    return {'scope': 'board' if manager else 'own', 'board': board,
            'grants': [serialize(g, now, valid[g.pk]) for g in grants],
            'events': [{'id': str(e.pk), 'grant': e.grant.public_id, 'board': e.board_id, 'kind': e.kind,
                        'actor_login': e.actor_login, 'via': e.via, 'at': e.at, 'data': e.data} for e in events],
            'delegated_signings': _signings(board, binding, manager)}


def _signings(board, binding, manager):
    from .sign_for import signing_rows
    return signing_rows(board, binding, manager)


def signable_slots(request, row, human):
    """Open slots on this request the caller may sign for (a valid-looking grant, nothing written): the board
    shows \"Sign for Dan\" for these. Send re-decides everything at sign time; this is only an offer."""
    binding = getattr(request, 'board_binding', None)
    if not human or binding is None or row.state in ENDED_REQUEST_STATES:
        return []
    now = timezone.now()
    grants = list(SigningGrant.objects.select_related('principal__send_user').filter(
        delegate=binding, board_id=row.board_id, revoked_at__isnull=True, expires_at__gt=now))
    if not grants:
        return []
    out = []
    for access in row.workflow.signer_accesses.all():
        if not slot_is_open(access, row):
            continue
        email = (access.email or '').strip().lower()
        for grant in grants:
            if (grant.principal.signer_email or '').strip().lower() == email and (grant.scope_kind == 'all' or grant.access_id == access.pk):
                out.append({'signer_id': str(access.pk), 'principal': _display(grant.principal)['name'], 'grant': grant.public_id})
                break
    return out
