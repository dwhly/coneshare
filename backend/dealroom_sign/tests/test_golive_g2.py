"""Go-live G2: outside signer mail through the reviewed Gmail relay, behind a three-mode switch. Fakes only."""
import json
import threading
from datetime import timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from io import StringIO
from pathlib import Path
from unittest.mock import patch

import pytest
from django.core import mail
from django.core.exceptions import ValidationError as DjangoValidationError
from django.core.management import call_command
from django.core.management.base import CommandError
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from dealroom_sign import mail_mode, mail_relay
from dealroom_sign.counterparty import observe_completion
from dealroom_sign.counterparty_mail import compose, copy_status, drain, enqueue, poll_delivery, send_effect
from dealroom_sign.models import CounterpartyEffect, ObservedSignEvent, SignMailMode, SignMailModeEvent, Workflow
from dealroom_sign.tests.test_counterparty import access  # noqa: F401  (fixture)
from dealroom_sign.tests.test_workflows import envelope, fixture, pdf, recipients  # noqa: F401
from dealroom_sign.workflows import command

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def relay_settings(settings):
    settings.SIGN_RELAY_URL, settings.SIGN_RELAY_TOKEN, settings.SIGN_MAIL_DISPATCHER = 'http://relay.test', 'bearer-for-tests', True
    settings.SIGN_FROM_EMAIL = 'dwhaley@amforge.com'


class Relay:
    """Records what Send hands over; `behaviour` returns a gmail id or raises."""
    def __init__(self):
        self.calls, self.behaviour = [], lambda raw, **kw: 'gmail-id-1'

    def __call__(self, raw, **kw):
        self.calls.append((raw, kw))
        return self.behaviour(raw, **kw)


@pytest.fixture
def relay():
    fake = Relay()
    with patch('dealroom_sign.mail_relay.send', fake):
        yield fake


def go(mode='open', allow=(), expect=0):
    return mail_mode.set_mode(mode, allow=allow, expect_epoch=expect, by='test', confirm_owner_go='test go' if mode == 'open' else '')


def external(access, epoch=1):
    Workflow.objects.filter(pk=access.workflow.pk).update(external=True, external_epoch=epoch)
    access.workflow.refresh_from_db()


def dispatch(effect, access):
    with patch('dealroom_sign.recipient_proxy.reconcile_native', return_value=envelope(access.workflow)):
        send_effect(effect.pk)
    effect.refresh_from_db()
    return effect


# ---------------- the switch ----------------
def test_missing_row_is_off_and_cas_rules():
    assert mail_mode.read()[0] == 'off'
    with pytest.raises(mail_mode.ModeRefused, match='open_requires_owner_confirmation'):
        mail_mode.set_mode('open', expect_epoch=0, by='t')
    with pytest.raises(mail_mode.ModeRefused, match='pilot_requires_list'):
        mail_mode.set_mode('pilot', expect_epoch=0, by='t')
    with pytest.raises(mail_mode.ModeRefused, match='pilot_address_invalid'):
        mail_mode.set_mode('pilot', allow=['not-an-address'], expect_epoch=0, by='t')
    with pytest.raises(mail_mode.ModeRefused, match='allow_only_with_pilot'):
        mail_mode.set_mode('off', allow=['a@b.test'], expect_epoch=0, by='t')
    go('pilot', ['A@x.test'], 0)
    assert mail_mode.read()[:3] == ('pilot', frozenset({'a@x.test'}), 1)
    with pytest.raises(mail_mode.ModeRefused, match='stale_epoch'):
        go('pilot', ['b@x.test'], 0)                     # built on the old view
    assert SignMailModeEvent.objects.count() == 1


def test_epoch_hold_open_off_open():
    go('open', expect=0)
    _, _, stamped, _ = mail_mode.read()
    go('off', expect=1)
    go('open', expect=2)
    assert mail_mode.gate(stamp_epoch=stamped, recipient='x@y.test') == 'stamped_before_off'
    assert mail_mode.gate(stamp_epoch=3, recipient='x@y.test') == ''
    assert mail_mode.gate(stamp_epoch=None, recipient='x@y.test') == 'stamped_before_off'


def test_restricting_classification():
    assert mail_mode.restricting('off', [], 'open', frozenset())
    assert mail_mode.restricting('pilot', ['a@x.test'], 'open', frozenset())
    assert mail_mode.restricting('pilot', ['a@x.test'], 'pilot', frozenset({'a@x.test', 'b@x.test'}))
    assert not mail_mode.restricting('pilot', ['a@x.test', 'b@x.test'], 'pilot', frozenset({'a@x.test'}))
    assert not mail_mode.restricting('open', [], 'pilot', frozenset({'a@x.test'}))
    assert not mail_mode.restricting('off', [], 'off', frozenset())


def test_command_refuses_without_tool_and_unstopped_restriction(monkeypatch):
    out = StringIO()
    with pytest.raises(CommandError, match='deploy/do1/sign-mail-mode'):
        call_command('sign_mail_mode', 'set', 'open', '--expect-epoch', '0', '--confirm-owner-go', 'n')
    go('open', expect=0)
    with pytest.raises(CommandError, match='dispatcher to be stopped'):
        call_command('sign_mail_mode', 'set', 'off', '--expect-epoch', '1', '--via-tool')
    monkeypatch.setenv('SIGN_MODE_DISPATCHER_STOPPED', '1')
    call_command('sign_mail_mode', 'set', 'off', '--expect-epoch', '1', '--via-tool', stdout=out)
    assert 'mode=off epoch=2' in out.getvalue() or 'ok mode=off epoch=2' in out.getvalue()
    with pytest.raises(CommandError, match='stale_epoch'):
        call_command('sign_mail_mode', 'set', 'open', '--expect-epoch', '1', '--via-tool', '--confirm-owner-go', 'n')
    status = StringIO()
    call_command('sign_mail_mode', 'status', stdout=status)
    assert 'mode=off epoch=2 last_off_epoch=2' in status.getvalue()


# ---------------- release stamping ----------------
def release(fixture, pdf, recipients, key, human=True, **kw):
    with patch('dealroom_sign.workflows.source_bytes', return_value=pdf):
        return command(owner=fixture.user, room=fixture.room, version=fixture.version, recipients=recipients,
                       idempotency_key=key, human=human, **kw)


def test_stamping_human_only_and_never_by_replay(fixture, pdf, recipients):
    assert fixture.work.external is False                          # created while the mode was off
    go('open', expect=0)
    agent = release(fixture, pdf, recipients, 'agent', human=False)
    assert agent.external is False and agent.external_epoch is None  # agent-originated release: no external effect
    human = release(fixture, pdf, recipients, 'human')
    assert human.external is True and human.external_epoch == 1
    replay = release(fixture, pdf, recipients, 'test')              # the pre-cutover idempotency key, replayed after the switch
    assert replay.pk == fixture.work.pk and replay.external is False
    replay.refresh_from_db()
    assert replay.external is False


def test_pilot_release_requires_every_destination_on_the_list(fixture, pdf, recipients):
    go('pilot', ['member@example.test', fixture.user.email], 0)
    with pytest.raises(ValidationError):
        release(fixture, pdf, recipients, 'r', requester={'name': 'Req', 'email': 'req@elsewhere.test'}, board_id='b', title='T')
    assert release(fixture, pdf, recipients, 'ok').external is True


def test_nda_is_never_external(access):
    go('open', expect=0)
    assert mail_mode.stamp_for_release(human=True, purpose='nda', destinations=[]) == (False, None)


# ---------------- dispatch ----------------
def test_open_mode_sends_through_the_relay_not_smtp(access, relay):
    go('open', expect=0)
    external(access)
    effect = dispatch(enqueue(access, 'invitation', 'release'), access)
    assert (effect.state, effect.last_error) == ('succeeded', '') and effect.provider == 'gmail' and effect.provider_id == 'gmail-id-1'
    assert effect.provider_state == 'accepted' and not mail.outbox
    raw, kw = relay.calls[0]
    assert kw == {'message_id': effect.message_id, 'recipient': access.email, 'mode_epoch': 1}
    head = raw.split(b'\r\n\r\n')[0].decode().replace('\r\n ', ' ')
    assert 'dwhaley@amforge.com' in head and 'Message-ID:  ' + effect.message_id in head


def test_off_mode_never_claims_and_stays_pending(access, relay):
    external(access)
    effect = dispatch(enqueue(access, 'invitation', 'release'), access)
    assert (effect.state, effect.last_error) == ('pending', 'external_mail_off')
    assert not relay.calls and not mail.outbox
    assert not ObservedSignEvent.objects.filter(kind__in=['mail.attempt', 'mail.preparation_attempt']).exists()
    stamp = effect.updated_at
    dispatch(effect, access)
    assert effect.updated_at == stamp                                # no churn while off


def test_only_the_dispatcher_claims_external_effects(access, relay, settings):
    go('open', expect=0)
    external(access)
    effect = enqueue(access, 'invitation', 'release')
    settings.SIGN_MAIL_DISPATCHER = False                            # worker / web
    before = CounterpartyEffect.objects.get(pk=effect.pk)
    with patch('dealroom_sign.recipient_proxy.reconcile_native', return_value=envelope(access.workflow)):
        drain()
    after = CounterpartyEffect.objects.get(pk=effect.pk)
    assert (after.state, after.updated_at, after.last_error) == (before.state, before.updated_at, before.last_error)
    assert not relay.calls and not mail.outbox


def test_stamp_older_than_off_is_held_for_review(access, relay):
    go('open', expect=0)
    external(access, epoch=1)
    go('off', expect=1)
    go('open', expect=2)
    effect = dispatch(enqueue(access, 'invitation', 'release'), access)
    assert (effect.state, effect.last_error) == ('held', 'stamped_before_off') and not relay.calls
    assert drain() is None and CounterpartyEffect.objects.get(pk=effect.pk).state == 'held'   # never retried


def test_pilot_envelope_recipient_is_rechecked_at_dispatch(access, relay):
    go('pilot', [access.email], 0)
    external(access)
    ok = dispatch(enqueue(access, 'invitation', 'one'), access)
    assert ok.state == 'succeeded'
    go('pilot', ['someone-else@amforge.com'], 1)
    held = dispatch(enqueue(access, 'invitation', 'two'), access)
    assert (held.state, held.last_error) == ('held', 'mail_recipient_not_allowlisted') and len(relay.calls) == 1


def test_restriction_between_prepare_and_submit_stops_the_submission(access, relay):
    go('open', expect=0)
    external(access)
    effect = enqueue(access, 'invitation', 'release')
    real = compose
    def compose_then_off(*a, **k):
        message = real(*a, **k)
        mail_mode.set_mode('off', expect_epoch=1, by='t')           # the restriction lands while the dispatcher is preparing
        return message
    with patch('dealroom_sign.counterparty_mail.compose', compose_then_off):
        effect = dispatch(effect, access)
    assert not relay.calls and effect.state == 'pending' and effect.last_error == 'external_mail_off'


@pytest.mark.parametrize('error,state,last', [
    (mail_relay.RelayRefused('recipient_not_allowlisted'), 'failed', 'relay_recipient_not_allowlisted'),
    (mail_relay.RelayNotReached(), 'pending', 'relay_unreachable'),
    (mail_relay.RelayUncertain(), 'delivery_uncertain', 'mail_acceptance_unknown'),
    (TimeoutError(), 'delivery_uncertain', 'mail_acceptance_unknown')])
def test_relay_outcomes(access, relay, error, state, last):
    go('open', expect=0)
    external(access)
    def boom(raw, **kw):
        raise error
    relay.behaviour = boom
    effect = dispatch(enqueue(access, 'invitation', 'release'), access)
    assert (effect.state, effect.last_error) == (state, last)
    dispatch(effect, access)
    if state != 'pending':
        assert len(relay.calls) == 1                               # failed and uncertain are never auto-retried


def test_non_external_and_nda_effects_stay_on_smtp(access, relay):
    go('open', expect=0)                                           # open, but the workflow predates the switch
    effect = dispatch(enqueue(access, 'invitation', 'release'), access)
    assert effect.state == 'succeeded' and effect.provider == '' and len(mail.outbox) == 1 and not relay.calls
    Workflow.objects.filter(pk=access.workflow.pk).update(external=True, external_epoch=1, purpose='nda')
    access.workflow.refresh_from_db()
    nda = dispatch(enqueue(access, 'invitation', 'nda'), access)
    assert nda.state == 'succeeded' and len(mail.outbox) == 2 and not relay.calls
    unknown = enqueue(access, 'reminder', 'x')
    Workflow.objects.filter(pk=access.workflow.pk).update(purpose='room_document')
    access.workflow.refresh_from_db()
    from dealroom_sign.counterparty_mail import is_external
    assert is_external(unknown) is False


def test_only_one_module_hands_mail_to_the_relay():
    root = Path(__file__).resolve().parents[1]
    users = sorted(p.name for p in root.glob('*.py') if 'mail_relay.send(' in p.read_text())
    assert users == ['counterparty_mail.py']
    assert 'get_connection' not in (root / 'mail_relay.py').read_text()
    assert all('SIGN_SMTP_HOST' not in p.read_text() and 'SIGN_SMTP_USER' not in p.read_text() for p in root.glob('*.py'))


# ---------------- link contract ----------------
def final_bytes(access):
    return compose(enqueue(access, 'invitation', 'release')).message().as_bytes(linesep='\r\n')


def check(access, raw=None, filenames=()):
    from dealroom_sign.counterparty_mail import personal_url
    from dealroom_sign.recipient_proxy import origin
    return mail_relay.validate_final(raw or final_bytes(access), origin=origin(), report='support@fleet.test', recipient=access.email,
                                     personal=personal_url(access), filenames=filenames)


def test_real_invitation_satisfies_the_link_contract(access):
    assert check(access) is True


ACCESS_HREF = b'href="https://recipient.test:9445/s/access"'


@pytest.mark.parametrize('mutate', [
    lambda b: b.replace(b'Review and sign', b'Review and sign evil.com'),
    lambda b: b.replace(b'Review and sign', b'Review and sign evil.xyz'),
    lambda b: b.replace(b'Review and sign', b'Review and sign evil.zz'),
    lambda b: b.replace(ACCESS_HREF, b'href="https://evil.test/x"'),
    lambda b: b.replace(ACCESS_HREF, b'href="/relative"'),
    lambda b: b.replace(ACCESS_HREF, b'href="//evil.test/x"'),
    lambda b: b.replace(ACCESS_HREF, b'href="https&#58;//evil.test/x"'),
    lambda b: b.replace(ACCESS_HREF, b'href="https://recipient.test:9445/s/access?x=1"'),
    lambda b: b.replace(ACCESS_HREF, b'href="https://recipient.test:9445/s/access."'),
    lambda b: b.replace(ACCESS_HREF, b'href="https://recipient.test:9446/s/access"'),
    lambda b: b.replace(ACCESS_HREF, b'href="https://recipient.test:9445/s/' + b'B' * 43 + b'"'),     # someone else's capability shape
    lambda b: b.replace(b'href="mailto:support@fleet.test"', b'href="mailto:support@fleet.test?cc=x@evil.test"'),
    lambda b: b.replace(b'href="mailto:support@fleet.test"', b'href="mailto:other@fleet.test"'),
])
def test_link_contract_refuses_each_mutation(access, mutate):
    raw = final_bytes(access)
    mutated = mutate(raw)
    assert mutated != raw                                      # the mutation was applied (never skipped)
    with pytest.raises(mail_relay.LinkRefused):
        check(access, mutated)


def test_free_text_domain_and_url_in_title_hold_the_effect(access, relay):
    go('open', expect=0)
    external(access)
    for title in ['Pay at evil.com now', 'See https://evil.test/a']:
        access.context['title'] = title
        access.save()
        effect = dispatch(enqueue(access, 'invitation', 'r-' + title[:5]), access)
        assert (effect.state, effect.last_error) == ('failed', 'mail_link_not_allowed')
    assert not relay.calls


def test_bearer_and_body_reach_the_relay_over_http(access, settings):
    seen = {}
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            seen['auth'] = self.headers['Authorization']
            seen['body'] = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            body = json.dumps({'gmail_id': 'g-http'}).encode()
            self.send_response(200); self.send_header('Content-Length', str(len(body))); self.end_headers(); self.wfile.write(body)
        def log_message(self, *a): pass
    server = HTTPServer(('127.0.0.1', 0), Handler)
    threading.Thread(target=server.handle_request, daemon=True).start()
    settings.SIGN_RELAY_URL = 'http://127.0.0.1:%d' % server.server_port
    assert mail_relay.send(b'raw', message_id='<m@amforge.com>', recipient='a@b.test', mode_epoch=7) == 'g-http'
    assert seen['body']['mode_epoch'] == 7 and seen['auth'] == 'Bearer bearer-for-tests' and seen['body']['to'] == ['a@b.test'] and seen['body']['message_id'] == '<m@amforge.com>'
    server.server_close()


def test_wall_clock_deadline_is_uncertain(settings, monkeypatch):
    monkeypatch.setattr(mail_relay, 'DEADLINE_SECONDS', 0.2)
    import time
    monkeypatch.setattr(mail_relay, '_request', lambda *a, **k: time.sleep(2))
    with pytest.raises(mail_relay.RelayUncertain):
        mail_relay.send(b'x', message_id='<m>', recipient='a@b.test', mode_epoch=1)


# ---------------- delivery evidence ----------------
def sent_effect(access, relay):
    go('open', expect=0)
    external(access)
    return dispatch(enqueue(access, 'invitation', 'release'), access)


def test_poll_records_bounce_and_miss_never_means_delivered(access, relay):
    effect = sent_effect(access, relay)
    now = timezone.now()
    with patch('dealroom_sign.mail_relay.status', return_value={'state': 'unknown', 'detail': 'relay_no_record'}):
        poll_delivery(now=now)
    effect.refresh_from_db()
    assert effect.provider_state == 'accepted'                    # a miss does not change the state, and is never "delivered"
    with patch('dealroom_sign.mail_relay.status', return_value={'state': 'bounced', 'detail': '5.1.1 user unknown'}) as lookup:
        poll_delivery(now=now + timedelta(seconds=30))            # inside the 2-minute gap: no lookup
        assert not lookup.called
        poll_delivery(now=now + timedelta(minutes=3))
    effect.refresh_from_db()
    assert (effect.provider_state, effect.provider_detail) == ('bounced', '5.1.1 user unknown')


def test_poll_cadence_after_the_first_hour_and_stops_at_72h(access, relay):
    effect = sent_effect(access, relay)
    base = effect.updated_at
    CounterpartyEffect.objects.filter(pk=effect.pk).update(provider_checked_at=base + timedelta(hours=2))
    with patch('dealroom_sign.mail_relay.status', return_value={'state': 'unknown', 'detail': ''}) as lookup:
        poll_delivery(now=base + timedelta(hours=2, minutes=30))
        assert not lookup.called
        poll_delivery(now=base + timedelta(hours=3, minutes=1))
        assert lookup.call_count == 1
        poll_delivery(now=base + timedelta(hours=73))
        assert lookup.call_count == 1


def test_status_lookup_uses_the_recorded_provider(access, relay):
    effect = sent_effect(access, relay)
    CounterpartyEffect.objects.filter(pk=effect.pk).update(provider='')       # an SMTP-era attempt is not looked up at the relay
    with patch('dealroom_sign.mail_relay.status') as lookup:
        poll_delivery(now=timezone.now() + timedelta(minutes=5))
    assert not lookup.called


def test_status_client_maps_responses(settings):
    with patch('dealroom_sign.mail_relay._request', return_value=(200, {'state': 'bounced', 'detail': 'x' * 500})):
        assert mail_relay.status('<m>') == {'state': 'bounced', 'detail': 'x' * 200, 'gmail_id': ''}
    with patch('dealroom_sign.mail_relay._request', return_value=(200, {'state': 'delivered'})):
        assert mail_relay.status('<m>')['state'] == 'unknown'          # there is no "delivered"
    with patch('dealroom_sign.mail_relay._request', side_effect=mail_relay.RelayUncertain()):
        assert mail_relay.status('<m>')['state'] == 'unknown'


def test_board_status_shows_bounce(access, relay):
    effect = enqueue(access, 'fully_signed', 'done')
    CounterpartyEffect.objects.filter(pk=effect.pk).update(state='succeeded', delivery='link_only', provider='gmail',
                                                          provider_id='g1', provider_state='bounced', provider_detail='5.1.1')
    parties = copy_status(access.workflow)['parties']
    assert parties[0]['state'] == 'bounced' and parties[0]['provider_id'] == 'g1'


def test_email_code_access_is_never_mailed_outside(access, relay):
    go('open', expect=0)
    external(access)
    access.required_auth = 'email_code'
    access.save()
    effect = dispatch(enqueue(access, 'invitation', 'release'), access)
    assert (effect.state, effect.last_error) == ('held', 'external_requires_link_auth') and not relay.calls


def test_dry_run_relay_is_never_recorded_as_an_acceptance(access):
    go('open', expect=0)
    external(access)
    with patch('dealroom_sign.mail_relay._request', return_value=(202, {'dry_run': True})):
        effect = dispatch(enqueue(access, 'invitation', 'release'), access)
    assert (effect.state, effect.last_error, effect.provider_id) == ('pending', 'relay_dry_run', '')


def test_quiesced_or_stale_relay_means_nothing_was_sent(access):
    go('open', expect=0)
    external(access)
    with patch('dealroom_sign.mail_relay._request', return_value=(423, {'error': 'relay_quiesced'})):
        effect = dispatch(enqueue(access, 'invitation', 'release'), access)
    assert (effect.state, effect.last_error) == ('pending', 'relay_quiesced')


def test_relay_redirect_and_plain_http_to_the_internet_are_refused(settings):
    class Redirect(BaseHTTPRequestHandler):
        hits = []
        def do_POST(self):
            self.rfile.read(int(self.headers['Content-Length']))
            Redirect.hits.append(self.headers.get('Authorization'))
            self.send_response(307); self.send_header('Location', 'http://127.0.0.1:1/'); self.send_header('Content-Length', '0'); self.end_headers()
        def log_message(self, *a): pass
    server = HTTPServer(('127.0.0.1', 0), Redirect)
    threading.Thread(target=server.handle_request, daemon=True).start()
    settings.SIGN_RELAY_URL = 'http://127.0.0.1:%d' % server.server_port
    with pytest.raises(mail_relay.RelayUncertain):
        mail_relay.send(b'x', message_id='<m>', recipient='a@b.test', mode_epoch=1)
    server.server_close()
    for url in ['http://relay.example.com', 'http://8.8.8.8:1', 'ftp://127.0.0.1']:
        settings.SIGN_RELAY_URL = url
        with pytest.raises(mail_relay.RelayUncertain):
            mail_relay.send(b'x', message_id='<m>', recipient='a@b.test', mode_epoch=1)
    for ok in ['https://relay.example.com', 'http://100.115.171.106:8765', 'http://127.0.0.1:1']:
        mail_relay._check_url(ok)


def test_uncertain_attempt_is_reconciled_read_only_from_the_relay(access, relay):
    go('open', expect=0)
    external(access)
    relay.behaviour = lambda raw, **kw: (_ for _ in ()).throw(mail_relay.RelayUncertain())
    effect = dispatch(enqueue(access, 'invitation', 'release'), access)
    assert effect.state == 'delivery_uncertain'
    now = timezone.now() + timedelta(minutes=5)
    with patch('dealroom_sign.mail_relay.status', return_value={'state': 'unknown', 'detail': 'relay_no_record', 'gmail_id': ''}):
        poll_delivery(now=now)
    effect.refresh_from_db()
    assert effect.state == 'delivery_uncertain'                      # no record: stays held, never resent
    with patch('dealroom_sign.mail_relay.status', return_value={'state': 'accepted', 'detail': '', 'gmail_id': 'g-recovered'}):
        poll_delivery(now=now + timedelta(minutes=5))
    effect.refresh_from_db()
    assert (effect.state, effect.provider_id, effect.provider_state) == ('succeeded', 'g-recovered', 'accepted')
    assert len(relay.calls) == 1


def test_pilot_release_checks_the_default_requester_copy_address(fixture, pdf, recipients):
    go('pilot', ['member@example.test'], 0)                          # the signer is listed, the owner (requester copy) is not
    with pytest.raises(ValidationError):
        release(fixture, pdf, recipients, 'no-requester')
    go('pilot', ['member@example.test', fixture.user.email], 1)
    assert release(fixture, pdf, recipients, 'with-owner').external is True


def load_relay():
    import importlib.util
    path = Path(__file__).resolve().parents[3] / 'deploy' / 'sign-relay' / 'relay.py'
    spec = importlib.util.spec_from_file_location('sign_relay', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.usefixtures('neutral_evidence')
@pytest.mark.parametrize('shape', ['invitation', 'final_attached', 'final_link_only'])
def test_every_real_django_message_passes_both_validators_with_the_deployed_identity(access, settings, shape):
    settings.SIGN_MESSAGE_DOMAIN, settings.SIGN_FROM_EMAIL = 'amforge.com', 'dwhaley@amforge.com'    # configured BEFORE composition
    relay_mod = load_relay()
    if shape == 'invitation':
        effect = enqueue(access, 'invitation', 'release')
        message = compose(effect)
    else:
        observe_completion(access, timezone.now())
        access.workflow.state = 'done'
        access.workflow.save()
        effect = enqueue(access, 'fully_signed', 'completion')
        files = [('Mutual NDA — signed.pdf', b'%PDF-' + b'x' * 100), ('Signing certificate.pdf', b'%PDF-' + b'y' * 100)]
        message = compose(effect, files=files, force_link=shape == 'final_link_only')
        assert bool(message.attachments) is (shape == 'final_attached')
    raw = message.message().as_bytes(linesep='\r\n')
    check(access, raw, filenames=message.listed_files)                         # Send's link contract
    relay_mod.validate(raw, mailbox='dwhaley@amforge.com', recipient=access.email, message_id=effect.message_id, domain='amforge.com')


def test_a_decision_and_its_epoch_come_from_one_snapshot(access, relay):
    go('open', expect=0)
    external(access)
    effect = enqueue(access, 'invitation', 'release')
    real = mail_mode.read
    calls = []
    def restricting_after_read(*a, **k):
        out = real(*a, **k)
        calls.append(1)
        if len(calls) == 2:                                                    # claim read, then the authorising pre-submission read
            mail_mode.set_mode('off', expect_epoch=1, by='t')                  # a restriction lands right after the authorising read
        return out
    with patch('dealroom_sign.mail_mode.read', restricting_after_read):
        effect = dispatch(effect, access)
    assert effect.state == 'succeeded' and relay.calls[0][1]['mode_epoch'] == 1  # exactly the authorising epoch, never the new one (2)
    assert mail_mode.read()[2] == 2                                              # the relay's epoch floor (2) would refuse this submission


def test_repeated_dry_run_and_quiesce_never_exhaust_the_attempt_budget(access):
    go('open', expect=0)
    external(access)
    effect = enqueue(access, 'invitation', 'release')
    with patch('dealroom_sign.mail_relay._request', return_value=(202, {'dry_run': True})):
        for _ in range(8):
            CounterpartyEffect.objects.filter(pk=effect.pk).update(updated_at=timezone.now() - timedelta(hours=1))
            effect = dispatch(effect, access)
            assert (effect.state, effect.last_error) == ('pending', 'relay_dry_run')
    CounterpartyEffect.objects.filter(pk=effect.pk).update(updated_at=timezone.now() - timedelta(hours=1))
    with patch('dealroom_sign.mail_relay._request', return_value=(200, {'gmail_id': 'g-live'})):
        effect = dispatch(effect, access)
    assert (effect.state, effect.provider_id) == ('succeeded', 'g-live')


def test_poll_picks_due_rows_before_the_limit(access, relay):
    effect = sent_effect(access, relay)
    now = timezone.now() + timedelta(minutes=10)
    other = CounterpartyEffect.objects.filter(pk=effect.pk)
    for i in range(3):                                                         # three recently-checked rows ahead of the due one
        clone = enqueue(access, 'invitation', 'clone-%d' % i)
        CounterpartyEffect.objects.filter(pk=clone.pk).update(state='succeeded', provider='gmail', provider_state='accepted',
                                                             provider_checked_at=now - timedelta(seconds=5))
    other.update(provider_checked_at=None)
    with patch('dealroom_sign.mail_relay.status', return_value={'state': 'bounced', 'detail': '5.1.1 x', 'gmail_id': ''}) as lookup:
        poll_delivery(limit=1, now=now)
    effect.refresh_from_db()
    assert lookup.call_count == 1 and effect.provider_state == 'bounced'


def test_requester_copy_address_is_the_one_checked_at_release(fixture, pdf, recipients):
    go('open', expect=0)
    workflow = release(fixture, pdf, recipients, 'snap')
    assert workflow.external_requester == fixture.user.email
    fixture.user.email = 'changed-later@elsewhere.test'
    fixture.user.save()
    from dealroom_sign.counterparty import sender_snapshot
    assert sender_snapshot(workflow)[2]['email'] == workflow.external_requester
    assert sender_snapshot(Workflow.objects.get(pk=fixture.work.pk))[2]['email'] == 'changed-later@elsewhere.test'   # pre-switch workflows are untouched


@pytest.mark.parametrize('text', ['Reply to mailto:support@fleet.test?cc=x@evil.test', 'see evil.museum', 'visit evil.technology',
                                  'x@evil.museum', 'Report: mailto:other@fleet.test', 'xmpp:evil@x.test'])
def test_free_text_uris_and_long_suffix_domains_are_refused(access, text):
    raw = final_bytes(access)
    mutated = raw.replace(b'Review and sign', b'Review and sign ' + text.encode(), 1)
    assert mutated != raw
    with pytest.raises(mail_relay.LinkRefused):
        check(access, mutated)


# ---------------------------------------------------------------- round-3 carried items 4, 7, 10 (failing-first)

def test_a_personal_link_with_trailing_text_is_a_different_destination(access):
    from dealroom_sign.counterparty_mail import personal_url
    url = personal_url(access)
    raw = final_bytes(access)
    for suffix in ('.', ',', ';', ':', 'x', '/', '?a=b', '#frag'):
        mutated = raw.replace(b'Review and sign', b'Review and sign ' + url.encode() + suffix.encode(), 1)
        assert mutated != raw
        with pytest.raises(mail_relay.LinkRefused):
            check(access, mutated)


@pytest.mark.parametrize('text', ['javascriptjavascriptjs:alert1', 'see evil.' + 'a' * 40, 'evil.pdf', 'open report.docx now',
                                  'file.PDF', 'x@evil.' + 'b' * 30])
def test_unbounded_scheme_suffix_and_filename_free_text_is_refused(access, text):
    raw = final_bytes(access)
    mutated = raw.replace(b'Review and sign', b'Review and sign ' + text.encode(), 1)
    assert mutated != raw
    with pytest.raises(mail_relay.LinkRefused):
        check(access, mutated)


def test_a_document_name_is_exempt_only_when_it_is_one_of_this_messages_attachment_names(access):
    raw = final_bytes(access)
    mutated = raw.replace(b'Review and sign', b'Review and sign Mutual NDA signed.pdf', 1)
    with pytest.raises(mail_relay.LinkRefused):
        check(access, mutated)
    assert check(access, mutated, filenames=['Mutual NDA signed.pdf']) is True
    with pytest.raises(mail_relay.LinkRefused):
        check(access, mutated, filenames=['Other.pdf'])


def test_a_retryable_live_failure_after_many_dry_runs_is_retried_not_exhausted(access):
    go('open', expect=0)
    external(access)
    effect = enqueue(access, 'invitation', 'release')
    with patch('dealroom_sign.mail_relay._request', return_value=(202, {'dry_run': True})):
        for _ in range(8):
            CounterpartyEffect.objects.filter(pk=effect.pk).update(updated_at=timezone.now() - timedelta(hours=1))
            effect = dispatch(effect, access)
    with patch('dealroom_sign.mail_relay._request', side_effect=mail_relay.RelayNotReached()):          # a REAL, retryable live failure
        CounterpartyEffect.objects.filter(pk=effect.pk).update(updated_at=timezone.now() - timedelta(hours=1))
        effect = dispatch(effect, access)
    assert (effect.state, effect.last_error) == ('pending', 'relay_unreachable')
    from dealroom_sign.counterparty_mail import attempt_history
    assert attempt_history(effect) == 1                                  # the eight dry runs and nothing else are not counted
    assert ObservedSignEvent.objects.filter(kind='mail.attempt', payload__data__effect_id=str(effect.pk)).count() == 9   # the audit keeps them all
    CounterpartyEffect.objects.filter(pk=effect.pk).update(updated_at=timezone.now() - timedelta(hours=3))
    with patch('dealroom_sign.mail_relay._request', return_value=(200, {'gmail_id': 'g-live'})):
        effect = dispatch(effect, access)
    assert (effect.state, effect.provider_id) == ('succeeded', 'g-live')


def test_quiescence_and_mode_off_outcomes_are_not_counted_either(access):
    go('open', expect=0)
    external(access)
    effect = enqueue(access, 'invitation', 'release')
    from dealroom_sign.counterparty_mail import attempt_history
    with patch('dealroom_sign.mail_relay._request', return_value=(423, {'error': 'relay_quiesced'})):
        for _ in range(7):
            CounterpartyEffect.objects.filter(pk=effect.pk).update(updated_at=timezone.now() - timedelta(hours=1))
            effect = dispatch(effect, access)
    assert attempt_history(effect) == 0 and effect.state == 'pending'


class _Stall(HTTPServer):
    pass


def _stalled_server(trickle):
    """A relay that accepts, then either says nothing or trickles one byte at a time: per-operation timeouts never fire."""
    import socket
    srv = socket.socket()
    srv.bind(('127.0.0.1', 0))
    srv.listen(1)
    state = {'closed': False, 'step': 'new'}

    def serve():
        state['step'] = 'accepting'
        conn, _ = srv.accept()
        state['step'] = 'accepted'
        conn.settimeout(8)
        try:
            conn.recv(65536)
            while True:
                if trickle:
                    conn.sendall(b'H')
                import time as _t
                _t.sleep(0.1)
                if not trickle:
                    if conn.recv(65536) == b'':                          # drains the request body; EOF means the client tore it down
                        raise OSError
        except OSError as exc:
            state['closed'] = True
            state['why'] = repr(exc)
    t = threading.Thread(target=serve, daemon=True)
    t.start()
    return srv, t, state


@pytest.mark.parametrize('trickle', [False, True])
def test_the_relay_call_has_an_end_to_end_deadline_and_tears_the_connection_down(settings, trickle):
    import time as _t
    srv, thread, state = _stalled_server(trickle)
    settings.SIGN_RELAY_URL = 'http://127.0.0.1:%d' % srv.getsockname()[1]
    with patch.object(mail_relay, 'DEADLINE_SECONDS', 0.8):
        started = _t.monotonic()
        with pytest.raises(mail_relay.RelayUncertain) as caught:
            mail_relay.send(b'raw', message_id='<a@amforge.com>', recipient='a@x.test', mode_epoch=1)
        state['cause'] = repr(caught.value.__cause__)
        state['elapsed'] = _t.monotonic() - started
        assert _t.monotonic() - started < 4
        assert mail_relay.status('<a@amforge.com>')['state'] == 'unknown'
    thread.join(5)
    assert state['closed'], state                                        # the socket was closed, not left running in a thread
    assert not [t for t in threading.enumerate() if t.name.startswith('ThreadPoolExecutor')]


def test_a_trickling_connection_close_relay_body_cannot_outlive_the_deadline(settings):
    """HTTP/1.0 framing: http.client forgets its socket after the headers, so the watchdog must hold its own reference."""
    import socket
    import time as _t
    srv = socket.socket()
    srv.bind(('127.0.0.1', 0))
    srv.listen(1)
    state = {}

    def serve():
        conn, _ = srv.accept()
        conn.settimeout(5)
        try:
            conn.recv(65536)
            conn.sendall(b'HTTP/1.0 200 OK\r\nContent-Type: application/json\r\n\r\n')
            for _ in range(100):                                          # at most ~5 s, so a missing deadline fails instead of hanging
                conn.sendall(b' ')
                _t.sleep(0.05)
            conn.close()
        except OSError:
            state['closed'] = True
    t = threading.Thread(target=serve, daemon=True)
    t.start()
    settings.SIGN_RELAY_URL = 'http://127.0.0.1:%d' % srv.getsockname()[1]
    with patch.object(mail_relay, 'DEADLINE_SECONDS', 0.6):
        started = _t.monotonic()
        with pytest.raises(mail_relay.RelayUncertain):
            mail_relay.send(b'raw', message_id='<a@amforge.com>', recipient='a@x.test', mode_epoch=1)
        assert _t.monotonic() - started < 3
    t.join(3)
    assert state.get('closed')
