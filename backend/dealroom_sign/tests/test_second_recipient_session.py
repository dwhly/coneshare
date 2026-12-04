"""Release sign-delegation-2 (live finding on BTP, same code as AmForge): a browser that already holds one recipient's
signing session opens a SECOND recipient's personal link. That used to answer 500 on `/s/session/consent`. The second
link must work (its own session, its own consent, its own signing page), and the first recipient's session must not
carry over. Fictional data only."""
from unittest.mock import patch

import pytest
from django.core.cache import cache
from django.db import transaction
from django.test import Client
from django.utils import timezone

from dealroom_sign.counterparty import COOKIE, capability, get_session, provision
from dealroom_sign.models import SignerSession
from dealroom_sign.tests.test_gate3_routes import BASE, ORIGIN
from dealroom_sign.tests.test_live_acceptance_r6 import FormPage
from dealroom_sign.tests.test_workflows import envelope, fixture, linked, pdf  # noqa: F401

pytestmark = pytest.mark.django_db


@pytest.fixture
def recipients():
    return [{'email': 'avery@example.test', 'name': 'Avery Example', 'role': 'SIGNER', 'fields': [
                {'type': 'SIGNATURE', 'page': 1, 'positionX': 10, 'positionY': 70, 'width': 30, 'height': 10}]},
            {'email': 'robin@example.test', 'name': 'Robin Example', 'role': 'SIGNER', 'fields': [
                {'type': 'SIGNATURE', 'page': 1, 'positionX': 50, 'positionY': 70, 'width': 30, 'height': 10}]}]


@pytest.fixture
def pair(fixture, settings):  # noqa: F811
    settings.SIGN_RECIPIENT_ORIGIN = ORIGIN
    settings.SIGN_CAPABILITY_KEY = 'test-purpose-key-not-a-proxy-key'
    settings.CACHES = {'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache'}}
    work = linked(fixture)
    env = two_signers(work)
    with transaction.atomic():                     # provision locks rows (FOR UPDATE), as reconciliation does
        first, second = provision(work, env)
    return work, env, first, second


def two_signers(work, status='PENDING'):
    env = envelope(work, status)
    now = timezone.now().isoformat()
    env['recipients'] = [
        {'id': 1, 'email': 'avery@example.test', 'name': 'Avery Example', 'role': 'SIGNER', 'signingStatus': 'NOT_SIGNED',
         'token': 'private-recipient-token-one', 'sentAt': now},
        {'id': 2, 'email': 'robin@example.test', 'name': 'Robin Example', 'role': 'SIGNER', 'signingStatus': 'NOT_SIGNED',
         'token': 'private-recipient-token-two', 'sentAt': now}]
    return env


def enter(browser, access, env):
    """Open the personal link, Continue, then load the welcome (consent) page, exactly as the browser does."""
    path = '/s/' + capability(access)
    landing = browser.get(path, **BASE)
    assert landing.status_code == 200
    document = FormPage(landing, path)
    entered = browser.post(path + '/enter', document.forms[path + '/enter'], **document.headers(fetch=True))
    assert entered.status_code == 200, entered.status_code
    with patch('dealroom_sign.recipient_proxy.reconcile_native', return_value=env):
        context = browser.get(entered.json()['url'], **BASE)
    assert context.status_code == 200
    return FormPage(context, entered.json()['url'])


def consent(browser, document, env):
    with patch('dealroom_sign.recipient_proxy.reconcile_native', return_value=env):
        return document.submit(browser, '/s/session/consent', agree='on')


def test_second_recipient_link_in_a_browser_holding_the_first_recipients_session(pair):
    cache.clear()
    work, env, first, second = pair
    browser = Client(enforce_csrf_checks=True, raise_request_exception=False)
    done = consent(browser, enter(browser, first, env), env)
    assert done.status_code == 303 and done['Location'] == '/sign/' + first.native_token
    first_raw = browser.cookies[COOKIE].value
    # Avery's session is live in this browser. Now Robin's link is opened in the same browser.
    document = enter(browser, second, env)
    result = consent(browser, document, env)
    assert result.status_code == 303, result.status_code
    assert result['Location'] == '/sign/' + second.native_token
    session = get_session(browser.cookies[COOKIE].value)
    assert session.access_id == second.pk and session.consented_at
    assert get_session(first_raw) is None              # the first recipient's session does not survive in this browser
    assert not SignerSession.objects.filter(access=first, expires_at__gt=timezone.now()).exclude(
        session_hash=session.session_hash).filter(consented_at__isnull=False, issued_at__gt=session.issued_at).exists()


def test_second_recipient_link_after_the_first_signed_and_saw_the_return_page(pair):
    """The BTP walk exactly: Avery signs and lands on the return page, then Robin's link opens in the same browser."""
    from dealroom_sign.counterparty import observe_completion
    cache.clear()
    work, env, first, second = pair
    browser = Client(enforce_csrf_checks=True, raise_request_exception=False)
    assert consent(browser, enter(browser, first, env), env).status_code == 303
    signed = two_signers(work)
    signed['recipients'][0].update(signingStatus='SIGNED', signedAt=timezone.now().isoformat())
    observe_completion(first, timezone.now())
    with patch('dealroom_sign.recipient_proxy.reconcile_native', return_value=signed):
        returned = browser.get('/s/return/' + str(work.pk), **BASE)
    assert returned.status_code == 200
    document = enter(browser, second, signed)
    result = consent(browser, document, signed)
    assert result.status_code == 303, result.status_code
    assert result['Location'] == '/sign/' + second.native_token


def test_second_recipient_link_before_the_first_consented(pair):
    cache.clear()
    work, env, first, second = pair
    browser = Client(enforce_csrf_checks=True, raise_request_exception=False)
    stale = enter(browser, first, env)                 # Avery's consent page stays open in one tab
    document = enter(browser, second, env)             # Robin's link opens in another tab of the same browser
    result = consent(browser, document, env)
    assert result.status_code == 303 and result['Location'] == '/sign/' + second.native_token
    # The stale tab submits Avery's consent form: the browser now holds Robin's session, so it must not consent for
    # anyone silently, and must answer with a clear page, never a 500.
    late = consent(browser, stale, env)
    assert late.status_code in {303, 403}, late.status_code
    if late.status_code == 303:
        assert late['Location'] == '/sign/' + second.native_token
