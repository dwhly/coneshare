"""Go-live G4 round-3 item 7: a STRUCTURED path-and-method inventory of what Send serves, compared with an independently written
table of expected routes and with BOTH generated projections (nginx listener maps and tunnel ingress, preview and public).

The inventory is read from the AST of recipient_proxy.handle/forward, so a route that only survives in a comment or a string
does not count, every alternative of `path in {...}` is its own entry, and every method guard on the same condition is kept."""
import ast
import json
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
PROXY = (Path(__file__).resolve().parents[1] / 'recipient_proxy.py').read_text()
SIGN_PUBLIC = ROOT / 'deploy' / 'sign-public'
CATCH_ALL = {('prefix', '/s/'), ('prefix', '/sign/'), ('prefix', '/api/trpc/'), ('prefix', '/api/files/token/')}


def _consts(node):
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return [node.value]
    if isinstance(node, (ast.Set, ast.Tuple, ast.List)):
        out = []
        for element in node.elts:
            sub = _consts(element)
            if sub is None:
                return None
            out += sub
        return out
    return None


def _is_path(node):
    return isinstance(node, ast.Name) and node.id == 'path'


def _path_tests(node):
    if isinstance(node, ast.Compare) and _is_path(node.left) and len(node.ops) == 1 and isinstance(node.ops[0], (ast.Eq, ast.In)):
        return [('exact', v) for v in (_consts(node.comparators[0]) or [])]
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
        if node.func.attr == 'startswith' and _is_path(node.func.value):
            return [('prefix', v) for v in (_consts(node.args[0]) or [])]
        if node.func.attr == 'fullmatch' and len(node.args) == 2 and _is_path(node.args[1]):
            return [('regex', v) for v in (_consts(node.args[0]) or [])]
    return []


def _method_test(node):
    if isinstance(node, ast.Compare) and isinstance(node.left, ast.Attribute) and node.left.attr == 'method' \
            and len(node.ops) == 1 and isinstance(node.ops[0], (ast.Eq, ast.In)):
        values = _consts(node.comparators[0])
        return set(values) if values else None
    return None


def inventory(source):
    """{(kind, value): set(methods) or None} for the routes `handle` and `forward` test on `path`."""
    tree = ast.parse(source)
    found = {}
    for fn in (f for f in ast.walk(tree) if isinstance(f, ast.FunctionDef) and f.name in ('handle', 'forward')):
        for node in ast.walk(fn):
            if isinstance(node, ast.BoolOp) and isinstance(node.op, ast.And):
                methods = next((m for m in map(_method_test, node.values) if m), None)
                for value in node.values:
                    for sub in ast.walk(value):
                        for key in _path_tests(sub):
                            if methods:
                                found[key] = (found.get(key) or set()) | methods
                            else:
                                found.setdefault(key, None)
            elif isinstance(node, (ast.Compare, ast.Call)):
                for key in _path_tests(node):
                    found.setdefault(key, None)
    return found


# ---- written independently of routes.py and of the proxy: (method, path, edge verdict, does Send serve it)
SERVED_ALLOWED = [
    ('GET', '/s/access'), ('POST', '/s/access'), ('GET', '/s/' + 'A' * 43), ('POST', '/s/' + 'A' * 43 + '/enter'),
    ('GET', '/s/nda/abc_DEF-123'), ('GET', '/s/session/context'), ('POST', '/s/session/consent'), ('GET', '/s/session/original'),
    ('POST', '/s/session/download'), ('POST', '/s/session/sign'), ('GET', '/s/return/' + '0' * 8 + '-0000-0000-0000-' + '0' * 12),
    ('GET', '/s/assets/entry.js'), ('GET', '/s/assets/fds/css/app.css'), ('GET', '/s/assets/dealroom/x/y.js'),
    ('GET', '/chief/tenant-logo'), ('GET', '/signing/tenant-logo'), ('GET', '/chief/sign-tenant-logo'),
    ('GET', '/articles/signature-disclosure'), ('GET', '/sign/tok_en-1'), ('GET', '/sign/tok_en-1/complete'),
    ('GET', '/api/trpc/envelope.signingStatus'), ('POST', '/api/trpc/envelope.field.sign'),
    ('GET', '/api/files/token/t/envelopeItem/i'), ('GET', '/api/files/token/t/envelopeItem/i/download/original'),
    ('GET', '/api/files/token/t/envelope/e/envelopeItem/i/dataId/d/current/item.pdf'),
    ('GET', '/__manifest'), ('GET', '/api/auth/session-json'), ('GET', '/assets/app-1.js'), ('GET', '/fonts/inter.woff2'),
    ('GET', '/api/branding/logo/team/12'),
]
SERVED_OMITTED = [('POST', '/s/session/code/verify')]           # Send serves it; the public edge deliberately does not (link-only launch)
NOT_SERVED = [('GET', '/admin/'), ('GET', '/mcp'), ('GET', '/api/v1/token/'), ('GET', '/api/v2/envelope'), ('GET', '/signup'),
              ('GET', '/'), ('GET', '/view/x'), ('GET', '/chief/'), ('GET', '/chief/anything'), ('GET', '/mailpit/'),
              ('GET', '/s/session/other'), ('GET', '/api/trpc/evil.proc'),
              ('GET', '/api/files/token/t/envelopeItem/i/download/signed'), ('GET', '/api/files/token/t/envelopeItem/i/download/pending')]
# Independently specified patterns/literals the proxy may test (everything else is an unreviewed route):
EXPECTED_LITERALS = {p for _, p in SERVED_ALLOWED + SERVED_OMITTED if not re.search(r'[A-Z]{5}|tok_en|abc_DEF|^/s/return|^/api/files|^/assets|^/fonts|^/sign/|^/s/assets/fds|^/s/assets/dealroom|^/s/nda|^/api/trpc|^/api/branding', p)}
EXPECTED_PREFIXES = {'/s/assets/fds/', '/s/assets/dealroom/', '/s/nda/', '/s/return/'}
EXPECTED_REGEXES = {
    '/s/([A-Za-z0-9_-]{43})(/enter)?',
    '/(assets|static|fonts|chief)/[A-Za-z0-9_./@-]+',
    '/sign/([^/]+?)(?:/(complete|expired|rejected|waiting))?(?:\\.data)?',
    '/api/files/token/([^/]+)/envelopeItem/([^/]+)(?:/download/(original|pending|signed))?',
    '/api/files/token/([^/]+)/envelope/([^/]+)/envelopeItem/([^/]+)/dataId/([^/]+)/(initial|current)/item\\.pdf',
    '/api/branding/logo/team/\\d+',
}
EXPECTED_EXACT_EXTRA = {'/__manifest', '/api/auth/session-json', '/chief/sign-tenant-logo', '/s/session/code/verify'}


def projection_regexes():
    """Every generated projection, parsed from the checked-in files (not from routes.py)."""
    out = {}
    for stem in ('public-listener', 'preview'):
        conf = (SIGN_PUBLIC / f'{stem}.conf').read_text()
        block = conf.split('map $uri $sign_projected {')[1].split('\n}\n')[0]
        out[f'{stem}.conf'] = re.findall(r'^\s*"~(.*)" 1;$', block, re.M)
        ingress = json.loads((SIGN_PUBLIC / f'{stem}.ingress.json').read_text())
        out[f'{stem}.ingress.json'] = [rule['path'] for rule in ingress['ingress'] if 'path' in rule]
    return out


def edge_allows(patterns, method, path):
    return method in ('GET', 'POST') and any(re.search(p, path) for p in patterns)


def test_the_inventory_comes_from_code_not_comments_and_splits_alternatives():
    source = "def handle(request):\n    path = request.path\n    # path == '/s/ghost'\n    s = \"path == '/s/ghost2'\"\n" \
             "    if path in {'/s/a', '/s/b'} and request.method == 'GET':\n        return 1\n    if path.startswith(('/x/', '/y/')):\n        return 2\n"
    found = inventory(source)
    assert ('exact', '/s/ghost') not in found and ('exact', '/s/ghost2') not in found
    assert found[('exact', '/s/a')] == {'GET'} and found[('exact', '/s/b')] == {'GET'}
    assert ('prefix', '/x/') in found and ('prefix', '/y/') in found


def test_the_inventory_of_the_real_proxy_is_fully_accounted_for():
    found = inventory(PROXY)
    unaccounted = []
    for (kind, value), methods in sorted(found.items()):
        if (kind, value) in CATCH_ALL:
            continue
        ok = (kind == 'exact' and (value in EXPECTED_LITERALS or value in EXPECTED_EXACT_EXTRA)) \
            or (kind == 'prefix' and value in EXPECTED_PREFIXES) or (kind == 'regex' and value in EXPECTED_REGEXES)
        if not ok:
            unaccounted.append((kind, value))
    assert not unaccounted, f'Send serves routes this table does not classify (add them to the edge projection or name them omitted): {unaccounted}'


def test_a_new_or_changed_route_is_detected():
    found = inventory(PROXY + "\n\ndef handle(request):\n    path = request.path\n    if path in {'/s/brand-new', '/s/session/context'} and request.method == 'DELETE':\n        return 1\n")
    assert ('exact', '/s/brand-new') in found and found[('exact', '/s/session/context')] >= {'DELETE'}


@pytest.mark.parametrize('method,path', SERVED_ALLOWED + SERVED_OMITTED)
def test_every_expected_route_is_served_by_send_with_that_method(method, path):
    if path.startswith('/api/trpc/'):
        from dealroom_sign.recipient_proxy import RPC
        assert RPC[path.removeprefix('/api/trpc/')][0] == method          # procedure AND method, not the name alone
        return
    found = inventory(PROXY)
    hits = []
    for (kind, value), methods in found.items():
        if (kind, value) in CATCH_ALL:
            continue
        match = (kind == 'exact' and path == value) or (kind == 'prefix' and path.startswith(value)) or (kind == 'regex' and re.fullmatch(value, path))
        if match:
            hits.append(methods)
    assert hits, f'no Send route for {path}'
    constrained = [m for m in hits if m]
    assert any(method in m for m in constrained) or any(m is None for m in hits), f'Send does not accept {method} {path}: {hits}'


@pytest.mark.parametrize('method,path', SERVED_ALLOWED)
def test_every_allowed_route_passes_all_four_generated_projections(method, path):
    for name, patterns in projection_regexes().items():
        assert edge_allows(patterns, method, path), (name, method, path)


@pytest.mark.parametrize('method,path', SERVED_OMITTED + NOT_SERVED)
def test_omitted_and_unserved_routes_pass_no_generated_projection(method, path):
    for name, patterns in projection_regexes().items():
        assert not edge_allows(patterns, method, path), (name, method, path)


def test_no_method_outside_get_and_post_is_ever_projected():
    for name, patterns in projection_regexes().items():
        for method in ('HEAD', 'OPTIONS', 'PUT', 'DELETE', 'PATCH'):
            assert not edge_allows(patterns, method, '/s/access'), (name, method)
    for stem in ('public-listener', 'preview'):
        assert 'if ($request_method !~ ^(GET|POST)$) { return 405; }' in (SIGN_PUBLIC / f'{stem}.conf').read_text()


def test_the_listener_map_and_the_tunnel_ingress_agree_on_every_path():
    """nginx joins alternatives inside one pattern; the ingress has one rule per route: same verdict for every sample either way."""
    projections = projection_regexes()
    samples = [p for _, p in SERVED_ALLOWED + SERVED_OMITTED + NOT_SERVED] + ['/s/' + 'A' * 42, '/s/x/y', '/assets/.hidden', '/assets//x']
    for stem in ('public-listener', 'preview'):
        for path in samples:
            assert edge_allows(projections[stem + '.conf'], 'GET', path) == edge_allows(projections[stem + '.ingress.json'], 'GET', path), (stem, path)
    assert projections['public-listener.conf'] == projections['preview.conf']


EXPECTED_RPC = {'envelope.field.sign': 'POST', 'field.removeSignedFieldWithToken': 'POST', 'recipient.completeDocumentWithToken': 'POST',
                'recipient.rejectDocumentWithToken': 'POST', 'envelope.signingStatus': 'GET', 'envelope.item.getManyByToken': 'GET',
                'envelope.attachment.find': 'GET'}


def test_trpc_procedures_and_their_methods_equal_the_independent_table_and_the_projections():
    from dealroom_sign.recipient_proxy import RPC
    assert {name: spec[0] for name, spec in RPC.items()} == EXPECTED_RPC
    for name in EXPECTED_RPC:
        for patterns in projection_regexes().values():
            assert edge_allows(patterns, 'GET', '/api/trpc/' + name), name
    for patterns in projection_regexes().values():
        assert not edge_allows(patterns, 'GET', '/api/trpc/envelope.unknown')
        assert not edge_allows(patterns, 'GET', '/api/trpc/envelope.signingStatus,evil')


# ---------------------------------------------------------------- round-3 item 6: strict client-IP contract on EVERY recipient route
from django.test import Client  # noqa: E402



@pytest.mark.django_db
@pytest.mark.parametrize('path', ['/s/access', '/articles/signature-disclosure', '/s/assets/entry.js', '/s/' + 'A' * 43, '/chief/tenant-logo'])
@pytest.mark.parametrize('address', ['2001:db8::1', '::1', '203.0.113.9', '2001:DB8:0:0:0:0:0:1', '::ffff:192.0.2.1'])
def test_valid_compressed_and_full_addresses_pass_on_every_route(settings, path, address):
    settings.SIGN_RECIPIENT_ORIGIN = 'https://recipient.test'
    settings.CACHES = {'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache'}}
    result = Client().get(path, HTTP_HOST='recipient.test', HTTP_X_FLEET_RECIPIENT_LISTENER='1', HTTP_X_FORWARDED_FOR=address)
    assert result.status_code != 400 and b'recipient_hop_unavailable' not in result.content


@pytest.mark.django_db
@pytest.mark.parametrize('path', ['/s/access', '/articles/signature-disclosure', '/s/assets/entry.js', '/s/' + 'A' * 43, '/chief/tenant-logo'])
@pytest.mark.parametrize('address', ['', 'not-an-ip', '1.2.3', '1.2.3.4, 5.6.7.8', '999.1.1.1', '::::::::::', '2001:db8:::1', '12345::1',
                                     '1.2.3.4:80', '[2001:db8::1]', '2001:db8::1%eth0', ' 1.2.3.4', '01.2.3.4'])
def test_an_invalid_hop_address_is_refused_on_every_route_not_only_where_rate_limiting_runs(settings, path, address):
    settings.SIGN_RECIPIENT_ORIGIN = 'https://recipient.test'
    result = Client().get(path, HTTP_HOST='recipient.test', HTTP_X_FLEET_RECIPIENT_LISTENER='1', HTTP_X_FORWARDED_FOR=address)
    assert result.status_code >= 400 and result.status_code != 404, (result.status_code, path, address)
    from dealroom_sign.counterparty import COOKIE
    assert COOKIE not in result.cookies                                  # no recipient session is ever started for a bad hop
