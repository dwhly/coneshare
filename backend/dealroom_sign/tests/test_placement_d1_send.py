"""Simple-v1 survives the durable command and pre-send evidence boundary."""
from unittest.mock import Mock, patch

import pytest

from dealroom_sign.client import SignError
from dealroom_sign.models import ObservedSignEvent
from dealroom_sign.tests.placement_d1_cases import SIGNER, certificate, vendor, pdf as generated_pdf
from dealroom_sign.tests.test_placement import no_network  # noqa: F401
from dealroom_sign.tests.test_workflows import fixture, pdf, recipients  # noqa: F401
from dealroom_sign.workflows import PlacementRequired, check_placement, command, execute

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def placement_settings(settings, monkeypatch):
    monkeypatch.setenv('PLACEMENT_SIMPLE_ENABLED', '1')
    settings.SIGN_RECIPIENT_ORIGIN = 'https://signer.example.test'
    settings.CACHES = {'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache'}}


def create(fixture, pages):
    with patch('dealroom_sign.workflows.source_bytes', return_value=generated_pdf(pages)):
        return command(owner=fixture.user, room=fixture.room, version=fixture.version,
                       recipients=[SIGNER], idempotency_key='simple-d1', placement='auto')


@pytest.mark.parametrize('family', ['certificate', 'vendor'])
def test_simple_result_persists_and_converts_once(fixture, family):
    pages = certificate() if family == 'certificate' else vendor()
    work = create(fixture, pages)
    evidence = ObservedSignEvent.objects.get(workflow=work, kind='placement.resolved').payload['data']['placement']
    assert evidence['placement_schema'] == 'simple-v1'
    check_placement(work)
    fields = work.recipients[0]['fields']
    assert fields[0]['height'] == round(100*18/792, 6)
    assert fields[0]['positionY'] == round(100*(582 if family == 'certificate' else 382)/792, 6)
    if family == 'vendor':
        assert [f['type'] for f in fields] == ['SIGNATURE', 'NAME', 'TEXT', 'TEXT', 'DATE']
        assert all('kind' not in f for f in fields)
    client = Mock()
    client.create.side_effect = SignError('captured_before_native_write')
    with patch('dealroom_sign.workflows.source_bytes', return_value=generated_pdf(pages)), pytest.raises(SignError, match='captured_before_native_write'):
        execute(work, client)
    assert client.create.call_args.args[0].recipients[0]['fields'] == fields
    client.distribute.assert_not_called()


def test_changed_simple_evidence_blocks_native_client(fixture):
    work = create(fixture, certificate())
    fact = ObservedSignEvent.objects.get(workflow=work, kind='placement.resolved')
    fact.payload['data']['placement']['fields'][0]['evidence']['cue'] = 'DATE'
    fact.save()
    client = Mock()
    with pytest.raises(SignError, match='placement_evidence_changed'):
        execute(work, client)
    client.create.assert_not_called()
    client.distribute.assert_not_called()


def test_hold_exposes_analysis_version_without_proposal_extension(fixture):
    with pytest.raises(PlacementRequired) as caught:
        create(fixture, vendor(filled='title'))
    assert caught.value.result['analysis_version'] == 'c2a.33'
    assert caught.value.result['suggestions'] == []
