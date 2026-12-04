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

    def __call__(self, method, path, body=None, allow=()):
        if method != "GET":
            self.writes.append((method, path))
            return {"id": "new-tunnel"} if path.endswith("/cfd_tunnel") else {}
        if path == "/accounts":
            return [{"id": "acct"}]
        if path.startswith("/zones?"):
            return [{"id": "zone", "name": "amforge.com", "account": {"id": "acct"}}] * self.zones
        if "/cfd_tunnel?" in path:
            return self.tunnels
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
        run(cf, ingress_file, apply=True)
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
        "http_ratelimit": {"rules": [{"enabled": True, "action": "block", "expression": expr + ' and starts_with(http.request.uri.path, "/s/")'}]},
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
