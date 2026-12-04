"""Release sign-delegation-2, review r1: the counterparty mail worker's claim locks ONLY its effect row. It used to lock
the effect, its SignerAccess and the Workflow in one statement (`select_related` + `select_for_update`), in an order the
query plan picks, while a recipient's session rotation holds the Workflow row and waits for the SignerAccess: a second
deadlock against the workflow-first order. Deterministic form: with a session transaction holding the Workflow row (as
`counterparty.lock_workflow_first` does), the claim must not wait for any lock (lock_timeout 2 s)."""
import threading
import time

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
                list(SignerAccess.objects.select_for_update(of=('self',)).filter(workflow=work).values_list('pk', flat=True))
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


@pytest.mark.parametrize('operation', ['finalise', 'retry'])
def test_the_mail_finalisation_takes_the_workflow_before_the_signer_row(pair, operation):
    """Review r2 (BLOCKER): finalising a send wrote the SignerAccess and then inserted an event referencing the Workflow,
    holding the effect/signer rows while waiting for the Workflow, against a reconcile that holds the Workflow (FOR UPDATE)
    and then waits for the signer row. Deterministic form: a transaction holds the Workflow FOR UPDATE; the finalisation
    starts and must wait on the Workflow WITHOUT holding the signer row, so the holder can still lock the signer rows
    (lock_timeout 2 s) before it releases the Workflow."""
    from dealroom_sign.models import SignerAccess
    work, env, first, second = pair
    effect = CounterpartyEffect.objects.filter(access=second).first() or CounterpartyEffect.objects.create(
        access=second, kind='invitation', state='pending', source_id='r2-finalise')
    CounterpartyEffect.objects.filter(pk=effect.pk).update(state='running', last_error='')
    effect = CounterpartyEffect.objects.select_related('access__workflow').get(pk=effect.pk)
    effect.state, effect.last_error = 'succeeded', ''
    if operation == 'retry':                # review r3: the manual retry of a failed send follows the same order
        CounterpartyEffect.objects.filter(pk=effect.pk).update(state='failed')
        from django.contrib.auth import get_user_model
        actor = get_user_model().objects.first() or get_user_model().objects.create(username='r3-actor')
    holder_has_workflow, release, result = threading.Event(), threading.Event(), {}

    def reconcile_like():
        try:
            with transaction.atomic():
                with connection.cursor() as cursor:
                    cursor.execute("SET LOCAL lock_timeout = '2s'")
                Workflow.objects.select_for_update().get(pk=work.pk)           # reconciliation's first lock
                holder_has_workflow.set()
                assert release.wait(20)
                list(SignerAccess.objects.select_for_update(of=('self',)).filter(workflow=work))   # then each signer row
                result['signer_rows'] = True
        except Exception as exc:
            result['holder'] = repr(exc)[:200]
        finally:
            connection.close()

    def finalise():
        try:
            if operation == 'retry':
                result['finalised'] = counterparty_mail.retry_email(effect, actor).state == 'pending'
            else:
                result['finalised'] = counterparty_mail.finalize(effect, 1)
        except Exception as exc:
            result['worker'] = repr(exc)[:200]
        finally:
            connection.close()

    holder = threading.Thread(target=reconcile_like, daemon=True)
    holder.start()
    assert holder_has_workflow.wait(20)
    worker = threading.Thread(target=finalise, daemon=True)
    worker.start()
    time.sleep(1.0)                      # the finalisation is now waiting (workflow-first) or holds the signer row (old order)
    release.set()
    holder.join(20)
    worker.join(20)
    assert result == {'signer_rows': True, 'finalised': True}, result
