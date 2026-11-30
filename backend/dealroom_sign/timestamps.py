"""RFC 3161 timestamps (EDD §8, amendment 1 A1): Send timestamps its own Dealroom delegation certificate and verifies the
timestamp on Sign's sealed PDF before anything is filed or mailed.

Rules: one TSA (`SIGN_TSA_URL`, a setting, never code); roots are pinned in `SIGN_TSA_ROOTS` and never trusted on first use;
every failure is a `SignError` that holds publication; nothing here ever returns "unverified" or skips quietly. This is the only
module that imports pyHanko (pinned in requirements.txt). No database access: callers run it outside every lock.
"""
import io
from pathlib import Path

from django.conf import settings

from .client import SignError

MISCONFIGURED, UNAVAILABLE = 'tsa_misconfigured', 'tsa_unavailable'


def url():
    return (getattr(settings, 'SIGN_TSA_URL', '') or '').strip()


def enabled():
    return bool(url())


def preview_untimestamped():
    """The explicit, named switch that lets the fictional preview publish a delegation certificate with no timestamp."""
    return bool(getattr(settings, 'SIGN_TSA_PREVIEW_UNTIMESTAMPED', False))


def roots():
    path = getattr(settings, 'SIGN_TSA_ROOTS', '') or ''
    try:
        from asn1crypto import pem, x509
        found = [x509.Certificate.load(der) for _, _, der in pem.unarmor(Path(path).read_bytes(), multiple=True)] if path else []
    except Exception:
        found = []
    if not found:
        raise SignError(MISCONFIGURED)
    return found


def ready():
    """Q9: delegation outside the fictional preview needs a working timestamp setup (URL and pinned roots)."""
    if enabled():
        try:
            return bool(roots())
        except SignError:
            return False
    return preview_untimestamped()


def _context():
    from pyhanko_certvalidator import ValidationContext
    return ValidationContext(trust_roots=roots(), allow_fetching=False, revocation_mode='soft-fail')


def _serial(signed_data):
    return format(signed_data['encap_content_info']['content'].parsed['serial_number'].native, 'x')


def _timestamping(certificate):
    return 'time_stamping' in (certificate.extended_key_usage_value.native if certificate.extended_key_usage_value else [])


def stamp(pdf):
    """Apply a document timestamp (no signing key). A TSA that cannot be reached or answers badly is `tsa_unavailable`."""
    roots()
    try:
        from pyhanko.pdf_utils.incremental_writer import IncrementalPdfFileWriter
        from pyhanko.sign import PdfTimeStamper
        from pyhanko.sign.timestamps import HTTPTimeStamper
        timeout = int(getattr(settings, 'SIGN_TSA_TIMEOUT', 10))
        out = PdfTimeStamper(HTTPTimeStamper(url(), timeout=timeout)).timestamp_pdf(IncrementalPdfFileWriter(io.BytesIO(pdf)), 'sha256')
        return out.getvalue()
    except Exception:
        raise SignError(UNAVAILABLE) from None


def _signatures(pdf, code):
    from pyhanko.pdf_utils.reader import PdfFileReader
    try:
        return PdfFileReader(io.BytesIO(pdf)).embedded_signatures
    except Exception:
        raise SignError(code) from None


def verify_document_timestamp(stamped, original):
    """The stamped file is the generated certificate plus exactly one valid, trusted, entire-file RFC 3161 document timestamp."""
    from pyhanko.sign.validation import validate_pdf_timestamp
    from pyhanko.sign.validation.status import SignatureCoverageLevel
    bad = SignError('delegation_timestamp_invalid')
    if not stamped.startswith(original) or len(stamped) == len(original):
        raise bad
    signatures = _signatures(stamped, bad.code)
    if len(signatures) != 1 or str(signatures[0].sig_object.get('/Type')) != '/DocTimeStamp':
        raise bad
    context = _context()
    try:
        status = validate_pdf_timestamp(signatures[0], validation_context=context)
        serial = _serial(signatures[0].signed_data)
    except Exception:
        raise bad from None
    if not (status.intact and status.valid and status.trusted and status.coverage == SignatureCoverageLevel.ENTIRE_FILE
            and _timestamping(status.signing_cert)):
        raise bad
    return {'time': status.timestamp, 'serial': serial}


def verify_seal(pdf):
    """Sign's sealed PDF: the seal covers the whole file (no later revision), is intact, and carries a valid RFC 3161 token on
    its signature value that chains to a pinned root. A delayed seal is fine: the token time is recorded, not compared."""
    from pyhanko.sign.validation import validate_pdf_signature
    from pyhanko.sign.validation.status import SignatureCoverageLevel
    bad = SignError('seal_timestamp_invalid')
    signatures = [s for s in _signatures(pdf, bad.code) if str(s.sig_object.get('/Type')) != '/DocTimeStamp']
    if not signatures:
        raise bad
    context, last = _context(), signatures[-1]
    try:
        status = validate_pdf_signature(last, ts_validation_context=context)
        tokens = [v['content'] for a in last.signer_info['unsigned_attrs'] if a['type'].native == 'signature_time_stamp_token' for v in a['values']]
        if len(tokens) > 1:           # the validator may accept any one of several: the time and serial recorded must be of the one token there is
            raise bad
        serial = _serial(tokens[0]) if tokens else None
    except Exception:
        raise bad from None
    if status.timestamp_validity is None or serial is None:
        raise SignError('seal_timestamp_missing')
    stamp_status = status.timestamp_validity
    if not (status.intact and status.valid and status.coverage == SignatureCoverageLevel.ENTIRE_FILE and stamp_status.intact
            and stamp_status.valid and stamp_status.trusted and _timestamping(stamp_status.signing_cert)):
        raise bad
    pin = (getattr(settings, 'SIGN_SEAL_SHA256', '') or '').lower()
    if pin and status.signing_cert.sha256.hex() != pin:
        raise SignError('seal_identity_mismatch')
    return {'time': stamp_status.timestamp, 'serial': serial}
