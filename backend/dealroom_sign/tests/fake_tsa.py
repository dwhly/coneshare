"""A LOCAL RFC 3161 responder for tests: a throw-away CA, a TSA leaf with the timestamping EKU, and `openssl ts -reply`.

Loopback only. Nothing here (or in the tests that use it) touches the network.
Modes: ok, down (HTTP 503), garbage, slow (blocks on `release`), rogue (signed by a second CA),
wrong_imprint (a valid token for different bytes), no_eku (leaf without the timestamping EKU, signed by pyHanko's dummy stamper).
"""
import datetime
import subprocess
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

NOW = datetime.datetime(2026, 1, 1, tzinfo=datetime.timezone.utc)
CONF = """[tsa]
default_tsa = t
[t]
serial = {dir}/serial
crypto_device = builtin
signer_cert = {dir}/tsa.pem
certs = {dir}/chain.pem
signer_key = {dir}/tsa.key
signer_digest = sha256
default_policy = 1.2.3.4.1
digests = sha256
accuracy = secs:1
ordering = no
tsa_name = no
ess_cert_id_chain = no
ess_cert_id_alg = sha256
"""


def _key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


def _name(cn):
    return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn)])


def _pem(cert):
    return cert.public_bytes(serialization.Encoding.PEM)


def make_ca(cn):
    key = _key()
    cert = (x509.CertificateBuilder().subject_name(_name(cn)).issuer_name(_name(cn)).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(NOW).not_valid_after(NOW + datetime.timedelta(days=36500))
            .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
            .add_extension(x509.KeyUsage(True, False, False, False, False, True, True, False, False), critical=True)
            .sign(key, hashes.SHA256()))
    return key, cert


def make_leaf(ca_key, ca_cert, cn, *, eku=True):
    key = _key()
    builder = (x509.CertificateBuilder().subject_name(_name(cn)).issuer_name(ca_cert.subject).public_key(key.public_key())
               .serial_number(x509.random_serial_number()).not_valid_before(NOW).not_valid_after(NOW + datetime.timedelta(days=36500))
               .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
               .add_extension(x509.KeyUsage(True, False, False, False, False, False, False, False, False), critical=True))
    if eku:
        builder = builder.add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.TIME_STAMPING]), critical=True)
    return key, builder.sign(ca_key, hashes.SHA256())


class Authority:
    """One signing identity: its directory holds the openssl config, key, certificate and chain."""

    def __init__(self, root, name, *, eku=True, ca=None):
        self.ca_key, self.ca_cert = ca or make_ca(name + ' Root')
        key, cert = make_leaf(self.ca_key, self.ca_cert, name + ' TSA', eku=eku)
        self.dir = Path(tempfile.mkdtemp(prefix=name.replace(' ', '-') + '-', dir=root))
        (self.dir / 'tsa.key').write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
        (self.dir / 'tsa.pem').write_bytes(_pem(cert))
        (self.dir / 'chain.pem').write_bytes(_pem(self.ca_cert))
        (self.dir / 'serial').write_text('0A01\n')
        (self.dir / 'openssl.cnf').write_text(CONF.format(dir=self.dir))
        self.roots = _pem(self.ca_cert)
        self.lock = threading.Lock()

    def reply(self, query):
        with self.lock:
            (self.dir / 'q.tsq').write_bytes(query)
            done = subprocess.run(['openssl', 'ts', '-reply', '-config', str(self.dir / 'openssl.cnf'), '-section', 't',
                                   '-queryfile', str(self.dir / 'q.tsq'), '-out', str(self.dir / 'r.tsr')], capture_output=True)
            if done.returncode:
                raise RuntimeError(done.stderr.decode()[-300:])
            return (self.dir / 'r.tsr').read_bytes()


def query_for(data):
    done = subprocess.run(['openssl', 'ts', '-query', '-data', '/dev/stdin', '-sha256', '-cert', '-no_nonce'], input=data, capture_output=True)
    return done.stdout


class FakeTsa:
    def __init__(self, root):
        self.good = Authority(root, 'Fake')
        self.rogue = Authority(root, 'Rogue')
        self.no_eku_leaf = make_leaf(self.good.ca_key, self.good.ca_cert, 'NoEku TSA', eku=False)     # openssl refuses to sign without the EKU
        self.mode = 'ok'
        self.requests = 0
        self.arrived = threading.Event()
        self.release = threading.Event()
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                pass

            def do_POST(self):
                owner.requests += 1
                body = self.rfile.read(int(self.headers.get('Content-Length', 0)))
                mode = owner.mode
                if mode == 'down':
                    self.send_response(503)
                    self.end_headers()
                    return
                if mode == 'slow':
                    owner.arrived.set()
                    owner.release.wait(30)
                    mode = 'ok'
                if mode == 'garbage':
                    out = b'not a timestamp reply'
                elif mode == 'rogue':
                    out = owner.rogue.reply(body)
                elif mode == 'no_eku':
                    out = owner.no_eku_reply(body)
                elif mode == 'wrong_imprint':
                    out = owner.wrong_imprint_reply(body)
                else:
                    out = owner.good.reply(body)
                self.send_response(200)
                self.send_header('Content-Type', 'application/timestamp-reply')
                self.send_header('Content-Length', str(len(out)))
                self.end_headers()
                self.wfile.write(out)

        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.url = 'http://127.0.0.1:%d/tsa' % self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def wrong_imprint_reply(self, body):
        """A token from the real TSA (valid, trusted, EKU) over other bytes, keeping the request's nonce so the client accepts it."""
        import asyncio
        import hashlib

        from asn1crypto import keys, pem, tsp, x509 as ax
        from pyhanko.sign.timestamps import DummyTimeStamper
        request = tsp.TimeStampReq.load(body)
        other = tsp.TimeStampReq({'version': 1, 'cert_req': True, 'nonce': request['nonce'], 'message_imprint': {
            'hash_algorithm': {'algorithm': 'sha256'}, 'hashed_message': hashlib.sha256(b'some other bytes').digest()}})
        leaf = ax.Certificate.load(pem.unarmor((self.good.dir / 'tsa.pem').read_bytes())[2])
        key = keys.PrivateKeyInfo.load(pem.unarmor((self.good.dir / 'tsa.key').read_bytes())[2])
        return asyncio.run(DummyTimeStamper(tsa_cert=leaf, tsa_key=key).async_request_tsa_response(other)).dump()

    def no_eku_reply(self, body):
        import asyncio

        from asn1crypto import keys, tsp, x509 as ax
        from pyhanko.sign.timestamps import DummyTimeStamper
        key, cert = self.no_eku_leaf
        stamper = DummyTimeStamper(tsa_cert=ax.Certificate.load(cert.public_bytes(serialization.Encoding.DER)),
            tsa_key=keys.PrivateKeyInfo.load(key.private_bytes(serialization.Encoding.DER, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())))
        return asyncio.run(stamper.async_request_tsa_response(tsp.TimeStampReq.load(body))).dump()

    def close(self):
        self.release.set()
        self.server.shutdown()
        self.server.server_close()
