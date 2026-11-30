"""Deploy preflight for delegated-signing 0005 (amendment 1 §4.1 Rollout). Reads the catalog only.

Run before `migrate` on every deploy: `python manage.py d3_schema_preflight && python manage.py migrate --noinput`.
Three cases, anything else stops the deploy with a message naming the failing check:
* fresh: no `0005_delegated_signing` record, and no D3 table, shared-table column, index, constraint or marker
  exists, empty or not (nothing adopts remnants);
* installed: a 0005 record, and the live D3 schema equals `d3_schema_amend1.json` exactly (columns, constraints,
  index validity, uniqueness and predicate) plus the `d3_schema_revision=amend-1-evidence` marker;
* inconsistent: everything else. The command never runs migrate, never fakes a record and never adopts remnants."""
import json
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError
from django.db import connections

SNAPSHOT = Path(__file__).resolve().parents[2] / 'd3_schema_amend1.json'
MIGRATION = '0005_delegated_signing'
MARKER = 'd3_schema_revision=amend-1-evidence'
TABLES = ('dealroom_sign_delegatedsigning', 'dealroom_sign_delegationeffect', 'dealroom_sign_delegationevidence')
SHARED = (('dealroom_sign_signaturerequest', 'delegation_revision'), ('dealroom_sign_signeraccess', 'principal_write_at'),
          ('dealroom_sign_workflow', 'voided_at'))
SQL_COLUMNS = """SELECT c.relname, a.attname, format_type(a.atttypid, a.atttypmod), a.attnotnull, pg_get_expr(d.adbin, d.adrelid)
  FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid JOIN pg_namespace n ON n.oid = c.relnamespace
  LEFT JOIN pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum
  WHERE n.nspname = current_schema() AND a.attnum > 0 AND NOT a.attisdropped AND c.relkind = 'r' AND (c.relname = ANY(%s) OR {shared})
  ORDER BY 1, 2"""
SQL_CONSTRAINTS = """SELECT c.relname, k.conname, k.contype, pg_get_constraintdef(k.oid) FROM pg_constraint k
  JOIN pg_class c ON c.oid = k.conrelid JOIN pg_namespace n ON n.oid = c.relnamespace
  WHERE n.nspname = current_schema() AND (c.relname = ANY(%s) OR (c.relname = ANY(%s) AND EXISTS (
    SELECT 1 FROM unnest(k.conkey) u(attnum) JOIN pg_attribute a ON a.attrelid = k.conrelid AND a.attnum = u.attnum
    WHERE a.attname = ANY(%s)))) ORDER BY 1, 2"""
SQL_INDEXES = """SELECT t.relname, i.relname, x.indisvalid, x.indisunique,
    ARRAY(SELECT a.attname FROM unnest(x.indkey) WITH ORDINALITY k(attnum, ord) JOIN pg_attribute a
          ON a.attrelid = t.oid AND a.attnum = k.attnum ORDER BY k.ord), pg_get_indexdef(x.indexrelid)
  FROM pg_index x JOIN pg_class t ON t.oid = x.indrelid JOIN pg_class i ON i.oid = x.indexrelid
  JOIN pg_namespace n ON n.oid = t.relnamespace WHERE n.nspname = current_schema() AND t.relname = ANY(%s) ORDER BY 1, 2"""
SQL_MARKER = "SELECT obj_description(c.oid, 'pg_class') FROM pg_class c WHERE c.oid = to_regclass(%s)"


def snapshot(connection):
    """The live D3 schema as plain data (also how `d3_schema_amend1.json` is generated)."""
    tables = list(TABLES)
    shared = ' OR '.join(f"(c.relname = '{t}' AND a.attname = '{col}')" for t, col in SHARED)
    with connection.cursor() as cursor:
        cursor.execute(SQL_COLUMNS.format(shared=shared), [tables])
        columns = [list(r) for r in cursor.fetchall()]
        cursor.execute(SQL_CONSTRAINTS, [tables, sorted({t for t, _ in SHARED}), sorted({c for _, c in SHARED})])     # and any check on a D3 column of a shared table
        constraints = [list(r) for r in cursor.fetchall()]
        cursor.execute(SQL_INDEXES, [tables])
        indexes = [[r[0], r[1], r[2], r[3], list(r[4]), r[5]] for r in cursor.fetchall()]
        cursor.execute(SQL_MARKER, [TABLES[0]])
        marker = (cursor.fetchone() or [None])[0]
    return {'columns': columns, 'constraints': constraints, 'indexes': indexes, 'marker': marker}


def remnants(connection, expected):
    """Names of D3 objects present in a database that has no 0005 record."""
    found = []
    names = {c[1] for c in expected['constraints']} | {i[1] for i in expected['indexes']}
    with connection.cursor() as cursor:
        cursor.execute("SELECT relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
                       "WHERE n.nspname = current_schema() AND relname = ANY(%s)", [[*TABLES, *names]])
        found += [f'table or index {r[0]}' for r in cursor.fetchall()]
        cursor.execute("SELECT conname FROM pg_constraint WHERE conname = ANY(%s)", [list(names)])
        found += [f'constraint {r[0]}' for r in cursor.fetchall()]
        for table, column in SHARED:
            cursor.execute("SELECT 1 FROM information_schema.columns WHERE table_schema = current_schema() AND table_name = %s "
                           "AND column_name = %s", [table, column])
            found += [f'column {table}.{column}'] if cursor.fetchone() else []
        cursor.execute("SELECT 1 FROM pg_description WHERE description = %s", [MARKER])
        found += ['marker ' + MARKER] if cursor.fetchone() else []
    return found


def diff(live, expected):
    """The first failing check, named, or None."""
    if live['marker'] != MARKER:
        return f"marker: expected {MARKER!r}, found {live['marker']!r}"
    for key, label in (('columns', 'column'), ('constraints', 'constraint'), ('indexes', 'index')):
        a, b = {tuple(r[:2]): r for r in live[key]}, {tuple(r[:2]): r for r in expected[key]}
        for name in sorted(set(a) | set(b)):
            if a.get(name) != b.get(name):
                return f'{label} {".".join(name)}: expected {b.get(name)}, found {a.get(name)}'
    return None


class Command(BaseCommand):
    help = 'Classify the database as fresh, installed (amended) or inconsistent before migrating delegated signing.'

    def add_arguments(self, parser):
        parser.add_argument('--database', default='default')

    def handle(self, *args, **options):
        connection = connections[options['database']]
        if connection.vendor != 'postgresql':
            raise CommandError('d3 preflight: PostgreSQL only')
        expected = json.loads(SNAPSHOT.read_text())
        with connection.cursor() as cursor:
            cursor.execute("SELECT to_regclass('django_migrations')")
            has_table = cursor.fetchone()[0] is not None
            recorded = False
            if has_table:
                cursor.execute("SELECT 1 FROM django_migrations WHERE app = 'dealroom_sign' AND name = %s", [MIGRATION])
                recorded = cursor.fetchone() is not None
        if not recorded:
            found = remnants(connection, expected)
            if found:
                raise CommandError('d3 preflight: no 0005 record but D3 remnants exist (clear them explicitly): ' + '; '.join(found))
            self.stdout.write('d3 preflight: fresh install, 0005 will apply')
            return
        live = snapshot(connection)
        problem = diff(live, expected)
        if problem:
            raise CommandError('d3 preflight: 0005 is recorded but the schema is not the amended one: ' + problem)
        self.stdout.write('d3 preflight: amended schema verified')
