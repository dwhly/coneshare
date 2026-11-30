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
