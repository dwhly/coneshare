import pytest


@pytest.fixture(autouse=True)
def fictional_capability_key(settings):
    settings.SIGN_CAPABILITY_KEY = 'fictional-capability-key-for-signing-tests'


@pytest.fixture(autouse=True)
def fictional_sign_integration(settings):
    settings.SIGN_INTERNAL_URL = 'http://sign.test'


@pytest.fixture(autouse=True)
def timestamping_off_in_the_preview(settings):
    """The D3 suites run the fictional preview with the TSA off (the explicit, named switch); D4 tests turn it on or off themselves."""
    settings.SIGN_TSA_URL, settings.SIGN_TSA_ROOTS, settings.SIGN_TSA_PREVIEW_UNTIMESTAMPED = '', '', True


@pytest.fixture(autouse=True)
def neutral_evidence_where_final_files_is_stubbed(request, monkeypatch):
    """Older mail tests stub `final_files` and file no manifest rows. They get a neutral evidence block; every test that
    files a real manifest (D3 amendment 1, D4) reads the real `final_evidence`."""
    if request.module.__name__.endswith('test_delegation_d4'):
        return
    from dealroom_sign import counterparty_mail
    from dealroom_sign.client import SignError
    real = counterparty_mail.final_evidence

    def evidence(workflow):
        try:
            return real(workflow)
        except SignError:
            return {'sealed_pdf': {'sha256': '0' * 64, 'size': 0, 'tsa_time': None, 'tsa_serial': ''}, 'delegation_certificate': None, 'timestamped': False}
    monkeypatch.setattr(counterparty_mail, 'final_evidence', evidence)
