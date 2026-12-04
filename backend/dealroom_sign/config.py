"""Board configuration parsing shared by Send and the signing deployment."""
import json
import re

from django.core.exceptions import ImproperlyConfigured


def parse_board_sign_boards(raw):
    """Require an explicit list for each board's owner, room, and team scope."""
    try:
        boards = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ImproperlyConfigured('BOARD_SIGN_BOARDS must be valid JSON.') from exc

    if not isinstance(boards, dict):
        raise ImproperlyConfigured('BOARD_SIGN_BOARDS must be a JSON object.')

    for board, config in boards.items():
        if not isinstance(config, dict):
            raise ImproperlyConfigured(
                f'BOARD_SIGN_BOARDS[{board!r}] must be an object.'
            )
        for field in ('owner_ids', 'room_ids', 'team_ids'):
            if not isinstance(config.get(field), list):
                raise ImproperlyConfigured(
                    f'BOARD_SIGN_BOARDS[{board!r}].{field} must be a list.'
                )
    return boards


_DIGEST = re.compile(r'sha256:[0-9a-f]{64}')
_RECORD_KEYS = {'include_signing_certificate': bool, 'playwright_pdf': bool, 'tested_image_digest': str}


def parse_image_digest(raw):
    """The running Sign image's digest (`sha256:<64 lower-case hex>`), set by the deployment; empty when not provisioned."""
    if raw and not _DIGEST.fullmatch(raw):
        raise ImproperlyConfigured('SIGN_IMAGE_DIGEST must be empty or sha256:<64 lower-case hex>.')
    return raw or ''


def parse_delegation_certificate(raw):
    """The delegation provisioning record (EDD amendment 1): exactly the three keys, with the Sign image digest that passed
    `test_sign_for_lifecycle_against_pinned_image`. Absent or empty means not provisioned ({}: every slot not delegable)."""
    if not raw or not raw.strip():
        return {}
    def unique(pairs):
        if len({k for k, _ in pairs}) != len(pairs):
            raise ImproperlyConfigured('SIGN_DELEGATION_CERTIFICATE must not repeat a key.')
        return dict(pairs)
    try:
        record = json.loads(raw, object_pairs_hook=unique)
    except json.JSONDecodeError as exc:
        raise ImproperlyConfigured('SIGN_DELEGATION_CERTIFICATE must be valid JSON.') from exc
    if not isinstance(record, dict) or set(record) != set(_RECORD_KEYS) or any(
            type(record[k]) is not t for k, t in _RECORD_KEYS.items()):
        raise ImproperlyConfigured('SIGN_DELEGATION_CERTIFICATE must be an object with exactly include_signing_certificate '
                                   '(boolean), playwright_pdf (boolean) and tested_image_digest.')
    if not _DIGEST.fullmatch(record['tested_image_digest']):
        raise ImproperlyConfigured('SIGN_DELEGATION_CERTIFICATE.tested_image_digest must be sha256:<64 lower-case hex>.')
    return record
