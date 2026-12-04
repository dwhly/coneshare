"""RFC 3161 timestamps (EDD §8, amendment 1 A1): Send timestamps its own Dealroom delegation certificate and verifies the
timestamp on Sign's sealed PDF before anything is filed or mailed.

Rules: one TSA (`SIGN_TSA_URL`, a setting, never code); roots are pinned in `SIGN_TSA_ROOTS` and never trusted on first use;
every failure is a `SignError` that holds publication; nothing here ever returns "unverified" or skips quietly. This is the only
module that imports pyHanko (pinned in requirements.txt). No database access: callers run it outside every lock.
"""
import contextlib
import hashlib
import hmac
import io
import logging
import re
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


def _reader(pdf, code):
    from pyhanko.pdf_utils.reader import PdfFileReader
    try:
        reader = PdfFileReader(io.BytesIO(pdf))
        reader.embedded_signatures
        return reader
    except Exception:
        raise SignError(code) from None


def _signatures(pdf, code):
    return _reader(pdf, code).embedded_signatures


@contextlib.contextmanager
def _quiet():
    """pyHanko logs every untrusted signer certificate (Sign's preview seal is self-signed) with a traceback. Seal trust is
    separate evidence here (`trusted`), so those lines would only bury real errors in the worker logs. Results are unchanged."""
    log = logging.getLogger('pyhanko')
    before = log.level
    log.setLevel(logging.CRITICAL)
    try:
        yield
    finally:
        log.setLevel(before)


def _is_stamp(signature):
    return str(signature.sig_object.get('/Type')) == '/DocTimeStamp'


def has_document_timestamp(pdf):
    try:
        return any(_is_stamp(s) for s in _signatures(pdf, 'unreadable'))
    except SignError:
        return False


def _byte_range(signature):
    br = [int(v) for v in signature.sig_object['/ByteRange']]
    if len(br) != 4 or br[0] != 0 or min(br) < 0 or br[2] < br[1]:
        raise ValueError('byte range')
    return br


def _imprint_matches(pdf, stamp):
    """The document timestamp's message imprint is the digest of exactly the bytes its ByteRange covers (recomputed here,
    not only taken from the validator's intact flag)."""
    try:
        br = _byte_range(stamp)
        if br[2] + br[3] > len(pdf):
            return False
        info = stamp.signed_data['encap_content_info']['content'].parsed
        algorithm = info['message_imprint']['hash_algorithm']['algorithm'].native
        if algorithm not in ('sha256', 'sha384', 'sha512'):
            return False
        covered = pdf[br[0]:br[1]] + pdf[br[2]:br[2] + br[3]]
        return hmac.compare_digest(hashlib.new(algorithm, covered).digest(), info['message_imprint']['hashed_message'].native)
    except Exception:
        return False


_OBJECT = re.compile(rb'[\x00\t\n\f\r ]*(\d+) (\d+) obj\b.*?endobj', re.S)
_REVISION_END = re.compile(rb'[\x00\t\n\f\r ]*startxref[\t\n\f\r ]+(\d+)[\t\n\f\r ]+%%EOF(?:\r\n|\r|\n)?')
_VALIDATION_ARRAYS = {'/Certs', '/OCSPs', '/CRLs'}
_VRI_KEYS = {'/Type', '/Cert', '/OCSP', '/CRL', '/TU', '/TS'}


def _covered_refs(value, reader, covered_revision):
    """Every reference in a validation-data array points to an object that a revision the timestamp covers introduced."""
    from pyhanko.pdf_utils import generic
    if not isinstance(value, generic.ArrayObject):
        return False
    for item in value:
        if not isinstance(item, generic.IndirectObject):
            return False
        introduced = reader.xrefs.get_introducing_revision(item.reference)
        if introduced is None or introduced > covered_revision:
            return False
    return True


def _refs(value):
    from pyhanko.pdf_utils import generic
    return [item.reference for item in value] if isinstance(value, generic.ArrayObject) and all(
        isinstance(item, generic.IndirectObject) for item in value) else None


def _keeps_covered_dss(dss, old_dss, stamp_key):
    """Sign's tail /DSS (review r1, the smallest rule that accepts Sign's real output): every array the covered /DSS had
    keeps all its entries; every covered /VRI entry is unchanged; at most one /VRI entry is new, and it is keyed by the
    document timestamp itself (upper-case SHA-1 of its /Contents, ISO 32000-2 12.8.4.4)."""
    from pyhanko.pdf_utils import generic
    if old_dss is None or not isinstance(old_dss, generic.DictionaryObject):
        return False
    for key in _VALIDATION_ARRAYS:               # review r2: the arrays are exactly the covered ones (Sign's tail adds none)
        if (key in old_dss) != (key in dss):
            return False
        if key in old_dss:
            old, now = _refs(old_dss.raw_get(key)), _refs(dss.raw_get(key))
            if old is None or now is None or len(old) != len(now) or set(old) != set(now):
                return False
    old_vri = old_dss.raw_get('/VRI') if '/VRI' in old_dss else generic.DictionaryObject()
    vri = dss.raw_get('/VRI') if '/VRI' in dss else generic.DictionaryObject()
    if not isinstance(old_vri, generic.DictionaryObject) or not isinstance(vri, generic.DictionaryObject):
        return False
    if set(old_vri.keys()) - set(vri.keys()) or set(vri.keys()) - set(old_vri.keys()) - {stamp_key}:
        return False
    return all(vri.raw_get(key) == old_vri.raw_get(key) for key in old_vri.keys())


def _validation_data_only(reader, revision, covered_revision, stamp_key=None):
    """A revision after the document timestamp: no signature covers its bytes, so it may only re-state validation data.
    Allowed: the catalog, unchanged except its /DSS entry; the /DSS dictionary that entry names (direct /VRI only); its own
    cross-reference stream. Every certificate, OCSP response, CRL or VRI timestamp it lists already exists in a covered
    revision, so nothing new is introduced. No object is freed, none sits in an object stream."""
    from pyhanko.pdf_utils import generic
    xrefs = reader.xrefs
    if list(xrefs.refs_freed_in_revision(revision)) or list(xrefs.object_streams_used_in(revision)):
        return False
    now, before = reader.get_historical_resolver(revision), reader.get_historical_resolver(revision - 1)
    root_ref = now.trailer_view.raw_get('/Root')
    if not isinstance(root_ref, generic.IndirectObject) or root_ref.reference != before.trailer_view.raw_get('/Root').reference:
        return False
    for key in ('/Info', '/Encrypt'):                       # trailer semantics unchanged (review r1)
        has, had = key in now.trailer_view, key in before.trailer_view
        if has != had or (has and now.trailer_view.raw_get(key) != before.trailer_view.raw_get(key)):
            return False
    root, old_root = now.root, before.root
    dss_ref = root.raw_get('/DSS') if '/DSS' in root else None
    if (set(root.keys()) - {'/DSS'} != set(old_root.keys()) - {'/DSS'} or not isinstance(dss_ref, generic.IndirectObject)
            or any(root.raw_get(k) != old_root.raw_get(k) for k in root.keys() if k != '/DSS')):
        return False
    for ref in xrefs.explicit_refs_in_revision(revision):
        if ref == root_ref.reference:
            continue
        value = now.get_object(ref)
        if ref in xrefs.xref_stream_refs and isinstance(value, generic.StreamObject) and value.get('/Type') == '/XRef':
            continue
        if ref != dss_ref.reference or not isinstance(value, generic.DictionaryObject) or ('/Type' in value and not (isinstance(value.raw_get('/Type'), generic.NameObject) and value.raw_get('/Type') == '/DSS')):
            return False
        if set(value.keys()) - (_VALIDATION_ARRAYS | {'/Type', '/VRI'}):
            return False
        if any(not _covered_refs(value.raw_get(k), reader, covered_revision) for k in _VALIDATION_ARRAYS if k in value):
            return False
        vri = value.raw_get('/VRI') if '/VRI' in value else generic.DictionaryObject()
        if not isinstance(vri, generic.DictionaryObject):
            return False
        for entry in vri.values():
            if not isinstance(entry, generic.DictionaryObject) or set(entry.keys()) - _VRI_KEYS:
                return False
            if any(not _covered_refs(entry.raw_get(k), reader, covered_revision) for k in ('/Cert', '/OCSP', '/CRL') if k in entry):
                return False
            if '/Type' in entry and not (isinstance(entry.raw_get('/Type'), generic.NameObject) and entry.raw_get('/Type') == '/VRI'):
                return False
            for member, array in (('/Cert', '/Certs'), ('/OCSP', '/OCSPs'), ('/CRL', '/CRLs')):      # review r2: same-named array only
                if member in entry and not (array in value and set(_refs(entry.raw_get(member)) or [None]) <= set(_refs(value.raw_get(array)) or [])):
                    return False
            if '/TS' in entry and not _covered_refs(generic.ArrayObject([entry.raw_get('/TS')]), reader, covered_revision):
                return False
            if '/TU' in entry and not isinstance(entry.raw_get('/TU'), (generic.TextStringObject, generic.ByteStringObject)):
                return False
        old_dss = before.root.raw_get('/DSS') if '/DSS' in before.root else None
        old_dss = old_dss.get_object() if isinstance(old_dss, generic.IndirectObject) else old_dss
        if stamp_key is not None and not _keeps_covered_dss(value, old_dss, stamp_key):
            return False
    return True


def _tail_is_exact(pdf, start, reader, first, last):
    """The bytes after the document timestamp are exactly the objects of revisions first..last at the offsets their
    cross-references give, each revision closed by its own startxref/%%EOF, and nothing after the end."""
    xrefs, at = reader.xrefs, start
    for revision in range(first, last + 1):
        expected = {(r.idnum, r.generation): xrefs.get_historical_ref(r, revision) for r in xrefs.explicit_refs_in_revision(revision)}
        seen = {}
        while (found := _OBJECT.match(pdf, at)):
            key = (int(found[1]), int(found[2]))
            if key in seen:
                return False
            seen[key], at = found.start(1), found.end()
        end = _REVISION_END.match(pdf, at)
        if not end or seen != expected or int(end[1]) != xrefs.get_startxref_for_revision(revision):
            return False
        at = end.end()
    return at == len(pdf)


def sealed_revision(pdf, code):
    """Sign's seal followed by one RFC 3161 document timestamp (Sign with `NEXT_PRIVATE_SIGNING_TIMESTAMP_AUTHORITY`).

    Accepted layout only: the seal (the last /Sig) is intact and valid over its own revision, and every later revision is
    validation data or the timestamp (pyHanko's difference analysis: LTA updates only); exactly one /DocTimeStamp, after
    the seal, whose ByteRange starts at 0 and covers the whole sealed revision; it is intact, valid, trusted by the PINNED
    roots, has the timestamping EKU and an imprint equal to the digest of the bytes it covers; whatever follows it is
    validation data only and exactly accounted for. Returns the sealed revision's length and the timestamp's time and serial.
    Anything else is `SignError(code)` (a missing root bundle is `tsa_misconfigured`): hold, never skip."""
    from pyhanko.sign.validation import validate_pdf_signature, validate_pdf_timestamp
    from pyhanko.sign.validation.status import ModificationLevel, SignatureCoverageLevel
    bad = SignError(code)
    reader = _reader(pdf, code)
    found = reader.embedded_signatures
    seals, stamps = [s for s in found if not _is_stamp(s)], [s for s in found if _is_stamp(s)]
    if not seals or len(stamps) != 1:
        raise bad
    seal, stamp = seals[-1], stamps[0]
    context = _context()                  # before anything else: no pinned roots, no acceptance
    try:
        with _quiet():
            seal_range, stamp_range = _byte_range(seal), _byte_range(stamp)
            seal_end, stamp_end = seal_range[2] + seal_range[3], stamp_range[2] + stamp_range[3]
            total = reader.xrefs.total_revisions
            if not (seal.signed_revision < stamp.signed_revision < total and seal_end <= stamp_range[1] and stamp_end <= len(pdf)
                    and all(s.signed_revision <= seal.signed_revision for s in seals)):
                raise bad
            seal_status = validate_pdf_signature(seal, ts_validation_context=context)
            stamp_status = validate_pdf_timestamp(stamp, validation_context=context)
            serial = _serial(stamp.signed_data)
            stamp_key = '/' + hashlib.sha1(stamp.pkcs7_content).hexdigest().upper()
            # Sign writes at most ONE revision after its document timestamp (review r1): validation data only.
            tail_ok = (total - stamp.signed_revision - 1 <= 1
                       and all(_validation_data_only(reader, r, stamp.signed_revision, stamp_key) for r in range(stamp.signed_revision + 1, total))
                       and _tail_is_exact(pdf, stamp_end, reader, stamp.signed_revision + 1, total - 1))
    except SignError:
        raise
    except Exception:
        raise bad from None
    lta = (ModificationLevel.NONE, ModificationLevel.LTA_UPDATES)
    if not (seal_status.intact and seal_status.valid and seal_status.coverage == SignatureCoverageLevel.ENTIRE_REVISION
            and seal_status.modification_level == ModificationLevel.LTA_UPDATES and seal_status.docmdp_ok is not False
            and stamp_status.intact and stamp_status.valid and stamp_status.trusted and _timestamping(stamp_status.signing_cert)
            and stamp_status.coverage in (SignatureCoverageLevel.ENTIRE_FILE, SignatureCoverageLevel.ENTIRE_REVISION)
            and (stamp_status.coverage == SignatureCoverageLevel.ENTIRE_FILE or stamp_status.modification_level in lta)
            and _imprint_matches(pdf, stamp) and tail_ok):
        raise bad
    return {'end': seal_end, 'time': stamp_status.timestamp, 'serial': serial, 'seal_status': seal_status}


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
    """Sign's sealed PDF: the seal is intact and carries exactly one valid RFC 3161 token on its signature value that chains
    to a pinned root. The seal covers the whole file, or (Sign with a TSA) its own revision followed by exactly the
    validation data and the one document timestamp `sealed_revision` accepts. A delayed seal is fine: the token time is
    recorded, not compared."""
    from pyhanko.sign.validation import validate_pdf_signature
    from pyhanko.sign.validation.status import SignatureCoverageLevel
    bad = SignError('seal_timestamp_invalid')
    signatures = _signatures(pdf, bad.code)
    seals = [s for s in signatures if not _is_stamp(s)]
    if not seals:
        raise bad
    last = seals[-1]
    layout = sealed_revision(pdf, bad.code) if any(_is_stamp(s) and s.signed_revision > last.signed_revision for s in signatures) else None
    context = _context()
    try:
        with _quiet():
            status = layout['seal_status'] if layout else validate_pdf_signature(last, ts_validation_context=context)
        tokens = [v['content'] for a in last.signer_info['unsigned_attrs'] if a['type'].native == 'signature_time_stamp_token' for v in a['values']]
        if len(tokens) > 1:           # the validator may accept any one of several: the time and serial recorded must be of the one token there is
            raise bad
        serial = _serial(tokens[0]) if tokens else None
    except Exception:
        raise bad from None
    if status.timestamp_validity is None or serial is None:
        raise SignError('seal_timestamp_missing')
    stamp_status = status.timestamp_validity
    coverage = SignatureCoverageLevel.ENTIRE_REVISION if layout else SignatureCoverageLevel.ENTIRE_FILE
    if not (status.intact and status.valid and status.coverage == coverage and stamp_status.intact
            and stamp_status.valid and stamp_status.trusted and _timestamping(stamp_status.signing_cert)):
        raise bad
    pin = (getattr(settings, 'SIGN_SEAL_SHA256', '') or '').lower()
    if pin and status.signing_cert.sha256.hex() != pin:
        raise SignError('seal_identity_mismatch')
    return {'time': stamp_status.timestamp, 'serial': serial}
