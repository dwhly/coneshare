#!/usr/bin/env bash
# suites.sh <frozen worktree> <out dir>: the release suites on a frozen tree.
#  1. SQLite: every dealroom_sign test file except the placement ones, plus test_placement_resources_r3.py (c2a-r33 runner).
#  2. PostgreSQL (throwaway fleet-e2e-pg): the D3/D4/D5 PostgreSQL files, the new bug-5 PostgreSQL file, and the delegation
#     SQLite files run again on PostgreSQL.
set -uo pipefail
tree=$1 out=$2
py=${PY:-/root/work/sign-product/send-venv/bin/python}
mkdir -p "$out"
cd "$tree/backend"
files=$(ls dealroom_sign/tests/test_*.py | grep -v '/test_placement' ; echo dealroom_sign/tests/test_placement_resources_r3.py)
D1_TEST_TREE=$tree $py "$tree/docs/implementation/c2a-r33/run_tests.py" $files -q -p no:cacheprovider \
  --junitxml="$out/sqlite.xml" > "$out/sqlite.log" 2>&1
echo "sqlite exit=$?" > "$out/exit.txt"
pg="dealroom_sign/tests/test_delegated_signing_pg.py dealroom_sign/tests/test_delegated_signing_amend1_pg.py
    dealroom_sign/tests/test_delegation_d4_pg.py dealroom_sign/tests/test_delegation_d5_pg.py
    dealroom_sign/tests/test_second_recipient_session_pg.py dealroom_sign/tests/test_mail_claim_lock_pg.py
    dealroom_sign/tests/test_delegated_signing.py dealroom_sign/tests/test_delegated_signing_amend1.py
    dealroom_sign/tests/test_delegation_d4.py dealroom_sign/tests/test_delegation_d5.py dealroom_sign/tests/test_delegation_grants.py
    dealroom_sign/tests/test_second_recipient_session.py dealroom_sign/tests/test_seal_doc_timestamp.py"
D1_TEST_TREE=$tree $py "$tree/docs/implementation/release-sign-delegation-2/run_tests_pg.py" $pg -q -p no:cacheprovider \
  --junitxml="$out/pg.xml" > "$out/pg.log" 2>&1
echo "pg exit=$?" >> "$out/exit.txt"
