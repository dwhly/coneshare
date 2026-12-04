"""tunnel_setup.py against a fake Cloudflare API: refusals happen before any write; additive only."""
import json
import os
import sys

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import gen  # noqa: E402
import tunnel_setup as T  # noqa: E402

HOST, TUNNEL = "sign-preview.amforge.com", "amforge-sign-preview"
SOCK = "/run/fleet-sign-preview/nginx.sock"
TOKEN = "/root/.config/amforge/cloudflared-sign-preview.token"


@pytest.fixture
def ingress_file(tmp_path):
    gen.main(["--host", HOST, "--socket", SOCK, "--upstream", "x:1", "--out", str(tmp_path), "--stem", "p"])
    return str(tmp_path / "p.ingress.json")


class Cf:
    def __init__(self, tunnels=(), config=None, dns=(), zones=1, rulesets=None):
        self.writes, self.tunnels, self.config, self.dns, self.zones, self.rulesets = [], list(tunnels), config, list(dns), zones, rulesets or {}
        self.bodies = []

    def __call__(self, method, path, body=None, allow=()):
        if method != "GET":
            self.writes.append((method, path))
            self.bodies.append((method, path, body))
            if method == "PUT" and path.endswith("/configurations"):
                self.config = body["config"]                        # the fake API stores what it is given
            return {"id": "new-tunnel"} if path.endswith("/cfd_tunnel") else {}
        if path == "/accounts":
            return [{"id": "acct"}]
        if path.startswith("/zones?"):
            return [{"id": "zone", "name": "amforge.com", "account": {"id": "acct"}}] * self.zones
        if "/cfd_tunnel?" in path:
            return self.tunnels
        if path.endswith("/token"):
            return "tok-0123456789"
        if path.endswith("/configurations"):
            return {"config": self.config} if self.config is not None else {}
        if "/dns_records" in path:
            return self.dns
        if "/rulesets/phases/" in path:
            phase = path.split("/phases/")[1].split("/")[0]
            if phase not in self.rulesets:
                raise SystemExit("10000 Authentication error")
            return self.rulesets[phase]
        raise AssertionError(path)


def run(cf, ingress_file, *extra, token=TOKEN, apply=False):
    args = ["--host", HOST, "--tunnel", TUNNEL, "--ingress", ingress_file, "--token-file", token, *extra] + (["--apply"] if apply else [])
    T.main(args, _api=cf, _token="t")


def test_dry_run_never_writes(ingress_file):
    cf = Cf()
    run(cf, ingress_file)
    assert cf.writes == []


def test_only_the_two_fixed_triples_and_their_token_files(ingress_file):
    with pytest.raises(SystemExit):
        T.main(["--host", "board.amforge.com", "--tunnel", "amforge-board", "--ingress", ingress_file, "--token-file", TOKEN], _api=Cf(), _token="t")
    with pytest.raises(SystemExit):
        T.main(["--host", HOST, "--tunnel", "other", "--ingress", ingress_file, "--token-file", TOKEN], _api=Cf(), _token="t")
    cf = Cf()
    with pytest.raises(SystemExit, match="bound to the selected tunnel"):
        run(cf, ingress_file, token="/root/.config/amforge/cloudflared-sign.token")
    assert cf.writes == []


def test_ingress_that_is_not_the_reviewed_projection_is_refused(ingress_file, tmp_path):
    data = json.load(open(ingress_file))
    data["ingress"].insert(0, {"hostname": HOST, "path": "^/admin/$", "service": "unix:" + SOCK, "originRequest": {}})
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps(data))
    cf = Cf()
    with pytest.raises(SystemExit, match="does not equal the projection"):
        run(cf, str(bad))
    assert cf.writes == []


def test_dns_conflict_is_refused_before_any_write(ingress_file):
    cf = Cf(dns=[{"type": "A", "content": "1.2.3.4"}])
    with pytest.raises(SystemExit, match="not touching"):
        run(cf, ingress_file, apply=True)
    assert cf.writes == []


def test_existing_different_config_is_never_replaced_without_pins(ingress_file):
    other = {"ingress": [{"hostname": HOST, "service": "http://elsewhere:80"}, {"service": "http_status:404"}]}
    cf = Cf(tunnels=[{"id": "tid", "name": TUNNEL}], config=other)
    with pytest.raises(SystemExit, match="different configuration"):
        run(cf, ingress_file, "--expect-tunnel-id", "tid", apply=True)
    assert cf.writes == []
    with pytest.raises(SystemExit, match="needs --expect-tunnel-id"):
        run(cf, ingress_file, "--update-ingress", apply=True)


def test_update_needs_the_pinned_id_and_an_exact_prior_config(ingress_file, tmp_path):
    prior = {"ingress": [{"hostname": HOST, "service": "unix:" + SOCK}, {"service": "http_status:404"}]}
    pf = tmp_path / "prior.json"
    pf.write_text(json.dumps(prior))
    cf = Cf(tunnels=[{"id": "tid", "name": TUNNEL}], config=prior, dns=[{"type": "CNAME", "content": "tid.cfargotunnel.com", "proxied": True}])
    with pytest.raises(SystemExit, match="ambiguous or unexpected"):
        run(cf, ingress_file, "--update-ingress", "--expect-tunnel-id", "other-id", "--prior-ingress", str(pf), apply=True)
    assert cf.writes == []
    cf = Cf(tunnels=[{"id": "tid", "name": TUNNEL}], config=dict(prior, originRequest={"x": 1}), dns=[{"type": "CNAME", "content": "tid.cfargotunnel.com", "proxied": True}])
    with pytest.raises(SystemExit, match="other configuration"):
        run(cf, ingress_file, "--update-ingress", "--expect-tunnel-id", "tid", "--prior-ingress", str(pf), apply=True)
    assert cf.writes == []


def test_equal_ingress_is_a_noop_and_ambiguity_is_refused(ingress_file):
    want = json.load(open(ingress_file))
    cf = Cf(tunnels=[{"id": "tid", "name": TUNNEL}], config=want, dns=[{"type": "CNAME", "content": "tid.cfargotunnel.com", "proxied": True}])
    run(cf, ingress_file, apply=False)
    assert cf.writes == []
    with pytest.raises(SystemExit, match="ambiguous"):
        run(Cf(tunnels=[{"id": "a", "name": TUNNEL}, {"id": "b", "name": TUNNEL}]), ingress_file)
    with pytest.raises(SystemExit, match="not unique"):
        run(Cf(zones=2), ingress_file)


EXPR = '(http.host eq "%s")' % HOST


def rate_rule(method="GET", prefix="/s/", count=60, period=60, characteristics=("cf.colo.id", "ip.src"), expr=None, **extra):
    return dict({"enabled": True, "action": "block",
                 "expression": expr or EXPR + ' and http.request.method eq "%s" and starts_with(http.request.uri.path, "%s")' % (method, prefix),
                 "ratelimit": {"characteristics": list(characteristics), "period": period, "requests_per_period": count, "mitigation_timeout": 60}}, **extra)


RATE_RULES = [rate_rule("GET", "/s/", 60), rate_rule("POST", "/s/", 20)]


def good_rulesets():
    return {
        "http_config_settings": {"rules": [{"enabled": True, "action": "set_config", "expression": EXPR, "action_parameters": {
            "rocket_loader": False, "email_obfuscation": False, "server_side_excludes": False, "automatic_https_rewrites": False, "rum": False}}]},
        "http_request_cache_settings": {"rules": [{"enabled": True, "action": "set_cache_settings", "expression": EXPR, "action_parameters": {"cache": False}}]},
        "http_ratelimit": {"rules": json.loads(json.dumps(RATE_RULES))},
    }


def test_edge_verification_checks_effective_scope_order_and_rate_parameters():
    assert T.verify_edge(Cf(rulesets=good_rulesets()), "zone", HOST) is True
    cases = {}
    # hostname scope is exact, not a substring: an `or` for another host, or a negation, is not scoped to this host
    wide = good_rulesets()
    wide["http_config_settings"]["rules"][0]["expression"] = EXPR + ' or (http.host eq "evil.amforge.com")'
    cases["host or other host (config)"] = wide
    wide = good_rulesets()
    wide["http_request_cache_settings"]["rules"][0]["expression"] = EXPR + ' and not http.request.uri.path eq "/s/"'
    cases["negated narrowing (cache)"] = wide
    # narrowing is not coverage: a bypass or config rule limited to a path or an address leaves the recipient paths uncovered
    for phase, extra in (("http_request_cache_settings", ' and starts_with(http.request.uri.path, "/health")'),
                         ("http_config_settings", ' and starts_with(http.request.uri.path, "/health")'),
                         ("http_request_cache_settings", ' and ip.src eq 192.0.2.1')):
        narrow = good_rulesets()
        narrow[phase]["rules"][0]["expression"] += extra
        cases["narrowed " + phase + extra] = narrow
    enable_then_narrow = good_rulesets()
    enable_then_narrow["http_request_cache_settings"]["rules"] = [
        {"enabled": True, "action": "set_cache_settings", "expression": EXPR, "action_parameters": {"cache": True}},
        {"enabled": True, "action": "set_cache_settings", "expression": EXPR + ' and starts_with(http.request.uri.path, "/health")', "action_parameters": {"cache": False}}]
    cases["host-wide cache-enabling rule then a /health-only bypass"] = enable_then_narrow
    narrow_rate = good_rulesets()
    narrow_rate["http_ratelimit"]["rules"][0]["expression"] += " and ip.src eq 192.0.2.1"
    cases["rate rule covering one address only"] = narrow_rate
    # a LATER enabled rule that matches the host and re-enables caching overrides the earlier bypass
    later = good_rulesets()
    later["http_request_cache_settings"]["rules"].append({"enabled": True, "action": "set_cache_settings", "expression": "true",
                                                           "action_parameters": {"cache": True}})
    cases["later cache-enabling rule"] = later
    later = good_rulesets()
    later["http_config_settings"]["rules"].append({"enabled": True, "action": "set_config", "expression": EXPR, "action_parameters": {"rocket_loader": True}})
    cases["later config rule"] = later
    # rate parameters
    for name, mutate in {
        "threshold too high (GET)": lambda r: r.__setitem__(0, rate_rule("GET", "/s/", 6000)),
        "window too long": lambda r: r.__setitem__(0, rate_rule("GET", "/s/", 60, period=3600)),
        "not per IP": lambda r: r.__setitem__(1, rate_rule("POST", "/s/", 20, characteristics=("cf.colo.id",))),
        "wrong method": lambda r: r.__setitem__(1, rate_rule("GET", "/s/", 20)),
        "wrong path": lambda r: r.__setitem__(0, rate_rule("GET", "/health", 60)),
        "POST rule absent": lambda r: r.pop(1),
        "GET rule absent": lambda r: r.pop(0),
        "other host only": lambda r: r.__setitem__(0, rate_rule("GET", "/s/", 60, expr='(http.host eq "evil.amforge.com") and http.request.method eq "GET" and starts_with(http.request.uri.path, "/s/")')),
        "log not block": lambda r: r[0].__setitem__("action", "log"),
        "no ratelimit block": lambda r: r[0].pop("ratelimit"),
        "any ip branch": lambda r: r.__setitem__(0, rate_rule("GET", "/s/", 60, expr=EXPR + ' and http.request.method eq "GET" and starts_with(http.request.uri.path, "/s/") or true')),
    }.items():
        bad = good_rulesets()
        mutate(bad["http_ratelimit"]["rules"])
        cases[name] = bad
    for name, rulesets in cases.items():
        assert T.verify_edge(Cf(rulesets=rulesets), "zone", HOST) is False, name
    # a rule for ANOTHER host after ours does not override ours, and a stricter-than-required limit is fine
    ok = good_rulesets()
    ok["http_request_cache_settings"]["rules"].append({"enabled": True, "action": "set_cache_settings", "expression": '(http.host eq "other.amforge.com")',
                                                        "action_parameters": {"cache": True}})
    ok["http_ratelimit"]["rules"][0] = rate_rule("GET", "/s/", 30)
    ok["http_ratelimit"]["rules"][1] = rate_rule("POST", "/s/", 100, period=600)       # 10 per minute
    assert T.verify_edge(Cf(rulesets=ok), "zone", HOST) is True


def test_edge_controls_are_verified_not_assumed(ingress_file):
    cf = Cf()
    with pytest.raises(SystemExit) as e:
        run(cf, ingress_file, "--edge-rules")
    assert e.value.code == 3
    expr = '(http.host eq "%s")' % HOST
    good = {
        "http_config_settings": {"rules": [{"enabled": True, "action": "set_config", "expression": expr, "action_parameters": {
            "rocket_loader": False, "email_obfuscation": False, "server_side_excludes": False, "automatic_https_rewrites": False, "rum": False}}]},
        "http_request_cache_settings": {"rules": [{"enabled": True, "action": "set_cache_settings", "expression": expr, "action_parameters": {"cache": False}}]},
        "http_ratelimit": {"rules": RATE_RULES},
    }
    assert T.verify_edge(Cf(rulesets=good), "zone", HOST) is True
    for phase in good:
        broken = json.loads(json.dumps(good))
        broken[phase]["rules"][0]["enabled"] = False
        assert T.verify_edge(Cf(rulesets=broken), "zone", HOST) is False, phase
        missing = {k: v for k, v in good.items() if k != phase}
        assert T.verify_edge(Cf(rulesets=missing), "zone", HOST) is False
    other = json.loads(json.dumps(good))
    other["http_config_settings"]["rules"][0]["expression"] = '(http.host eq "evil.amforge.com")'
    assert T.verify_edge(Cf(rulesets=other), "zone", HOST) is False


def test_a_mismatched_expected_id_refuses_even_without_update(ingress_file):
    cf = Cf(tunnels=[{"id": "tid", "name": TUNNEL}])
    with pytest.raises(SystemExit, match="ambiguous or unexpected"):
        run(cf, ingress_file, "--expect-tunnel-id", "someone-elses", apply=True)
    assert cf.writes == []


def test_prior_must_equal_the_complete_remote_config(ingress_file, tmp_path):
    prior = {"ingress": [{"hostname": HOST, "service": "unix:" + SOCK}, {"service": "http_status:404"}]}
    pf = tmp_path / "prior.json"
    pf.write_text(json.dumps(prior))
    remote = dict(prior, **{"warp-routing": {"enabled": False}})              # the remote carries a key the prior omits
    cf = Cf(tunnels=[{"id": "tid", "name": TUNNEL}], config=remote, dns=[{"type": "CNAME", "content": "tid.cfargotunnel.com", "proxied": True}])
    with pytest.raises(SystemExit, match="different configuration"):
        run(cf, ingress_file, "--update-ingress", "--expect-tunnel-id", "tid", "--prior-ingress", str(pf), apply=True)
    assert cf.writes == []


PRIOR_WARP = {"ingress": [{"hostname": HOST, "service": "unix:" + SOCK}, {"service": "http_status:404"}], "warp-routing": {"enabled": True}}
DNS_OK = [{"type": "CNAME", "content": "tid.cfargotunnel.com", "proxied": True}]


@pytest.fixture(autouse=True)
def lock_dir(tmp_path, monkeypatch):
    d = tmp_path / "locks"
    d.mkdir()
    monkeypatch.setattr(T, "LOCK_DIR", str(d))


@pytest.fixture
def no_token(monkeypatch):
    monkeypatch.setattr(T, "write_token", lambda path, data: print("token written to", path))


def test_applying_to_an_existing_tunnel_needs_the_exact_pinned_id(ingress_file, tmp_path, no_token):
    # no pin: neither the ingress PUT nor the DNS POST may be issued for a tunnel that already exists
    cf = Cf(tunnels=[{"id": "tid", "name": TUNNEL}], config={})
    with pytest.raises(SystemExit, match="pin --expect-tunnel-id"):
        run(cf, ingress_file, apply=True)
    assert cf.writes == []
    cf = Cf(tunnels=[{"id": "tid", "name": TUNNEL}], config=json.load(open(ingress_file)))      # ingress equal, DNS missing
    with pytest.raises(SystemExit, match="pin --expect-tunnel-id"):
        run(cf, ingress_file, apply=True)
    assert cf.writes == []
    run(cf, ingress_file, "--expect-tunnel-id", "tid", apply=True)                                # pinned: the DNS record is created
    assert [w[0] for w in cf.writes] == ["POST"]
    run(Cf(tunnels=[{"id": "tid", "name": TUNNEL}]), ingress_file, apply=False)                    # a dry run needs no pin


def test_update_preserves_the_pinned_warp_routing_and_sends_the_full_body(ingress_file, tmp_path, no_token):
    pf = tmp_path / "prior.json"
    pf.write_text(json.dumps(PRIOR_WARP))
    cf = Cf(tunnels=[{"id": "tid", "name": TUNNEL}], config=PRIOR_WARP, dns=DNS_OK)
    run(cf, ingress_file, "--update-ingress", "--expect-tunnel-id", "tid", "--prior-ingress", str(pf), apply=True)
    puts = [b for b in cf.bodies if b[0] == "PUT"]
    want = dict(json.load(open(ingress_file)), **{"warp-routing": {"enabled": True}})
    assert len(puts) == 1 and puts[0][2] == {"config": want}
    # the rerun is a no-op once the remote carries the new ingress with warp-routing intact
    cf2 = Cf(tunnels=[{"id": "tid", "name": TUNNEL}], config=want, dns=DNS_OK)
    run(cf2, ingress_file, "--expect-tunnel-id", "tid", apply=True)
    assert cf2.writes == []


def test_a_config_that_changed_between_read_and_write_is_not_overwritten(ingress_file, tmp_path, no_token):
    pf = tmp_path / "prior.json"
    pf.write_text(json.dumps(PRIOR_WARP))

    class Racing(Cf):
        reads = 0

        def __call__(self, method, path, body=None, allow=()):
            if method == "GET" and path.endswith("/configurations"):
                Racing.reads += 1
                if Racing.reads > 1:                                   # someone else wrote after our preflight read
                    return {"config": dict(PRIOR_WARP, **{"warp-routing": {"enabled": False}})}
            return super().__call__(method, path, body, allow)
    cf = Racing(tunnels=[{"id": "tid", "name": TUNNEL}], config=PRIOR_WARP, dns=DNS_OK)
    with pytest.raises(SystemExit, match="changed"):
        run(cf, ingress_file, "--update-ingress", "--expect-tunnel-id", "tid", "--prior-ingress", str(pf), apply=True)
    assert [w for w in cf.writes if w[0] == "PUT"] == []


@pytest.mark.skipif(os.geteuid() != 0, reason="the credential is root-owned")
def test_token_replacement_is_complete_unique_and_cleans_up(tmp_path, monkeypatch):
    tmp_path = tmp_path / "cred"
    tmp_path.mkdir()
    dest = tmp_path / "tok"
    dest.write_text("OLD-CREDENTIAL")
    real_write = os.write
    monkeypatch.setattr(T.os, "write", lambda fd, data: real_write(fd, data[:3]))              # a short write per call
    T.write_token(str(dest), "0123456789abc")                                                    # loops until complete
    assert dest.read_text() == "0123456789abc" and oct(dest.stat().st_mode & 0o777) == "0o600"
    assert sorted(os.listdir(tmp_path)) == ["tok"]                                              # no stray temp files
    monkeypatch.setattr(T.os, "write", lambda fd, data: 0)                                       # a write that makes no progress
    with pytest.raises(SystemExit, match="incomplete"):
        T.write_token(str(dest), "NEW-CREDENTIAL")
    assert dest.read_text() == "0123456789abc" and sorted(os.listdir(tmp_path)) == ["tok"]      # existing credential kept


def test_a_second_writer_is_refused_while_one_holds_the_lock(ingress_file, no_token):
    T.take_lock(TUNNEL)
    try:
        with pytest.raises(SystemExit, match="holds the lock"):
            run(Cf(), ingress_file, apply=True)
    finally:
        T.release_locks()


def test_a_write_that_does_not_read_back_identically_fails_loudly(ingress_file, tmp_path, no_token):
    pf = tmp_path / "prior.json"
    pf.write_text(json.dumps(PRIOR_WARP))

    class Clobbered(Cf):
        puts = 0

        def __call__(self, method, path, body=None, allow=()):
            out = super().__call__(method, path, body, allow)
            if method == "PUT":
                Clobbered.puts += 1
                self.config = dict(body["config"], **{"warp-routing": {"enabled": False}})   # a concurrent writer wins
            return out
    cf = Clobbered(tunnels=[{"id": "tid", "name": TUNNEL}], config=PRIOR_WARP, dns=DNS_OK)
    with pytest.raises(SystemExit, match="read back"):
        run(cf, ingress_file, "--update-ingress", "--expect-tunnel-id", "tid", "--prior-ingress", str(pf), apply=True)
