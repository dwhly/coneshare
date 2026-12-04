"""sign-mail-mode ordering and fail-safe tests with a fake docker. Run: python3 -m pytest deploy/do1/test_sign_mail_mode.py"""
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
    def __init__(self, mode="open", epoch=1, pilot="", cas_fails=False, stops=True, die_in_cas=False):
        self.log, self.mode, self.epoch, self.pilot = [], mode, epoch, pilot
        self.poll, self.cas_fails, self.stops, self.die = "running", cas_fails, stops, die_in_cas
        self.relay = None

    def __call__(self, args, **kw):
        out = types.SimpleNamespace(returncode=0, stdout="", stderr="")
        if args[:2] == ["docker", "inspect"]:
            out.stdout = self.poll + "\n"
        elif args[:2] == ["docker", "stop"]:
            self.log.append("stop")
            if self.stops:
                self.poll = "exited"
        elif args[:2] == ["docker", "start"]:
            self.log.append("start")
            self.poll = "running"
        elif args[:2] == ["docker", "logs"]:
            out.stdout = "mail mode loaded epoch=%d mode=%s\n" % (self.epoch, self.mode) if self.poll == "running" else ""
        elif args[:2] == ["docker", "exec"]:
            rest = args[args.index("sign_mail_mode") + 1:]
            if rest[0] == "status":
                out.stdout = "mode=%s epoch=%d last_off_epoch=0 pilot=%s" % (self.mode, self.epoch, self.pilot)
            else:
                self.log.append("cas:" + " ".join(rest[:2]) + (":poll=" + self.poll))
                if self.die:
                    raise KeyboardInterrupt
                if self.cas_fails:
                    out.returncode, out.stderr = 1, "refused: stale_epoch"
                else:
                    self.epoch += 1
                    self.mode = rest[1]
                    out.stdout = "ok mode=%s epoch=%d" % (self.mode, self.epoch)
        return out


@pytest.fixture(autouse=True)
def lock(tmp_path, monkeypatch):
    monkeypatch.setattr(smm, "LOCK", str(tmp_path / "lock"))


class Relay:
    def __init__(self, quiesce_ok=True, resume_ok=True):
        self.calls, self.ok = [], {"/quiesce": quiesce_ok, "/resume": resume_ok}

    def __call__(self, path, body):
        self.calls.append((path, body))
        return self.ok[path]


def run(docker, *argv, relay=None):
    rel = relay or Relay()
    def traced(path, body):
        docker.log.append(path.strip("/") + (":%d" % body["epoch"] if "epoch" in body else ""))
        return rel(path, body)
    tool = smm.Tool(run=docker, sleep=lambda s: None, relay=traced)
    return smm.main(list(argv), tool=tool), docker


def test_restriction_is_stop_then_cas_then_start_then_applied():
    code, d = run(Docker(), "set", "off", "--expect-epoch", "1")
    assert code == 0 and d.log == ["stop", "quiesce", "cas:set off:poll=exited", "start", "resume:2"]


def test_widening_needs_no_stop():
    code, d = run(Docker(mode="off", epoch=2), "set", "open", "--expect-epoch", "2", "--confirm-owner-go", "dan")
    assert code == 0 and d.log == ["cas:set open:poll=running"]


def test_narrowing_pilot_list_stops_and_adding_does_not():
    code, d = run(Docker(mode="pilot", pilot="a@x.test,b@x.test"), "set", "pilot", "--allow", "a@x.test", "--expect-epoch", "1")
    assert code == 0 and d.log[0] == "stop"
    code, d = run(Docker(mode="pilot", pilot="a@x.test"), "set", "pilot", "--allow", "a@x.test", "--allow", "b@x.test", "--expect-epoch", "1")
    assert code == 0 and "stop" not in d.log


def test_open_to_pilot_is_restricting():
    code, d = run(Docker(mode="open"), "set", "pilot", "--allow", "a@x.test", "--expect-epoch", "1")
    assert code == 0 and d.log[0] == "stop"


def test_dispatcher_that_will_not_stop_means_nothing_changes():
    code, d = run(Docker(stops=False), "set", "off", "--expect-epoch", "1")
    assert code == 3 and not any(x.startswith("cas") for x in d.log) and "start" not in d.log


def test_stale_epoch_leaves_the_dispatcher_stopped(capsys):
    code, d = run(Docker(cas_fails=True), "set", "off", "--expect-epoch", "0")
    assert code == 1 and d.poll == "exited" and "start" not in d.log
    assert "STOPPED" in capsys.readouterr().out


def test_tool_killed_after_stop_leaves_dispatcher_stopped_and_status_shows_it(capsys):
    d = Docker(die_in_cas=True)
    with pytest.raises(KeyboardInterrupt):
        run(d, "set", "off", "--expect-epoch", "1")
    assert d.poll == "exited" and "start" not in d.log
    smm.Tool(run=d, sleep=lambda s: None).status()
    assert "send-poll: exited" in capsys.readouterr().out
    d.die = False                                                       # re-running recovers: stop (no-op), CAS, start
    code, _ = run(d, "set", "off", "--expect-epoch", "1")
    assert code == 0 and d.poll == "running"


def test_not_applied_is_not_reported_as_applied(capsys):
    d = Docker()
    tool = smm.Tool(run=d, sleep=lambda s: None, clock=iter(range(0, 1000, 30)).__next__, relay=lambda p, b: True)
    d.poll = "running"
    orig = d.__call__
    def deaf(args, **kw):
        if args[:2] == ["docker", "logs"]:
            return types.SimpleNamespace(returncode=0, stdout="", stderr="")
        return orig(args, **kw)
    tool.run = deaf
    assert smm.main(["set", "off", "--expect-epoch", "1"], tool=tool) == 4
    assert "applied" not in capsys.readouterr().out.replace("NOT confirmed", "")


def test_second_holder_refuses_with_no_wait(tmp_path):
    import fcntl
    with open(smm.LOCK, "a") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        code, d = run(Docker(), "set", "off", "--expect-epoch", "1", "--no-wait")
    assert code == 5 and d.log == []


def test_relay_that_will_not_quiesce_means_no_cas_and_dispatcher_stays_stopped():
    code, d = run(Docker(), "set", "off", "--expect-epoch", "1", relay=Relay(quiesce_ok=False))
    assert code == 3 and not any(x.startswith("cas") for x in d.log) and d.poll == "exited" and "start" not in d.log


def test_pending_start_crossing_the_cas_window_is_caught_by_the_recheck():
    d = Docker()
    states = iter(["exited", "running"])                 # the first inspect (stop confirmed) says exited, the re-check right before the CAS says running
    orig = d.__call__
    def racing(args, **kw):
        if args[:2] == ["docker", "inspect"]:
            return types.SimpleNamespace(returncode=0, stdout=next(states, "running") + "\n", stderr="")
        return orig(args, **kw)
    tool = smm.Tool(run=racing, sleep=lambda s: None, relay=lambda p, b: True)
    assert smm.main(["set", "off", "--expect-epoch", "1"], tool=tool) == 3
    assert not any(x.startswith("cas") for x in d.log)


def test_relay_resumes_with_the_applied_epoch_only_after_the_dispatcher_confirmed():
    code, d = run(Docker(), "set", "off", "--expect-epoch", "1")
    assert d.log.index("start") < d.log.index("resume:2")


def test_widening_does_not_touch_the_relay_gate():
    code, d = run(Docker(mode="off", epoch=2), "set", "open", "--expect-epoch", "2", "--confirm-owner-go", "dan")
    assert code == 0 and not any(x in d.log for x in ("quiesce", "resume:3"))


def test_applied_looks_only_at_logs_since_this_run():
    seen = []
    d = Docker()
    orig = d.__call__
    def spy(args, **kw):
        if args[:2] == ["docker", "logs"]:
            seen.append(args)
        return orig(args, **kw)
    tool = smm.Tool(run=spy, sleep=lambda s: None, relay=lambda p, b: True)
    smm.main(["set", "off", "--expect-epoch", "1"], tool=tool)
    assert seen and "--since" in seen[0] and "--tail" not in seen[0]
