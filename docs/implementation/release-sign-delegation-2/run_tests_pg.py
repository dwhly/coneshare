"""Run the Send tests against the throwaway PostgreSQL `fleet-e2e-pg` (same env as c2a-r33/run_tests.py otherwise)."""
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

ROOT = Path(os.environ.get('D1_TEST_TREE', Path(__file__).resolve().parents[3]))
with TemporaryDirectory(prefix='dg2-pg-tests-') as scratch:
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE='1', DJANGO_SETTINGS_MODULE='backend.settings',
               SECRET_KEY='dummy-secret-key-for-ci-tests',
               DATABASE_URL=os.environ.get('PG_URL', 'postgres://e2e:e2e@127.0.0.1:55499/e2e'),
               REDIS_URL='redis://127.0.0.1:16379', CELERY_TASK_ALWAYS_EAGER='True',
               INTERNAL_API_TOKEN='dummy-internal-api-token-for-ci',
               FIELD_ENCRYPTION_KEY='S-c9WBE3DEJE2R7i-b-sOmegRChW2McTDIOWcrG0-C8=',
               CORE_API_URL='http://127.0.0.1:18080', SIGN_INTERNAL_URL='http://sign.test', TMPDIR=scratch)
    for key in ('OPENROUTER_API_KEY', 'PLACE_MODEL'):
        env.pop(key, None)
    sys.exit(subprocess.run([sys.executable, '-m', 'pytest', '-q', '-p', 'no:cacheprovider', *sys.argv[1:]], cwd=ROOT / 'backend', env=env).returncode)
