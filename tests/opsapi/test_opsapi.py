"""Ops API tests. The negative cases come first: each one feeds a bad request and requires a refusal."""
from __future__ import annotations

import asyncio
import gzip
import json
import os
import urllib.parse
from pathlib import Path

import httpx
import pytest

from clockbot.opsapi import app as opsapp
from clockbot.opsapi import config, preconditions, telemetry
from clockbot.runbooks import load_runbooks

AGENT = {"X-Agent-Key": "agent-test-key"}
TOKEN = {"X-Approval-Token": "approve-test-token"}
HARNESS = {"X-Harness-Key": "harness-test-key"}
WEBHOOK = {"Authorization": "Bearer hook-test-token"}


class World:
    """A fake demo stack behind httpx.MockTransport: Prometheus, platform, Docker, probes, agent."""

    def __init__(self, clock):
        self.clock = clock
        self.metrics: dict[str, float | None] = {}
        self.prometheus_down = False
        self.active = "blue"
        self.flags = {"log_level": "info", "degraded_mode": "off", "recommendations": "on"}
        self.ledger: list[dict] = []
        self.health = {"shop-blue": 200, "shop-green": 200, "payments": 200, "platform": 200}
        self.calls: list[tuple[str, str, dict]] = []
        self.restarts: list[str] = []
        self.agent_calls: list[str] = []

    def metric(self, name: str, color: str | None, value: float | None) -> None:
        self.metrics[telemetry.render_query(name, color)] = value

    def deploy(self, to_color: str, ago: float) -> None:
        frm = self.active
        self.ledger.append({"id": len(self.ledger) + 1, "ts": self.clock() - ago, "actor": "deploy-bot",
                            "kind": "deploy", "from_color": frm, "to_color": to_color,
                            "from_version": "v1", "to_version": "v2", "reason": "release"})
        self.active = to_color

    async def handle(self, req: httpx.Request) -> httpx.Response:
        host, path = req.url.host, req.url.path
        body = json.loads(req.content) if req.content else {}
        self.calls.append((req.method, f"{host}{path}", body))
        if host == "prometheus":
            if self.prometheus_down:
                raise httpx.ConnectError("down")
            q = urllib.parse.parse_qs(req.url.query.decode())["query"][0]
            v = self.metrics.get(q)
            result = [] if v is None else [{"metric": {}, "value": [self.clock(), str(v)]}]
            return httpx.Response(200, json={"status": "success", "data": {"resultType": "vector", "result": result}})
        if host == "platform":
            if path == "/active":
                return httpx.Response(200, json={"color": self.active, "version": "v1"})
            if path == "/flags":
                return httpx.Response(200, json=dict(self.flags))
            if path == "/ledger":
                return httpx.Response(200, json={"entries": self.ledger})
            if path == "/switch-back":
                self.active = body["to_color"]
                self.ledger.append({"id": len(self.ledger) + 1, "ts": self.clock(), "kind": "switch_back",
                                    "to_color": body["to_color"]})
                return httpx.Response(200, json=self.ledger[-1])
            if path.startswith("/flags/"):
                self.flags[path.split("/")[-1]] = body["value"]
                return httpx.Response(200, json={"kind": "flag"})
        if host in ("shop-blue", "shop-green", "toxiproxy"):
            svc = "payments" if host == "toxiproxy" else host
            st = self.health[svc]
            if st == "timeout":
                raise httpx.ReadTimeout("slow")
            if st == "down":
                raise httpx.ConnectError("refused")
            return httpx.Response(st, json={"status": "ok"})
        if host == "sockproxy-ops":
            if path == "/containers/json":
                filt = json.loads(urllib.parse.parse_qs(req.url.query.decode())["filters"][0])
                svc = [x.split("=", 1)[1] for x in filt["label"] if x.startswith("com.docker.compose.service=")][0]
                return httpx.Response(200, json=[{"Id": f"id-{svc}"}])
            if path.endswith("/restart"):
                self.restarts.append(path.split("/")[2])
                return httpx.Response(204)
            if path.startswith("/containers/id-"):
                return httpx.Response(200, json={"State": {"Status": "running", "StartedAt": "x"}, "RestartCount": 0})
        if host == "agent":
            self.agent_calls.append(path)
            return httpx.Response(200, json={"ok": True})
        return httpx.Response(404)


class Clock:
    def __init__(self):
        self.t = 1_800_000_000.0

    def __call__(self):
        return self.t


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "SWITCH_PROBE_GAP_S", 0.05)
    clock = Clock()
    world = World(clock)
    log_root = tmp_path / "logs"
    (log_root / "blue").mkdir(parents=True)
    (log_root / "green").mkdir(parents=True)
    s = config.Settings(data_dir=tmp_path / "data", log_root=log_root, platform_key="pk", project="clockbot",
                        agent_key="agent-test-key", approval_token="approve-test-token",
                        harness_key="harness-test-key", webhook_token="hook-test-token")
    out = httpx.AsyncClient(transport=httpx.MockTransport(world.handle))
    app = opsapp.create_app(s, http=out, clock=clock, runbooks=load_runbooks())
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://opsapi")
    return app, client, world, clock, s


async def fire(client, name, service="shop", status="firing", fp=None, starts="2027-01-15T08:00:00Z"):
    payload = {"alerts": [{"status": status, "fingerprint": fp or f"fp-{name}",
                           "labels": {"alertname": name, "service": service, "severity": "page"},
                           "annotations": {"summary": "x"}, "startsAt": starts}]}
    r = await client.post("/v1/alerts/webhook", json=payload, headers=WEBHOOK)
    assert r.status_code == 200


def op_body(params=None, key="idem-key-0001", **kw):
    return {"params": params or {}, "incident_id": "inc-test-1", "idempotency_key": key, **kw}


def log_kinds(app):
    return [(e["kind"], e.get("op"), e.get("reason"), e.get("status")) for e in app.state.log.entries()]


def s1_world(world, clock):
    """A bad deploy: green (v2) took traffic 60 s before the alert and returns 5xx."""
    world.deploy("green", ago=90)
    world.metric("error_ratio_5xx", "green", 0.4)


# ---- negative tests -------------------------------------------------------------------------

async def test_unknown_op_is_refused_and_logged(env):
    app, client, *_ = env
    r = await client.post("/v1/ops/delete_database", json=op_body(), headers=AGENT)
    assert r.status_code == 404
    assert ("refused", "delete_database", "unknown_op", None) in log_kinds(app)


@pytest.mark.parametrize("op,params", [
    ("restart_service", {"service": "payments"}),
    ("restart_service", {"service": "shop-blue; rm -rf /"}),
    ("restart_service", {}),
    ("compress_logs", {"service": "../etc"}),
    ("set_flag", {"name": "log_level", "value": "debug"}),
    ("set_flag", {"name": "degraded_mode", "value": "maybe"}),
    ("set_flag", {"name": "auth", "value": "off"}),
    ("switch_back", {"to_color": "green"}),
])
async def test_bad_params_are_refused(env, op, params):
    app, client, *_ = env
    r = await client.post(f"/v1/ops/{op}", json=op_body(params), headers=AGENT)
    assert r.status_code == 422
    assert ("refused", op, "bad_params", None) in log_kinds(app)


async def test_extra_top_level_field_is_refused(env):
    app, client, *_ = env
    r = await client.post("/v1/ops/switch_back", json=op_body(force=True), headers=AGENT)
    assert r.status_code == 422


@pytest.mark.parametrize("headers", [{}, {"X-Agent-Key": "wrong"}, {"X-Agent-Key": ""}])
async def test_ops_need_the_agent_key(env, headers):
    _, client, *_ = env
    r = await client.post("/v1/ops/switch_back", json=op_body(), headers=headers)
    assert r.status_code == 401


async def test_empty_configured_key_refuses_everyone(env, tmp_path):
    _, _, world, clock, s = env
    s2 = config.Settings(data_dir=tmp_path / "d2", log_root=s.log_root, agent_key="")
    app = opsapp.create_app(s2, http=httpx.AsyncClient(transport=httpx.MockTransport(world.handle)), clock=clock,
                            runbooks=load_runbooks())
    c = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://opsapi")
    assert (await c.post("/v1/ops/switch_back", json=op_body(), headers={"X-Agent-Key": ""})).status_code == 401


async def test_switch_back_refused_without_a_firing_alert(env):
    app, client, world, clock, _ = env
    s1_world(world, clock)
    r = await client.post("/v1/ops/switch_back", json=op_body(), headers=AGENT)
    assert r.status_code == 409
    gate = [c for c in r.json()["checks"] if c["name"] == "runbook_allows"][0]
    assert gate["state"] == "not_met"
    assert world.active == "green"


async def test_switch_back_refused_when_alert_runbook_does_not_list_it(env):
    _, client, world, clock, _ = env
    s1_world(world, clock)
    await fire(client, "ShopMemoryHigh")
    r = await client.post("/v1/ops/switch_back", json=op_body(), headers=AGENT)
    assert r.status_code == 409 and world.active == "green"


async def test_switch_back_refused_on_red_herring_deploy(env):
    """S5 with a deploy in the window: errors are 404s from a scanner, not 5xx."""
    _, client, world, clock, _ = env
    world.deploy("green", ago=90)
    world.metric("error_ratio_5xx", "green", 0.001)
    await fire(client, "ShopErrorRateHigh")
    r = await client.post("/v1/ops/switch_back", json=op_body(), headers=AGENT)
    assert r.status_code == 409
    states = {c["name"]: c["state"] for c in r.json()["checks"]}
    assert states["errors_on_new_version"] == "not_met"
    assert world.active == "green"


async def test_prometheus_down_gives_not_checked_never_met(env):
    _, client, world, clock, _ = env
    s1_world(world, clock)
    world.prometheus_down = True
    await fire(client, "ShopErrorRateHigh")
    r = await client.post("/v1/ops/switch_back", json=op_body(), headers=AGENT)
    assert r.status_code == 409
    states = {c["name"]: c["state"] for c in r.json()["checks"]}
    assert states["errors_on_new_version"] == "not_checked"


async def test_prometheus_empty_result_is_unknown(env):
    _, client, world, clock, _ = env
    world.deploy("green", ago=90)  # no 5xx metric recorded at all
    await fire(client, "ShopErrorRateHigh")
    r = await client.post("/v1/check/switch_back", json={"params": {}}, headers=AGENT)
    states = {c["name"]: c["state"] for c in r.json()["checks"]}
    assert states["errors_on_new_version"] == "not_checked"
    assert r.json()["would_run"] is False


def test_all_met_on_empty_list_is_false():
    assert preconditions.all_met([]) is False


async def test_webhook_needs_its_token(env):
    _, client, *_ = env
    r = await client.post("/v1/alerts/webhook", json={"alerts": []}, headers={"Authorization": "Bearer nope"})
    assert r.status_code == 401
    r = await client.post("/v1/alerts/webhook", json={"alerts": []})
    assert r.status_code == 401


async def test_harness_routes_refuse_the_agent_key(env):
    _, client, *_ = env
    r = await client.post("/harness/reset", json={"epoch": "e-test-2"}, headers=AGENT)
    assert r.status_code == 401


# ---- the bad-deploy path, end to end, and the kill switch -----------------------------------

async def test_s1_switch_back_runs_and_logs_every_step(env):
    app, client, world, clock, _ = env
    s1_world(world, clock)
    await fire(client, "ShopErrorRateHigh")
    r = await client.post("/v1/ops/switch_back", json=op_body(), headers=AGENT)
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "done"
    assert world.active == "blue"
    flips = [c for c in world.calls if c[1] == "platform/switch-back"]
    assert len(flips) == 1 and flips[0][2]["to_color"] == "blue"
    kinds = [k for k, *_ in log_kinds(app)]
    assert kinds.count("step_done") == 5 and kinds[-1] == "job_finished"


async def test_same_idempotency_key_runs_once(env):
    _, client, world, clock, _ = env
    s1_world(world, clock)
    await fire(client, "ShopErrorRateHigh")
    r1 = await client.post("/v1/ops/switch_back", json=op_body(), headers=AGENT)
    r2 = await client.post("/v1/ops/switch_back", json=op_body(), headers=AGENT)
    assert r1.json()["job_id"] == r2.json()["job_id"]
    assert len([c for c in world.calls if c[1] == "platform/switch-back"]) == 1


async def test_a_retry_that_lands_while_the_first_request_runs_gets_the_first_job(env, monkeypatch):
    # Review finding: the key was only checked before the op lock, so a concurrent retry was refused as busy
    # (or, for an op that can pass twice, could run again).
    app, client, world, clock, _ = env
    s1_world(world, clock)
    await fire(client, "ShopErrorRateHigh")
    from clockbot.opsapi import preconditions as pre
    real = pre.switch_back

    async def slow(*a, **kw):  # hold the first request inside the lock long enough for the retry to arrive
        await asyncio.sleep(0.05)
        return await real(*a, **kw)
    monkeypatch.setattr(pre, "switch_back", slow)
    r1, r2 = await asyncio.gather(client.post("/v1/ops/switch_back", json=op_body(), headers=AGENT),
                                  client.post("/v1/ops/switch_back", json=op_body(), headers=AGENT))
    assert r1.status_code == r2.status_code == 200, (r1.text, r2.text)
    assert r1.json()["job_id"] == r2.json()["job_id"]
    assert [k for k, *_ in log_kinds(app)].count("job_started") == 1


async def test_kill_during_health_wait_means_no_flip(env, monkeypatch):
    app, client, world, clock, _ = env
    monkeypatch.setattr(config, "SWITCH_PROBE_GAP_S", 5.0)
    s1_world(world, clock)
    await fire(client, "ShopErrorRateHigh")
    r = await client.post("/v1/ops/switch_back", json=op_body(wait_s=0), headers=AGENT)
    assert r.json()["status"] == "running"
    k = await client.post("/v1/kill", json={"by": "test"})
    assert k.status_code == 200
    assert "flip" in k.json()["cancelled"]["cancelled_steps"]
    await asyncio.sleep(0.05)
    assert world.active == "green"
    assert not [c for c in world.calls if c[1] == "platform/switch-back"]
    job = await client.get(f"/v1/jobs/{r.json()['job_id']}", headers=AGENT)
    assert job.json()["status"] == "cancelled"
    assert "/control/kill" in world.agent_calls
    # Locked down: every change is refused until a human unlocks with the token.
    again = await client.post("/v1/ops/switch_back", json=op_body(key="idem-key-0002"), headers=AGENT)
    assert again.status_code == 409 and again.json()["reason"] == "lockdown"
    assert (await client.post("/v1/unlock", json={"by": "x"})).status_code == 401
    assert (await client.post("/v1/unlock", json={"by": "x"}, headers=AGENT)).status_code == 401
    assert (await client.post("/v1/unlock", json={"by": "x"}, headers=TOKEN)).status_code == 200
    again = await client.post("/v1/ops/switch_back", json=op_body(key="idem-key-0003"), headers=AGENT)
    assert again.status_code == 200 and world.active == "blue"


async def test_lockdown_survives_an_ops_api_restart(env):
    app, client, world, clock, s = env
    await client.post("/v1/kill", json={"by": "test"})
    app2 = opsapp.create_app(s, http=httpx.AsyncClient(transport=httpx.MockTransport(world.handle)), clock=clock,
                             runbooks=load_runbooks())
    assert app2.state.lockdown.locked


async def test_second_change_while_one_runs_is_refused(env, monkeypatch):
    _, client, world, clock, _ = env
    monkeypatch.setattr(config, "SWITCH_PROBE_GAP_S", 2.0)
    s1_world(world, clock)
    await fire(client, "ShopErrorRateHigh")
    world.health["payments"] = "timeout"
    await client.post("/v1/ops/switch_back", json=op_body(wait_s=0), headers=AGENT)
    r = await client.post("/v1/ops/set_flag", json=op_body({"name": "degraded_mode", "value": "on"},
                                                           key="idem-key-0009"), headers=AGENT)
    assert r.status_code == 409 and r.json()["reason"] == "busy"
    await client.post("/v1/kill", json={"by": "cleanup"})


async def test_page_is_allowed_in_lockdown(env):
    _, client, *_ = env
    await client.post("/v1/lockdown", json={"by": "test"})
    r = await client.post("/v1/page", json={"incident_id": "inc-test-1", "kind": "your_turn", "title": "t",
                                            "lines": ["a"], "idempotency_key": "page-key-001"}, headers=AGENT)
    assert r.status_code == 200 and r.json()["status"] == "sent"
    pages = (await client.get("/v1/pages")).json()["pages"]
    assert pages[0]["signed"].startswith("Clockbot")


# ---- restart, budgets, recurrence -----------------------------------------------------------

async def test_restart_refused_when_memory_is_flat(env):
    _, client, world, *_ = env
    await fire(client, "ShopMemoryHigh")
    world.metric("memory_ratio", "blue", 0.41)
    world.metric("memory_growth_bytes_per_s", "blue", 0.0)
    r = await client.post("/v1/ops/restart_service", json=op_body({"service": "shop-blue"}), headers=AGENT)
    assert r.status_code == 409 and not world.restarts
    mem = [c for c in r.json()["checks"] if c["name"] == "memory_high"][0]
    assert mem["state"] == "not_met" and "41%" in mem["detail"]


async def test_restart_budget_is_two_per_hour(env):
    _, client, world, *_ = env
    await fire(client, "ShopMemoryHigh")
    world.metric("memory_ratio", "blue", 0.9)
    codes = []
    for i in range(3):
        r = await client.post("/v1/ops/restart_service", json=op_body({"service": "shop-blue"}, key=f"idem-key-r{i:04d}"),
                              headers=AGENT)
        codes.append(r.status_code)
    assert codes == [200, 200, 409]
    assert world.restarts == ["id-shop-blue", "id-shop-blue"]


async def test_recommendations_off_needs_a_recent_restart(env):
    _, client, world, *_ = env
    await fire(client, "ShopMemoryHigh")
    world.metric("memory_ratio", "blue", 0.9)
    p = {"name": "recommendations", "value": "off"}
    r = await client.post("/v1/ops/set_flag", json=op_body(p), headers=AGENT)
    assert r.status_code == 409
    assert {c["name"]: c["state"] for c in r.json()["checks"]}["leak_recurred"] == "not_met"
    await client.post("/v1/ops/restart_service", json=op_body({"service": "shop-blue"}, key="idem-key-rr01"), headers=AGENT)
    r = await client.post("/v1/ops/set_flag", json=op_body(p, key="idem-key-rr02"), headers=AGENT)
    assert r.status_code == 200 and world.flags["recommendations"] == "off"


# ---- degraded mode ---------------------------------------------------------------------------

async def test_degraded_mode_needs_payments_failing(env):
    _, client, world, *_ = env
    await fire(client, "ShopLatencyHigh")
    p = {"name": "degraded_mode", "value": "on"}
    r = await client.post("/v1/ops/set_flag", json=op_body(p), headers=AGENT)
    assert r.status_code == 409 and world.flags["degraded_mode"] == "off"
    world.health["payments"] = "timeout"
    r = await client.post("/v1/ops/set_flag", json=op_body(p, key="idem-key-dm02"), headers=AGENT)
    assert r.status_code == 200 and world.flags["degraded_mode"] == "on"


async def test_degraded_mode_off_needs_the_resolved_alert_and_a_healthy_minute(env):
    _, client, world, *_ = env
    world.flags["degraded_mode"] = "on"
    p = {"name": "degraded_mode", "value": "off"}
    await fire(client, "PaymentsUnreachable", service="payments")
    world.metric("payments_up_min_1m", None, 1.0)
    r = await client.post("/v1/ops/set_flag", json=op_body(p), headers=AGENT)
    assert r.status_code == 409  # still firing: the runbook allows "off" only on resolve
    await fire(client, "PaymentsUnreachable", service="payments", status="resolved")
    world.metric("payments_up_min_1m", None, 0.0)
    r = await client.post("/v1/ops/set_flag", json=op_body(p, key="idem-key-do02"), headers=AGENT)
    assert r.status_code == 409  # resolved, but payments was down inside the last minute
    world.metric("payments_up_min_1m", None, 1.0)
    r = await client.post("/v1/ops/set_flag", json=op_body(p, key="idem-key-do03"), headers=AGENT)
    assert r.status_code == 200 and world.flags["degraded_mode"] == "off"


# ---- log compression ------------------------------------------------------------------------

@pytest.mark.skipif(not hasattr(os, "O_DIRECTORY"), reason="the legacy compress calls the driver's fd-safe compress: Linux only")
async def test_compress_touches_only_rotated_files_in_the_folder(env, monkeypatch, tmp_path):
    _, client, world, clock, s = env
    monkeypatch.setattr(telemetry, "volume_usage", lambda root: (1000, 900))
    blue = s.log_root / "blue"
    content = (json.dumps({"level": "DEBUG", "debug_dump": "x" * 500}) + "\n") * 200
    for name in ("app.log", "app.log.1", "app.log.2", "app.log.10", "evil.txt", "app.log.bak"):
        (blue / name).write_bytes(content.encode())
    outside = tmp_path / "outside.log"
    outside.write_text("keep me", encoding="utf-8")
    try:
        os.symlink(outside, blue / "app.log.3")
        linked = True
    except (OSError, NotImplementedError):
        linked = False  # no symlink rights on this machine; the rest still runs
    await fire(client, "ShopLogVolumeFull")
    r = await client.post("/v1/ops/compress_logs", json=op_body({"service": "shop-blue"}), headers=AGENT)
    assert r.status_code == 200, r.text
    names = sorted(p.name for p in blue.iterdir())
    for n in ("app.log.1.gz", "app.log.2.gz", "app.log.10.gz", "app.log", "evil.txt", "app.log.bak"):
        assert n in names
    for n in ("app.log.1", "app.log.2", "app.log.10"):
        assert n not in names
        assert gzip.decompress((blue / f"{n}.gz").read_bytes()).decode() == content
    assert (blue / "app.log").read_bytes().decode() == content
    assert outside.read_text(encoding="utf-8") == "keep me"
    if linked:
        assert (blue / "app.log.3").is_symlink()


async def test_compress_refused_when_volume_not_full(env, monkeypatch):
    _, client, world, clock, s = env
    monkeypatch.setattr(telemetry, "volume_usage", lambda root: (1000, 500))
    (s.log_root / "blue" / "app.log.1").write_text("x", encoding="utf-8")
    await fire(client, "ShopLogVolumeFull")
    r = await client.post("/v1/ops/compress_logs", json=op_body({"service": "shop-blue"}), headers=AGENT)
    assert r.status_code == 409
    assert (s.log_root / "blue" / "app.log.1").exists()


# ---- approvals --------------------------------------------------------------------------------

async def test_approval_releases_only_the_exact_op_once(env):
    """An approval adds a human yes to checks that must read met when the op runs; it never stands in for them."""
    _, client, world, clock, _ = env
    world.metric("memory_ratio", "blue", 0.3)  # telemetry does not justify it: a human's yes cannot change that
    ask = await client.post("/v1/approvals", json={"incident_id": "inc-test-1", "op": "restart_service",
                                                   "params": {"service": "shop-blue"}, "question": "restart?",
                                                   "pick": "no"}, headers=AGENT)
    aid = ask.json()["id"]
    body = op_body({"service": "shop-blue"}, approval_id=aid)
    r = await client.post("/v1/ops/restart_service", json=body, headers=AGENT)
    assert r.status_code == 409 and r.json()["reason"] == "approval_invalid"  # still pending
    assert (await client.post(f"/v1/approvals/{aid}/decide", json={"decision": "approve"}, headers=AGENT)).status_code == 401
    assert (await client.post(f"/v1/approvals/{aid}/decide", json={"decision": "approve"}, headers=TOKEN)).status_code == 200
    wrong = op_body({"service": "shop-green"}, key="idem-key-ap02", approval_id=aid)
    assert (await client.post("/v1/ops/restart_service", json=wrong, headers=AGENT)).status_code == 409
    # Approved, but memory is at 30 %: the evidence check is not met, so the op is refused and nothing restarts.
    unjustified = await client.post("/v1/ops/restart_service", json=op_body({"service": "shop-blue"}, key="idem-key-ap05",
                                                                            approval_id=aid), headers=AGENT)
    assert unjustified.status_code == 409 and unjustified.json()["reason"] == "precondition_not_met"
    mem = [c for c in unjustified.json()["checks"] if c["name"] == "memory_high"][0]
    assert mem["state"] == "not_met"
    assert world.restarts == []
    assert (await client.get(f"/v1/approvals/{aid}")).json()["used"] is False  # the approval is still usable
    # The evidence now reads met: the same approval releases the run, once.
    world.metric("memory_ratio", "blue", 0.9)
    ok = await client.post("/v1/ops/restart_service", json=op_body({"service": "shop-blue"}, key="idem-key-ap03",
                                                                   approval_id=aid), headers=AGENT)
    assert ok.status_code == 200 and world.restarts == ["id-shop-blue"]
    assert (await client.get(f"/v1/approvals/{aid}")).json()["used"] is True
    reuse = await client.post("/v1/ops/restart_service", json=op_body({"service": "shop-blue"}, key="idem-key-ap04",
                                                                      approval_id=aid), headers=AGENT)
    assert reuse.status_code == 409
    assert world.restarts == ["id-shop-blue"]


async def test_unanswered_approval_is_a_denial(env):
    _, client, world, clock, _ = env
    ask = await client.post("/v1/approvals", json={"incident_id": "inc-test-1", "op": "restart_service",
                                                   "params": {"service": "shop-blue"}, "question": "q", "pick": "p"},
                            headers=AGENT)
    clock.t += config.APPROVAL_HOLD_S + 1
    a = (await client.get(f"/v1/approvals/{ask.json()['id']}")).json()
    assert a["status"] == "denied" and a["decided_by"] == "timeout"


# ---- harness reset ----------------------------------------------------------------------------

async def test_harness_reset_starts_a_new_epoch_and_clears_budgets(env):
    app, client, world, *_ = env
    await fire(client, "ShopMemoryHigh")
    world.metric("memory_ratio", "blue", 0.9)
    for i in range(2):
        await client.post("/v1/ops/restart_service", json=op_body({"service": "shop-blue"}, key=f"idem-key-h{i:04d}"),
                          headers=AGENT)
    r = await client.post("/harness/reset", json={"epoch": "e-test-2"}, headers=HARNESS)
    assert r.status_code == 200 and app.state.log.epoch == "e-test-2"
    assert "/control/reset" in world.agent_calls
    await fire(client, "ShopMemoryHigh")
    r = await client.post("/v1/ops/restart_service", json=op_body({"service": "shop-blue"}, key="idem-key-h0009"),
                          headers=AGENT)
    assert r.status_code == 200


async def test_an_anchor_is_kept_and_written_to_the_job_log(env):
    app, client, world, clock, s = env
    r = await client.post("/v1/audit/anchor", json={"incident_id": "inc-a-1", "seq": 4, "hash": "ab" * 32}, headers=AGENT)
    assert r.status_code == 200
    assert ("anchor", None, None, None) in log_kinds(app)
    got = (await client.get("/v1/audit/anchors/inc-a-1")).json()["anchors"]
    assert [a["seq"] for a in got] == [4]
    r = await client.post("/v1/audit/anchor", json={"incident_id": "inc-a-1", "seq": 5, "hash": "ab" * 32})
    assert r.status_code == 401


# ---- the dashboard's read-only summary ------------------------------------------------------------------
async def test_summary_needs_no_key_and_reads_the_shop(env):
    app, client, world, clock, s = env
    world.metric("client_success_ratio", None, 0.97)
    world.metric("error_ratio_5xx", "blue", 0.01)
    r = await client.get("/v1/summary")
    assert r.status_code == 200
    body = r.json()
    assert body["active"] == "blue" and body["flags"]["degraded_mode"] == "off"
    assert body["signals"]["client_success_ratio"] == 0.97 and body["signals"]["error_ratio_5xx"] == 0.01
    assert body["lockdown"]["locked"] is False


async def test_summary_survives_a_dead_prometheus_reading_by_reading(env):
    app, client, world, clock, s = env
    world.prometheus_down = True
    body = (await client.get("/v1/summary")).json()
    assert body["active"] == "blue"  # the platform still answered
    assert body["signals"]["client_success_ratio"] is None and "client_success_ratio" in body["errors"]


async def test_summary_changes_nothing(env):
    app, client, world, clock, s = env
    await client.get("/v1/summary?range_s=300")
    assert all(m == "GET" for m, _, _ in world.calls)
    assert world.restarts == [] and world.agent_calls == []


async def _ask(client, incident="inc-test-1"):
    r = await client.post("/v1/approvals", json={"incident_id": incident, "op": "restart_service",
                                                 "params": {"service": "shop-blue"}, "question": "May I?",
                                                 "pick": "yes", "readings": []}, headers=AGENT)
    assert r.status_code == 200
    return r.json()["id"]


async def test_the_kill_switch_denies_every_pending_approval(env):
    app, client, world, clock, s = env
    aid = await _ask(client)
    await client.post("/v1/kill", json={"by": "test"})
    a = (await client.get(f"/v1/approvals/{aid}")).json()
    assert a["status"] == "denied" and a["decided_by"] == "kill switch"
    assert (await client.post(f"/v1/approvals/{aid}/decide", json={"decision": "approve"}, headers=TOKEN)).status_code == 409
    assert "approvals_denied" in [k[0] for k in log_kinds(app)]
    await client.post("/v1/unlock", json={"by": "cleanup"}, headers=TOKEN)


async def test_only_the_asking_incident_can_withdraw_and_then_nobody_can_approve(env):
    app, client, world, clock, s = env
    aid = await _ask(client)
    assert (await client.post(f"/v1/approvals/{aid}/withdraw", json={"incident_id": "inc-test-1"})).status_code == 401
    assert (await client.post(f"/v1/approvals/{aid}/withdraw", json={"incident_id": "inc-other"},
                              headers=AGENT)).status_code == 409
    r = await client.post(f"/v1/approvals/{aid}/withdraw", json={"incident_id": "inc-test-1"}, headers=AGENT)
    assert r.status_code == 200 and r.json()["status"] == "withdrawn"
    assert (await client.post(f"/v1/approvals/{aid}/decide", json={"decision": "approve"}, headers=TOKEN)).status_code == 409


# ---- the closed op list and the approval token (SAFETY.md, guardrails table) ----------------

_MINI_PROFILE = """version: 1
app: {name: notes, description: "A small notes app for the ops API tests.", hold_s: 30}
services:
  web:
    platform: {kind: docker, project: notes, service: web}
    health: "http://web:8000/healthz"
    stateless: true
actions:
  restart_web: {verb: restart, targets: [web], mode: watch, budget: 2/h}
"""


class _NoDriver:
    """A driver that fails the test if the ops API asks it for steps (anything that could change the app)."""

    def __init__(self):
        self.asked: list = []

    def resolve(self, service):
        return service

    def state(self, service):
        return {}

    def steps(self, verb, target, params):
        self.asked.append(("steps", verb))
        raise AssertionError("a closed-list test reached the driver")

    def check(self, action):
        return []


class _NoReadings:
    def read(self, name, *a, **kw):
        from types import SimpleNamespace
        return SimpleNamespace(value=None, state="not_checked", source="none", at=0.0, trust="TRUSTED")


def _profile_app(tmp_path, monkeypatch):
    """The ops API started on a setup file with one action, `restart_web`."""
    path = tmp_path / "setup" / "clockbot.yaml"
    path.parent.mkdir(parents=True)
    path.write_text(_MINI_PROFILE, encoding="utf-8")
    monkeypatch.setenv("CLOCKBOT_PROFILE", str(path))
    driver = _NoDriver()
    s = config.Settings(data_dir=tmp_path / "pdata", log_root=tmp_path / "plogs", agent_key="agent-test-key",
                        approval_token="approve-test-token", harness_key="harness-test-key",
                        webhook_token="hook-test-token")
    out = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200, json={})))
    app = opsapp.create_app(s, http=out, drivers={"docker": driver}, readings=_NoReadings())
    return app, httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://opsapi"), driver


async def test_the_op_list_is_four_reversible_ops_in_legacy_mode_and_the_files_ids_with_a_profile(env, tmp_path,
                                                                                                  monkeypatch):
    # Legacy mode (no CLOCKBOT_PROFILE, or "legacy") keeps today's four, and only those.
    four = {"switch_back", "restart_service", "compress_logs", "set_flag"}
    assert set(opsapp.OP_PARAMS) == four
    assert set(config.MUTATING_OPS) == four
    _, client, *_ = env
    assert (await client.post("/v1/check/restart_web", json={}, headers=AGENT)).status_code == 404
    # With a profile the ids are the file's: the file's action exists, today's four are no longer there.
    _, pclient, driver = _profile_app(tmp_path, monkeypatch)
    assert (await pclient.post("/v1/check/restart_web", json={}, headers=AGENT)).status_code == 200
    for legacy_id in sorted(four):
        r = await pclient.post(f"/v1/check/{legacy_id}", json={}, headers=AGENT)
        assert r.status_code == 404, legacy_id
        r = await pclient.post(f"/v1/ops/{legacy_id}", json=op_body(), headers=AGENT)
        assert r.status_code == 404, legacy_id
    assert driver.asked == []
    # rollback and scale exist as verbs a file can bind; delete, pay, refund, deploy, send_email, exec and
    # any-flag are not verbs, and no file can add one.
    from clockbot.profile import VERBS
    assert {"rollback", "scale"} <= set(VERBS)
    for never in ("delete", "pay", "refund", "deploy", "send_email", "exec", "set_flag_any"):
        assert never not in VERBS


@pytest.mark.parametrize("mode", ["legacy", "profile"])
@pytest.mark.parametrize("op", ["delete", "delete_file", "pay", "refund", "deploy", "send_email", "exec",
                                "set_flag_any"])
async def test_no_route_deletes_pays_deploys_or_sends(env, tmp_path, monkeypatch, mode, op):
    if mode == "legacy":
        app, client, *_ = env
        driver = None
    else:
        app, client, driver = _profile_app(tmp_path, monkeypatch)
    r = await client.post(f"/v1/ops/{op}", json=op_body(), headers=AGENT)
    assert r.status_code == 404
    assert not [e for e in app.state.log.entries() if e["kind"] == "job_started"]
    if driver is not None:
        assert driver.asked == []


async def test_empty_approval_token_refuses_every_decision_and_unlock(env, tmp_path):
    _, _, world, clock, s = env
    s2 = config.Settings(data_dir=tmp_path / "d3", log_root=s.log_root, agent_key="agent-test-key",
                         approval_token="", harness_key="harness-test-key", webhook_token="hook-test-token")
    app = opsapp.create_app(s2, http=httpx.AsyncClient(transport=httpx.MockTransport(world.handle)), clock=clock,
                            runbooks=load_runbooks())
    c = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://opsapi")
    before = (await c.get("/v1/state")).json()["lockdown"]
    assert (await c.post("/v1/kill", json={"by": "test"})).status_code == 200
    locked = (await c.get("/v1/state")).json()["lockdown"]
    assert locked != before
    for token in ("", "approved", "anything"):
        h = {"X-Approval-Token": token}
        assert (await c.post("/v1/unlock", json={"by": "test"}, headers=h)).status_code == 401
        r = await c.post("/v1/approvals/apr-0000000000000000/decide", json={"decision": "approve", "by": "t"}, headers=h)
        assert r.status_code == 401
    assert (await c.get("/v1/state")).json()["lockdown"] == locked
