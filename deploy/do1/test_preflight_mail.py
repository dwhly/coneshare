import copy
import importlib.machinery
import importlib.util
import os

path = os.path.join(os.path.dirname(__file__), "preflight-mail")
spec = importlib.util.spec_from_loader("pfm", importlib.machinery.SourceFileLoader("pfm", path))
pfm = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pfm)

P = "proj"
APPROVED = {"mailbox": "dwhaley@amforge.com", "message_domain": "amforge.com"}
DJANGO = {"EMAIL_HOST": "mailpit", "EMAIL_PORT": "1025", "EMAIL_USE_TLS": "False"}
# service -> {container: env}; every replica of every expected service is listed
GOOD = {
    "send-poll": {f"{P}-send-poll-1": {**DJANGO, "SIGN_MAIL_DISPATCHER": "1", "SIGN_RELAY_TOKEN": "x" * 40,
                                       "SIGN_RELAY_URL": "http://100.115.171.106:8765", "SIGN_FROM_EMAIL": "dwhaley@amforge.com",
                                       "SIGN_MESSAGE_DOMAIN": "amforge.com"}},
    "send-web": {f"{P}-send-web-1": dict(DJANGO), f"{P}-send-web-2": dict(DJANGO)},
    "send-worker": {f"{P}-send-worker-1": dict(DJANGO)},
    "send-web-room": {f"{P}-send-web-room-1": dict(DJANGO)},
    "send-mcp": {f"{P}-send-mcp-1": dict(DJANGO)},
    "sign": {f"{P}-sign-1": {"NEXT_PRIVATE_SMTP_HOST": "mailpit", "NEXT_PRIVATE_SMTP_TRANSPORT": "smtp-auth", "FLEET_PIN_INSTANCE_MAIL": "1"}},
    "mailpit": {f"{P}-mailpit-1": {"MP_MAX_MESSAGES": "500"}},
}


def fake(stack):
    def get(project, service=None):
        if service is None:
            return {n: e for reps in stack.values() for n, e in reps.items()}
        return dict(stack.get(service, {}))
    return get


def run(mutate=lambda stack: None):
    stack = copy.deepcopy(GOOD)
    mutate(stack)
    return pfm.check(fake(stack), P, APPROVED)


def test_good_stack_passes():
    assert run() == []


def test_each_violation_is_caught():
    poll = f"{P}-send-poll-1"
    cases = {
        "worker holds the credential": lambda s: s["send-worker"][f"{P}-send-worker-1"].update(SIGN_RELAY_TOKEN="t"),
        "web is a dispatcher": lambda s: s["send-web"][f"{P}-send-web-1"].update(SIGN_MAIL_DISPATCHER="1"),
        "poll lacks credential": lambda s: s["send-poll"][poll].pop("SIGN_RELAY_TOKEN"),
        "relay url on the internet": lambda s: s["send-poll"][poll].update(SIGN_RELAY_URL="http://8.8.8.8:80"),
        "email host not mailpit": lambda s: s["send-web-room"][f"{P}-send-web-room-1"].update(EMAIL_HOST="smtp.example.com"),
        "sign transport not pinned": lambda s: s["sign"][f"{P}-sign-1"].pop("FLEET_PIN_INSTANCE_MAIL"),
        "sign api transport": lambda s: s["sign"][f"{P}-sign-1"].update(NEXT_PRIVATE_SMTP_TRANSPORT="resend"),
        "sign smtp elsewhere": lambda s: s["sign"][f"{P}-sign-1"].update(NEXT_PRIVATE_SMTP_HOST="smtp.gmail.com"),
        "mailpit forwards": lambda s: s["mailpit"][f"{P}-mailpit-1"].update(MP_SMTP_RELAY_HOST="smtp.gmail.com"),
        "poll missing": lambda s: s["send-poll"].clear(),
    }
    for name, mutate in cases.items():
        assert run(mutate), name


def test_a_missing_service_is_a_failure_not_a_skip():
    for svc in pfm.EXPECTED:
        bad = run(lambda s: s[svc].clear())
        assert any(svc in line for line in bad), svc


def test_every_replica_is_inspected_not_one_fixed_name():
    bad = run(lambda s: s["send-web"][f"{P}-send-web-2"].update(EMAIL_HOST="smtp.example.com"))      # the second replica
    assert any("send-web-2" in line for line in bad)
    bad = run(lambda s: s["send-worker"].update({f"{P}-send-worker-2": {**DJANGO, "SIGN_RELAY_TOKEN": "t"}}))
    assert any("send-worker-2" in line for line in bad)


def test_two_dispatchers_are_refused():
    bad = run(lambda s: s["send-poll"].update({f"{P}-send-poll-2": dict(s["send-poll"][f"{P}-send-poll-1"])}))
    assert any("exactly one" in line for line in bad)


def test_django_backend_port_and_tls_are_checked_not_just_the_host():
    cases = [("EMAIL_BACKEND", "django.core.mail.backends.console.EmailBackend"), ("EMAIL_BACKEND", "anymail.backends.mailgun.EmailBackend"),
             ("EMAIL_PORT", "587"), ("EMAIL_USE_TLS", "True")]
    for key, value in cases:
        for svc, name in (("send-web", f"{P}-send-web-1"), ("send-poll", f"{P}-send-poll-1")):
            assert run(lambda s: s[svc][name].update({key: value})), (key, value, svc)
    assert run(lambda s: s["send-web"][f"{P}-send-web-1"].pop("EMAIL_PORT"))               # Django's default 587 is not Mailpit
    assert run(lambda s: s["send-web"][f"{P}-send-web-1"].pop("EMAIL_USE_TLS"))            # Django's default is TLS on
    assert run(lambda s: s["send-web"][f"{P}-send-web-1"].update(EMAIL_BACKEND="django.core.mail.backends.smtp.EmailBackend")) == []


def test_the_poller_identity_must_match_the_relays_approved_mailbox_and_domain():
    poll = f"{P}-send-poll-1"
    assert any("SIGN_FROM_EMAIL" in l for l in run(lambda s: s["send-poll"][poll].update(SIGN_FROM_EMAIL="sign@fleet.test")))
    assert any("SIGN_FROM_EMAIL" in l for l in run(lambda s: s["send-poll"][poll].pop("SIGN_FROM_EMAIL")))
    assert any("SIGN_MESSAGE_DOMAIN" in l for l in run(lambda s: s["send-poll"][poll].update(SIGN_MESSAGE_DOMAIN="fleet.test")))
    assert any("SIGN_MESSAGE_DOMAIN" in l for l in run(lambda s: s["send-poll"][poll].pop("SIGN_MESSAGE_DOMAIN")))
    assert run(lambda s: s["send-poll"][poll].update(SIGN_FROM_EMAIL="DWhaley@Amforge.com")) == []


def test_an_unlisted_container_with_the_relay_credential_is_refused():
    def extra(s):
        s["other"] = {f"{P}-newsvc-1": {"SIGN_RELAY_TOKEN": "t" * 40}}
    assert any("newsvc" in l and "relay credential" in l for l in run(extra))


def test_an_uninspectable_stack_fails_closed():
    def boom(project, service=None):
        raise RuntimeError("cannot inspect proj-send-web-1")
    out = pfm.check(boom, P, APPROVED)
    assert out and "cannot inspect" in out[0]
    assert pfm.main(["--project", P, "--approved", os.path.join(os.path.dirname(__file__), "..", "sign-relay", "approved.json")], get_replicas=boom) == 1


def test_no_container_other_than_the_sole_poller_may_hold_the_relay_credential():
    for svc, extra in (("sign", {"SIGN_RELAY_TOKEN": "t" * 40}), ("sign", {"SIGN_RELAY_URL": "http://127.0.0.1:1"}), ("mailpit", {"SIGN_RELAY_TOKEN": "t"}),
                       ("sign", {"SIGN_MAIL_DISPATCHER": "1"}), ("send-mcp", {"SIGN_MAIL_DISPATCHER": "1"})):
        name = next(iter(GOOD[svc]))
        bad = run(lambda s: s[svc][name].update(extra))
        assert any(name in line and ("relay credential" in line or "dispatcher" in line) for line in bad), (svc, extra, bad)
