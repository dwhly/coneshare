"""Delivery truth: Sign's per-signer sendStatus and the email resend flag reach the board API.
Incident 2026-11-29: Recipient.sendStatus stayed NOT_SENT while the board showed the request as sent."""
import pytest
from django.utils import timezone

from dealroom_sign.models import ObservedSignEvent
from dealroom_sign.tests.test_product_reads import PREFIX, base, get, no_remote_network, product, remote  # noqa: F401
from dealroom_sign.workflows import reconcile

pytestmark = pytest.mark.django_db


def reconciled(base, **recipient):
    client = remote(base)
    client.get.return_value['recipients'][0].update(token='', **recipient)
    reconcile(base.work, client, client.get.return_value)
    base.work.refresh_from_db()


@pytest.mark.parametrize('value', ['NOT_SENT', 'SENT'])
def test_reconcile_keeps_documenso_send_status_in_projection(base, value):
    reconciled(base, sendStatus=value)
    assert base.work.signer_projection[0]['sendStatus'] == value


@pytest.mark.parametrize('value', ['NOT_SENT', 'SENT'])
def test_people_expose_send_status_beside_sent_at(base, value):
    req, _ = product(base)
    base.work.signer_projection[0].update(sendStatus=value, sentAt='2026-11-29T10:00:00Z')
    base.work.save()
    person = get(PREFIX + f'/requests/{req.pk}').data['people'][0]
    assert person['send_status'] == value and person['sent_at'] == '2026-11-29T10:00:00Z'


def test_people_send_status_is_none_when_sign_omits_it(base):
    req, _ = product(base)
    assert get(PREFIX + f'/requests/{req.pk}').data['people'][0]['send_status'] is None


def test_activity_flags_resent_email_but_not_the_invitation(base):
    req, _ = product(base)
    at = timezone.now()
    for sid, resend in (('mail-first', False), ('mail-again', True)):
        ObservedSignEvent.objects.create(workflow=base.work, source_id=sid, kind='native_email.alert', occurred_at=at,
            recipient_id='12', payload={'type': 'EMAIL_SENT', 'data': {'emailType': 'SIGNING_REQUEST', 'isResending': resend}})
    events = {e['id']: e for e in get(PREFIX + f'/requests/{req.pk}').data['activity']}
    assert events['mail-first']['is_resend'] is False
    assert events['mail-again']['is_resend'] is True


def test_activity_is_resend_is_none_when_sign_omits_flag(base):
    req, _ = product(base)
    ObservedSignEvent.objects.create(workflow=base.work, source_id='m', kind='native_email.alert', occurred_at=timezone.now(),
        recipient_id='12', payload={'type': 'EMAIL_SENT', 'data': {'emailType': 'SIGNING_REQUEST'}})
    events = {e['id']: e for e in get(PREFIX + f'/requests/{req.pk}').data['activity']}
    assert events['m']['is_resend'] is None


def test_resend_flag_survives_audit_rows_first_seen_after_completion(base):
    req, _ = product(base)
    base.work.state = 'done'; base.work.save()
    client = remote(base)
    client.audit.return_value = {'data': [{'id': 'late', 'type': 'EMAIL_SENT', 'createdAt': timezone.now().isoformat(),
        'data': {'emailType': 'SIGNING_REQUEST', 'recipientId': 12, 'isResending': True}}]}
    reconcile(base.work, client, client.get.return_value)
    event = next(e for e in get(PREFIX + f'/requests/{req.pk}').data['activity'] if 'late' in e['source_event_ids'])
    assert event['is_resend'] is True and event['source_kind'] == 'EMAIL_SENT' and event['email_type'] == 'SIGNING_REQUEST'


def test_mirrored_activity_keeps_is_resend_none_when_sign_omits_flag(base):
    req, _ = product(base)
    base.work.state = 'done'; base.work.save()
    client = remote(base)
    client.audit.return_value = {'data': [{'id': 'old', 'type': 'EMAIL_SENT', 'createdAt': timezone.now().isoformat(),
        'data': {'emailType': 'SIGNING_REQUEST', 'recipientId': 12}}]}
    reconcile(base.work, client, client.get.return_value)
    event = next(e for e in get(PREFIX + f'/requests/{req.pk}').data['activity'] if 'old' in e['source_event_ids'])
    assert 'is_resend' in event and event['is_resend'] is None


def test_evidence_sent_at_ignores_a_resend_when_the_invitation_was_never_observed(base):
    req, _ = product(base)
    base.work.signer_projection[0].pop('sentAt', None)
    base.work.save()
    late = timezone.now()
    ObservedSignEvent.objects.create(workflow=base.work, source_id='mail-again', kind='native_email.alert', occurred_at=late,
        recipient_id='12', payload={'type': 'EMAIL_SENT', 'data': {'emailType': 'SIGNING_REQUEST', 'isResending': True}})
    assert get(PREFIX + f'/requests/{req.pk}').data['evidence'][0]['sent_at'] is None
    first_at = late - timezone.timedelta(days=1)
    for n, data in enumerate(({}, {'isResending': None}, {'isResending': False})):
        ObservedSignEvent.objects.filter(source_id='mail-first').delete()
        ObservedSignEvent.objects.create(workflow=base.work, source_id='mail-first', kind='native_email.alert',
            occurred_at=first_at, recipient_id='12', payload={'type': 'EMAIL_SENT', 'data': {'emailType': 'SIGNING_REQUEST', **data}})
        assert get(PREFIX + f'/requests/{req.pk}').data['evidence'][0]['sent_at'] == first_at
