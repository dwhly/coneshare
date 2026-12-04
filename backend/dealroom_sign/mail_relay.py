"""Go-live G2: the Send side of the Gmail relay hand-off, and the final-message link contract.

Send composes the invitation; a small reviewed relay (deploy/sign-relay/relay.py, on h-af beside the Workspace
delegation) validates it again and sends it through the Gmail API as the sender mailbox. Send never holds a Google
credential: it holds only a bearer for the relay (`SIGN_RELAY_TOKEN`, mounted into send-poll alone).
"""
import base64
import email
import ipaddress
import json
import http.client
import re
import socket
import threading
import urllib.error
import urllib.parse
from email.policy import default as policy
from html.parser import HTMLParser
from urllib.parse import urlsplit

from django.conf import settings

DEADLINE_SECONDS = 60
CAPABILITY = re.compile(r'^/s/[A-Za-z0-9_-]{43}$')
URL_TEXT = re.compile(r'(?i)\b(?:https?|ftp)://[^\s<>"\')\]]+|\bwww\.[^\s<>"\')\]]+')
SCHEME_TOKEN = re.compile(r'(?i)(?<![A-Za-z0-9+.-])([a-z][a-z0-9+.-]*):(?=[^\s])[^\s<>"\')\]]*')
DOC_EXTENSIONS = {'pdf', 'doc', 'docx', 'xls', 'xlsx', 'ppt', 'pptx', 'txt', 'png', 'jpg', 'jpeg', 'gif', 'csv'}
EMAIL_TEXT = re.compile(r'[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}')
TLDS = ('com net org io co us uk de fr ai app dev edu gov info biz me xyz ly to cc tv ca au in nz eu ch nl se no dk jp '
        'cn ru br mx es it online site tech cloud page link sh test example invalid local').split()
DOMAIN_TEXT = re.compile(r'(?i)(?<![\w@.-])(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+([a-z]{2,63})(?![\w-])')


class LinkRefused(Exception):
    def __init__(self, code='mail_link_not_allowed'):
        self.code = code
        super().__init__(code)


class RelayRefused(Exception):
    """The relay answered with a definite refusal: nothing was sent."""
    def __init__(self, code):
        self.code = code[:100]
        super().__init__(self.code)


class RelayNotReached(Exception):
    """Nothing was sent (connection refused, relay quiesced or dry-run): safe to retry later."""
    code = 'relay_unreachable'

    def __init__(self, code=None):
        if code:
            self.code = code
        super().__init__(self.code)


class RelayUncertain(Exception):
    """The request may have reached Gmail (timeout, reset, 5xx, redirect): never retried automatically."""


class _Links(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.urls, self.text = [], []

    def handle_starttag(self, tag, attrs):
        for name, value in attrs:
            value = value or ''
            if name in ('href', 'src', 'action', 'background', 'poster', 'formaction', 'data', 'cite', 'longdesc'):
                self.urls.append(value)
            elif name == 'srcset':
                self.urls += [part.split()[0] for part in value.split(',') if part.strip()]
            elif name == 'style':
                self.urls += re.findall(r'(?i)url\(\s*[\'"]?([^\'")]*)', value)
                self.urls += re.findall(r'(?i)@import\s+[\'"]([^\'"]+)', value)

    def handle_data(self, data):
        self.text.append(data)


def _url_allowed(url, exact, cids):
    """Clickable destinations: EXACT strings only (this effect's personal URL, /s/access, the report mailto, vetted URLs),
    or a `cid:` reference that resolves to an inline part of this message. No normalisation, no punctuation stripping."""
    if url.lower().startswith('cid:'):
        return url[4:].strip('<>') in cids
    return url in exact


def _sender_address(message, address):
    for header in ('From', 'Reply-To'):
        for value in message.get_all(header, []):
            if any(a.addr_spec.lower() == address.lower() for a in value.addresses):
                return True
    return False


def validate_final(raw, *, origin, report, recipient, personal, filenames=()):
    """Parse the FINAL serialized message (decoded MIME) and refuse any destination outside the contract.

    Clickable destinations allowed: the personal link and /s/access (generated from the recipient origin), the report
    mailto, exactly-configured vetted URLs, and `cid:` references that resolve to an inline part of this message.
    Free text may not carry URL-like or domain-like text that a mail client would autolink. Every URL-like token is compared
    WHOLE (no trailing-punctuation stripping, no length bounds). A document name such as `Mutual NDA — signed.pdf` is exempt
    only when it is one of this message's own attachment or listed file names (`filenames` plus the attachment parts).
    """
    message = email.message_from_bytes(raw, policy=policy)
    exact = {personal, origin.rstrip('/') + '/s/access', 'mailto:' + report, *getattr(settings, 'SIGN_MAIL_ALLOWED_LINKS', ())}
    if not CAPABILITY.match(urlsplit(personal).path) or urlsplit(personal).netloc != urlsplit(origin).netloc:
        raise LinkRefused()
    cids = {str(p.get('Content-ID')).strip('<>') for p in message.walk()
            if p.get('Content-ID') and (p.get_content_disposition() or '') == 'inline'}
    names = {str(n).lower() for n in filenames} | {str(p.get_filename()).lower() for p in message.walk() if p.get_filename()}
    texts, urls = [], []
    for part in message.walk():
        kind = part.get_content_type()
        if kind not in ('text/plain', 'text/html'):
            continue
        body = part.get_content()
        if kind == 'text/html':
            parser = _Links()
            parser.feed(body)
            parser.close()
            urls += parser.urls
            texts.append(' '.join(parser.text))
        else:
            texts.append(body)
    explicit = list(urls)
    for url in explicit:
        if not _url_allowed(url, exact, cids):
            raise LinkRefused()
    for text in texts:                       # any scheme token or URL-like free text: allowed only when the WHOLE token IS an exact destination
        for url in URL_TEXT.findall(text):
            if not _url_allowed(url, exact, cids):
                raise LinkRefused()
        for match in SCHEME_TOKEN.finditer(text):
            if not _url_allowed(match.group(0), exact, cids):
                raise LinkRefused()
    allowed_text = {report.lower(), recipient.lower()}
    for text in texts:
        stripped = URL_TEXT.sub(' ', text)
        for address in EMAIL_TEXT.findall(stripped):
            if address.lower() not in allowed_text and not _sender_address(message, address):
                raise LinkRefused()
        residue = SCHEME_TOKEN.sub(' ', EMAIL_TEXT.sub(' ', stripped))
        for match in DOMAIN_TEXT.finditer(residue):                    # fail closed: any dotted word with an alphabetic suffix autolinks somewhere
            if not (match.group(1).lower() in DOC_EXTENSIONS and any(match.group(0).lower() in name for name in names)):
                raise LinkRefused()
    return True


def _check_url(url):
    """https, or plain http only to loopback or a tailnet (100.64.0.0/10) address, which is already encrypted."""
    parts = urlsplit(url)
    if parts.scheme == 'https':
        return
    try:
        ip = ipaddress.ip_address(parts.hostname or '')
    except ValueError:
        raise RelayUncertain('relay_url_not_allowed')
    if parts.scheme != 'http' or not (ip.is_loopback or ip in ipaddress.ip_network('100.64.0.0/10')):
        raise RelayUncertain('relay_url_not_allowed')


def _request(path, body, timeout=None):
    """One exchange with the relay under an END-TO-END deadline (connect, send, every read, teardown). A watchdog shuts the
    socket down when the budget is spent, so a stalled or trickling relay cannot outlive the call, and no thread is left
    running behind it. No redirect is followed and no environment proxy is used (http.client uses neither)."""
    total = DEADLINE_SECONDS if timeout is None else min(timeout, DEADLINE_SECONDS)
    url = settings.SIGN_RELAY_URL.rstrip('/') + path
    _check_url(url)
    parts = urlsplit(url)
    connection_class = http.client.HTTPSConnection if parts.scheme == 'https' else http.client.HTTPConnection
    connection = connection_class(parts.hostname, parts.port, timeout=min(total, 10))
    expired = threading.Event()

    held = {}                                  # our OWN socket reference: http.client drops connection.sock after a close-framed reply's headers

    def stop():
        expired.set()
        sock = held.get('sock') or connection.sock
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    timer = threading.Timer(total, stop)
    timer.daemon = True
    timer.start()
    try:
        connection.connect()
        held['sock'] = connection.sock
        connection.sock.settimeout(total)
        connection.request('POST' if body is not None else 'GET', (parts.path or '/') + ('?' + parts.query if parts.query else ''),
                           body=json.dumps(body).encode() if body is not None else None,
                           headers={'Authorization': 'Bearer ' + settings.SIGN_RELAY_TOKEN, 'Content-Type': 'application/json'})
        response = connection.getresponse()
        raw = response.read(1 << 20)
        if expired.is_set():
            raise TimeoutError('deadline exceeded')
        try:
            payload = json.loads(raw or b'{}')
        except ValueError:
            payload = {}
        return response.status, payload if isinstance(payload, dict) else {}
    except ConnectionRefusedError as exc:
        if expired.is_set():
            raise RelayUncertain() from exc
        raise RelayNotReached() from exc
    except Exception as exc:
        raise RelayUncertain() from exc
    finally:
        timer.cancel()
        connection.close()


def send(raw, *, message_id, recipient, mode_epoch):
    """Hand one validated message to the relay -> gmail id. Raises RelayRefused / RelayNotReached / RelayUncertain."""
    body = {'raw': base64.urlsafe_b64encode(raw).decode(), 'message_id': message_id, 'to': [recipient], 'mode_epoch': mode_epoch}
    try:
        status, payload = _request('/send', body, 55)
    except (RelayNotReached, RelayUncertain):
        raise
    except Exception as exc:
        raise RelayUncertain() from exc
    if status == 200 and payload.get('gmail_id'):
        return payload['gmail_id']
    if status == 202 and payload.get('dry_run'):
        raise RelayNotReached('relay_dry_run')     # a dry-run relay accepted nothing: never recorded as an acceptance
    if status == 423:
        raise RelayNotReached('relay_quiesced')   # a restriction is in progress or the epoch is stale: nothing was sent
    if status in (400, 403, 422, 429) and payload.get('error'):
        raise RelayRefused(str(payload['error']))
    raise RelayUncertain()          # 409 (an earlier attempt is unresolved), 5xx, anything unexpected: held, never retried


def status(message_id):
    """-> {'state': 'accepted'|'bounced'|'unknown', 'detail': str}. A lookup miss stays `unknown`, never delivered."""
    try:
        code, payload = _request('/status?message_id=' + urllib.parse.quote(message_id, safe=''), None, 20)
    except Exception:
        return {'state': 'unknown', 'detail': 'relay_unreachable'}
    state = payload.get('state') if code == 200 else None
    if state not in ('accepted', 'bounced'):
        return {'state': 'unknown', 'detail': 'relay_no_record'}
    return {'state': state, 'detail': str(payload.get('detail', ''))[:200], 'gmail_id': str(payload.get('gmail_id', ''))[:64]}
