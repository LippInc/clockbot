"""Property 9: the launcher `python -m clockbot.opsapi` uses when CLOCKBOT_PROFILE names a file.

Legacy is unchanged (the same routes as create_app()); a file with a kind that cannot be built stops the start with
exit 2 naming the kind and what it needs; the sandbox's `demo` kind is refused; a kind nothing acts on is left out
with a line saying so, never in silence.
"""
from __future__ import annotations

import runpy
import sys

import httpx
import pytest

from clockbot.opsapi import launch
from clockbot.opsapi.app import create_app
from clockbot.profile import ProfileError, load

HEAD = 'version: 1\napp: {name: notes, description: "notes app"}\n'
DOCKER_FILE = HEAD + """\
services:
  web: {platform: {kind: docker, project: notes, service: web}, health: "http://web:8000/healthz", stateless: true}
actions:
  restart_web: {verb: restart, targets: [web], mode: watch, budget: 2/h}
"""
SYSTEMD_FILE = HEAD + """\
services:
  web: {platform: {kind: systemd, unit: cb-web.service}, health: "http://web:8000/healthz", stateless: true}
actions:
  restart_web: {verb: restart, targets: [web], mode: watch, budget: 2/h}
"""
K8S_FILE = HEAD + """\
services:
  api: {platform: {kind: k8s, namespace: shop, deployment: api}, health: "http://api:9000/ready", stateless: true}
actions:
  restart_api: {verb: restart, targets: [api], mode: watch, budget: 2/h}
"""
VERCEL_FILE = HEAD + """\
services:
  site: {platform: {kind: vercel, project: site}, health: "https://example.com/", rollback_safe: true}
actions:
  rollback_site: {verb: rollback, targets: [site], mode: watch, budget: 1/h}
"""
WATCH_ONLY_SYSTEMD = HEAD + """\
services:
  web: {platform: {kind: docker, project: notes, service: web}, health: "http://web:8000/healthz", stateless: true}
  journal: {platform: {kind: systemd, unit: systemd-journald.service}}
  db: {platform: {kind: external, provider: rds}, health: "http://db.example:5432/"}
actions:
  restart_web: {verb: restart, targets: [web], mode: watch, budget: 2/h}
"""
DEMO_FILE = HEAD + """\
services:
  router: {platform: {kind: demo}, health: "http://router:8000/h"}
"""


def write(tmp_path, text, name="clockbot.yaml", sub=None):
    d = tmp_path / sub if sub else tmp_path
    d.mkdir(parents=True, exist_ok=True)
    p = d / name
    p.write_text(text, encoding="utf-8", newline="\n")
    return str(p)


@pytest.fixture
def mp(monkeypatch, tmp_path):
    monkeypatch.delenv("CLOCKBOT_PROFILE_SHADOW", raising=False)
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("AGENT_KEY", "a" * 12)
    return monkeypatch


def routes(app):
    return sorted((r.path, tuple(sorted(getattr(r, "methods", None) or ()))) for r in app.routes)


def run_module(monkeypatch, profile):
    """Run `python -m clockbot.opsapi` with uvicorn.run captured; returns (exit code, what uvicorn.run got)."""
    seen = {}
    import uvicorn
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: seen.update(app=app, **kw))
    if profile is None:
        monkeypatch.delenv("CLOCKBOT_PROFILE", raising=False)
    else:
        monkeypatch.setenv("CLOCKBOT_PROFILE", profile)
    monkeypatch.delitem(sys.modules, "clockbot.opsapi.__main__", raising=False)
    try:
        runpy.run_module("clockbot.opsapi", run_name="__main__")
        code = 0
    except SystemExit as e:
        code = e.code
    return code, seen


@pytest.mark.parametrize("value", [None, "", "legacy"])
def test_legacy_is_unchanged_and_serves_the_same_routes_as_create_app(mp, value):
    code, seen = run_module(mp, value)
    assert code == 0 and seen["host"] == "0.0.0.0" and seen["port"] == 7000
    assert routes(seen["app"]) == routes(create_app())
    assert getattr(seen["app"].state, "profile", None) is None      # no file in force


def test_a_path_builds_the_file_mode_app_with_its_drivers(mp, tmp_path):
    path = write(tmp_path, DOCKER_FILE)
    mp.setenv("DOCKER_URL", "http://sockproxy:2375")
    code, seen = run_module(mp, path)
    assert code == 0 and seen["host"] == "0.0.0.0" and seen["port"] == 7000
    app = seen["app"]
    assert app.state.profile.app.name == "notes"
    assert set(app.state.drivers) == {"web"}                           # the app keys its drivers by service id
    assert type(app.state.drivers["web"]).__name__ == "DockerDriver"
    assert app.state.drivers["web"].base_url == "http://sockproxy:2375"


def test_build_hands_create_app_drivers_and_a_readings_source(mp, tmp_path):
    from clockbot.readings import ReadingsSource
    path = write(tmp_path, DOCKER_FILE)
    seen = {}
    launch.build({"CLOCKBOT_PROFILE": path, "DOCKER_URL": "http://sockproxy:2375"}, http=httpx.AsyncClient(),
                 create=lambda **kw: seen.update(kw) or "app")
    assert set(seen) == {"drivers", "readings"} and set(seen["drivers"]) == {"docker"}
    assert isinstance(seen["readings"], ReadingsSource)


@pytest.mark.parametrize("text,kind,needs", [
    (SYSTEMD_FILE, "systemd", "host"),
    (K8S_FILE, "k8s", "CLOCKBOT_K8S_API"),
    (VERCEL_FILE, "vercel", "VERCEL_TOKEN"),
    (DOCKER_FILE, "docker", "DOCKER_URL"),
])
def test_a_kind_with_an_action_that_cannot_be_built_exits_2_naming_it(mp, tmp_path, capsys, text, kind, needs):
    path = write(tmp_path, text)
    for var in ("DOCKER_URL", "VERCEL_TOKEN", "CLOCKBOT_K8S_API", "CLOCKBOT_K8S_TOKEN_FILE"):
        mp.delenv(var, raising=False)
    code, seen = run_module(mp, path)
    err = capsys.readouterr().err
    assert code == 2 and "app" not in seen, err                       # never started
    assert f"`{kind}`" in err and needs in err, err


def test_the_buildable_kinds_build_from_env(mp, tmp_path):
    token = tmp_path / "token"
    token.write_text("t", encoding="utf-8")
    cases = [(K8S_FILE, {"CLOCKBOT_K8S_API": "https://k8s.example:6443", "CLOCKBOT_K8S_TOKEN_FILE": str(token)}, "K8sDriver"),
             (VERCEL_FILE, {"VERCEL_TOKEN": "x" * 8}, "VercelDriver")]
    for text, extra, cls in cases:
        profile = load(write(tmp_path, text))
        got = launch.drivers_for(profile, extra, http=httpx.AsyncClient())
        assert [type(d).__name__ for d in got.values()] == [cls]


def test_a_broken_file_prints_every_reason_exit_2_never_legacy(mp, tmp_path, capsys):
    path = write(tmp_path, DOCKER_FILE.replace("mode: watch", "mode: bogus").replace("budget: 2/h", "budget: nope"))
    mp.setenv("DOCKER_URL", "http://sockproxy:2375")
    code, seen = run_module(mp, path)
    err = capsys.readouterr().err
    assert code == 2 and "app" not in seen
    assert len([line for line in err.splitlines() if line.strip()]) >= 2, err   # every reason, one per line
    assert launch.main({"CLOCKBOT_PROFILE": str(tmp_path / "missing.yaml")}) == 2


def test_the_sandbox_demo_kind_is_refused(mp, tmp_path, capsys):
    path = write(tmp_path, DEMO_FILE, sub="sandbox")                   # the loader only reads `demo` under sandbox/
    code, seen = run_module(mp, path)
    err = capsys.readouterr().err
    assert code == 2 and "app" not in seen and "demo" in err and "sandbox" in err, err


def test_a_kind_nothing_acts_on_is_left_out_with_a_line_never_in_silence(mp, tmp_path):
    profile = load(write(tmp_path, WATCH_ONLY_SYSTEMD))
    lines = []
    got = launch.drivers_for(profile, {"DOCKER_URL": "http://sockproxy:2375"}, say=lines.append)
    assert set(got) == {"docker"}                                      # external needs no driver; systemd cannot be built
    assert len(lines) == 1 and "systemd" in lines[0] and "journal" in lines[0] and "health" in lines[0]


def test_drivers_for_raises_a_profile_error_with_the_reason(mp, tmp_path):
    profile = load(write(tmp_path, SYSTEMD_FILE))
    with pytest.raises(ProfileError) as e:
        launch.drivers_for(profile, {})
    assert "systemd" in str(e.value) and "restart_web" in str(e.value)


def test_process_env_must_agree_with_the_path_when_the_real_app_is_built(mp, tmp_path):
    path = write(tmp_path, DOCKER_FILE)
    mp.delenv("CLOCKBOT_PROFILE", raising=False)
    with pytest.raises(ProfileError):
        launch.build({"CLOCKBOT_PROFILE": path, "DOCKER_URL": "http://x:2375"})


# LOW-B (I-docker re-review): uvicorn reads FORWARDED_ALLOW_IPS from the environment (ops.env can set it) and, with its
# proxy headers on, lets an X-Forwarded-For from a trusted peer rewrite the client address the origin guard checks;
# FORWARDED_ALLOW_IPS=* makes every peer trusted. Both ops API starts turn proxy headers off, so a request from the app
# network stays refused whatever it claims. Run through uvicorn's own Config.load, which is what wraps the app.
OPS_IP, OPS_NET_PEER, APP_PEER = "172.30.4.3", "172.30.4.9", "172.21.0.9"
ROUTES = ("Iface\tDestination\tGateway \tFlags\tRefCnt\tUse\tMetric\tMask\t\tMTU\tWindow\tIRTT\n"
          "eth0\t00041EAC\t00000000\t0001\t0\t0\t0\t00FFFFFF\t0\t0\t0\n"
          "eth1\t000015AC\t00000000\t0001\t0\t0\t0\t0000FFFF\t0\t0\t0\n")


@pytest.mark.parametrize("mode", ["legacy", "file"])
async def test_a_forwarded_header_never_changes_the_address_the_guard_checks(mp, tmp_path, mode):
    import uvicorn
    from clockbot.opsapi import origin
    mp.setenv("FORWARDED_ALLOW_IPS", "*")
    mp.setenv(origin.ENV, "opsapi-ops")
    mp.setattr(origin, "_resolve_v4", lambda name: [origin.ipaddress.IPv4Address(OPS_IP)])
    mp.setattr(origin, "_read_routes", lambda: ROUTES)
    mp.setattr(origin, "_is_local", lambda ip: True, raising=False)
    if mode == "legacy":
        code, seen = run_module(mp, None)
    else:
        mp.setenv("DOCKER_URL", "http://sockproxy:2375")
        code, seen = run_module(mp, write(tmp_path, DOCKER_FILE))
    assert code == 0
    cfg = uvicorn.Config(seen["app"], log_config=None, **{k: v for k, v in seen.items() if k != "app"})
    cfg.load()
    transport = httpx.ASGITransport(app=cfg.loaded_app, client=(APP_PEER, 40000))
    async with httpx.AsyncClient(transport=transport, base_url=f"http://{OPS_IP}:7000") as c:
        r = await c.get("/v1/oplog", headers={"X-Forwarded-For": OPS_NET_PEER})
    assert r.status_code == 403 and r.json()["detail"] == origin.REASON
