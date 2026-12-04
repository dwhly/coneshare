"""Go-live G4: the public route projection (deploy/sign-public/routes.py) and recipient_proxy must not drift apart."""
import importlib.util
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
PROXY = (Path(__file__).resolve().parents[1] / 'recipient_proxy.py').read_text()
spec = importlib.util.spec_from_file_location('sign_public_routes', ROOT / 'deploy' / 'sign-public' / 'routes.py')
routes = importlib.util.module_from_spec(spec)
spec.loader.exec_module(routes)

# Broad guards in the proxy that are catch-alls, not routes (the projection is deliberately narrower).
# '/s/assets/' only slices the two covered prefixes (fds/, dealroom/).
CATCH_ALL_PREFIXES = {'/s/', '/sign/', '/api/trpc/', '/api/files/token/', '/s/assets/'}


def matches(path):
    return any(re.search(r['regex'], path) for r in routes.PROJECTION)


def test_every_projected_route_is_still_served_by_the_proxy():
    missing = [r['name'] for r in routes.PROJECTION if r['anchor'] not in PROXY]
    assert not missing, missing


def test_every_proxy_path_literal_is_projected_or_named_omitted():
    literals = set(re.findall(r"path (?:==|in \{?)\s*'(/[^']*)'", PROXY))
    literals |= set(re.findall(r"'(/[A-Za-z_/-]+(?:\.js)?)'", ' '.join(re.findall(r"path in \{[^}]*\}", PROXY))))
    exact = {p for p in literals if not re.search(r'[\[\](){}*+?|\\]', p)}
    unprojected = sorted(p for p in exact if not matches(p) and p not in routes.OMITTED)
    assert not unprojected, unprojected
    prefixes = set(re.findall(r"startswith\(\(?'(/[^']*)'", PROXY)) - CATCH_ALL_PREFIXES
    prefixes |= set(re.findall(r"removeprefix\('(/[^']*)'", PROXY))
    prefixes -= CATCH_ALL_PREFIXES
    gaps = sorted(p for p in prefixes if not any(matches(p + s) for s in ('x', 'x.css', 'x.js', '0' * 36, 'x/y')))
    assert not gaps, gaps


def test_the_omitted_path_really_is_in_the_proxy_and_not_projected():
    assert all(p in PROXY for p in routes.OMITTED)
    assert not any(matches(p) for p in routes.OMITTED)


@pytest.mark.parametrize('path', routes.ALLOWED_SAMPLES)
def test_allowed_samples_match(path):
    assert matches(path), path


@pytest.mark.parametrize('path', routes.DENIED_SAMPLES)
def test_denied_samples_do_not_match(path):
    assert not matches(path), path


def test_gunicorn_access_log_never_records_paths_queries_or_referrers():
    conf = (ROOT / 'backend' / 'docker.dist' / 'runtime' / 'gunicorn.conf.py').read_text()
    line = next(l for l in conf.splitlines() if l.startswith('access_log_format'))
    for forbidden in ('%(r)s', '%(U)s', '%(q)s', '%(f)s', '%({'):
        assert forbidden not in line


def test_trpc_projection_names_equal_the_proxy_procedures():
    from dealroom_sign.recipient_proxy import RPC
    assert sorted(routes.TRPC_NAMES) == sorted(RPC)
