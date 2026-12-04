"""Go-live G4 (cherry-picked into release sign-delegation-2): capability URLs are bearers (/s/<cap>, /sign/<token>,
/api/files/token/<t>, tRPC inputs carrying the recipient token). Gunicorn's access log records method, status, size and
timing only: never the request line, path, query string or referrer. When this runs inside the Send image, the config
gunicorn actually loads (/home/coneshare/runtime/gunicorn.conf.py) is checked too."""
from pathlib import Path

import pytest

REPO_CONF = Path(__file__).resolve().parents[2] / 'docker.dist' / 'runtime' / 'gunicorn.conf.py'
IMAGE_CONF = Path('/home/coneshare/runtime/gunicorn.conf.py')
FORBIDDEN = ('%(r)s', '%(U)s', '%(q)s', '%(f)s', '%({')


def access_format(path):
    namespace = {}
    exec(compile(path.read_text(), str(path), 'exec'), namespace)       # the same evaluation gunicorn does
    return namespace.get('access_log_format')


@pytest.mark.parametrize('conf', [REPO_CONF, IMAGE_CONF], ids=['repo', 'image'])
def test_gunicorn_access_log_never_records_paths_queries_or_referrers(conf):
    if conf == IMAGE_CONF and not conf.exists():
        pytest.skip('not inside the Send image')
    line = next(l for l in conf.read_text().splitlines() if l.startswith('access_log_format'))
    for forbidden in FORBIDDEN:
        assert forbidden not in line
    value = access_format(conf)
    assert isinstance(value, str) and value and not any(f in value for f in FORBIDDEN)


def test_a_bearer_path_never_reaches_the_formatted_access_line():
    """Format a real gunicorn access line for a request to a bearer URL and check no part of the URL survives."""
    from datetime import timedelta
    from types import SimpleNamespace
    from gunicorn.config import Config
    from gunicorn.glogging import Logger
    config = Config()
    config.set('access_log_format', access_format(REPO_CONF))
    logger = Logger(config)
    marker = 'BEARERMARKERxyzzy0123456789abcdefghijklmnopq'
    request = SimpleNamespace(method='POST', uri='/s/' + marker + '/enter?t=' + marker, path='/s/' + marker + '/enter',
                              query='t=' + marker, version=(1, 1), headers=[('REFERER', 'https://r.test/sign/' + marker)])
    response = SimpleNamespace(status='200 OK', response_length=49, sent=49, headers=[])
    environ = {'REQUEST_METHOD': 'POST', 'SERVER_PROTOCOL': 'HTTP/1.1', 'REMOTE_ADDR': '127.0.0.1', 'HTTP_REFERER': 'https://r.test/sign/' + marker, 'HTTP_USER_AGENT': 'ua',
               'RAW_URI': '/s/' + marker, 'PATH_INFO': '/s/' + marker, 'QUERY_STRING': 't=' + marker}
    atoms = logger.atoms(response, request, environ, timedelta(seconds=0.01))
    line = logger.cfg.access_log_format % atoms
    assert marker not in line and '/s/' not in line and 'POST' in line and '200' in line
