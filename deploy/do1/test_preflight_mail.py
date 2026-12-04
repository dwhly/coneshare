import importlib.machinery
import importlib.util
import os

path = os.path.join(os.path.dirname(__file__), "preflight-mail")
spec = importlib.util.spec_from_loader("pfm", importlib.machinery.SourceFileLoader("pfm", path))
pfm = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pfm)

P = "proj"
GOOD = {
    f"{P}-send-poll-1": {"SIGN_MAIL_DISPATCHER": "1", "SIGN_RELAY_TOKEN": "x" * 40, "SIGN_RELAY_URL": "http://100.115.171.106:8765", "EMAIL_HOST": "mailpit"},
    f"{P}-send-web-1": {"EMAIL_HOST": "mailpit"}, f"{P}-send-worker-1": {"EMAIL_HOST": "mailpit"},
    f"{P}-send-web-room-1": {"EMAIL_HOST": "mailpit"}, f"{P}-send-mcp-1": {"EMAIL_HOST": "mailpit"},
    f"{P}-sign-1": {"NEXT_PRIVATE_SMTP_HOST": "mailpit", "NEXT_PRIVATE_SMTP_TRANSPORT": "smtp-auth", "FLEET_PIN_INSTANCE_MAIL": "1"},
    f"{P}-mailpit-1": {"MP_MAX_MESSAGES": "500"},
}


def run(mutate=lambda env: None):
    env = {k: dict(v) for k, v in GOOD.items()}
    mutate(env)
    return pfm.check(lambda n: env.get(n), P)


def test_good_stack_passes():
    assert run() == []


def test_each_violation_is_caught():
    cases = {
        "worker holds the credential": lambda e: e[f"{P}-send-worker-1"].update(SIGN_RELAY_TOKEN="t"),
        "web is a dispatcher": lambda e: e[f"{P}-send-web-1"].update(SIGN_MAIL_DISPATCHER="1"),
        "poll lacks credential": lambda e: e[f"{P}-send-poll-1"].pop("SIGN_RELAY_TOKEN"),
        "relay url on the internet": lambda e: e[f"{P}-send-poll-1"].update(SIGN_RELAY_URL="http://8.8.8.8:80"),
        "email host not mailpit": lambda e: e[f"{P}-send-web-room-1"].update(EMAIL_HOST="smtp.example.com"),
        "sign transport not pinned": lambda e: e[f"{P}-sign-1"].pop("FLEET_PIN_INSTANCE_MAIL"),
        "sign api transport": lambda e: e[f"{P}-sign-1"].update(NEXT_PRIVATE_SMTP_TRANSPORT="resend"),
        "sign smtp elsewhere": lambda e: e[f"{P}-sign-1"].update(NEXT_PRIVATE_SMTP_HOST="smtp.gmail.com"),
        "mailpit forwards": lambda e: e[f"{P}-mailpit-1"].update(MP_SMTP_RELAY_HOST="smtp.gmail.com"),
        "poll missing": lambda e: e.pop(f"{P}-send-poll-1"),
    }
    for name, mutate in cases.items():
        assert run(mutate), name
