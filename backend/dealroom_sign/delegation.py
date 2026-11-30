"""Signing grants (PRD R9.2/R9.8, EDD sign-delegated-signing slice D1).

A principal, from their own verified board sign-in, lets another board user sign for them.
D1 only stores and shows grants: nothing here signs, sends mail or touches Sign.
Grant events are board-scoped (`GrantEvent`); they are never written to the organisation-wide
`dealroom.Activity`.
"""
import re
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
from .models import BoardStaffBinding, GrantEvent, SignatureRequest, SigningGrant, Workflow
from .requests import scoped_request

CROCKFORD = '0123456789ABCDEFGHJKMNPQRSTVWXYZ'
DEFAULT_TERM = timedelta(days=365)       # "12 months"
MAX_TERM = timedelta(days=366)
ENDED_REQUEST_STATES = {'done', 'cancelled', 'declined', 'failed', 'quarantined'}
SCOPE_LABELS = {'all': 'All requests', 'request': 'Only this request'}
DOC_TYPES = {'nda': 'NDA', 'order_form': 'Order form', 'contract': 'Contract', 'offer_letter': 'Offer letter', 'other': 'Other'}
SCOPED = ('doc_types', 'counterparties')          # D5: the grant lists what it covers
ALL_SCOPES = {'all', 'request', *SCOPED}
MAX_COUNTERPARTIES = 25
MAX_PRINCIPALS = 5
EMAIL = re.compile(r'[^@\s]+@[^@\s]+\.[^@\s]+')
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


def _sound(grant):
    """Both bindings enabled at the snapshot epochs and both Send users active staff (no write)."""
    bindings = {b.pk: b for b in BoardStaffBinding.objects.select_related('send_user').filter(
        pk__in=[grant.principal_id, grant.delegate_id])}
    principal, delegate = bindings.get(grant.principal_id), bindings.get(grant.delegate_id)
    return (principal is not None and delegate is not None
            and principal.board_id == delegate.board_id == grant.board_id
            and principal.authority_epoch == grant.principal_epoch
            and delegate.authority_epoch == grant.delegate_epoch
            and _usable(principal) and _usable(delegate))


def grant_is_live(grant, now=None):
    """The same predicate as `grant_is_valid`, but it never writes: the read-only lookup uses this one."""
    now = now or timezone.now()
    if grant.revoked_at or not _sound(grant) or now >= grant.expires_at:
        return False
    return not (grant.scope_kind == 'request' and not slot_is_open(grant.access, grant.request))


def grant_is_valid(grant, now=None):
    """EDD S3: unrevoked, unexpired, both bindings enabled at the snapshot epochs, both Send users active staff.

    The first check that sees a binding or user mismatch revokes the grant for good (`binding_changed`),
    so restoring the binding never revives it. Callers that run inside an error response will see this
    write rolled back; the next successful check repeats it.
    """
    now = now or timezone.now()
    if grant.revoked_at:
        return False
    if not _sound(grant):
        _void(grant, 'binding_changed', now)
        return False
    return grant_is_live(grant, now)


def status_of(grant, now=None):
    now = now or timezone.now()
    if grant.revoked_at:
        return 'revoked'
    if grant.scope_kind == 'request' and not slot_is_open(grant.access, grant.request):
        return 'ended'
    return 'expired' if now >= grant.expires_at else 'active'


def stored_scope(kind, scope):
    """The list a stored scope grants, or None. Strict: version 1, only the kind's own list, no repeats, every entry valid and
    in the canonical form `normalise_scope` writes. Anything else is damage and grants nothing."""
    if kind not in SCOPED or not isinstance(scope, dict) or type(scope.get('v')) is not int or scope['v'] != 1 \
            or any(k != kind and k in scope for k in SCOPED):          # `type(...) is int`: JSON true and 1.0 are not version 1
        return None
    values = scope.get(kind)
    if not isinstance(values, list) or not values or len(values) != len(set(map(str, values))):
        return None
    if kind == 'doc_types':
        ok = all(isinstance(v, str) and v in DOC_TYPES for v in values)
    else:
        ok = len(values) <= MAX_COUNTERPARTIES and all(isinstance(v, str) and v == v.strip().lower() and len(v) <= 254 and EMAIL.fullmatch(v) for v in values)
    return sorted(values) if ok else None


def grant_scope(grant):
    """(doc_types | None, counterparties | None) for display; None when the row is not that kind or is damaged."""
    return (stored_scope('doc_types', grant.scope) if grant.scope_kind == 'doc_types' else None,
            stored_scope('counterparties', grant.scope) if grant.scope_kind == 'counterparties' else None)


def scope_label(grant):
    types, parties = grant_scope(grant)
    if grant.scope_kind == 'doc_types':
        return 'Only these document types: ' + ', '.join(DOC_TYPES.get(t, t) for t in types) if types else 'Limited scope'
    if grant.scope_kind == 'counterparties':
        return 'Only these counterparties: ' + ', '.join(parties) if parties else 'Limited scope'
    return SCOPE_LABELS.get(grant.scope_kind, grant.scope_kind)


def scope_covers(kind, scope, doc_type, outside):
    """The one reading of a scoped grant. Fails closed: a damaged, incomplete or unknown scope covers nothing."""
    listed = stored_scope(kind, scope)
    if listed is None:
        return False
    if kind == 'doc_types':
        return bool(doc_type) and doc_type in listed
    return bool(outside) and set(outside) <= set(listed)


def board_emails(board):
    return {e.strip().lower() for e in BoardStaffBinding.objects.filter(board_id=board, enabled=True).values_list('signer_email', flat=True) if e}


def outside_of(board, emails):
    """Outside signers: the signing emails that are not an enabled board person."""
    return {e.strip().lower() for e in emails if isinstance(e, str) and e.strip()} - board_emails(board)


def request_facts(access):
    """The request's document type and outside signers, read fresh from the database (never from a cached row)."""
    if access.request_id is None:
        return None, set()
    row = SignatureRequest.objects.filter(pk=access.request_id).values_list('doc_type', 'board_id').first()
    recipients = Workflow.objects.filter(pk=access.workflow_id).values_list('recipients', flat=True).first() or []
    if row is None:
        return None, set()
    signing = [r.get('email', '') for r in recipients if isinstance(r, dict) and r.get('role', 'SIGNER') != 'CC']
    return row[0], outside_of(row[1], signing)


def grant_covers(grant, access, facts=None):
    """Does this grant reach this slot? Every path that offers, invites or uses a grant asks this and nothing else."""
    if grant.scope_kind == 'all':
        return True
    if grant.scope_kind == 'request':
        return grant.access_id == access.pk
    if grant.scope_kind in SCOPED:
        doc_type, outside = facts if facts is not None else request_facts(access)
        return scope_covers(grant.scope_kind, grant.scope, doc_type, outside)
    return False


def serialize(grant, now=None, valid=None):
    """Plain read. Pass `valid` from settle() so listing never writes in display order; with no `valid`
    (a single grant just written by this request) the check runs here."""
    grant_now = now or timezone.now()
    if valid is None:
        valid = grant_is_valid(grant, grant_now)
    out = {
        'id': str(grant.pk), 'public_id': grant.public_id, 'board': grant.board_id,
        'principal': _display(grant.principal), 'delegate': _display(grant.delegate),
        'scope_kind': grant.scope_kind, 'scope_label': scope_label(grant),
        'doc_types': grant_scope(grant)[0], 'counterparties': grant_scope(grant)[1],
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


def normalise_scope(scope_kind, doc_types=None, counterparties=None):
    """The scope lists of a create request, cleaned and sorted; a list that does not belong to the kind is refused."""
    if scope_kind not in ALL_SCOPES:
        raise GrantError('bad_request')
    lists = {'doc_types': doc_types, 'counterparties': counterparties}
    if any(v is not None for k, v in lists.items() if k != scope_kind):
        raise GrantError('bad_request')
    if scope_kind not in SCOPED:
        return {}
    values = lists[scope_kind]
    if not isinstance(values, list) or not values or not all(isinstance(v, str) for v in values):
        raise GrantError('bad_request')
    if scope_kind == 'doc_types':
        cleaned = {v.strip().lower() for v in values}
        if not cleaned <= set(DOC_TYPES):
            raise GrantError('bad_request')
    else:
        cleaned = {v.strip().lower() for v in values}
        if len(cleaned) > MAX_COUNTERPARTIES or not all(len(v) <= 254 and EMAIL.fullmatch(v) for v in cleaned):
            raise GrantError('bad_request')
    return {scope_kind: sorted(cleaned)}


def _same_request(existing, delegate, scope_kind, request_row, access, expires_at, notify, listed=None):
    """An idempotent replay must repeat the complete request, consent terms and scope lists included."""
    return (existing.delegate_id == delegate.pk and existing.scope_kind == scope_kind
            and all(existing.scope.get(k) == (listed or {}).get(k) for k in SCOPED)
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
                 request_row=None, access=None, doc_types=None, counterparties=None):
    """Create one grant for `principal` (always the verified context binding). Returns (grant, created)."""
    now = timezone.now()
    listed = normalise_scope(scope_kind, doc_types, counterparties)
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
            if not (dgt and _same_request(existing, dgt, scope_kind, request_row, access, expires_at, notify_principal, listed)):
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
        scope = {'v': 1, 'requested_expires_at': _terms(expires_at), **listed}
        try:
            with transaction.atomic():
                grant = _insert(me, delegate, via, scope_kind, scope, request_row, access, expires,
                                notify_principal, idempotency_key, now)
        except IntegrityError:
            existing = SigningGrant.objects.filter(principal=me, idempotency_key=idempotency_key).first()
            if existing and _same_request(existing, delegate, scope_kind, request_row, access, expires_at, notify_principal, listed):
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
        kept = {k: old.scope[k] for k in SCOPED if k in old.scope}            # a renewal never changes what the grant covers
        grant = _insert(me, delegate, via, old.scope_kind, {'v': 1, 'requested_expires_at': _terms(expires_at), **kept}, old.request, old.access, expires,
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
        facts = request_facts(access)
        for grant in grants:
            if (grant.principal.signer_email or '').strip().lower() == email and grant_covers(grant, access, facts):
                out.append({'signer_id': str(access.pk), 'principal': _display(grant.principal)['name'], 'grant': grant.public_id})
                break
    return out


# ---------------------------------------------------------------- D5: the read-only lookup and the sender's pick

def _name(binding):
    return _display(binding)['name']


def _first(name):
    return name.split()[0] if name else name


def out_of_scope_reason(principal, delegate, kinds, to_you=False):
    """\"Dan's grant to you doesn't cover this document type.\" The words follow what the live grants list."""
    what = ' or '.join(w for k, w in (('doc_types', 'this document type'), ('counterparties', 'these counterparties')) if k in kinds)
    return f"{_first(_name(principal))}'s grant to {'you' if to_you else _first(_name(delegate))} doesn't cover {what or 'this request'}."


def live_scoped_kinds(principal, delegate, now):
    """Kinds of the principal's live, valid scoped grants to this delegate. Pure reads."""
    grants = SigningGrant.objects.select_related('principal__send_user', 'delegate__send_user').filter(
        principal=principal, delegate=delegate, board_id=principal.board_id, revoked_at__isnull=True,
        expires_at__gt=now).exclude(scope_kind__in=('all', 'request'))        # anything narrower than `all`, even a kind this build does not know
    return {g.scope_kind for g in grants if grant_is_live(g, now)}


def pick_for(principal, delegate, doc_type, outside, now):
    """Can `delegate` sign for `principal` on a request with these facts? A pure read (no lazy revocation).

    -> {allowed, code, reason, grant?} with code ok | no_grant | revoked | expired | out_of_scope."""
    ever = SigningGrant.objects.filter(principal=principal, delegate=delegate, board_id=principal.board_id)
    live = [g for g in ever.select_related('principal__send_user', 'delegate__send_user').filter(
        revoked_at__isnull=True, expires_at__gt=now).exclude(scope_kind='request').order_by('-created_at', '-pk') if grant_is_live(g, now)]
    for grant in sorted(live, key=lambda g: g.scope_kind == 'all'):                   # scoped first; stable, so newest first within a rank
        if grant.scope_kind == 'all' or scope_covers(grant.scope_kind, grant.scope, doc_type, outside):
            return {'allowed': True, 'code': 'ok', 'reason': '', 'grant': grant}
    kinds = {g.scope_kind for g in live if g.scope_kind != 'all'}
    if kinds:
        return {'allowed': False, 'code': 'out_of_scope', 'reason': out_of_scope_reason(principal, delegate, kinds)}
    if ever.filter(revoked_at__isnull=False).exists() or ever.filter(expires_at__gt=now).exists():
        code = 'revoked'
    elif ever.exists():
        code = 'expired'
    else:
        code = 'no_grant'
    reason = {'no_grant': "{p} hasn't delegated to {d}.", 'revoked': "{p}'s authority for {d} was withdrawn.",
              'expired': "{p}'s authority for {d} has expired."}[code]
    return {'allowed': False, 'code': code, 'reason': reason.format(p=_first(_name(principal)), d=_first(_name(delegate)))}


def principal_bindings(board, emails):
    """{email: binding} for the emails that are exactly one enabled, usable board person; anyone else is not a principal."""
    out = {}
    for email in dict.fromkeys(e.strip().lower() for e in emails):
        rows = list(BoardStaffBinding.objects.select_related('send_user').filter(board_id=board, enabled=True, signer_email__iexact=email))
        if len(rows) == 1 and _usable(rows[0]):
            out[email] = rows[0]
    return out


def candidates(binding, data):
    """The agent's and the sender's read: who may sign for these principals on a request like this one.

    Names and public grant IDs only. It writes nothing (no grant, event, mail or lazy revocation)."""
    now = timezone.now()
    board, doc_type = binding.board_id, data.get('doc_type')
    outside = outside_of(board, data.get('counterparty_emails') or [])
    principals = principal_bindings(board, data['principal_emails'])
    out, picks = [], []
    logins = list(dict.fromkeys(l.strip().lower() for l in [data.get('delegate_login') or '', *(data.get('delegate_logins') or [])] if l and l.strip()))
    delegates = {b.login: b for b in BoardStaffBinding.objects.select_related('send_user').filter(board_id=board, login__in=logins, enabled=True)}
    for email, principal in principals.items():
        seen = set()
        grants = SigningGrant.objects.select_related('principal__send_user', 'delegate__send_user').filter(
            principal=principal, board_id=board, revoked_at__isnull=True, expires_at__gt=now).exclude(scope_kind='request')
        ranked = sorted(grants, key=lambda g: (g.scope_kind == 'all', -g.created_at.timestamp()))   # scoped first, newest first
        for grant in ranked:
            if grant.delegate_id in seen or not grant_is_live(grant, now):
                continue
            if grant.scope_kind == 'all' or scope_covers(grant.scope_kind, grant.scope, doc_type, outside):
                seen.add(grant.delegate_id)
                out.append({'principal': _name(principal), 'principal_email': email, 'delegate': _name(grant.delegate),
                            'delegate_login': grant.delegate.login, 'grant_public_id': grant.public_id,
                            'scope_label': scope_label(grant)})
        picks += [_pick_entry(principal, email, delegates.get(login), login, doc_type, outside, now) for login in logins]
    return {'candidates': out, **({'picks': picks} if logins else {})}


def _pick_entry(principal, email, delegate, login, doc_type, outside, now):
    if delegate is None or delegate.pk == principal.pk:
        verdict = {'allowed': False, 'code': 'no_grant', 'reason': f"{_first(_name(principal))} hasn't delegated to {login}."}
    else:
        verdict = pick_for(principal, delegate, doc_type, outside, now)
    entry = {'principal_email': email, 'delegate_login': login, **{k: verdict[k] for k in ('allowed', 'code', 'reason')}}
    if verdict.get('grant') is not None:
        entry['grant_public_id'] = verdict['grant'].public_id
    return entry


def check_designations(board, recipients, doc_type, designated):
    """Revalidate the sender's \"Becki signs for Dan\" picks against the request's real signers. None, or the first failure
    `{code, reason, principal_email, delegate_login}`. A designation grants nothing: signing decides again."""
    now = timezone.now()
    signing = {r.get('email', '').strip().lower() for r in recipients if r.get('role', 'SIGNER') != 'CC'}
    outside = outside_of(board, signing)
    seen = set()
    for item in designated or []:
        email, login = item['principal_email'].strip().lower(), item['delegate_login'].strip().lower()
        base = {'principal_email': email, 'delegate_login': login}
        if (email, login) in seen:
            return {'code': 'duplicate', 'reason': 'The same pick was made twice.', **base}
        seen.add((email, login))
        principal = principal_bindings(board, [email]).get(email)
        if principal is None or email not in signing:
            return {'code': 'not_a_signer', 'reason': f'{email} is not a board signer on this request.', **base}
        delegate = BoardStaffBinding.objects.select_related('send_user').filter(board_id=board, login=login, enabled=True).first()
        verdict = _pick_entry(principal, email, delegate, login, doc_type, outside, now)
        if not verdict['allowed']:
            return {'code': verdict['code'], 'reason': verdict['reason'], **base}
    return None
