"""Go-live G2: which release requests may stamp a workflow `external` (real endpoint, real authenticators)."""
import json
from unittest.mock import patch

import pytest
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import RefreshToken

from core.authentication import generate_raw_api_key
from core.models import APIKey
from dealroom_sign import mail_mode
from dealroom_sign.models import BoardStaffBinding, Workflow
from dealroom_sign.tests.test_product_reads import headers
from dealroom_sign.tests.test_workflows import fixture, pdf, recipients  # noqa: F401

pytestmark = pytest.mark.django_db
URL = '/api/v1/dealroom-sign/envelopes/'


@pytest.fixture
def staff(fixture, settings):
    settings.BOARD_SIGN_PROXY_KEY = 'fixture-board-proxy-key'
    fixture.user.is_staff = True
    fixture.user.save()
    BoardStaffBinding.objects.create(board_id='fixture', login='staff@example.test', send_user=fixture.user, enabled=True)
    mail_mode.set_mode('open', expect_epoch=0, by='t', confirm_owner_go='test')
    return fixture


def post(staff, recipients, pdf, key, **extra):
    body = {'room_id': str(staff.room.pk), 'version_id': str(staff.version.pk), 'recipients': recipients, 'idempotency_key': key}
    client = APIClient()
    kwargs = {}
    if 'board' in extra:
        raw = json.dumps(body).encode()
        kwargs = headers('POST', URL, raw, via=extra['board'])
    elif 'jwt' in extra:
        client.credentials(HTTP_AUTHORIZATION='Bearer ' + str(RefreshToken.for_user(staff.user).access_token))
    elif 'apikey' in extra:
        raw, prefix, hashed = generate_raw_api_key()
        APIKey.objects.create(user=staff.user, name='a', prefix=prefix, hashed_key=hashed, tier='read_write')
        client.credentials(HTTP_AUTHORIZATION='Bearer ' + raw)
    with patch('dealroom_sign.workflows.source_bytes', return_value=pdf), patch('dealroom_sign.views.room_version', return_value=staff.version):
        response = client.post(URL, body, format='json', **kwargs) if 'board' not in extra else \
            client.generic('POST', URL, json.dumps(body), content_type='application/json', **kwargs)
    return response


@pytest.mark.parametrize('who,external', [({'board': 'tailscale'}, True), ({'board': 'cloudflare'}, True),
                                          ({'board': 'service'}, False), ({'jwt': 1}, False)])
def test_only_a_signed_human_board_release_is_external(staff, recipients, pdf, who, external):
    response = post(staff, recipients, pdf, 'k-' + str(sorted(who.items())), **who)
    assert response.status_code == 201, response.content
    assert Workflow.objects.get(pk=response.data['id']).external is external


def test_api_key_and_agent_releases_are_never_external(staff, recipients, pdf):
    response = post(staff, recipients, pdf, 'agent', apikey=1)
    assert response.status_code == 202                         # held for human approval: no workflow, so nothing external
    assert not Workflow.objects.filter(idempotency_key='agent').exists()
