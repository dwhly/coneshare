"""Release sign-delegation-2, review r1: the counterparty mail worker's claim locks ONLY its effect row. It used to lock
the effect, its SignerAccess and the Workflow in one statement (`select_related` + `select_for_update`), in an order the
query plan picks, while a recipient's session rotation holds the Workflow row and waits for the SignerAccess: a second
deadlock against the workflow-first order. Deterministic form: with a session transaction holding the Workflow row (as
`counterparty.lock_workflow_first` does), the claim must not wait for any lock (lock_timeout 2 s)."""
import threading

import pytest
from django.db import connection, transaction

from dealroom_sign import counterparty_mail
from dealroom_sign.models import CounterpartyEffect, Workflow
from dealroom_sign.tests.test_second_recipient_session import pair, recipients, two_signers  # noqa: F401
from dealroom_sign.tests.test_workflows import fixture, pdf  # noqa: F401

pytestmark = [pytest.mark.django_db(transaction=True),
              pytest.mark.skipif(connection.vendor != 'postgresql', reason='PostgreSQL row locks (DATABASE_URL=postgres://...)')]


class Claimed(Exception):
    pass


def test_the_mail_claim_never_waits_on_the_workflow_or_signer_rows(pair):
    work, env, first, second = pair
    effect = CounterpartyEffect.objects.filter(access=second).first() or CounterpartyEffect.objects.create(
        access=second, kind='invitation', state='pending', source_id='r1-claim')
    held, release, result = threading.Event(), threading.Event(), {}

    def session_transaction():
        try:
            with transaction.atomic():
                Workflow.objects.select_for_update(no_key=True).filter(pk=work.pk).values_list('pk', flat=True).first()
                from dealroom_sign.models import SignerAccess
                SignerAccess.objects.select_for_update(of=('self',)).filter(workflow=work).values_list('pk', flat=True).count()
                held.set()
                release.wait(20)
        finally:
            connection.close()

    def stop_after_claim(found):
        raise Claimed()

    def claim():
        try:
            with transaction.atomic():
                with connection.cursor() as cursor:
                    cursor.execute("SET LOCAL lock_timeout = '2s'")
                try:
                    with pytest.MonkeyPatch.context() as mp:
                        mp.setattr(counterparty_mail, 'attempt_history', stop_after_claim)
                        counterparty_mail.send_effect(effect.pk)
                except Claimed:
                    result['claimed'] = True
                except Exception as exc:
                    result['error'] = repr(exc)[:200]
        finally:
            connection.close()

    holder = threading.Thread(target=session_transaction, daemon=True)
    holder.start()
    assert held.wait(20)
    worker = threading.Thread(target=claim, daemon=True)
    worker.start()
    worker.join(20)
    release.set()
    holder.join(20)
    assert result == {'claimed': True}, result
