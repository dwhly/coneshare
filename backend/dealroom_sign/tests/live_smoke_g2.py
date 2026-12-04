"""ONE real test email through the reviewed relay (owner-approved: at most one, to dwhaley@amforge.com only).

Not collected by default (name does not match test_*.py). Run explicitly with RELAY_SMOKE=1 and SIGN_RELAY_URL/SIGN_RELAY_TOKEN
(the relay must be live, mode pilot with exactly dwhaley@amforge.com). Prints the effect outcome; never prints the token.
"""
import os

import pytest

from dealroom_sign import mail_mode
from dealroom_sign.counterparty_mail import enqueue, send_effect
from dealroom_sign.models import CounterpartyEffect, Workflow
from dealroom_sign.tests.test_counterparty import access  # noqa: F401
from dealroom_sign.tests.test_workflows import envelope, fixture, pdf, recipients  # noqa: F401
from unittest.mock import patch

pytestmark = [pytest.mark.django_db, pytest.mark.skipif(os.environ.get('RELAY_SMOKE') != '1', reason='real send needs RELAY_SMOKE=1')]


def test_one_real_invitation(access, settings):
    settings.SIGN_RELAY_URL, settings.SIGN_RELAY_TOKEN = os.environ['SIGN_RELAY_URL'], os.environ['SIGN_RELAY_TOKEN']
    settings.SIGN_MAIL_DISPATCHER = True
    settings.SIGN_FROM_EMAIL = 'dwhaley@amforge.com'
    settings.SIGN_MESSAGE_DOMAIN = 'amforge.com'
    settings.SIGN_REPORT_EMAIL = 'dwhaley@amforge.com'
    settings.SIGN_RECIPIENT_ORIGIN = 'https://sign-preview.amforge.com'
    mail_mode.set_mode('pilot', allow=['dwhaley@amforge.com'], expect_epoch=0, by='live-smoke')
    access.email = 'dwhaley@amforge.com'
    access.context['title'] = 'TEST - AmForge Sign relay check (fictional, do not sign)'
    access.save()
    Workflow.objects.filter(pk=access.workflow.pk).update(external=True, external_epoch=1)
    access.workflow.refresh_from_db()
    effect = enqueue(access, 'invitation', 'live-smoke')
    with patch('dealroom_sign.recipient_proxy.reconcile_native', return_value=envelope(access.workflow)):
        send_effect(effect.pk)
    effect.refresh_from_db()
    print('SMOKE RESULT', effect.state, effect.last_error, effect.provider, effect.provider_id, effect.provider_state, effect.message_id)
    assert effect.state == 'succeeded' and effect.provider_id
