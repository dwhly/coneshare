"""D4 on PostgreSQL: a Void commits on a second connection while the TSA call is genuinely in flight. Skipped on SQLite."""
from unittest.mock import patch

import pytest
from django.db import connection

from dealroom_sign import models, sign_for, timestamps
from dealroom_sign.client import SignError
from dealroom_sign.models import CounterpartyEffect, ExecutedArtifact
from dealroom_sign.tests.test_delegated_signing import DAN, dw, signed_op, world  # noqa: F401
from dealroom_sign.tests.test_delegated_signing_pg import in_thread
from dealroom_sign.tests.test_delegation_d4 import sealed_set, tsa, tsa_server, loopback_only  # noqa: F401
from dealroom_sign.tests.test_delegated_signing_amend1 import publish

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.skipif(connection.vendor != 'postgresql', reason='PostgreSQL (DATABASE_URL=postgres://...)')]


def test_void_commits_on_a_second_connection_while_the_tsa_call_is_in_flight(dw, tsa):  # noqa: F811
    signed_op(dw)
    sealed = sealed_set(tsa)
    work = dw.slots[DAN].workflow
    seen, results = {}, {}
    real = timestamps.stamp

    def watched(pdf):
        seen['in_atomic_block'] = connection.in_atomic_block          # the publishing thread's own connection: autocommit, no open transaction
        return real(pdf)
    tsa.mode = 'slow'
    tsa.release.clear()
    tsa.arrived.clear()
    try:
        with patch('dealroom_sign.timestamps.stamp', side_effect=watched):
            publisher = in_thread('publish', results, lambda: publish(dw, sealed=sealed))
            assert tsa.arrived.wait(30), results                       # the TSA request is open
            assert publisher.is_alive()
            voided, _ = sign_for.void_workflow(work)                   # commits now: nothing held it
            assert voided and models.Workflow.objects.get(pk=work.pk).voided_at is not None
            assert publisher.is_alive()                                # still waiting on the TSA
            tsa.release.set()
            publisher.join(60)
    finally:
        tsa.release.set()
    assert not publisher.is_alive()
    assert seen == {'in_atomic_block': False}
    assert isinstance(results['publish'], SignError) and results['publish'].code == 'completed_after_void', results
    assert not ExecutedArtifact.objects.exists() and not CounterpartyEffect.objects.exists()
