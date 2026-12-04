"""Release sign-delegation-2, bug 5 on PostgreSQL: a recipient's consent (or entry) while a reconcile of the same request
is inside its transaction. Reconciliation locks Workflow first, then each SignerAccess (`provision`). The recipient's
session rotation (`new_session`) used to lock its SignerAccess first and the Workflow second (`select_related` +
`select_for_update` locks both, in that order), so the two transactions could deadlock and PostgreSQL aborted one: the
recipient saw a 500 on `/s/session/consent`, or the reconcile failed. Live finding on BTP: a second recipient's link,
opened right after the first recipient signed (the poller reconciles then), answered 500 on consent.

The reconcile side here is the real `provision` (the exact lock sequence of `workflows._reconcile_locked`), parked
inside its transaction after the Workflow lock until the recipient's request is waiting on a lock."""
import threading
import time
from unittest.mock import patch

import pytest
from django.db import connection, connections, transaction
from django.test import Client

from dealroom_sign.counterparty import COOKIE, get_session, provision
from dealroom_sign.models import Workflow
from dealroom_sign.tests.test_gate3_routes import BASE
from dealroom_sign.tests.test_live_acceptance_r6 import FormPage
from dealroom_sign.tests.test_second_recipient_session import consent, enter, pair, recipients, two_signers  # noqa: F401
from dealroom_sign.tests.test_workflows import fixture, pdf  # noqa: F401

pytestmark = [pytest.mark.django_db(transaction=True),
              pytest.mark.skipif(connection.vendor != 'postgresql', reason='PostgreSQL lock order (DATABASE_URL=postgres://...)')]


def waiting_locks():
    with connections['default'].cursor() as cursor:
        cursor.execute('SELECT count(*) FROM pg_locks WHERE NOT granted')
        return cursor.fetchone()[0]


def run(name, results, fn):
    def body():
        try:
            results[name] = fn()
        except BaseException as exc:
            results[name] = exc
        finally:
            connection.close()
    thread = threading.Thread(target=body, name=name, daemon=True)
    thread.start()
    return thread


def reconcile_parked(work, env, parked, release):
    with transaction.atomic():
        Workflow.objects.select_for_update().get(pk=work.pk)          # reconciliation's first lock
        parked.set()
        assert release.wait(20)
        return [a.pk for a in provision(work, env)]                   # then every SignerAccess, FOR UPDATE


@pytest.mark.parametrize('step', ['consent', 'enter'])
def test_a_recipient_request_and_a_reconcile_never_deadlock(pair, step):
    work, env, first, second = pair
    browser = Client(enforce_csrf_checks=True, raise_request_exception=False)
    assert consent(browser, enter(browser, first, env), env).status_code == 303     # Avery's session in this browser
    document = enter(browser, second, env) if step == 'consent' else None
    if step == 'enter':
        from dealroom_sign.counterparty import capability
        path = '/s/' + capability(second)
        landing = FormPage(browser.get(path, **BASE), path)
    results, parked, release = {}, threading.Event(), threading.Event()
    reconciler = run('reconcile', results, lambda: reconcile_parked(work, env, parked, release))
    assert parked.wait(20), results
    before = waiting_locks()

    def recipient():
        with patch('dealroom_sign.recipient_proxy.reconcile_native', return_value=env):
            if step == 'consent':
                return document.submit(browser, '/s/session/consent', agree='on')
            return browser.post(path + '/enter', landing.forms[path + '/enter'], **landing.headers(fetch=True))
    request = run('recipient', results, recipient)
    deadline = time.monotonic() + 10
    while waiting_locks() <= before and time.monotonic() < deadline:   # the recipient's request is now waiting on a lock
        time.sleep(0.05)
    release.set()
    reconciler.join(30)
    request.join(30)
    assert not isinstance(results.get('reconcile'), BaseException), results
    response = results.get('recipient')
    assert not isinstance(response, BaseException), results
    assert response.status_code == (303 if step == 'consent' else 200), response.status_code
    session = get_session(browser.cookies[COOKIE].value)
    assert session is not None and session.access_id == second.pk
