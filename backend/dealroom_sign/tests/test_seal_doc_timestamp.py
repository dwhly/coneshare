"""Release sign-delegation-2: Sign's seal followed by its RFC 3161 document timestamp (PAdES B-LTA layout).

With `NEXT_PRIVATE_SIGNING_TIMESTAMP_AUTHORITY` set, Sign seals the document and then appends validation data (/DSS), one
/DocTimeStamp and more validation data. Both of Send's seal checks used to refuse that layout (`storage.verify_seal`:
pdfsig cannot validate a DocTimeStamp; `timestamps.verify_seal`: the seal no longer covers the whole file), so every
completion was held. The fixtures are REAL Sign output from the live AmForge stack (fictional `tsa-selftest-*` envelopes,
two fictional staff identities, sealed through the TSA egress relay): `sealed-with-doc-timestamp.pdf` and
`sealed-without-timestamp.pdf` (the same stack with the TSA off). The pinned root is DigiCert Trusted Root G4 (public).

Accepted: exactly that layout, with the document timestamp covering the whole sealed revision, intact, valid, trusted by
the pinned roots, with the timestamping EKU and a message imprint equal to the digest of the bytes it covers; every
revision after the seal holds validation data only. Refused: every other byte change after the seal.
No test reaches the network (the local TSA is loopback; validation never fetches).
"""
import io
import re
import socket
from pathlib import Path

import pytest

from dealroom_sign import storage, timestamps
from dealroom_sign.client import SignError
from dealroom_sign.tests.fake_tsa import FakeTsa

HERE = Path(__file__).resolve().parent / 'fixtures' / 'sign_seal'
REAL = (HERE / 'sealed-with-doc-timestamp.pdf').read_bytes()
PLAIN = (HERE / 'sealed-without-timestamp.pdf').read_bytes()
DIGICERT = HERE / 'digicert-trusted-root-g4.pem'
SEAL_END = 534594            # the seal's ByteRange end in REAL (revision 1)
STAMP_END = 569200           # the DocTimeStamp's ByteRange end in REAL (revision 3); revision 4 is a /DSS update


@pytest.fixture(autouse=True)
def loopback_only(monkeypatch):
    real = socket.socket.connect

    def guard(self, address, *a, **k):
        host = address[0] if isinstance(address, tuple) else ''
        assert host in {'127.0.0.1', '::1', 'localhost'} or not isinstance(address, tuple), 'non-loopback connection: %r' % (address,)
        return real(self, address, *a, **k)
    monkeypatch.setattr(socket.socket, 'connect', guard)


@pytest.fixture
def pinned(settings):
    settings.SIGN_TSA_URL, settings.SIGN_TSA_ROOTS, settings.SIGN_SEAL_SHA256 = 'http://127.0.0.1:9/unused', str(DIGICERT), ''
    return settings


@pytest.fixture(scope='module')
def local_tsa(tmp_path_factory):
    server = FakeTsa(str(tmp_path_factory.mktemp('tsa')))
    yield server
    server.close()


@pytest.fixture
def both_roots(pinned, local_tsa, tmp_path):
    """Pinned roots that ALSO trust a local TSA, so an attacker-made document timestamp is trusted: only the layout rules
    can refuse it."""
    roots = tmp_path / 'roots.pem'
    roots.write_bytes(DIGICERT.read_bytes() + local_tsa.good.roots)
    pinned.SIGN_TSA_ROOTS = str(roots)
    local_tsa.mode = 'ok'
    return local_tsa


def refused_by_both(pdf):
    with pytest.raises(SignError) as first:
        storage.verify_seal(pdf)
    with pytest.raises(SignError) as second:
        timestamps.verify_seal(pdf)
    assert first.value.code == 'sealed_signature_invalid', first.value.code
    assert second.value.code in {'seal_timestamp_invalid', 'seal_timestamp_missing'}, second.value.code


def flip(pdf, at):
    return pdf[:at] + bytes([pdf[at] ^ 0x01]) + pdf[at + 1:]


def stamp_with(tsa, pdf):
    from pyhanko.pdf_utils.incremental_writer import IncrementalPdfFileWriter
    from pyhanko.sign import PdfTimeStamper
    from pyhanko.sign.timestamps import HTTPTimeStamper
    return PdfTimeStamper(HTTPTimeStamper(tsa.url, timeout=5)).timestamp_pdf(IncrementalPdfFileWriter(io.BytesIO(pdf)), 'sha256').getvalue()


def with_new_page_content(pdf):
    """An incremental update that draws new text on page 1 (a real content change after the seal)."""
    from pyhanko.pdf_utils import generic
    from pyhanko.pdf_utils.incremental_writer import IncrementalPdfFileWriter
    writer = IncrementalPdfFileWriter(io.BytesIO(pdf))
    ref = writer.add_object(generic.StreamObject(stream_data=b'BT /F1 18 Tf 72 72 Td (ALTERED AFTER THE SEAL) Tj ET'))
    writer.add_stream_to_page(0, ref)
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


def with_root_change(pdf):
    from pyhanko.pdf_utils import generic
    from pyhanko.pdf_utils.incremental_writer import IncrementalPdfFileWriter
    writer = IncrementalPdfFileWriter(io.BytesIO(pdf))
    writer.root['/PageMode'] = generic.NameObject('/UseOutlines')
    writer.update_root()
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


# ================================================================ accepted: the real layout

def test_real_fixture_has_the_layout_this_release_accepts():
    from pyhanko.pdf_utils.reader import PdfFileReader
    reader = PdfFileReader(io.BytesIO(REAL))
    kinds = [(str(s.sig_object.get('/Type')), s.signed_revision) for s in reader.embedded_signatures]
    assert kinds == [('/Sig', 1), ('/DocTimeStamp', 3)] and reader.xrefs.total_revisions == 5
    ranges = [list(s.sig_object['/ByteRange']) for s in reader.embedded_signatures]
    assert ranges[0][2] + ranges[0][3] == SEAL_END and ranges[1][2] + ranges[1][3] == STAMP_END


def test_storage_accepts_signs_seal_with_a_trailing_document_timestamp(pinned):
    result = storage.verify_seal(REAL)
    assert result == storage.verify_seal(PLAIN)                 # same evidence shape and trust reading as a seal without a TSA


def test_timestamps_accepts_signs_seal_with_a_trailing_document_timestamp(pinned):
    proof = timestamps.verify_seal(REAL)
    assert re.fullmatch(r'[0-9a-f]+', proof['serial']) and proof['time'].year >= 2026


def test_seal_without_a_document_timestamp_is_unchanged(pinned, settings):
    assert storage.verify_seal(PLAIN)['signature_valid'] is True
    with pytest.raises(SignError) as held:                  # no token on this seal: D4 still holds exactly as before
        timestamps.verify_seal(PLAIN)
    assert held.value.code == 'seal_timestamp_missing'
    settings.SIGN_TSA_ROOTS = ''                            # pdfsig alone, no roots needed, when there is no DocTimeStamp
    assert storage.verify_seal(PLAIN)['signature_valid'] is True


def test_the_seal_identity_pin_still_applies(pinned):
    from pyhanko.pdf_utils.reader import PdfFileReader
    seal = PdfFileReader(io.BytesIO(REAL)).embedded_signatures[0]
    pinned.SIGN_SEAL_SHA256 = seal.signer_cert.sha256.hex()
    assert timestamps.verify_seal(REAL)['serial']
    pinned.SIGN_SEAL_SHA256 = 'f' * 64
    with pytest.raises(SignError) as held:
        timestamps.verify_seal(REAL)
    assert held.value.code == 'seal_identity_mismatch'


def test_a_document_timestamp_needs_the_pinned_roots(pinned, local_tsa, tmp_path):
    pinned.SIGN_TSA_ROOTS = ''
    with pytest.raises(SignError) as held:
        storage.verify_seal(REAL)
    assert held.value.code == 'tsa_misconfigured'           # hold, never pdfsig-only, never trust on first use
    other = tmp_path / 'other-roots.pem'
    other.write_bytes(local_tsa.good.roots)                 # pinned roots that do not include DigiCert
    pinned.SIGN_TSA_ROOTS = str(other)
    refused_by_both(REAL)


def test_a_correctly_formed_document_timestamp_from_another_pinned_tsa_is_accepted(both_roots):
    """The rule is the layout, not the vendor: the sealed revision alone plus one trusted document timestamp."""
    stamped = stamp_with(both_roots, REAL[:SEAL_END])
    assert storage.verify_seal(stamped)['signature_valid'] is True
    assert timestamps.verify_seal(stamped)['serial']


# ================================================================ refused: any other byte change after the seal

@pytest.mark.parametrize('where', ['seal_revision', 'dss_before_stamp', 'stamp_token', 'stamp_byte_range'])
def test_a_flipped_byte_anywhere_the_signatures_cover_is_refused(pinned, where):
    if where == 'seal_revision':
        at = REAL.index(b'/Type', 1000)                             # page content, inside the seal
    elif where == 'dss_before_stamp':
        at = REAL.index(b'/Type /DSS', SEAL_END) + 7                 # the validation data the timestamp covers
    elif where == 'stamp_token':
        at = REAL.index(b'/Contents', STAMP_END - 30000) + 400       # inside the timestamp token's hex
        assert REAL[at:at + 1] in b'0123456789abcdefABCDEF'
        at = at if REAL[at:at + 1] != b'0' else at + 1
    else:
        at = REAL.index(b'/ByteRange [0 544228') + len(b'/ByteRange [0 54422')   # 544228 -> 544229
    refused_by_both(flip(REAL, at))


def test_a_content_change_after_the_final_revision_is_refused(pinned):
    refused_by_both(with_new_page_content(REAL))
    refused_by_both(with_root_change(REAL))


def test_trailing_bytes_after_the_last_revision_are_refused(pinned):
    refused_by_both(REAL + b'% not part of any revision\n')
    refused_by_both(REAL + b'\n%%EOF\n')


def test_a_content_change_hidden_under_a_trusted_document_timestamp_is_refused(both_roots):
    """The attacker-friendly case: change the page after the seal, then get a TRUSTED document timestamp over the change."""
    refused_by_both(stamp_with(both_roots, with_new_page_content(REAL[:SEAL_END])))
    refused_by_both(stamp_with(both_roots, with_new_page_content(REAL)))


def test_a_second_document_timestamp_is_refused(both_roots):
    refused_by_both(stamp_with(both_roots, REAL))


def test_a_document_timestamp_before_the_seal_is_not_a_seal_timestamp(both_roots):
    """Only a timestamp AFTER the seal, over the whole sealed revision, is accepted. A timestamped source that Sign then
    sealed keeps the old behaviour: pdfsig cannot validate the source's DocTimeStamp, so storage holds it (unchanged)."""
    from pyhanko.pdf_utils.reader import PdfFileReader
    from dealroom_sign.tests.test_delegation_d4 import seal as sign_style_seal
    source = stamp_with(both_roots, REAL[:REAL.index(b'%%EOF') + 6])       # revision 0 only, then a timestamp
    sealed = sign_style_seal(both_roots, source, stamped=True)
    kinds = [str(s.sig_object.get('/Type')) for s in PdfFileReader(io.BytesIO(sealed)).embedded_signatures]
    assert kinds == ['/DocTimeStamp', '/Sig']
    with pytest.raises(SignError) as held:
        storage.verify_seal(sealed)
    assert held.value.code == 'sealed_signature_invalid'
    assert timestamps.verify_seal(sealed)['serial']      # D4 as before: the seal's own token, entire-file coverage


def test_a_new_stream_in_the_revision_after_the_timestamp_is_refused(pinned):
    """The uncovered tail may only re-state validation data: new objects there would be bytes no signature covers."""
    from pyhanko.pdf_utils import generic
    from pyhanko.pdf_utils.incremental_writer import IncrementalPdfFileWriter
    writer = IncrementalPdfFileWriter(io.BytesIO(REAL))
    dss = writer.root['/DSS']
    certs = generic.ArrayObject(list(dss['/Certs']) + [writer.add_object(generic.StreamObject(stream_data=b'0' * 64))])
    dss = generic.DictionaryObject({**dss, generic.NameObject('/Certs'): certs})
    writer.root['/DSS'] = writer.add_object(dss)
    writer.update_root()
    out = io.BytesIO()
    writer.write(out)
    refused_by_both(out.getvalue())


def test_the_imprint_is_recomputed_from_the_covered_bytes(pinned):
    """Send recomputes the document timestamp's message imprint itself (not only the validator's intact flag)."""
    from pyhanko.pdf_utils.reader import PdfFileReader
    stamp = PdfFileReader(io.BytesIO(REAL)).embedded_signatures[1]
    assert timestamps._imprint_matches(REAL, stamp) is True
    assert timestamps._imprint_matches(flip(REAL, 2000), stamp) is False
    assert timestamps._imprint_matches(REAL[:STAMP_END - 1] + b'X' + REAL[STAMP_END:], stamp) is False


# Review r1 (stricter tail): Sign's real tail is ONE revision after the document timestamp, whose /DSS keeps every covered
# array entry and every covered /VRI entry unchanged and adds exactly one /VRI entry, keyed by the document timestamp.


def stamp_revision_prefix(pdf=REAL):
    """REAL up to the end of the document timestamp's own revision (revision 3): the bytes the tail is appended to."""
    assert pdf[:STAMP_END].endswith(b'%%EOF\n')         # the timestamp covers its own revision up to its %%EOF
    return pdf[:STAMP_END]


def with_tail(dss_edit, pdf=None):
    """Re-write Sign's tail revision with an edited /DSS (`dss_edit(dss, writer)` returns the new dictionary)."""
    from pyhanko.pdf_utils import generic
    from pyhanko.pdf_utils.incremental_writer import IncrementalPdfFileWriter
    from pyhanko.pdf_utils.reader import PdfFileReader
    final = PdfFileReader(io.BytesIO(REAL)).root['/DSS']           # Sign's own final DSS (with the stamp's VRI entry)
    writer = IncrementalPdfFileWriter(io.BytesIO(pdf or stamp_revision_prefix()))
    writer._update_meta = lambda: None              # like Sign: the tail never rewrites /Info (pyHanko's writer would)
    dss = generic.DictionaryObject({k: final.raw_get(k) for k in final})
    dss[generic.NameObject('/VRI')] = generic.DictionaryObject({k: v for k, v in final['/VRI'].items()})
    writer.root['/DSS'] = writer.add_object(dss_edit(dss, writer))
    writer.update_root()
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


def test_rewriting_signs_tail_unchanged_is_still_accepted(pinned):
    """The helper itself: Sign's tail re-written with the same /DSS content is accepted (so refusals below are the edit)."""
    same = with_tail(lambda dss, writer: dss)
    assert storage.verify_seal(same)['signature_valid'] is True
    assert timestamps.verify_seal(same)['serial']


def test_a_second_validation_data_revision_after_signs_tail_is_refused(pinned):
    from pyhanko.pdf_utils import generic
    again = with_tail(lambda dss, writer: dss, pdf=REAL)
    refused_by_both(again)


def test_the_tail_may_not_drop_covered_validation_data(pinned):
    from pyhanko.pdf_utils import generic
    def drop(dss, writer):
        dss[generic.NameObject('/Certs')] = generic.ArrayObject(list(dss.raw_get('/Certs'))[:-1])
        return dss
    refused_by_both(with_tail(drop))


def test_the_tail_may_not_change_a_covered_vri_entry(pinned):
    from pyhanko.pdf_utils import generic
    def edit(dss, writer):
        vri = dss['/VRI']
        key = sorted(vri.keys())[0]
        entry = generic.DictionaryObject({k: vri[key].raw_get(k) for k in vri[key]})
        entry[generic.NameObject('/TU')] = generic.TextStringObject('D:20990101000000Z')
        vri[key] = entry
        return dss
    refused_by_both(with_tail(edit))


def test_the_tail_may_add_only_the_document_timestamps_vri_entry(pinned):
    from pyhanko.pdf_utils import generic
    def extra(dss, writer):
        dss['/VRI'][generic.NameObject('/' + 'A' * 40)] = generic.DictionaryObject({generic.NameObject('/TU'): generic.TextStringObject('D:20261204000000Z')})
        return dss
    refused_by_both(with_tail(extra))
    def renamed(dss, writer):
        vri = dss['/VRI']
        stamp_key = [k for k in vri if k not in PdfFileReaderAt(stamp_revision_prefix()).root['/DSS']['/VRI']][0]
        vri[generic.NameObject('/' + 'B' * 40)] = vri.pop(stamp_key)
        return dss
    refused_by_both(with_tail(renamed))


def PdfFileReaderAt(pdf):
    from pyhanko.pdf_utils.reader import PdfFileReader
    return PdfFileReader(io.BytesIO(pdf), strict=False)


def test_the_tail_may_not_change_the_trailer_info(pinned):
    from pyhanko.pdf_utils import generic
    from pyhanko.pdf_utils.incremental_writer import IncrementalPdfFileWriter
    writer = IncrementalPdfFileWriter(io.BytesIO(stamp_revision_prefix()))
    writer._update_meta = lambda: None
    final = PdfFileReaderAt(REAL).root['/DSS']
    dss = generic.DictionaryObject({k: final.raw_get(k) for k in final})
    writer.root['/DSS'] = writer.add_object(dss)
    writer.update_root()
    writer.set_info(generic.DictionaryObject({generic.NameObject('/Title'): generic.TextStringObject('Changed after the seal')}))
    out = io.BytesIO()
    writer.write(out)
    refused_by_both(out.getvalue())


# Review r2 (the tail's validation references): arrays are unchanged and a VRI entry only draws from the same-named array.

def test_the_tail_may_not_move_a_covered_certificate_into_the_ocsp_array(pinned):
    from pyhanko.pdf_utils import generic
    def cross(dss, writer):
        dss[generic.NameObject('/OCSPs')] = generic.ArrayObject(list(dss.raw_get('/OCSPs')) + [dss.raw_get('/Certs')[0]])
        return dss
    refused_by_both(with_tail(cross))


def test_the_tail_may_not_add_a_crl_array(pinned):
    from pyhanko.pdf_utils import generic
    def crls(dss, writer):
        dss[generic.NameObject('/CRLs')] = generic.ArrayObject([dss.raw_get('/Certs')[0]])
        return dss
    refused_by_both(with_tail(crls))


def test_the_new_vri_entry_may_only_name_entries_of_the_same_dss_array(pinned):
    from pyhanko.pdf_utils import generic
    def cross(dss, writer):
        key = [k for k in dss['/VRI'] if k not in PdfFileReaderAt(stamp_revision_prefix()).root['/DSS']['/VRI']][0]
        entry = generic.DictionaryObject({k: dss['/VRI'][key].raw_get(k) for k in dss['/VRI'][key]})
        entry[generic.NameObject('/OCSP')] = generic.ArrayObject([dss.raw_get('/Certs')[0]])      # a certificate, not an OCSP response
        dss['/VRI'][key] = entry
        return dss
    refused_by_both(with_tail(cross))


def test_the_new_vri_entry_type_is_checked(pinned):
    from pyhanko.pdf_utils import generic
    def typed(dss, writer):
        key = [k for k in dss['/VRI'] if k not in PdfFileReaderAt(stamp_revision_prefix()).root['/DSS']['/VRI']][0]
        entry = generic.DictionaryObject({k: dss['/VRI'][key].raw_get(k) for k in dss['/VRI'][key]})
        entry[generic.NameObject('/Type')] = generic.NameObject('/Page')
        dss['/VRI'][key] = entry
        return dss
    refused_by_both(with_tail(typed))


def test_the_new_vri_entry_type_must_be_a_name_not_a_string(pinned):
    from pyhanko.pdf_utils import generic
    def typed(dss, writer):
        key = [k for k in dss['/VRI'] if k not in PdfFileReaderAt(stamp_revision_prefix()).root['/DSS']['/VRI']][0]
        entry = generic.DictionaryObject({k: dss['/VRI'][key].raw_get(k) for k in dss['/VRI'][key]})
        entry[generic.NameObject('/Type')] = generic.TextStringObject('/VRI')
        dss['/VRI'][key] = entry
        return dss
    refused_by_both(with_tail(typed))


def test_the_tail_dss_type_must_be_a_name_not_a_string(pinned):
    from pyhanko.pdf_utils import generic
    def typed(dss, writer):
        dss[generic.NameObject('/Type')] = generic.TextStringObject('/DSS')
        return dss
    refused_by_both(with_tail(typed))
