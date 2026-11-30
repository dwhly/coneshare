"""Delegated signing D4, evidence independence: RFC 3161 timestamps, hold-never-skip, copy delivery, the final hash in mail.
Fictional data only. The TSA is a LOCAL responder (`fake_tsa.py`) on 127.0.0.1; no test reaches the network."""
import hashlib
import io
import re
import socket
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from django.db import connection
from django.utils import timezone

from dealroom_sign import delegation_certificate as cert, delegation_mail, models, recipient_proxy, sign_for, timestamps
from dealroom_sign.client import SignError
from dealroom_sign.counterparty_mail import compose as counterparty_compose, copy_status, final_evidence, send_effect
from dealroom_sign.models import CounterpartyEffect, DelegationEffect, ExecutedArtifact, ObservedSignEvent
from dealroom_sign.tests.fake_tsa import FakeTsa
from dealroom_sign.tests.test_delegated_signing import DAN, PACKAGE, dw, grant_to_becki, make_pdf, panel, signed_op, world  # noqa: F401
from dealroom_sign.tests.test_delegated_signing_amend1 import FakeSmtp, pdfs, publish, served

pytestmark = pytest.mark.django_db
HEX = re.compile(r'[0-9a-f]{64}')


# ================================================================ the local TSA and real Sign-style seals

@pytest.fixture(scope='module')
def tsa_server(tmp_path_factory):
    server = FakeTsa(str(tmp_path_factory.mktemp('tsa')))
    yield server
    server.close()


@pytest.fixture
def tsa(tsa_server, dw, tmp_path):  # noqa: F811
    roots = tmp_path / 'tsa-roots.pem'
    roots.write_bytes(tsa_server.good.roots)
    tsa_server.mode, tsa_server.requests = 'ok', 0
    tsa_server.arrived.clear()
    tsa_server.release.set()
    dw.settings.SIGN_TSA_URL, dw.settings.SIGN_TSA_ROOTS, dw.settings.SIGN_TSA_TIMEOUT = tsa_server.url, str(roots), 5
    dw.settings.SIGN_TSA_PREVIEW_UNTIMESTAMPED = False
    dw.settings.SIGN_SEAL_SHA256 = ''
    return tsa_server


@pytest.fixture(autouse=True)
def loopback_only(monkeypatch):
    real = socket.socket.connect

    def guard(self, address, *a, **k):
        host = address[0] if isinstance(address, tuple) else ''
        assert host in {'127.0.0.1', '::1', 'localhost'} or not isinstance(address, tuple), 'non-loopback connection: %r' % (address,)
        return real(self, address, *a, **k)
    monkeypatch.setattr(socket.socket, 'connect', guard)


_SEAL = {}


def seal(tsa, content=None, *, stamped=True, mode='ok'):
    """A Sign-style seal: a PDF signed with a self-signed Fleet seal certificate plus an RFC 3161 token on the signature."""
    from asn1crypto import keys, x509 as ax
    from cryptography.hazmat.primitives import serialization
    from pyhanko.pdf_utils.incremental_writer import IncrementalPdfFileWriter
    from pyhanko.sign import PdfSignatureMetadata, signers
    from pyhanko.sign.timestamps import HTTPTimeStamper
    from pyhanko_certvalidator.registry import SimpleCertificateStore
    from dealroom_sign.tests.fake_tsa import make_ca
    if 'signer' not in _SEAL:
        key, certificate = make_ca('Fleet Seal')
        _SEAL['cert'] = certificate
        _SEAL['signer'] = signers.SimpleSigner(
            signing_cert=ax.Certificate.load(certificate.public_bytes(serialization.Encoding.DER)),
            signing_key=keys.PrivateKeyInfo.load(key.private_bytes(serialization.Encoding.DER, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())),
            cert_registry=SimpleCertificateStore())
    before, tsa.mode = tsa.mode, mode
    try:
        out = signers.sign_pdf(IncrementalPdfFileWriter(io.BytesIO(content or make_pdf())), PdfSignatureMetadata(field_name='Seal'),
                               signer=_SEAL['signer'], timestamper=HTTPTimeStamper(tsa.url, timeout=5) if stamped else None)
    finally:
        tsa.mode = before
    return out.getvalue()


def with_second_token(sealed, other):
    """The seal's signature-timestamp attribute holds two tokens: an untrusted one first, the real one second (unsigned attributes are not covered by the seal)."""
    from asn1crypto import cms
    def parts(pdf):
        found = re.search(rb'/Contents ?<([0-9a-fA-F]+)>', pdf)
        info = cms.ContentInfo.load(bytes.fromhex(found.group(1).decode()))
        return found, info, info['content']['signer_infos'][0]
    found, info, signer = parts(sealed)
    def token(signer_info):
        return next(a for a in signer_info['unsigned_attrs'] if a['type'].native == 'signature_time_stamp_token')['values'][0]
    first, second = cms.ContentInfo.load(token(parts(other)[2]).dump()), cms.ContentInfo.load(token(signer).dump())
    for each in (first, second):                                        # leaf only: the reserved space is limited, the roots are pinned anyway
        each['content']['certificates'] = cms.CertificateSet([c for c in each['content']['certificates'] if c.chosen.subject != c.chosen.issuer])
    attrs = [a for a in signer['unsigned_attrs'] if a['type'].native != 'signature_time_stamp_token']
    attrs.append(cms.CMSAttribute({'type': 'signature_time_stamp_token', 'values': [first, second]}))
    signer['unsigned_attrs'] = cms.CMSAttributes(attrs)
    raw = info.dump(force=True)
    width = len(found.group(1))
    assert len(raw) * 2 <= width
    return sealed[:found.start(1)] + raw.hex().encode().ljust(width, b'0') + sealed[found.end(1):]


def sealed_set(tsa, **kwargs):
    return dict(pdfs(), sealed_pdf=seal(tsa, **kwargs))


def seal_sha():
    from cryptography.hazmat.primitives import hashes
    return _SEAL['cert'].fingerprint(hashes.SHA256()).hex()


def nothing_filed(work):
    assert not ExecutedArtifact.objects.exists() and not CounterpartyEffect.objects.exists() and not DelegationEffect.objects.filter(kind='delegate_copy').exists()
    assert models.Workflow.objects.get(pk=work).state != 'done'


def validated(pdf, kind):
    """Independent check with pyHanko directly (not Send's verifier): the token chains to the test root."""
    from asn1crypto import pem, x509 as ax
    from pyhanko.pdf_utils.reader import PdfFileReader
    from pyhanko.sign.validation import validate_pdf_timestamp
    from pyhanko_certvalidator import ValidationContext
    roots = [ax.Certificate.load(pem.unarmor(open(timestamps_roots()).read().encode())[2])]
    vc = ValidationContext(trust_roots=roots, allow_fetching=False, revocation_mode='soft-fail')
    return validate_pdf_timestamp(PdfFileReader(io.BytesIO(pdf)).embedded_signatures[-1], validation_context=vc)


def timestamps_roots():
    from django.conf import settings
    return settings.SIGN_TSA_ROOTS


# ================================================================ the certificate timestamp

def test_delegated_publication_requires_verified_certificate_timestamp(dw, tsa):
    op = signed_op(dw)
    work = publish(dw, sealed=sealed_set(tsa))
    assert work.state == 'done'
    entry = ExecutedArtifact.objects.get(workflow=work, kind='delegation_certificate')
    stored = dw.store[entry.version.storage_key]
    assert hashlib.sha256(stored).hexdigest() == entry.sha256 and entry.tsa_time and entry.tsa_serial
    status = validated(stored, 'delegation_certificate')
    assert status.intact and status.valid and status.trusted and status.timestamp.replace(tzinfo=None) - entry.tsa_time.replace(tzinfo=None) < timedelta(seconds=2)
    hashes = {'sealed_pdf': [(i.item_id, i.sha256) for i in ExecutedArtifact.objects.filter(workflow=work, kind='sealed_pdf')],
              'certificate': ExecutedArtifact.objects.get(workflow=work, kind='certificate').sha256,
              'audit': ExecutedArtifact.objects.get(workflow=work, kind='audit').sha256}
    assert stored.startswith(cert.render(cert.build_data(work, hashes)))     # the exact generated bytes, then the token
    assert ObservedSignEvent.objects.filter(kind='signer.delegation_certificate', payload__data__sha256=entry.sha256, payload__data__tsa_serial=entry.tsa_serial).exists()


def test_a_swapped_certificate_is_refused(dw, tsa):
    signed_op(dw)
    other = timestamps.stamp(cert.render(cert.build_data(dw.slots[DAN].workflow, {'sealed_pdf': [('x', 'a' * 64)], 'certificate': 'b' * 64, 'audit': 'c' * 64})))
    with patch('dealroom_sign.timestamps.stamp', return_value=other), pytest.raises(SignError) as held:
        publish(dw, sealed=sealed_set(tsa))
    assert held.value.code == 'delegation_timestamp_invalid'
    nothing_filed(dw.slots[DAN].workflow_id)


@pytest.mark.parametrize('mode', ['down', 'garbage'])
def test_tsa_down_holds_publication_and_nothing_is_mailed(dw, tsa, mode):
    signed_op(dw)
    sealed = sealed_set(tsa)
    tsa.mode = mode
    with pytest.raises(SignError) as held:
        publish(dw, sealed=sealed)
    assert held.value.code == 'tsa_unavailable' and tsa.requests >= 1
    nothing_filed(dw.slots[DAN].workflow_id)
    assert not DelegationEffect.objects.filter(kind='delegate_copy').exists()
    tsa.mode = 'ok'                                          # the TSA is back: the next pass publishes
    assert publish(dw, sealed=sealed).state == 'done' and ExecutedArtifact.objects.filter(kind='delegation_certificate').count() == 1


def test_tsa_timeout_holds_publication(dw, tsa):
    signed_op(dw)
    sealed = sealed_set(tsa)
    tsa.mode, tsa.requests = 'slow', 0
    tsa.release.clear()
    dw.settings.SIGN_TSA_TIMEOUT = 1
    try:
        with pytest.raises(SignError) as held:
            publish(dw, sealed=sealed)
    finally:
        tsa.release.set()
    assert held.value.code == 'tsa_unavailable'
    nothing_filed(dw.slots[DAN].workflow_id)


def test_connection_refused_holds_publication(dw, tsa):
    signed_op(dw)
    sealed = sealed_set(tsa)
    dw.settings.SIGN_TSA_URL = 'http://127.0.0.1:9/tsa'      # nothing listens
    with pytest.raises(SignError) as held:
        publish(dw, sealed=sealed)
    assert held.value.code == 'tsa_unavailable'
    nothing_filed(dw.slots[DAN].workflow_id)


@pytest.mark.parametrize('mode', ['rogue', 'no_eku', 'wrong_imprint'])
def test_untrusted_no_eku_and_wrong_imprint_tokens_hold_publication(dw, tsa, mode):
    signed_op(dw)
    sealed = sealed_set(tsa)
    tsa.mode = mode
    with pytest.raises(SignError) as held:
        publish(dw, sealed=sealed)
    assert held.value.code == 'delegation_timestamp_invalid'
    nothing_filed(dw.slots[DAN].workflow_id)


def test_send_requires_the_timestamping_eku_itself_not_only_pyhanko(tsa):
    """pyHanko also refuses a TSA leaf without the EKU (the no_eku case above); Send's own check is the second layer."""
    from asn1crypto import pem, x509 as ax
    from cryptography.hazmat.primitives import serialization
    good = ax.Certificate.load(pem.unarmor((tsa.good.dir / 'tsa.pem').read_bytes())[2])
    bare = ax.Certificate.load(tsa.no_eku_leaf[1].public_bytes(serialization.Encoding.DER))
    assert timestamps._timestamping(good) is True and timestamps._timestamping(bare) is False


def test_a_certificate_changed_after_stamping_is_refused(dw, tsa):
    pdf = cert.render(cert.build_data(*(lambda op: (op.access.workflow, {'sealed_pdf': [('x', 'a' * 64)], 'certificate': 'b' * 64, 'audit': 'c' * 64}))(signed_op(dw))))
    stamped = timestamps.stamp(pdf)
    assert timestamps.verify_document_timestamp(stamped, pdf)['serial']
    i = stamped.index(b'/Type') + 1
    with pytest.raises(SignError) as bad:
        timestamps.verify_document_timestamp(stamped[:i] + bytes([stamped[i] ^ 1]) + stamped[i + 1:], pdf)
    assert bad.value.code == 'delegation_timestamp_invalid'
    with pytest.raises(SignError) as bad:
        timestamps.verify_document_timestamp(stamped + b'\n% appended\n', pdf)
    assert bad.value.code == 'delegation_timestamp_invalid'


def test_tsa_without_roots_holds_and_never_trusts_first_use(dw, tsa):
    signed_op(dw)
    sealed = sealed_set(tsa)
    dw.settings.SIGN_TSA_ROOTS = ''
    tsa.requests = 0
    with pytest.raises(SignError) as held:
        publish(dw, sealed=sealed)
    assert held.value.code == 'tsa_misconfigured' and tsa.requests == 0
    dw.settings.SIGN_TSA_ROOTS = '/nonexistent/roots.pem'
    with pytest.raises(SignError) as held:
        publish(dw, sealed=sealed)
    assert held.value.code == 'tsa_misconfigured'
    nothing_filed(dw.slots[DAN].workflow_id)


def test_void_commits_while_tsa_call_stalled(dw, tsa):
    signed_op(dw)
    sealed = sealed_set(tsa)
    real = timestamps.stamp

    def stalled(pdf):
        out = real(pdf)
        models.Workflow.objects.filter(pk=dw.slots[DAN].workflow_id).update(voided_at=timezone.now())      # the Void commits during the TSA call
        return out
    with patch('dealroom_sign.timestamps.stamp', side_effect=stalled), pytest.raises(SignError) as vetoed:
        publish(dw, sealed=sealed)
    assert vetoed.value.code == 'completed_after_void'
    assert not ExecutedArtifact.objects.exists() and not CounterpartyEffect.objects.exists()


def test_tsa_calls_run_outside_every_db_lock_and_transaction(dw, tsa):
    signed_op(dw)
    seen = []
    for name in ('stamp', 'verify_document_timestamp', 'verify_seal'):
        real = getattr(timestamps, name)

        def guarded(*a, _real=real, _name=name, **k):
            seen.append(_name)
            assert not sign_for.holding_lock() and not connection.savepoint_ids, 'TSA work inside a lock or publication transaction: ' + _name
            return _real(*a, **k)
        patcher = patch('dealroom_sign.timestamps.' + name, side_effect=guarded)
        patcher.start()
        dw.cleanup = getattr(dw, 'cleanup', []) + [patcher]
    try:
        publish(dw, sealed=sealed_set(tsa))
    finally:
        for patcher in dw.cleanup:
            patcher.stop()
    assert {'stamp', 'verify_document_timestamp', 'verify_seal'} <= set(seen)


# ================================================================ the Sign PDF's timestamp, verified before filing or mailing

@pytest.mark.parametrize('case', ['none', 'rogue', 'wrong_imprint', 'two_tokens', 'appended', 'tampered', 'pin'])
def test_seal_requires_valid_tsa_token(dw, tsa, case):
    signed_op(dw)
    if case == 'none':
        sealed = seal(tsa, stamped=False)
    elif case == 'rogue':
        sealed = seal(tsa, mode='rogue')
    elif case == 'wrong_imprint':
        sealed = seal(tsa, mode='wrong_imprint')         # a valid, trusted token over other bytes
    elif case == 'two_tokens':
        sealed = with_second_token(seal(tsa), seal(tsa, mode='rogue'))
    elif case == 'appended':
        sealed = seal(tsa) + b'\n% an unsigned revision after the seal\n'
    elif case == 'tampered':
        good = seal(tsa)
        at = good.index(b'/Type')
        sealed = good[:at + 1] + bytes([good[at + 1] ^ 1]) + good[at + 2:]
    else:
        sealed = seal(tsa)
        dw.settings.SIGN_SEAL_SHA256 = 'f' * 64
    with pytest.raises(SignError) as held:
        publish(dw, sealed=dict(pdfs(), sealed_pdf=sealed))
    assert held.value.code == {'none': 'seal_timestamp_missing', 'pin': 'seal_identity_mismatch'}.get(case, 'seal_timestamp_invalid')
    nothing_filed(dw.slots[DAN].workflow_id)


def test_a_valid_seal_with_the_pinned_identity_is_filed_with_its_time_and_serial(dw, tsa):
    signed_op(dw)
    sealed = seal(tsa)
    dw.settings.SIGN_SEAL_SHA256 = seal_sha()
    work = publish(dw, sealed=dict(pdfs(), sealed_pdf=sealed))
    final = ExecutedArtifact.objects.get(workflow=work, kind='sealed_pdf')
    assert final.tsa_time and re.fullmatch(r'[0-9a-f]+', final.tsa_serial)
    assert timestamps.verify_seal(sealed)['serial'] == final.tsa_serial


def test_delayed_seal_accepted_separate_times(dw, tsa):
    signed_op(dw)
    work = publish(dw, sealed=sealed_set(tsa), completed_at=timezone.now() - timedelta(hours=8))
    final = ExecutedArtifact.objects.get(workflow=work, kind='sealed_pdf')
    assert work.state == 'done' and final.tsa_time - (timezone.now() - timedelta(hours=8)) >= timedelta(hours=7, minutes=59)    # the seal time is its own fact, not the signing time
    assert final.tsa_time != work.completed_at


def test_non_delegated_completion_also_verifies_the_seal_when_a_tsa_is_set(dw, tsa):
    with pytest.raises(SignError) as held:
        publish(dw, sealed=dict(pdfs(), sealed_pdf=seal(tsa, stamped=False)))
    assert held.value.code == 'seal_timestamp_missing'
    assert publish(dw, sealed=sealed_set(tsa)).state == 'done'
    assert not ExecutedArtifact.objects.filter(kind='delegation_certificate').exists()


# ================================================================ Q9: delegation outside the preview needs D4

def test_delegation_not_delegable_without_tsa_outside_preview(dw):
    grant_to_becki(dw)
    dw.settings.SIGN_TSA_PREVIEW_UNTIMESTAMPED = True
    assert sign_for.provisioned() is True and panel(dw).data['blocked'] is None
    dw.settings.SIGN_TSA_PREVIEW_UNTIMESTAMPED = False                 # the production default: no TSA and no preview switch
    assert sign_for.provisioned() is False and panel(dw).data['blocked']['code'] == 'not_delegable'
    dw.settings.SIGN_TSA_URL = 'http://127.0.0.1:9/tsa'                # a URL without pinned roots is not "ready" either
    assert sign_for.provisioned() is False


def test_delegation_is_delegable_with_a_tsa_and_roots(dw, tsa):
    grant_to_becki(dw)
    assert sign_for.provisioned() is True and panel(dw).data['blocked'] is None


def test_a_delegated_completion_with_the_tsa_removed_holds(dw, tsa):
    signed_op(dw)
    sealed = sealed_set(tsa)
    dw.settings.SIGN_TSA_URL = ''
    with pytest.raises(SignError) as held:
        publish(dw, sealed=sealed)
    assert held.value.code == 'tsa_not_configured'
    nothing_filed(dw.slots[DAN].workflow_id)


def test_preview_switch_publishes_untimestamped_and_says_so(dw):
    signed_op(dw)
    work = publish(dw)
    entry = ExecutedArtifact.objects.get(workflow=work, kind='delegation_certificate')
    assert entry.tsa_time is None and entry.tsa_serial == ''
    assert ObservedSignEvent.objects.filter(kind='signer.timestamp_off').exists()
    assert final_evidence(work)['timestamped'] is False
    with served(dw)[0], patch('dealroom_sign.counterparty_mail.get_tenant_brand') as brand:
        brand.return_value = SimpleNamespace(logo_bytes=None, chrome='#111', name='Fleet')
        message = counterparty_compose(Mock(access=models.SignerAccess.objects.get(pk=dw.slots[DAN].pk), kind='fully_signed', message_id='<m@example.test>'))
        copy = delegation_mail.compose(delegation_mail.enqueue('delegate_copy', 'becki@example.test', 'p1', {
            'title': 'Mutual NDA', 'principal': 'Dan', 'board': 'fixture', 'access': str(dw.slots[DAN].pk)}))
    for text in (message.body, message.alternatives[0][0], copy.body):
        assert 'No independent timestamp (preview)' in text


# ================================================================ the final hash, TSA time and serial in every completion email

def expected_lines(work):
    seal_row = ExecutedArtifact.objects.get(workflow=work, kind='sealed_pdf')
    cert_row = ExecutedArtifact.objects.get(workflow=work, kind='delegation_certificate')
    out = []
    for row in (seal_row, cert_row):
        out += [row.sha256, row.tsa_time.strftime('%Y-%m-%d %H:%M:%S UTC'), row.tsa_serial]
    return out


@pytest.mark.parametrize('link_only', [False, True])
def test_every_completion_email_carries_final_hash_tsa_time_and_serial(dw, tsa, link_only):
    signed_op(dw)
    work = publish(dw, sealed=sealed_set(tsa))
    wanted = expected_lines(work)
    access = models.SignerAccess.objects.get(pk=dw.slots[DAN].pk)
    with served(dw)[0], patch('dealroom_sign.counterparty_mail.get_tenant_brand') as brand:
        brand.return_value = SimpleNamespace(logo_bytes=None, chrome='#111', name='Fleet')
        message = counterparty_compose(Mock(access=access, kind='fully_signed', message_id='<m@example.test>'), force_link=link_only)
        copy = delegation_mail.compose(delegation_mail.enqueue('delegate_copy', 'becki@example.test', 'e%s' % link_only, {
            'title': 'Mutual NDA', 'principal': 'Dan', 'board': 'fixture', 'access': str(access.pk)}), force_link=link_only)
    for text in (message.body, message.alternatives[0][0], copy.body):
        assert all(item in text for item in wanted), (text, wanted)
        assert 'Independent timestamp' in text
    assert bool(message.attachments) is not link_only and bool(copy.attachments) is not link_only
    for attached in (message, copy):                     # what is printed is what is attached
        printed = {a[0]: a[1] for a in attached.attachments}
        if printed:
            assert hashlib.sha256(printed['Delegation certificate.pdf']).hexdigest() in attached.body
            assert hashlib.sha256([v for k, v in printed.items() if k.endswith('signed.pdf')][0]).hexdigest() == ExecutedArtifact.objects.get(workflow=work, kind='sealed_pdf').sha256


def test_final_evidence_reads_only_the_manifest(dw, tsa):
    signed_op(dw)
    work = publish(dw, sealed=sealed_set(tsa))
    assert final_evidence(work)['sealed_pdf']['sha256'] == ExecutedArtifact.objects.get(workflow=work, kind='sealed_pdf').sha256
    ExecutedArtifact.objects.filter(workflow=work, kind='sealed_pdf').delete()
    dw.settings.SIGN_TSA_URL = ''                    # so only the missing manifest row can refuse
    with pytest.raises(SignError) as gone:
        final_evidence(work)
    assert gone.value.code == 'copy_not_ready'


def test_every_composer_refuses_when_the_manifest_evidence_is_gone(dw, tsa):
    signed_op(dw)
    work = publish(dw, sealed=sealed_set(tsa))
    access = models.SignerAccess.objects.get(pk=dw.slots[DAN].pk)
    copy = delegation_mail.enqueue('delegate_copy', 'becki@example.test', 'gone', {'title': 't', 'principal': 'Dan', 'board': 'fixture', 'access': str(access.pk)})
    with served(dw)[0], patch('dealroom_sign.counterparty_mail.get_tenant_brand') as brand, \
            patch('dealroom_sign.counterparty_mail.final_files', return_value=[('x — signed.pdf', b'%PDF-x')]):     # the files read passes; only the evidence read is left
        brand.return_value = SimpleNamespace(logo_bytes=None, chrome='#111', name='Fleet')
        ExecutedArtifact.objects.filter(workflow=work, kind='sealed_pdf').delete()
        for compose in (lambda: counterparty_compose(Mock(access=access, kind='fully_signed', message_id='<m@example.test>')), lambda: delegation_mail.compose(copy)):
            with pytest.raises(SignError) as gone:
                compose()
            assert gone.value.code == 'copy_not_ready'


def preview_publication_then_tsa_required(dw, tsa):
    """A delegated request completed in the untimestamped preview; later the TSA is configured and the preview switch turned off."""
    dw.settings.SIGN_TSA_URL, dw.settings.SIGN_TSA_PREVIEW_UNTIMESTAMPED = '', True
    signed_op(dw)
    work = publish(dw)
    assert ExecutedArtifact.objects.get(workflow=work, kind='delegation_certificate').tsa_time is None
    dw.settings.SIGN_TSA_URL, dw.settings.SIGN_TSA_PREVIEW_UNTIMESTAMPED = tsa.url, False
    return work


def test_copies_of_a_request_filed_untimestamped_are_held_once_a_tsa_is_required(dw, tsa):
    work = preview_publication_then_tsa_required(dw, tsa)
    access = models.SignerAccess.objects.get(pk=dw.slots[DAN].pk)
    pending = delegation_mail.enqueue('delegate_copy', 'becki@example.test', 'held', {'title': 't', 'principal': 'Dan', 'board': 'fixture', 'access': str(access.pk)})
    mine = CounterpartyEffect.objects.filter(access=access).first() or party_effects(dw, work)['principal']
    smtp = FakeSmtp()
    with served(dw)[0], patch('dealroom_sign.counterparty_mail.get_tenant_brand') as brand, patch('dealroom_sign.delegation_mail.get_connection', return_value=smtp), \
            patch('dealroom_sign.recipient_proxy.reconcile_native', return_value=Mock()), patch('dealroom_sign.counterparty_mail.StableMessage.send', autospec=True) as sent:
        brand.return_value = SimpleNamespace(logo_bytes=None, chrome='#111', name='Fleet')
        with pytest.raises(SignError) as held:
            counterparty_compose(Mock(access=access, kind='fully_signed', message_id='<m@example.test>'))
        assert held.value.code == 'copy_not_ready'
        send_effect(mine.pk)
        delegation_mail.send(pending.pk)
    mine.refresh_from_db()
    pending.refresh_from_db()
    assert mine.state != 'succeeded' and pending.state != 'succeeded' and not sent.called and smtp.sent == []
    assert pending.last_error.startswith('mail_preparation_SignError')


# ================================================================ copy delivery status per party

def party_effects(dw, work):
    """Four parties: the principal, a CC, the requester and the delegate."""
    base = models.SignerAccess.objects.get(pk=dw.slots[DAN].pk)
    fields = dict(workflow=work, request=base.request, revision=base.revision, native_token='', context=base.context, sender=base.sender,
                  sending_staff=base.sending_staff, released_at=base.released_at, signing_expires_at=base.signing_expires_at)
    from dealroom_sign.counterparty import set_lookups

    def make(**more):
        access = models.SignerAccess(**fields, **more)
        set_lookups(access)
        access.save()
        return access
    cc = make(native_recipient_id='cc1', role='CC', email='cc@example.test', name='Carol')
    requester = make(native_recipient_id='requester', role='CC', email='owner@example.test', name='Owner')
    CounterpartyEffect.objects.all().delete()
    DelegationEffect.objects.filter(kind='delegate_copy').delete()
    from dealroom_sign.counterparty_mail import enqueue
    effects = {key: enqueue(access, 'fully_signed', 'done') for key, access in (('principal', base), ('cc', cc), ('requester', requester))}
    effects['delegate'] = delegation_mail.enqueue('delegate_copy', 'becki@example.test', f'{work.pk}:done:copy', {
        'title': 'Mutual NDA', 'principal': 'Dan', 'board': 'fixture', 'workflow': str(work.pk), 'access': str(base.pk)})
    return effects


def test_copy_status_per_party_and_counts(dw, tsa):
    signed_op(dw)
    work = publish(dw, sealed=sealed_set(tsa))
    effects = party_effects(dw, work)
    pending = copy_status(work)
    assert pending['total'] == 4 and pending['accepted_attached'] == 0 and {p['state'] for p in pending['parties']} == {'pending'}
    CounterpartyEffect.objects.filter(pk=effects['principal'].pk).update(state='succeeded', delivery='attached')
    CounterpartyEffect.objects.filter(pk=effects['cc'].pk).update(state='succeeded', delivery='link_only')
    CounterpartyEffect.objects.filter(pk=effects['requester'].pk).update(state='delivery_uncertain', last_error='mail_acceptance_unknown')
    DelegationEffect.objects.filter(pk=effects['delegate'].pk).update(state='failed', last_error='mail_rejected')
    status = copy_status(work)
    states = {p['role']: p['state'] for p in status['parties']}
    assert states == {'signer': 'relay_accepted_attached', 'cc': 'relay_accepted_link_only', 'requester': 'uncertain', 'delegate': 'failed'}
    assert status['accepted_attached'] == 1 and status['total'] == 4
    assert status['summary'] == 'Copy attached and accepted by the mail relay: 1 of 4 parties'
    assert 'held outside' not in str(status).lower()
    DelegationEffect.objects.filter(pk=effects['delegate'].pk).update(state='succeeded', payload={**effects['delegate'].payload, 'delivery': 'attached'})
    assert copy_status(work)['accepted_attached'] == 2


def test_request_detail_exposes_copies_for_humans_only(dw, tsa):
    signed_op(dw)
    work = publish(dw, sealed=sealed_set(tsa))
    party_effects(dw, work)
    from dealroom_sign.tests.test_delegated_signing import get
    human = get(f'/api/v1/dealroom-sign/requests/{dw.req.pk}', login=DAN)
    assert human.status_code == 200 and human.data['copies']['total'] == 4
    final = next(a for a in human.data['artifacts'] if a['kind'] == 'final')
    assert final['tsa_time'] and final['tsa_serial'] and HEX.fullmatch(final['sha256'])
    agent = get(f'/api/v1/dealroom-sign/requests/{dw.req.pk}', login=DAN, via='service:fixture-agent')
    assert agent.status_code == 200 and agent.data['human'] is False and agent.data['copies'] is None


def test_composers_say_how_the_copy_was_composed(dw, tsa):
    signed_op(dw)
    work = publish(dw, sealed=sealed_set(tsa))
    effects = party_effects(dw, work)
    access = models.SignerAccess.objects.get(pk=dw.slots[DAN].pk)
    with served(dw)[0], patch('dealroom_sign.counterparty_mail.get_tenant_brand') as brand:
        brand.return_value = SimpleNamespace(logo_bytes=None, chrome='#111', name='Fleet')
        attached = counterparty_compose(Mock(access=access, kind='fully_signed', message_id='<m@example.test>'))
        link = counterparty_compose(Mock(access=access, kind='fully_signed', message_id='<m@example.test>'), force_link=True)
        delegate = delegation_mail.compose(effects['delegate'])
        delegate_link = delegation_mail.compose(effects['delegate'], force_link=True)
    assert (attached.delivery, link.delivery, delegate.delivery, delegate_link.delivery) == ('attached', 'link_only', 'attached', 'link_only')


OUTCOMES = {                      # how the relay answered -> (effect state, delivery stored, copy status)
    'accepted': (None, 'succeeded', 'attached', 'relay_accepted_attached'),
    'too_large_552': ('552', 'succeeded', 'link_only', 'relay_accepted_link_only'),
    'rejected': ('rejected', 'failed', 'attached', 'failed'),
    'unknown': ('unknown', 'delivery_uncertain', 'attached', 'uncertain'),
    'too_large_then_rejected': ('552_rejected', 'failed', 'link_only', 'failed'),
    'too_large_then_unknown': ('552_unknown', 'delivery_uncertain', 'link_only', 'uncertain'),
}


def relay_answer(how, has_attachments, refuse):
    """What the relay does with one submission: raises, or returns 1 (accepted)."""
    import smtplib
    how = how or ''
    if how.startswith('552') and has_attachments:
        raise smtplib.SMTPDataError(552, b'too large')
    if how in ('rejected', '552_rejected'):
        raise smtplib.SMTPRecipientsRefused({'x@example.test': (550, b'no')})
    if how in ('unknown', '552_unknown'):
        raise OSError('connection dropped after DATA')
    return 1


@pytest.mark.parametrize('outcome', list(OUTCOMES))
def test_counterparty_send_stores_how_the_copy_went(dw, tsa, outcome):
    signed_op(dw)
    work = publish(dw, sealed=sealed_set(tsa))
    access = models.SignerAccess.objects.get(pk=dw.slots[DAN].pk)
    CounterpartyEffect.objects.all().delete()
    effect = enqueue_copy(access)
    how, state, delivery, shown = OUTCOMES[outcome]
    submissions = []

    def relay(message, *a, **k):
        # at the moment of THIS submission the stored mode must already be the one being sent (before, not after)
        submissions.append((CounterpartyEffect.objects.get(pk=effect.pk).delivery, 'attached' if message.attachments else 'link_only'))
        return relay_answer(how, bool(message.attachments), False)
    with served(dw)[0], patch('dealroom_sign.counterparty_mail.get_tenant_brand') as brand, patch('dealroom_sign.recipient_proxy.reconcile_native', return_value=Mock()), \
            patch('dealroom_sign.counterparty_mail.StableMessage.send', autospec=True, side_effect=relay):
        brand.return_value = SimpleNamespace(logo_bytes=None, chrome='#111', name='Fleet')
        send_effect(effect.pk)
    effect.refresh_from_db()
    assert (effect.state, effect.delivery) == (state, delivery), submissions
    assert len(submissions) == (2 if (how or '').startswith('552') else 1) and all(stored == sent for stored, sent in submissions), submissions
    assert [p['state'] for p in copy_status(work)['parties'] if p['effect_id'] == str(effect.pk)] == [shown]


def enqueue_copy(access):
    from dealroom_sign.counterparty_mail import enqueue
    return enqueue(access, 'fully_signed', 'send-test')


class RelaySmtp(FakeSmtp):
    """A relay connection that answers per `relay_answer` and records, at each submission, the delivery mode already stored."""
    def __init__(self, how, effect, **kwargs):
        super().__init__(**kwargs)
        self.how, self.effect, self.submissions = how, effect, []

    def send_messages(self, messages):
        for message in messages:
            self.submissions.append((DelegationEffect.objects.get(pk=self.effect.pk).payload.get('delivery'), 'attached' if message.attachments else 'link_only'))
            relay_answer(self.how, bool(message.attachments), False)
            self.sent.append(message)
        return len(messages)


@pytest.mark.parametrize('outcome', list(OUTCOMES))
def test_delegate_send_stores_how_the_copy_went_before_it_is_sent(dw, tsa, outcome):
    signed_op(dw)
    work = publish(dw, sealed=sealed_set(tsa))
    access = models.SignerAccess.objects.get(pk=dw.slots[DAN].pk)
    DelegationEffect.objects.filter(kind='delegate_copy').delete()
    effect = delegation_mail.enqueue('delegate_copy', 'becki@example.test', f'{work.pk}:{outcome}:copy', {
        'title': 'Mutual NDA', 'principal': 'Dan', 'delegate': 'Becki', 'board': 'fixture', 'workflow': str(work.pk), 'access': str(access.pk)})
    how, state, delivery, shown = OUTCOMES[outcome]
    smtp = RelaySmtp(how or '', effect, size='50000000')
    with served(dw)[0], patch('dealroom_sign.delegation_mail.get_connection', return_value=smtp):
        delegation_mail.send(effect.pk)
    effect.refresh_from_db()
    assert (effect.state, effect.payload['delivery']) == (state, delivery), smtp.submissions
    assert len(smtp.submissions) == (2 if how and how.startswith('552') else 1) and all(stored == sent for stored, sent in smtp.submissions), smtp.submissions
    assert [p['state'] for p in copy_status(work)['parties'] if p['role'] == 'delegate'] == [shown]


# ================================================================ settings, dependency and structure

def test_the_tsa_is_a_setting_with_safe_defaults():
    from django.conf import settings
    text = (PACKAGE.parent / 'backend/settings.py').read_text()
    for name in ('SIGN_TSA_URL', 'SIGN_TSA_ROOTS', 'SIGN_TSA_TIMEOUT', 'SIGN_TSA_PREVIEW_UNTIMESTAMPED', 'SIGN_SEAL_SHA256'):
        assert name in text, name
    assert re.search(r"SIGN_TSA_PREVIEW_UNTIMESTAMPED = os\.environ\.get\('SIGN_TSA_PREVIEW_UNTIMESTAMPED', ''\)\.lower\(\) in", text)
    assert 'timestamp.digicert.com' not in (PACKAGE / 'timestamps.py').read_text()          # the URL is a setting, never code


def test_pyhanko_is_pinned_and_only_timestamps_py_imports_it():
    assert re.search(r'^pyhanko==\d', (PACKAGE.parent / 'requirements.txt').read_text(), re.M)
    importers = [p.name for p in PACKAGE.glob('*.py') if re.search(r'^\s*(from|import) (pyhanko|asn1crypto)', p.read_text(), re.M)]
    assert importers == ['timestamps.py']


def test_migration_0006_touches_no_d3_table():
    text = (PACKAGE / 'migrations/0006_artifact_timestamps.py').read_text()
    assert "'executedartifact'" in text and "'counterpartyeffect'" in text
    assert not re.search(r"model_name='(delegat|signingrant|signeraccess|signaturerequest|workflow)", text)
