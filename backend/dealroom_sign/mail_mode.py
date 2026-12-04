"""Outside-mail switch (go-live EDD D1, owner amendment 2026-12-02): off | pilot | open.

One authoritative row in Send's DB. Env variables are never the mode. Changes are compare-and-set on `epoch`.
`off` is the default and the meaning of a missing row. Stamping and per-submission gating read this row only.
"""
import re

from django.db import transaction
from django.utils import timezone

from .models import SignMailMode, SignMailModeEvent

MODES = ('off', 'pilot', 'open')
ADDRESS = re.compile(r'^[^@\s<>",;]+@[^@\s<>",;]+\.[^@\s<>",;]+$')


class ModeRefused(Exception):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def read(lock=False):
    """(mode, pilot_set, epoch, last_off_epoch). A missing row is off at epoch 0."""
    query = SignMailMode.objects.select_for_update() if lock else SignMailMode.objects
    row = query.filter(pk=1).first()
    if row is None:
        return 'off', frozenset(), 0, 0
    return row.mode, frozenset(a.lower() for a in row.pilot), row.epoch, row.last_off_epoch


def normalise(addresses):
    out = sorted({a.strip().lower() for a in addresses or []})
    if any(not ADDRESS.match(a) for a in out):
        raise ModeRefused('pilot_address_invalid')
    return out


def set_mode(mode, *, allow=(), expect_epoch, by, note='', confirm_owner_go=''):
    """Compare-and-set. Raises ModeRefused on a stale epoch, an invalid pilot list or an unconfirmed `open`."""
    if mode not in MODES:
        raise ModeRefused('mode_invalid')
    allow = normalise(allow)
    if mode == 'pilot' and not allow:
        raise ModeRefused('pilot_requires_list')
    if mode != 'pilot' and allow:
        raise ModeRefused('allow_only_with_pilot')
    if mode == 'open' and not confirm_owner_go.strip():
        raise ModeRefused('open_requires_owner_confirmation')
    with transaction.atomic():
        row = SignMailMode.objects.select_for_update().filter(pk=1).first()
        if row is None:
            SignMailMode.objects.get_or_create(pk=1)       # concurrent creators converge on one row
            row = SignMailMode.objects.select_for_update().get(pk=1)
        if row.epoch != expect_epoch:
            raise ModeRefused('stale_epoch')
        row.epoch += 1
        row.mode, row.pilot, row.changed_by, row.changed_at = mode, allow, by[:200], timezone.now()
        if mode == 'off':
            row.last_off_epoch = row.epoch
        row.save()
        SignMailModeEvent.objects.create(epoch=row.epoch, mode=mode, pilot=allow, changed_by=by[:200],
                                         note=(note or confirm_owner_go)[:200])
        return row


def restricting(new_mode, new_allow, current_mode, current_pilot):
    """True when the change can only narrow what may be sent (the tool stops the dispatcher first)."""
    if new_mode == 'off':
        return current_mode != 'off'
    if new_mode == 'pilot':
        return current_mode == 'open' or (current_mode == 'pilot' and not set(new_allow) >= set(current_pilot))
    return False


def stamp_for_release(*, human, purpose, destinations):
    """-> (external, epoch). Called inside the release transaction that creates a NEW workflow.

    Only a human release of a standalone (non-NDA) request, while the mode is pilot/open, is external. In `pilot`
    every intended destination must be on the list, else the release is refused.
    """
    if not human or purpose == 'nda':
        return False, None
    mode, pilot, epoch, _ = read(lock=True)
    if mode == 'off':
        return False, None
    if mode == 'pilot':
        bad = sorted({d.strip().lower() for d in destinations if d} - pilot)
        if bad:
            raise ModeRefused('release_destination_not_allowlisted')
    return True, epoch


def snapshot_gate(*, stamp_epoch, recipient):
    """ONE read of the mode row -> (hold, epoch). hold is '' when allowed, else the hold code.

    The decision and the epoch it was made under come from the same snapshot, and that exact epoch is what the relay
    receives, so a submission authorised before a restriction can never carry a later epoch.
    """
    mode, pilot, epoch, last_off = read()
    if mode == 'off':
        return 'external_mail_off', epoch
    if stamp_epoch is None or stamp_epoch <= last_off:
        return 'stamped_before_off', epoch
    if mode == 'pilot' and recipient.strip().lower() not in pilot:
        return 'mail_recipient_not_allowlisted', epoch
    return '', epoch


def gate(*, stamp_epoch, recipient):
    return snapshot_gate(stamp_epoch=stamp_epoch, recipient=recipient)[0]
