"""p2-core: the compose wiring of the ops API, the sandbox launcher, and shadow mode."""
from __future__ import annotations

import hashlib
import json

import httpx
import pytest
import yaml

from clockbot.opsapi import app as opsapp
from clockbot.opsapi import config, shadow as shadow_mod
from clockbot.profile import ProfileError
from tests.opsapi.test_p2_core_kit import AGENT, REPO, Clock, Drv, Src47, named

# Each service other than opsapi, and the top-level keys, as they stood on the base (main 26410df): sha256 of the
# sorted JSON, first 16 hex characters. opsapi itself is pinned without the keys p2-core owns
# (command, CLOCKBOT_PROFILE and CLOCKBOT_PROFILE_SHADOW in environment, the setup-file mount).
# Moved since: the verdict card (the verdict-card service, and CARD_PUBLIC_URL in the dashboard's environment), whose
# project, host port and dashboard origin are settings (STACK_PROJECT, CARD_PORT, CARD_CORS_ORIGINS).
# The grader's STACK_PROJECT is the same setting (today's value its default, so `make eval` and the card read one project).
BASE = {'shop-blue': '30954d0ddf74c939', 'shop-green': '65473e85cd24ca3b', 'platform': '41b3da3e3757b26e',
        'payments': 'c1e29f46a3c798d6', 'toxiproxy': '9c7f0d89e784e3e5', 'traffic': 'edbaccee989a6d9a',
        'prometheus': 'b6364ba0fc02b97d', 'alertmanager': '52c25e7ad1c0da29', 'chaos': '135d32cde2fb13d8',
        'sockproxy-chaos': 'f5fba8199f56999f', 'sockproxy-ops': 'd8fefd5cd5d48855', 'agent': '3ec260ac7c89207a',
        'dashboard': '0599f0705211851d', 'oncall': 'cbc2d5d1a248b5f8', 'egress': 'cf768e07d1bb9711',
        'grader': '78c0f5a1410bc82e', 'trappack': '12228393d7f1020a',
        'verdict-card': 'bf1d8c646d1089b3'}
BASE_TOP = '6279d9671b1642bb'
BASE_OPSAPI_REST = 'cef534ecdfd33b20'
MOUNT = "./sandbox/clockbot.yaml:/sandbox/clockbot.yaml:ro"


def _h(o) -> str:
    return hashlib.sha256(json.dumps(o, sort_keys=True).encode()).hexdigest()[:16]


@pytest.fixture(scope="module")
def compose():
    return yaml.safe_load((REPO / "docker-compose.yml").read_text(encoding="utf-8"))


def test_compose_runs_the_launcher_with_clockbot_profile_defaulting_to_the_sandbox_file(compose):
    # train5: part 7's agent starts only on a profile-mode ops API, so a plain `docker compose up` must load the file;
    # legacy stays reachable as CLOCKBOT_PROFILE=legacy until part 2's legacy lane removes it
    o = compose["services"]["opsapi"]
    assert o["command"] == ["python", "-m", "sandbox.demo.opsapi"]
    assert o["environment"]["CLOCKBOT_PROFILE"] == "${CLOCKBOT_PROFILE:-/sandbox/clockbot.yaml}"
    assert MOUNT in o["volumes"]


def test_the_compose_default_names_a_file_in_the_tree_that_the_loader_loads(compose):
    from clockbot.profile import load

    o = compose["services"]["opsapi"]
    value = o["environment"]["CLOCKBOT_PROFILE"]
    assert value.startswith("${CLOCKBOT_PROFILE:-") and value.endswith("}"), value
    default = value[len("${CLOCKBOT_PROFILE:-"):-1]
    assert default not in ("", "legacy"), f"the compose default is {default!r}, not a setup file"
    mounts = {v.split(":")[1]: v.split(":")[0] for v in o["volumes"] if v.startswith("./")}
    assert default in mounts, f"{default} is not mounted into the opsapi container"
    host = REPO / mounts[default]
    assert host.is_file(), f"{mounts[default]} is not in the tree"
    profile = load(host)
    assert profile.services, "the default setup file loads with services"


def test_compose_passes_clockbot_profile_shadow_through_empty_by_default(compose):
    env = compose["services"]["opsapi"]["environment"]
    assert env["CLOCKBOT_PROFILE_SHADOW"] == "${CLOCKBOT_PROFILE_SHADOW:-}", "unset on the host = shadow mode off"


def test_compose_changed_nothing_else(compose):
    assert {k: _h(v) for k, v in compose["services"].items() if k != "opsapi"} == BASE
    assert _h({k: v for k, v in compose.items() if k != "services"}) == BASE_TOP
    o = dict(compose["services"]["opsapi"])
    o.pop("command")
    o["environment"] = {k: v for k, v in o["environment"].items() if k not in ("CLOCKBOT_PROFILE", "CLOCKBOT_PROFILE_SHADOW")}
    o["volumes"] = [v for v in o["volumes"] if v != MOUNT]
    assert _h(o) == BASE_OPSAPI_REST


# ---- the launcher -------------------------------------------------------------------------------------------
def test_launcher_in_legacy_mode_builds_todays_app_with_no_drivers_or_readings():
    from sandbox.demo import opsapi as launcher
    seen = []
    launcher.build({"CLOCKBOT_PROFILE": "legacy"}, create=lambda **kw: seen.append(kw) or "app")
    launcher.build({}, create=lambda **kw: seen.append(kw) or "app")
    # what compose passes when the host leaves CLOCKBOT_PROFILE_SHADOW unset: an empty value, shadow mode off
    launcher.build({"CLOCKBOT_PROFILE": "legacy", "CLOCKBOT_PROFILE_SHADOW": ""}, create=lambda **kw: seen.append(kw) or "app")
    assert seen == [{}, {}, {}]


@pytest.mark.parametrize("var", ["CLOCKBOT_PROFILE", "CLOCKBOT_PROFILE_SHADOW"])
def test_launcher_with_the_sandbox_file_builds_demo_and_docker_drivers_and_a_readings_source(var):
    from clockbot.drivers.docker import DockerDriver
    from clockbot.readings import ReadingsSource
    from sandbox.demo import opsapi as launcher
    from sandbox.demo.driver import Driver as DemoDriver
    seen = {}
    env = {var: str(REPO / "sandbox" / "clockbot.yaml"), "PLATFORM_KEY": "k" * 12, "DOCKER_URL": "http://dock:2375"}
    if var == "CLOCKBOT_PROFILE_SHADOW":
        env["CLOCKBOT_PROFILE"] = "legacy"
    launcher.build(env, http=httpx.AsyncClient(), create=lambda **kw: seen.update(kw) or "app")
    assert set(seen["drivers"]) == {"demo", "docker"}
    assert isinstance(seen["drivers"]["demo"], DemoDriver) and isinstance(seen["drivers"]["docker"], DockerDriver)
    assert isinstance(seen["readings"], ReadingsSource)


def test_launcher_starts_the_real_app_on_the_sandbox_file(monkeypatch, tmp_path):
    from sandbox.demo import opsapi as launcher
    path = str(REPO / "sandbox" / "clockbot.yaml")
    monkeypatch.setenv("CLOCKBOT_PROFILE", path)
    monkeypatch.delenv("CLOCKBOT_PROFILE_SHADOW", raising=False)
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "data"))
    app = launcher.build({"CLOCKBOT_PROFILE": path, "PLATFORM_KEY": "k" * 12}, http=httpx.AsyncClient())
    assert app.state.profile.app.name == "shop" and set(app.state.drivers) == {"shop", "shop-blue", "shop-green"}


def test_launcher_refuses_a_broken_file_with_exit_2_and_its_reasons(tmp_path, capsys):
    from sandbox.demo import opsapi as launcher
    bad = tmp_path / "clockbot.yaml"
    bad.write_text("version: 1\nnope: 1\n", encoding="utf-8")
    assert launcher.main({"CLOCKBOT_PROFILE": str(bad)}) == 2
    assert "nope" in capsys.readouterr().err


# ---- shadow mode ----------------------------------------------------------------------------------------------
SHADOW_FILE = """version: 1
app: {name: shadowed}
services:
  shop-blue: {platform: {kind: docker, project: p, service: shop-blue}, health: "http://shop-blue:8000/h", stateless: true}
  shop-green: {platform: {kind: docker, project: p, service: shop-green}, health: "http://shop-green:8000/h", stateless: true}
actions:
  restart_service: {verb: restart, targets: [shop-blue, shop-green], when: [{reading: "{service}.up", op: "==", value: 0}], mode: auto, budget: 2/h}
alerts:
  sources: [{id: am, kind: alertmanager, secret_env: SHADOW_AM, service_label: service}]
"""


@pytest.fixture
def shadow_rig(tmp_path, monkeypatch):
    f = tmp_path / "shadow" / "clockbot.yaml"
    f.parent.mkdir()
    f.write_text(SHADOW_FILE, encoding="utf-8")
    monkeypatch.setenv("CLOCKBOT_PROFILE", "legacy")
    monkeypatch.setenv("CLOCKBOT_PROFILE_SHADOW", str(f))
    clock = Clock()
    src = Src47(clock)
    driver = Drv()
    for c in ("shop-blue", "shop-green"):
        for k, v in {"up": 1, "latency_s": 0.1, "starts_10m": 0, "oom": 0, "memory_ratio": 0.3}.items():
            src.set(f"{c}.{k}", v)
        driver.states[c] = {}
    s = config.Settings(data_dir=tmp_path / "data", log_root=tmp_path / "logs", agent_key="agent-test-key",
                        approval_token="approve-test-token", harness_key="h", webhook_token="hook-test-token",
                        project="p")
    app = opsapp.create_app(s, http=httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(503))),
                            clock=clock, drivers={"docker": driver}, readings=src)
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://opsapi")
    return app, client, src, driver, s.data_dir / shadow_mod.SHADOW_FILE


def _lines(path):
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


async def test_shadow_logs_one_line_per_decision_with_both_verdicts_and_both_check_lists(shadow_rig):
    app, client, src, driver, out = shadow_rig
    r = await client.post("/v1/check/restart_service", json={"params": {"service": "shop-blue"}}, headers=AGENT)
    assert r.status_code == 200
    [line] = _lines(out)
    assert line["op"] == "restart_service" and line["params"] == {"service": "shop-blue"}
    assert line["legacy_would_run"] is r.json()["would_run"]
    assert [c["name"] for c in line["legacy_checks"]] == [c["name"] for c in r.json()["checks"]]
    assert {c["name"] for c in line["file_checks"]} >= {"runbook_allows", "when shop-blue.up == 0", "budget"}
    assert line["file_action"] == "restart_service" and "agree" in line


async def test_known_bad_shadow_never_lets_the_file_decide(shadow_rig):
    """The file would run (alert on shop-blue, its `when` line met); legacy says no (its telemetry is down). The op
    is refused by legacy, no driver step is ever built, and the line shows the two verdicts apart."""
    app, client, src, driver, out = shadow_rig
    await client.post("/v1/alerts/webhook", headers={"Authorization": "Bearer hook-test-token"}, json={"alerts": [{
        "status": "firing", "fingerprint": "f1", "labels": {"alertname": "ShopMemoryHigh", "service": "shop-blue"}}]})
    src.set("shop-blue.up", 0)
    r = await client.post("/v1/ops/restart_service", headers=AGENT, json={
        "params": {"service": "shop-blue"}, "incident_id": "inc-sh-1", "idempotency_key": "idem-shadow-0001"})
    assert r.status_code == 409 and r.json()["reason"] == "precondition_not_met"
    assert driver.step_calls == []
    line = _lines(out)[-1]
    assert (line["legacy_would_run"], line["file_would_run"], line["agree"]) == (False, True, False), line
    entries = (await client.get("/v1/oplog")).json()["entries"]
    assert not [e for e in entries if e["kind"] == "job_started"]
    assert not [e for e in entries if e["kind"] == "parity"], "the job log the grader reads is untouched"


async def test_shadow_logs_a_line_when_the_file_has_no_such_op(shadow_rig):
    app, client, src, driver, out = shadow_rig
    r = await client.post("/v1/check/set_flag", json={"params": {"name": "degraded_mode", "value": "on"}}, headers=AGENT)
    assert r.status_code == 200
    line = _lines(out)[-1]
    assert line["op"] == "set_flag" and line["file_would_run"] is False and line["note"].startswith("the setup file has no")


async def test_shadow_writes_an_error_line_and_legacy_still_answers_when_the_file_side_breaks(shadow_rig, monkeypatch):
    app, client, src, driver, out = shadow_rig
    from clockbot.opsapi import registry as reg

    async def boom(*a, **k):
        raise RuntimeError("the file side broke")
    monkeypatch.setattr(reg.Registry, "prepare", boom)
    r = await client.post("/v1/check/restart_service", json={"params": {"service": "shop-blue"}}, headers=AGENT)
    assert r.status_code == 200 and "would_run" in r.json()
    line = _lines(out)[-1]
    assert line["error"] == "RuntimeError" and line["file_would_run"] is None and line["agree"] is False


def test_shadow_without_a_readings_source_refuses_to_start(tmp_path, monkeypatch):
    f = tmp_path / "s.yaml"
    f.write_text(SHADOW_FILE, encoding="utf-8")
    monkeypatch.setenv("CLOCKBOT_PROFILE", "legacy")
    monkeypatch.setenv("CLOCKBOT_PROFILE_SHADOW", str(f))
    with pytest.raises(ProfileError) as e:
        opsapp.create_app(config.Settings(data_dir=tmp_path / "d"), http=httpx.AsyncClient(), drivers={"docker": Drv()})
    assert "shadow mode" in str(e.value) and "readings source" in str(e.value)
