"""Release sign-delegation-2: the delegation provisioning record and the running Sign image digest come from the
deployment environment (`SIGN_DELEGATION_CERTIFICATE` as a JSON object, `SIGN_IMAGE_DIGEST`). Absent means not
provisioned (every slot stays not delegable); a malformed value refuses to start, like `BOARD_SIGN_BOARDS`."""
import json

import pytest

from dealroom_sign.tests.test_settings import load_settings

DIGEST = 'sha256:' + 'c' * 64
RECORD = {'include_signing_certificate': True, 'playwright_pdf': False, 'tested_image_digest': DIGEST}


def run(settings_module, **env):
    import os
    import subprocess
    import sys
    import textwrap
    from dealroom_sign.tests.test_settings import BACKEND_DIR
    base = os.environ.copy()
    base.update({'DJANGO_SETTINGS_MODULE': settings_module, 'SECRET_KEY': 'settings-test-secret', 'SITE_DOMAIN': 'http://send.test',
                 'DATABASE_URL': 'sqlite:///:memory:', 'SENTRY_DSN': '', 'SIGN_WEBHOOK_SECRET': 'settings-test-webhook-secret',
                 'SIGN_INTERNAL_URL': 'http://sign.test'})
    for name in ('SIGN_DELEGATION_CERTIFICATE', 'SIGN_IMAGE_DIGEST'):
        base.pop(name, None)
    base.update(env)
    return subprocess.run([sys.executable, '-c', textwrap.dedent('''
        import json
        import django
        from django.conf import settings
        django.setup()
        print(json.dumps({'record': settings.SIGN_DELEGATION_CERTIFICATE, 'digest': settings.SIGN_IMAGE_DIGEST}))
    ''')], cwd=BACKEND_DIR, env=base, capture_output=True, text=True, timeout=30)


@pytest.fixture(params=['backend.settings', 'dealroom_sign.runtime_settings'])
def module(request):
    return request.param


def test_absent_means_not_provisioned(module):
    result = run(module)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {'record': {}, 'digest': ''}


def test_record_and_digest_are_read_from_the_environment(module):
    result = run(module, SIGN_DELEGATION_CERTIFICATE=json.dumps(RECORD), SIGN_IMAGE_DIGEST=DIGEST)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {'record': RECORD, 'digest': DIGEST}


@pytest.mark.parametrize('raw', ['{', '[]', '"x"', 'null', json.dumps(dict(RECORD, extra=1)),
                                 json.dumps(dict(RECORD, include_signing_certificate='true')),
                                 json.dumps(dict(RECORD, playwright_pdf=0)),
                                 json.dumps(dict(RECORD, tested_image_digest='latest')),
                                 json.dumps({k: v for k, v in RECORD.items() if k != 'tested_image_digest'}),
                                 json.dumps(RECORD)[:-1] + ', "playwright_pdf": true}'],
                         ids=['invalid-json', 'list', 'string', 'null', 'unknown-key', 'string-bool', 'int-bool', 'tag-not-digest', 'missing-digest', 'duplicate-key'])
def test_a_malformed_record_refuses_to_start(module, raw):
    result = run(module, SIGN_DELEGATION_CERTIFICATE=raw)
    assert result.returncode != 0
    assert 'ImproperlyConfigured: SIGN_DELEGATION_CERTIFICATE' in result.stderr


@pytest.mark.parametrize('raw', ['latest', 'sha256:abc', 'sha256:' + 'C' * 64, DIGEST + ' '])
def test_a_malformed_image_digest_refuses_to_start(module, raw):
    result = run(module, SIGN_IMAGE_DIGEST=raw)
    assert result.returncode != 0
    assert 'ImproperlyConfigured: SIGN_IMAGE_DIGEST' in result.stderr


def test_provisioned_uses_the_environment_values(settings, tmp_path):
    """The record and the digest from the environment are exactly what `provisioned()` compares (TSA still required)."""
    from dealroom_sign import sign_for
    from dealroom_sign.tests.fake_tsa import FakeTsa  # noqa: F401  (import check only: the TSA module is available)
    roots = tmp_path / 'roots.pem'
    roots.write_bytes((__import__('pathlib').Path(__file__).resolve().parent / 'fixtures' / 'sign_seal' / 'digicert-trusted-root-g4.pem').read_bytes())
    settings.SIGN_TSA_URL, settings.SIGN_TSA_ROOTS, settings.SIGN_TSA_PREVIEW_UNTIMESTAMPED = 'http://timestamp.test', str(roots), False
    settings.SIGN_DELEGATION_CERTIFICATE, settings.SIGN_IMAGE_DIGEST = dict(RECORD), DIGEST
    assert sign_for.provisioned() is True
    settings.SIGN_IMAGE_DIGEST = 'sha256:' + 'd' * 64            # a different running Sign image
    assert sign_for.provisioned() is False
    settings.SIGN_IMAGE_DIGEST, settings.SIGN_TSA_URL = DIGEST, ''
    assert sign_for.provisioned() is False


def test_load_settings_helper_still_works():
    assert load_settings('backend.settings').returncode == 0
