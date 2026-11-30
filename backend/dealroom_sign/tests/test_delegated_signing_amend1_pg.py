"""Delegated signing D3, amendment 1, on PostgreSQL: the deploy preflight and 0005 (each on its own throwaway database
cloned on the existing server, through the real `manage.py`), and the lock interleavings (two real connections).
Skipped on SQLite. Run with DATABASE_URL pointing at a throwaway PostgreSQL."""
import json
import os
import subprocess
import sys
import threading
import uuid
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from django.db import connection, transaction
from django.utils import timezone

from dealroom_sign import models, sign_for, workflows
from dealroom_sign.client import SignError
from dealroom_sign.management.commands import d3_schema_preflight as pre
from dealroom_sign.models import DelegatedSigning, ObservedSignEvent
from dealroom_sign.tests.test_delegated_signing import DAN, PACKAGE, dw, grant_to_becki, run, sign, signed_op, world  # noqa: F401
from dealroom_sign.tests.test_delegated_signing_amend1 import publish, resolve, voided_review
from dealroom_sign.tests.test_delegated_signing_pg import Park, in_thread, park_bump

POSTGRES = connection.vendor == 'postgresql'
pg = pytest.mark.skipif(not POSTGRES, reason='PostgreSQL (DATABASE_URL=postgres://...)')
locks = [pytest.mark.django_db(transaction=True), pg]
BACKEND = PACKAGE.parent
KIT = 'python manage.py d3_schema_preflight && python manage.py migrate --noinput'
STATES = ('decided', 'staging', 'completing', 'fenced', 'paused', 'needs_review')


# ================================================================ schema and the deploy preflight (own databases)

def admin():
    import psycopg
    return psycopg.connect(os.environ['DATABASE_URL'], autocommit=True)


def url(name):
    return os.environ['DATABASE_URL'].rsplit('/', 1)[0] + '/' + name


def manage(db, *args, shell=None):
    env = {k: v for k, v in os.environ.items() if k != 'PYTHONPATH'}
    env['DATABASE_URL'] = url(db)
    if shell:
        return subprocess.run(['sh', '-c', shell.replace('python', sys.executable, 1).replace('&& python', '&& ' + sys.executable)], cwd=BACKEND, env=env,
                              capture_output=True, text=True)
    return subprocess.run([sys.executable, 'manage.py', *args], cwd=BACKEND, env=env, capture_output=True, text=True)


def catalog(db):
    import psycopg
    with psycopg.connect(url(db), autocommit=True) as conn:
        return pre.snapshot(conn), conn.execute("SELECT count(*) FROM django_migrations WHERE name = '0005_delegated_signing'").fetchone()[0]


def sql(db, *statements):
    import psycopg
    with psycopg.connect(url(db), autocommit=True) as conn:
        for statement in statements:
            conn.execute(statement)


def clone(source):
    name = 'd3pf_' + uuid.uuid4().hex[:10]
    with admin() as conn:
        conn.execute(f'CREATE DATABASE {name} TEMPLATE {source}')
    return name


@pytest.fixture(scope='module')
def templates():
    """`base`: everything up to 0004. `applied`: the amended 0005 on top of it."""
    if not POSTGRES:
        pytest.skip('PostgreSQL only')
    base = 'd3pf_base_' + uuid.uuid4().hex[:8]
    with admin() as conn:
        conn.execute(f'CREATE DATABASE {base}')
    assert manage(base, 'migrate', 'dealroom_sign', '0004_signing_grants', '-v0').returncode == 0
    applied = clone(base)
    done = manage(applied, 'migrate', '-v0')
    assert done.returncode == 0, done.stderr[-800:]
    made = [base, applied]
    yield SimpleNamespace(base=base, applied=applied, made=made)
    with admin() as conn:
        for name in made:
            conn.execute(f'DROP DATABASE IF EXISTS {name} WITH (FORCE)')


@pytest.fixture
def scratch(templates):
    def make(source):
        name = clone(getattr(templates, source))
        templates.made.append(name)
        return name
    return make


@pg
def test_fresh_0005_creates_amended_schema_and_index_includes_needs_review(templates):
    live, recorded = catalog(templates.applied)
    assert recorded == 1 and live['marker'] == pre.MARKER
    index = next(i for i in live['indexes'] if i[1] == 'sign_delegated_one_active')
    assert index[2] and index[3] and index[4] == ['access_id'] and all(f"'{s}'::character varying" in index[5] for s in STATES)
    assert ['dealroom_sign_delegatedsigning', 'client_ua', 'character varying(512)', True, None][:3] == next(
        c for c in live['columns'] if c[:2] == ['dealroom_sign_delegatedsigning', 'client_ua'])[:3]
    assert {c[1] for c in live['columns']} >= {'resolution', 'completion_audit_at', 'delegation_revision', 'principal_write_at', 'voided_at'}


@pg
def test_snapshot_regenerated_from_0005_equals_committed(templates):
    """The committed `d3_schema_amend1.json` cannot drift from the migration: 0005 applied to an empty database gives it exactly."""
    assert catalog(templates.applied)[0] == json.loads(pre.SNAPSHOT.read_text())


@pg
def test_preflight_fresh_install_passes_and_applies_0005(scratch):
    db = scratch('base')
    done = manage(db, shell=KIT)
    assert done.returncode == 0 and 'fresh install' in done.stdout and 'dealroom_sign.0005_delegated_signing' in done.stdout, done.stderr[-500:]
    assert catalog(db)[1] == 1 and catalog(db)[0]['marker'] == pre.MARKER
    again = manage(db, shell=KIT)
    assert again.returncode == 0 and 'amended schema verified' in again.stdout


REMNANTS = {'empty_table': ['CREATE TABLE dealroom_sign_delegationeffect (id uuid)'],
            'nonempty_table': ['CREATE TABLE dealroom_sign_delegatedsigning (id int)', 'INSERT INTO dealroom_sign_delegatedsigning VALUES (1)'],
            'shared_column': ['ALTER TABLE dealroom_sign_workflow ADD COLUMN voided_at timestamptz'],
            'index_name': ['CREATE INDEX sign_delegated_one_active ON dealroom_sign_workflow (id)'],
            'constraint_name': ['ALTER TABLE dealroom_sign_workflow ADD CONSTRAINT sign_delegated_idempotency CHECK (true)']}


@pg
@pytest.mark.parametrize('remnant', sorted(REMNANTS))
def test_preflight_rejects_empty_or_nonempty_remnants_without_record(scratch, remnant):
    db = scratch('base')
    sql(db, *REMNANTS[remnant])
    before = catalog(db)
    done = manage(db, shell=KIT)
    assert done.returncode != 0 and 'D3 remnants' in done.stderr and 'Applying' not in done.stdout, (done.stdout, done.stderr[-400:])
    assert catalog(db) == before and before[1] == 0                      # nothing adopted, nothing recorded, nothing changed


@pg
def test_preflight_rejects_old_0005_record_even_with_empty_tables(scratch):
    db = scratch('base')
    legacy = (PACKAGE / 'tests/fixtures/legacy_0005_delegated_signing.py.txt').as_posix()
    code = ("import importlib.util\nfrom django.db import connection\nfrom django.db.migrations.loader import MigrationLoader\n"
            "from django.db.migrations.recorder import MigrationRecorder\n"
            f"spec = importlib.util.spec_from_file_location('legacy0005', {legacy!r}, submodule_search_locations=None)\n"
            "from importlib.machinery import SourceFileLoader\nmod = SourceFileLoader('legacy0005', " + repr(legacy) + ").load_module()\n"
            "state = MigrationLoader(connection).project_state(('dealroom_sign', '0004_signing_grants'))\n"
            "with connection.schema_editor() as editor:\n    mod.Migration('0005_delegated_signing', 'dealroom_sign').apply(state, editor)\n"
            "MigrationRecorder(connection).record_applied('dealroom_sign', '0005_delegated_signing')\n")
    assert manage(db, 'shell', '-c', code).returncode == 0
    assert catalog(db)[1] == 1 and catalog(db)[0]['marker'] is None
    before = catalog(db)
    done = manage(db, shell=KIT)
    assert done.returncode != 0 and 'not the amended one' in done.stderr and 'Applying' not in done.stdout
    assert catalog(db) == before
    amended = scratch('applied')                                       # the schema is amended but the marker is missing: also refused
    sql(amended, 'COMMENT ON TABLE dealroom_sign_delegatedsigning IS NULL')
    done = manage(amended, shell=KIT)
    assert done.returncode != 0 and 'marker' in done.stderr and 'Applying' not in done.stdout


@pg
def test_preflight_rejects_record_without_schema_and_schema_without_record(scratch):
    record = scratch('base')                                           # a 0005 record, no schema
    sql(record, "INSERT INTO django_migrations (app, name, applied) VALUES ('dealroom_sign', '0005_delegated_signing', now())")
    done = manage(record, shell=KIT)
    assert done.returncode != 0 and 'not the amended one' in done.stderr and 'Applying' not in done.stdout
    schema = scratch('applied')                                        # the schema, no record
    sql(schema, "DELETE FROM django_migrations WHERE name = '0005_delegated_signing'")
    done = manage(schema, shell=KIT)
    assert done.returncode != 0 and 'D3 remnants' in done.stderr and 'Applying' not in done.stdout


@pg
def test_interrupted_0005_leaves_no_partial_schema(scratch):
    db = scratch('base')
    code = ("import importlib\nfrom django.core.management import call_command\n"
            "mod = importlib.import_module('dealroom_sign.migrations.0005_delegated_signing')\n"
            "def boom(apps, editor):\n    raise RuntimeError('interrupted')\n"
            "mod.Migration.operations[-1].code = boom\n"
            "try:\n    call_command('migrate', 'dealroom_sign', '0005_delegated_signing', verbosity=0)\nexcept RuntimeError as exc:\n    print('INTERRUPTED', exc)\n")
    done = manage(db, 'shell', '-c', code)
    assert 'INTERRUPTED interrupted' in done.stdout, done.stderr[-500:]
    live, recorded = catalog(db)
    assert recorded == 0 and live['columns'] == [] and live['indexes'] == [] and live['marker'] is None
    assert manage(db, 'd3_schema_preflight').returncode == 0           # and it is a clean fresh install again


@pg
def test_repeat_deploy_of_amended_schema_with_rows_passes(scratch):
    db = scratch('applied')
    sql(db, "INSERT INTO dealroom_sign_delegationeffect (id, kind, target_email, source_id, state, message_id, payload, last_error, updated_at) "
            "VALUES (gen_random_uuid(), 'slot_open', 'a@example.test', 's1', 'pending', '', '{}', '', now())")
    before = catalog(db)
    done = manage(db, shell=KIT)
    assert done.returncode == 0 and 'amended schema verified' in done.stdout and 'No migrations to apply' in done.stdout, done.stderr[-400:]
    assert catalog(db) == before
    import psycopg
    with psycopg.connect(url(db), autocommit=True) as conn:
        assert conn.execute('SELECT count(*) FROM dealroom_sign_delegationeffect').fetchone()[0] == 1


@pg
def test_preflight_rejects_narrowed_active_index_predicate(scratch):
    db = scratch('applied')
    sql(db, 'DROP INDEX sign_delegated_one_active',
        "CREATE UNIQUE INDEX sign_delegated_one_active ON dealroom_sign_delegatedsigning (access_id) WHERE state = 'needs_review'")
    before = catalog(db)
    assert before[1] == 1 and before[0]['marker'] == pre.MARKER        # the record and the marker are both intact
    done = manage(db, shell=KIT)
    assert done.returncode != 0 and 'index dealroom_sign_delegatedsigning.sign_delegated_one_active' in done.stderr
    assert 'Applying' not in done.stdout and 'Operations to perform' not in done.stdout       # migrate was never invoked
    assert catalog(db) == before


@pg
@pytest.mark.parametrize('change', ['dropped', 'altered'])
def test_preflight_rejects_a_changed_check_on_a_shared_table_column(scratch, change):
    db = scratch('applied')
    check = 'dealroom_sign_signaturerequest_delegation_revision_check'
    sql(db, f'ALTER TABLE dealroom_sign_signaturerequest DROP CONSTRAINT {check}',
        *([f'ALTER TABLE dealroom_sign_signaturerequest ADD CONSTRAINT {check} CHECK (delegation_revision >= -5)'] if change == 'altered' else []))
    before = catalog(db)
    assert before[1] == 1 and before[0]['marker'] == pre.MARKER
    done = manage(db, shell=KIT)
    assert done.returncode != 0 and f'constraint dealroom_sign_signaturerequest.{check}' in done.stderr, (done.stdout, done.stderr[-400:])
    assert 'Operations to perform' not in done.stdout and catalog(db) == before


# ================================================================ lock interleavings

def settle(*threads):
    for thread in threads:
        thread.join(30)
    assert not any(t.is_alive() for t in threads), 'deadlock'


@pytest.mark.parametrize('first', ['decision', 'void'])
def test_decision_and_void_serialize_on_workflow_lock(dw, monkeypatch, first):
    """A decision parked before commit makes Void wait and then capture it; a Void parked before commit makes the
    decision wait (Workflow is its first lock) and then refuse. Never an uncaptured active op."""
    grant_to_becki(dw)
    work, results = dw.slots[DAN].workflow, {}
    if first == 'decision':
        park = park_bump(monkeypatch, 'decide', lambda frame: frame.f_code.co_name == 'decide')
        decider = in_thread('decide', results, lambda: sign(dw).status_code)
        assert park.reached.wait(20), results
        voider = in_thread('void', results, lambda: sign_for.void_workflow(work))
        voider.join(1.5)
        assert voider.is_alive(), 'Void committed while a decision held the Workflow lock'
        park.go.set()
        settle(decider, voider)
        assert results['decide'] == 202 and results['void'] == (True, '')
        assert DelegatedSigning.objects.get().resolution['call'] is None            # in the captured set
    else:
        park = park_bump(monkeypatch, 'void', lambda frame: frame.f_code.co_name == 'void_workflow')
        voider = in_thread('void', results, lambda: sign_for.void_workflow(work))
        assert park.reached.wait(20), results
        decider = in_thread('decide', results, lambda: sign(dw).status_code)
        decider.join(1.0)
        assert decider.is_alive(), 'the decision did not wait for the Workflow lock'
        park.go.set()
        settle(decider, voider)
        assert results['decide'] == 409 and not DelegatedSigning.objects.exists()


@pytest.mark.parametrize('parked', ['resolve', 'cancel'])
def test_cancel_and_resolve_do_not_deadlock(dw, monkeypatch, parked):
    """A rejected request whose slot A is in review, slot B's lost Finish allowed the Void: the cancel and A's Resolve
    interleave at the revision bump, the last lock either takes. One order (Workflow, op, revision): no cycle."""
    grant_to_becki(dw)
    sign(dw)
    dw.fake.fail['complete'] = 'lose'
    run(dw)
    dw.fake.status = 'REJECTED'
    sign_for.advance(DelegatedSigning.objects.get(), dw.fake)
    op = DelegatedSigning.objects.get()
    assert op.state == 'needs_review' and op.resolution['closed']['status'] == 'REJECTED'
    work = dw.slots[DAN].workflow
    sign_for.void_workflow(work)
    results = {}
    where = (lambda frame: frame.f_code.co_name == '_set') if parked == 'resolve' else (lambda frame: frame.f_code.co_name == 'cancel_voided')
    park = park_bump(monkeypatch, parked, where)
    names = {'resolve': lambda: resolve(dw, op).status_code, 'cancel': lambda: sign_for.cancel_voided(lambda w: dw.fake.envelope())}
    first = in_thread(parked, results, names[parked])
    assert park.reached.wait(20), results
    other = 'cancel' if parked == 'resolve' else 'resolve'
    second = in_thread(other, results, names[other])
    second.join(1.0)
    park.go.set()
    settle(first, second)
    assert not any(isinstance(v, BaseException) for v in results.values()), results
    stored = DelegatedSigning.objects.get()
    assert stored.state in ('needs_review', 'terminal') and models.Workflow.objects.get(pk=work.pk).state == 'cancelled'
    if stored.state == 'needs_review':                          # the cancel won, the resolve was refused or came after: retry settles it
        assert resolve(dw, stored).status_code == 200
    assert DelegatedSigning.objects.get().error == 'resolved'


def test_decision_and_reconcile_provision_do_not_deadlock(dw, monkeypatch):
    """Reconciliation holds the Workflow lock and then locks SignerAccess (provision); a decision takes Workflow first too."""
    grant_to_becki(dw)
    work = dw.slots[DAN].workflow
    models.SignerAccess.objects.filter(native_recipient_id='101').update(native_token='o')
    from dealroom_sign import counterparty
    real, park, results = counterparty.provision, Park(), {}

    def parked_provision(*args, **kwargs):
        if threading.current_thread().name == 'reconcile':
            park.reached.set()
            assert park.go.wait(20)
        return real(*args, **kwargs)
    monkeypatch.setattr(counterparty, 'provision', parked_provision)
    client = Mock()
    client.audit.return_value = []
    envelope = dw.fake.envelope()
    reconciler = in_thread('reconcile', results, lambda: workflows.reconcile(work, client, envelope).pk)
    assert park.reached.wait(20), results
    decider = in_thread('decide', results, lambda: sign(dw).status_code)
    decider.join(1.0)
    assert decider.is_alive(), 'the decision did not wait behind the Workflow lock'
    park.go.set()
    settle(reconciler, decider)
    assert results['reconcile'] == work.pk and results['decide'] in (202, 409), results


def test_evidence_and_resolve_race_one_wins(dw, monkeypatch):
    """Evidence and Resolve contend for the same op: whichever commits first stands; the loser changes nothing it must not."""
    op = voided_review(dw)
    dw.fake._finish()
    load = lambda: DelegatedSigning.objects.select_related('access__workflow', 'grant', 'delegate__send_user').get(pk=op.pk)
    gateway = Mock()
    gateway.read.side_effect, gateway.audit.side_effect = dw.fake.envelope, lambda: list(dw.fake.audit_rows)
    results = {}
    park = park_bump(monkeypatch, 'evidence', lambda frame: frame.f_code.co_name == '_set')
    evidence = in_thread('evidence', results, lambda: sign_for._review(load(), gateway))
    assert park.reached.wait(20), results
    resolver = in_thread('resolve', results, lambda: resolve(dw, op).status_code)
    resolver.join(1.0)
    assert resolver.is_alive()                                          # it waits for the Workflow lock the evidence write holds
    park.go.set()
    settle(evidence, resolver)
    stored = DelegatedSigning.objects.get()
    assert results['resolve'] == 409 and (stored.state, stored.error) == ('terminal', 'completed_after_void') and stored.completion_audit_id


def test_cancel_takes_the_op_rows_before_the_revision_row_against_a_dispatcher_write(dw, monkeypatch):
    """Gate 3 r2 #9: a dispatcher state write (op row, then the revision row, no Workflow lock) is parked at its bump
    while the cancel runs. The cancel locks its op rows before the revision row, so it waits for the op and the write
    finishes; the other order would have each wait for the other's row."""
    grant_to_becki(dw)
    sign(dw)
    dw.fake.fail['complete'] = 'lose'
    run(dw)
    dw.fake.status = 'REJECTED'
    sign_for.advance(DelegatedSigning.objects.get(), dw.fake)
    op = DelegatedSigning.objects.select_related('access__workflow').get()
    assert op.state == 'needs_review'
    sign_for.void_workflow(dw.slots[DAN].workflow)
    results = {}
    park = park_bump(monkeypatch, 'dispatcher', lambda frame: frame.f_code.co_name == '_set')
    writer = in_thread('dispatcher', results, lambda: sign_for._set(op, resolution=op.resolution))
    assert park.reached.wait(20), results
    canceller = in_thread('cancel', results, lambda: sign_for.cancel_voided(lambda w: dw.fake.envelope()))
    canceller.join(1.0)
    park.go.set()
    settle(writer, canceller)
    assert not any(isinstance(v, BaseException) for v in results.values()), results
    assert models.Workflow.objects.get(pk=dw.slots[DAN].workflow.pk).state == 'cancelled'


def test_evidence_in_hand_while_resolve_holds_the_lock_is_persisted_then_appended(dw, monkeypatch):
    """B4, the other order: a bound completion row is in hand while Resolve holds the Workflow lock. The evidence is
    persisted at once (no Workflow lock, nothing waits) and appended by the next dispatcher pass after Resolve commits."""
    op = voided_review(dw)
    dw.fake._finish()
    load = lambda: DelegatedSigning.objects.select_related('access__workflow', 'grant', 'delegate__send_user').get(pk=op.pk)
    gateway = Mock()
    gateway.read.side_effect, gateway.audit.side_effect = dw.fake.envelope, lambda: list(dw.fake.audit_rows)
    results = {}
    park = park_bump(monkeypatch, 'resolve', lambda frame: frame.f_code.co_name == '_set')
    resolver = in_thread('resolve', results, lambda: resolve(dw, op).status_code)
    assert park.reached.wait(20), results
    evidence = in_thread('evidence', results, lambda: sign_for._review(load(), gateway))
    evidence.join(5)
    assert not evidence.is_alive()                                      # it did not wait for the lock
    park.go.set()
    settle(resolver)
    sign_for.run_once()                                                 # the next dispatcher pass
    stored = DelegatedSigning.objects.get()
    assert results['resolve'] == 200 and (stored.state, stored.error) == ('terminal', 'resolved')
    assert ObservedSignEvent.objects.filter(kind='signer.delegation_completed_after_resolution').count() == 1
    assert stored.resolution['resolved_by_login'] == DAN and not stored.completion_audit_id        # the resolution itself is untouched


def test_resolve_holding_the_lock_past_the_retry_window_then_commit_keeps_evidence_applied_once(dw, monkeypatch):
    """Gate 3 r3 (r1 #1): Resolve holds the Workflow lock longer than any retry window and then commits. The evidence
    survives and is applied exactly once, whichever pass sees it, however many passes run."""
    import time
    monkeypatch.setattr(sign_for, 'LOCK_TIMEOUT', '200ms')
    monkeypatch.setattr(sign_for, 'EVIDENCE_ATTEMPTS', 3, raising=False)         # the old retry window: 3 x 200 ms
    op = voided_review(dw)
    dw.fake._finish()
    load = lambda: DelegatedSigning.objects.select_related('access__workflow', 'grant', 'delegate__send_user').get(pk=op.pk)
    gateway = Mock()
    gateway.read.side_effect, gateway.audit.side_effect = dw.fake.envelope, lambda: list(dw.fake.audit_rows)
    results = {}
    park = park_bump(monkeypatch, 'resolve', lambda frame: frame.f_code.co_name == '_set')
    resolver = in_thread('resolve', results, lambda: resolve(dw, op).status_code)
    assert park.reached.wait(20), results
    evidence = in_thread('evidence', results, lambda: sign_for._review(load(), gateway))
    time.sleep(2.0)                                                     # well past the retry window
    park.go.set()
    settle(resolver, evidence)
    assert results['resolve'] == 200
    for _ in range(3):
        sign_for.run_once()
    appended = ObservedSignEvent.objects.filter(kind='signer.delegation_completed_after_resolution')
    assert appended.count() == 1
    assert models.DelegationEvidence.objects.count() == 1 and models.DelegationEvidence.objects.get().applied_at is not None


def test_two_passes_apply_one_piece_of_evidence_once(dw, monkeypatch):
    """Two dispatcher passes at the same instant: the lock is taken NOWAIT and `applied_at` is set in the applying
    transaction, so the fact and the notice are written once."""
    grant_to_becki(dw)
    sign(dw)
    DelegatedSigning.objects.update(state='completing', step='complete:dispatched', dispatched_at=timezone.now())
    op = DelegatedSigning.objects.select_related('access__workflow', 'grant', 'delegate__send_user').get()
    sign_for.persist_evidence(op, {'id': 'audit-1', 'createdAt': '2026-11-30T10:00:00+00:00'})
    results = {}
    threads = [in_thread(f'pass{i}', results, lambda: sign_for.run_once()) for i in range(2)]
    settle(*threads)
    assert not any(isinstance(v, BaseException) for v in results.values()), results
    sign_for.run_once()
    assert ObservedSignEvent.objects.filter(kind='signer.delegated_completed').count() == 1
    assert DelegatedSigning.objects.get().state == 'signed'


def test_dispatcher_state_write_is_bounded_when_the_revision_row_is_held(dw, monkeypatch):
    """Gate 3 r2 #9: `_set` outside a lock section never waits unboundedly for the revision row (op -> revision)."""
    import time
    from django.db import OperationalError
    monkeypatch.setattr(sign_for, 'LOCK_TIMEOUT', '1s')
    grant_to_becki(dw)
    sign(dw)
    op = DelegatedSigning.objects.select_related('access__workflow').get()
    park, results = Park(), {}

    def hold_revision():
        with transaction.atomic():
            models.SignatureRequest.objects.select_for_update().get(workflow_id=op.access.workflow_id)
            park.reached.set()
            park.go.wait(8)
    holder = in_thread('holder', results, hold_revision)
    assert park.reached.wait(20), results
    started = time.monotonic()
    with pytest.raises(OperationalError):
        sign_for._set(op, error='probe')
    waited = time.monotonic() - started
    park.go.set()
    settle(holder)
    assert waited < 4 and DelegatedSigning.objects.get().error != 'probe'


def test_certificate_filed_in_publication_transaction_and_vetoed_by_void(dw):
    signed_op(dw)
    work, seen = dw.slots[DAN].workflow, {}
    from dealroom_sign.delegation_certificate import render as real

    def void_during_generation(data):
        thread = in_thread('void', seen, lambda: sign_for.void_workflow(work))
        thread.join(10)
        seen['finished_during_render'] = not thread.is_alive()                # no lock is held while the certificate is generated
        return real(data)
    with patch('dealroom_sign.delegation_certificate.render', side_effect=void_during_generation), pytest.raises(SignError) as vetoed:
        publish(dw)
    assert seen['finished_during_render'] and seen['void'] == (True, '') and vetoed.value.code == 'completed_after_void'
    assert not models.ExecutedArtifact.objects.exists()
    # and the artifacts, the certificate and its fact are one transaction: a failure on the last write leaves none of them
    models.Workflow.objects.filter(pk=work.pk).update(voided_at=None)
    real_fact = workflows.record_fact

    def failing(workflow, kind, *args, **kwargs):
        if kind == 'signer.delegation_certificate':
            raise RuntimeError('rolled back')
        return real_fact(workflow, kind, *args, **kwargs)
    with patch('dealroom_sign.workflows.record_fact', side_effect=failing), pytest.raises(RuntimeError):
        publish(dw)
    assert not models.ExecutedArtifact.objects.exists() and models.Workflow.objects.get(pk=work.pk).state != 'done'
    assert publish(dw).state == 'done' and models.ExecutedArtifact.objects.filter(kind='delegation_certificate').count() == 1


for _test in (test_decision_and_void_serialize_on_workflow_lock, test_cancel_and_resolve_do_not_deadlock, test_decision_and_reconcile_provision_do_not_deadlock,
              test_evidence_and_resolve_race_one_wins, test_evidence_in_hand_while_resolve_holds_the_lock_is_persisted_then_appended, test_resolve_holding_the_lock_past_the_retry_window_then_commit_keeps_evidence_applied_once, test_two_passes_apply_one_piece_of_evidence_once, test_cancel_takes_the_op_rows_before_the_revision_row_against_a_dispatcher_write, test_dispatcher_state_write_is_bounded_when_the_revision_row_is_held, test_certificate_filed_in_publication_transaction_and_vetoed_by_void):
    _test.pytestmark = [*getattr(_test, 'pytestmark', []), *locks]
