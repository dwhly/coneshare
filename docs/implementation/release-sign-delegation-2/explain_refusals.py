"""Diagnostic (not a test): for each refusal case in test_seal_doc_timestamp, print WHICH rule of
timestamps.sealed_revision refuses it, so every refusal is shown to be for the intended reason."""
import io
import os
import sys

import django

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'backend.settings')
django.setup()
from django.conf import settings  # noqa: E402

from dealroom_sign import timestamps  # noqa: E402
from dealroom_sign.tests import test_seal_doc_timestamp as t  # noqa: E402
from dealroom_sign.tests.fake_tsa import FakeTsa  # noqa: E402


def explain(pdf):
    from pyhanko.sign.validation import validate_pdf_signature, validate_pdf_timestamp
    try:
        reader = timestamps._reader(pdf, 'x')
    except Exception as e:
        return {'rule': 'unreadable by pyHanko: ' + type(e).__name__}
    sigs = reader.embedded_signatures
    seals = [s for s in sigs if not timestamps._is_stamp(s)]
    stamps = [s for s in sigs if timestamps._is_stamp(s)]
    out = {'sigs': [(str(s.sig_object.get('/Type')), s.signed_revision) for s in sigs], 'revisions': reader.xrefs.total_revisions}
    if len(stamps) != 1:
        out['rule'] = 'stamp count %d' % len(stamps)
        return out
    seal, stamp = seals[-1], stamps[0]
    ctx = timestamps._context()
    with timestamps._quiet():
        try:
            ss = validate_pdf_signature(seal, ts_validation_context=ctx)
            out.update(seal_intact=ss.intact, seal_cov=ss.coverage.name, seal_mod=ss.modification_level.name if ss.modification_level else None)
        except Exception as e:
            out['seal_error'] = type(e).__name__
        try:
            st = validate_pdf_timestamp(stamp, validation_context=ctx)
            out.update(stamp_intact=st.intact, stamp_trusted=st.trusted, stamp_cov=st.coverage.name)
        except Exception as e:
            out['stamp_error'] = type(e).__name__
    out['imprint'] = timestamps._imprint_matches(pdf, stamp)
    total = reader.xrefs.total_revisions
    try:
        out['tail_data_only'] = all(timestamps._validation_data_only(reader, r, stamp.signed_revision) for r in range(stamp.signed_revision + 1, total))
        br = timestamps._byte_range(stamp)
        out['tail_exact'] = timestamps._tail_is_exact(pdf, br[2] + br[3], reader, stamp.signed_revision + 1, total - 1)
    except Exception as e:
        out['tail_error'] = type(e).__name__
    return out


def main():
    settings.SIGN_TSA_ROOTS = str(t.DIGICERT)
    tsa = FakeTsa(sys.argv[1] if len(sys.argv) > 1 else '/tmp')
    roots = os.path.join(sys.argv[1] if len(sys.argv) > 1 else '/tmp', 'roots.pem')
    open(roots, 'wb').write(t.DIGICERT.read_bytes() + tsa.good.roots)
    real = t.REAL
    cases = {
        'flip seal revision': t.flip(real, real.index(b'/Type', 1000)),
        'flip dss before stamp': t.flip(real, real.index(b'/Type /DSS', t.SEAL_END) + 7),
        'new page content after final': t.with_new_page_content(real),
        'root change after final': t.with_root_change(real),
        'trailing comment': real + b'% not part of any revision\n',
        'trailing EOF': real + b'\n%%EOF\n',
    }
    for name, pdf in cases.items():
        print(name, explain(pdf))
    settings.SIGN_TSA_ROOTS = roots
    tsa.mode = 'ok'
    print('content under trusted stamp (prefix)', explain(t.stamp_with(tsa, t.with_new_page_content(real[:t.SEAL_END]))))
    print('content under trusted stamp (full)', explain(t.stamp_with(tsa, t.with_new_page_content(real))))
    print('second stamp', explain(t.stamp_with(tsa, real)))
    print('good other tsa', explain(t.stamp_with(tsa, real[:t.SEAL_END])))
    tsa.close()


main()
