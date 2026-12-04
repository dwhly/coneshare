"""sign-mail-mode ordering and fail-safe tests with a fake docker and a fake relay gate.
Run: python3 -m pytest deploy/do1/test_sign_mail_mode.py"""
import importlib.machinery
import importlib.util
import os
import types

import pytest

path = os.path.join(os.path.dirname(__file__), "sign-mail-mode")
spec = importlib.util.spec_from_loader("smm", importlib.machinery.SourceFileLoader("smm", path))
smm = importlib.util.module_from_spec(spec)
spec.loader.exec_module(smm)


class Docker:
    def __init__(self, mode="open", epoch=1, pilot="", cas_fails=False, stops=True, die_in_cas=False, dies_after_log=False):
        self.log, self.mode, self.epoch, self.pilot = [], mode, epoch, pilot
        self.poll, self.gen, self.cas_fails, self.stops, self.die = "running", 1, cas_fails, stops, die_in_cas
        self.dies_after_log = dies_after_log
        self.inspects = 0
        self.logged_epoch = None

    def __call__(self, args, **kw):
        out = types.SimpleNamespace(returncode=0, stdout="", stderr="")
        if args[:2] == ["docker", "inspect"]:
            self.inspects += 1
            out.stdout = "%s 2026-12-04T05:00:0%dZ\n" % (self.poll, self.gen)
        elif args[:2] == ["docker", "stop"]:
            self.log.append("stop")
            if self.stops:
                self.poll = "exited"
        elif args[:2] == ["docker", "start"]:
            self.log.append("start")
            self.poll, self.gen = "running", self.gen + 1
        elif args[:2] == ["docker", "logs"]:
            self.log_args = args
            if self.poll == "running":
                out.stdout = "mail mode loaded epoch=%d mode=%s\n" % (self.epoch, self.mode)
                if self.dies_after_log:
                    self.poll = "exited"                 # the process logged the epoch and then died before the tool re-checked
        elif args[:2] == ["docker", "exec"]:
            rest = args[args.index("sign_mail_mode") + 1:]
            if rest[0] == "status":
                out.stdout = "mode=%s epoch=%d last_off_epoch=0 pilot=%s" % (self.mode, self.epoch, self.pilot)
            else:
                self.log.append("cas:" + " ".join(rest[:2]) + ":poll=" + self.poll)
                if self.die:
                    raise KeyboardInterrupt
                if self.cas_fails:
                    out.returncode, out.stderr = 1, "refused: stale_epoch"
                else:
                    self.epoch += 1
                    self.mode = rest[1]
                    out.stdout = "ok mode=%s epoch=%d" % (self.mode, self.epoch)
        return out


class Relay:
    """The relay admin gate: quiesce / resume(epoch, transition) / gate."""
    def __init__(self, quiesce_ok=True, resume_ok=True, quiesced=False, docker=None):
        self.calls, self.quiesce_ok, self.resume_ok = [], quiesce_ok, resume_ok
        self.quiesced, self.transition, self.min_epoch, self.docker = quiesced, "t-1" if quiesced else "", 0, docker
        self.intent = {"mode": "off", "expect_epoch": 1} if quiesced else None

    def __call__(self, path, body=None):
        self.calls.append(path.strip("/") + (":%d" % body["epoch"] if body and "epoch" in body else ""))
        if self.docker is not None:
            self.docker.log.append(self.calls[-1])
        if path == "/gate":
            return 200, {"quiesced": self.quiesced, "min_epoch": self.min_epoch, "transition": self.transition, "intent": self.intent}
        if path == "/quiesce":
            if not self.quiesce_ok:
                return 0, {}
            self.quiesced, self.transition = True, self.transition or "t-1"
            self.sent_intent = (body or {}).get("intent")
            self.intent = self.sent_intent or self.intent
            return 200, {"quiesced": True, "transition": self.transition}
        if path == "/resume":
            if not self.resume_ok:
                return 0, {}
            if self.quiesced and body["transition"] != self.transition:
                return 409, {"error": "transition_mismatch"}
            self.quiesced, self.min_epoch, self.intent = False, max(self.min_epoch, body["epoch"]), None
            return 200, {}


@pytest.fixture(autouse=True)
def lock(tmp_path, monkeypatch):
    monkeypatch.setattr(smm, "LOCK", str(tmp_path / "lock"))


def run(docker, *argv, relay=None):
    relay = relay or Relay(docker=docker)
    if relay.docker is None:
        relay.docker = docker
    tool = smm.Tool(run=docker, sleep=lambda s: None, relay=relay)
    return smm.main(list(argv), tool=tool), docker, relay


def test_restriction_is_stop_quiesce_cas_start_applied_resume():
    code, d, r = run(Docker(), "set", "off", "--expect-epoch", "1")
    gate = [x for x in d.log if not x.startswith("gate")]
    assert code == 0 and gate == ["stop", "quiesce", "cas:set off:poll=exited", "start", "resume:2"]
    assert not r.quiesced and r.min_epoch == 2


def test_widening_needs_no_stop_and_no_quiesce():
    code, d, r = run(Docker(mode="off", epoch=2), "set", "open", "--expect-epoch", "2", "--confirm-owner-go", "dan")
    assert code == 0 and d.log[0].startswith("gate") and not any(x in d.log for x in ("stop", "quiesce", "start"))


def test_narrowing_pilot_list_stops_and_adding_does_not():
    code, d, _ = run(Docker(mode="pilot", pilot="a@x.test,b@x.test"), "set", "pilot", "--allow", "a@x.test", "--expect-epoch", "1")
    assert code == 0 and "stop" in d.log
    code, d, _ = run(Docker(mode="pilot", pilot="a@x.test"), "set", "pilot", "--allow", "a@x.test", "--allow", "b@x.test", "--expect-epoch", "1")
    assert code == 0 and "stop" not in d.log


def test_open_to_pilot_is_restricting():
    code, d, _ = run(Docker(mode="open"), "set", "pilot", "--allow", "a@x.test", "--expect-epoch", "1")
    assert code == 0 and "stop" in d.log


def test_dispatcher_that_will_not_stop_means_nothing_changes():
    code, d, r = run(Docker(stops=False), "set", "off", "--expect-epoch", "1")
    assert code == 3 and not any(x.startswith("cas") for x in d.log) and "start" not in d.log and "quiesce" not in d.log


def test_relay_that_will_not_quiesce_means_no_cas_and_dispatcher_stays_stopped():
    code, d, _ = run(Docker(), "set", "off", "--expect-epoch", "1", relay=Relay(quiesce_ok=False))
    assert code == 3 and not any(x.startswith("cas") for x in d.log) and d.poll == "exited" and "start" not in d.log


def test_stale_epoch_leaves_dispatcher_stopped_and_relay_quiesced(capsys):
    code, d, r = run(Docker(cas_fails=True), "set", "off", "--expect-epoch", "0")
    assert code == 1 and d.poll == "exited" and "start" not in d.log and r.quiesced
    assert "STOPPED" in capsys.readouterr().out


def test_tool_killed_after_quiesce_then_rerun_recovers(capsys):
    d = Docker(die_in_cas=True)
    relay = Relay(docker=d)
    with pytest.raises(KeyboardInterrupt):
        run(d, "set", "off", "--expect-epoch", "1", relay=relay)
    assert d.poll == "exited" and "start" not in d.log and relay.quiesced
    smm.Tool(run=d, sleep=lambda s: None, relay=relay).status()
    out = capsys.readouterr().out
    assert "send-poll: exited" in out and "relay gate: quiesced" in out
    d.die = False                                       # a re-run with the current epoch: stop (no-op), quiesce (same transition), CAS, start, resume
    code, _, _ = run(d, "set", "off", "--expect-epoch", "1", relay=relay)
    assert code == 0 and d.poll == "running" and not relay.quiesced


def test_cas_committed_but_resume_lost_is_finished_by_recover(capsys):
    d = Docker()
    relay = Relay(docker=d, resume_ok=False)
    code, _, _ = run(d, "set", "off", "--expect-epoch", "1", relay=relay)
    assert code == 4 and relay.quiesced and d.mode == "off" and d.epoch == 2          # committed, relay still closed (fail safe)
    relay.resume_ok = True
    code, _, _ = run(d, "recover", relay=relay)
    assert code == 0 and not relay.quiesced and relay.min_epoch == 2
    assert run(d, "recover", relay=relay)[0] == 0                                    # idempotent


def test_a_rerun_set_after_a_committed_restriction_is_treated_as_unfinished():
    d = Docker(mode="off", epoch=2)
    relay = Relay(docker=d, quiesced=True)                                           # an earlier tool run quiesced and died before resume
    code, _, _ = run(d, "set", "off", "--expect-epoch", "2", relay=relay)
    assert code == 0 and not relay.quiesced and "stop" in d.log


def test_acknowledgement_from_a_dispatcher_that_then_exits_is_not_accepted(capsys):
    tool_clock = iter(range(0, 10000, 20))
    d = Docker(dies_after_log=True)
    relay = Relay(docker=d)
    tool = smm.Tool(run=d, sleep=lambda s: None, clock=lambda: next(tool_clock), relay=relay)
    code = smm.main(["set", "off", "--expect-epoch", "1"], tool=tool)
    assert code == 4 and relay.quiesced and "resume:2" not in d.log


def test_resume_binds_to_the_quiescing_transition():
    relay = Relay(quiesced=True)
    assert relay("/resume", {"epoch": 3, "transition": "other"})[0] == 409 and relay.quiesced


def test_applied_looks_only_at_logs_since_this_run_and_not_tail():
    d = Docker()
    run(d, "set", "off", "--expect-epoch", "1")
    assert "--since" in d.log_args and "--tail" not in d.log_args


def test_second_holder_refuses_with_no_wait():
    import fcntl
    with open(smm.LOCK, "a") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        code, d, _ = run(Docker(), "set", "off", "--expect-epoch", "1", "--no-wait")
    assert code == 5 and d.log == []


@pytest.mark.parametrize("url,ok", [("https://relay.example", True), ("http://100.115.171.106:8765", True), ("http://127.0.0.1:1", True),
                                    ("http://relay.example", False), ("http://8.8.8.8", False), ("ftp://127.0.0.1", False)])
def test_admin_client_only_talks_https_or_tailnet(url, ok):
    assert smm.check_url(url) is ok


def test_recover_refuses_when_the_recorded_change_has_not_committed():
    d = Docker(mode="open", epoch=1)                                  # the CAS (open@1 -> off@2) never landed
    relay = Relay(docker=d, quiesced=True)
    code, _, _ = run(d, "recover", relay=relay)
    assert code == 3 and relay.quiesced and relay.min_epoch == 0 and "start" not in d.log


def test_recover_refuses_when_something_else_changed_the_mode():
    d = Docker(mode="pilot", epoch=2)                                 # epoch matches, mode does not
    relay = Relay(docker=d, quiesced=True)
    code, _, _ = run(d, "recover", relay=relay)
    assert code == 3 and relay.quiesced


def test_recover_without_a_recorded_intent_never_reopens():
    d = Docker(mode="off", epoch=2)
    relay = Relay(docker=d, quiesced=True)
    relay.intent = None
    code, _, _ = run(d, "recover", relay=relay)
    assert code == 3 and relay.quiesced


def test_logs_are_scoped_to_the_inspected_generation():
    d = Docker()
    orig = d.__call__
    def old_generation_logged(args, **kw):
        if args[:2] == ["docker", "logs"]:
            since = args[args.index("--since") + 1]
            # the previous generation (started 05:00:01Z) logged epoch 2; the current one (05:00:02Z) has logged nothing
            if since < "2026-12-04T05:00:02Z":
                return types.SimpleNamespace(returncode=0, stdout="mail mode loaded epoch=2 mode=off\n", stderr="")
            return types.SimpleNamespace(returncode=0, stdout="", stderr="")
        return orig(args, **kw)
    ticks = iter(range(0, 10000, 25))
    tool = smm.Tool(run=old_generation_logged, sleep=lambda s: None, clock=lambda: next(ticks), relay=Relay(docker=d))
    d.gen = 2                                                            # the container restarted: StartedAt ...:02Z
    assert tool.applied(2, "2026-12-04T05:00:00Z") is False


def test_recover_refuses_when_a_different_pilot_allowlist_won_the_write():
    # the first interrupted run wanted {a,b}; a re-run recorded {a}; the first write committed and left pilot=a,b
    d = Docker(mode="pilot", epoch=2, pilot="a@x.test,b@x.test")
    relay = Relay(docker=d, quiesced=True)
    relay.intent = {"mode": "pilot", "expect_epoch": 1, "allow": ["a@x.test"]}
    code, _, _ = run(d, "recover", relay=relay)
    assert code == 3 and relay.quiesced and "start" not in d.log


def test_recover_accepts_the_exact_recorded_pilot_allowlist():
    d = Docker(mode="pilot", epoch=2, pilot="b@x.test,A@x.test")
    relay = Relay(docker=d, quiesced=True)
    relay.intent = {"mode": "pilot", "expect_epoch": 1, "allow": ["a@x.test", "b@x.test"]}
    code, _, _ = run(d, "recover", relay=relay)
    assert code == 0 and not relay.quiesced


def test_set_sends_the_normalised_allowlist_with_the_intent():
    code, d, relay = run(Docker(mode="open"), "set", "pilot", "--allow", "B@x.test", "--allow", "a@x.test", "--expect-epoch", "1")
    assert code == 0 and relay.sent_intent == {"mode": "pilot", "expect_epoch": 1, "allow": ["a@x.test", "b@x.test"]}


def _same_second_docker(started):
    d = Docker()
    orig = d.__call__

    def fake(args, **kw):
        if args[:2] == ["docker", "inspect"]:
            return types.SimpleNamespace(returncode=0, stdout="running %s\n" % started, stderr="")
        if args[:2] == ["docker", "logs"]:
            since = args[args.index("--since") + 1]
            # the previous dispatcher acknowledged at 05:00:02.500Z; the current one started at 05:00:02.900Z
            if smm.ts_key(since) <= smm.ts_key("2026-12-04T05:00:02.500Z"):
                return types.SimpleNamespace(returncode=0, stdout="mail mode loaded epoch=2 mode=off\n", stderr="")
            return types.SimpleNamespace(returncode=0, stdout="", stderr="")
        return orig(args, **kw)
    ticks = iter(range(0, 10000, 25))
    return smm.Tool(run=fake, sleep=lambda s: None, clock=lambda: next(ticks), relay=Relay(docker=d))


def test_same_second_restart_does_not_admit_the_previous_acknowledgement():
    tool = _same_second_docker("2026-12-04T05:00:02.900123456Z")
    assert tool.applied(2, "2026-12-04T05:00:02Z") is False


def test_timestamps_compare_chronologically_at_nanosecond_precision():
    k = smm.ts_key
    assert k("2026-12-04T05:00:02Z") < k("2026-12-04T05:00:02.9Z") < k("2026-12-04T05:00:02.900000001Z") < k("2026-12-04T05:00:03Z")
    assert k("2026-12-04T05:00:02.5Z") == k("2026-12-04T05:00:02.500000000Z")


def test_an_oversized_allowlist_is_refused_before_anything_stops():
    many = []
    for i in range(3000):
        many += ["--allow", "signer-%04d@north-america.signing.example.test" % i]
    code, d, relay = run(Docker(mode="open"), "set", "pilot", *many, "--expect-epoch", "1")
    assert code == 2 and d.log == [x for x in d.log if x.startswith("gate")] and not relay.quiesced
