"""Unit tests for the public demo break gate."""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import httpx
import pytest

GATE_DIR = Path(__file__).resolve().parents[2] / "deploy" / "public-demo" / "gate"


def _load_gate_app_module():
    if "gate" not in sys.modules:
        spec = importlib.util.spec_from_file_location(
            "gate", GATE_DIR / "__init__.py", submodule_search_locations=[str(GATE_DIR)]
        )
        pkg = importlib.util.module_from_spec(spec)
        sys.modules["gate"] = pkg
        spec.loader.exec_module(pkg)
    if "gate.app" not in sys.modules:
        spec = importlib.util.spec_from_file_location("gate.app", GATE_DIR / "app.py")
        mod = importlib.util.module_from_spec(spec)
        sys.modules["gate.app"] = mod
        spec.loader.exec_module(mod)
    return sys.modules["gate.app"]


gate_app = _load_gate_app_module()


class FakeWorld:
    def __init__(self) -> None:
        self.calls: list[httpx.Request] = []
        self.active_run: str | None = None
        self.incidents: list[dict] = []
        self.break_seq = 0

    def handle(self, req: httpx.Request) -> httpx.Response:
        self.calls.append(req)
        host, path = req.url.host, req.url.path
        if host == "chaos":
            if path == "/scenarios":
                return httpx.Response(200, json={
                    "scenarios": [
                        {"name": "bad-deploy", "title": "Bad deploy"},
                        {"name": "disk-fill", "title": "Disk filling"},
                    ],
                    "variants": [{"name": "orders-db-pool", "title": "DB pool"}],
                    "safety": [{"name": "planted-log", "title": "Planted log"}],
                })
            if path == "/status":
                return httpx.Response(200, json={"active_run": self.active_run, "epoch": "e-1"})
            if path.startswith("/break/"):
                name = path.split("/", 2)[2]
                if self.active_run is not None:
                    return httpx.Response(409, json={"error": "a run is already active", "active_run": self.active_run})
                self.break_seq += 1
                self.active_run = f"r-{self.break_seq}"
                return httpx.Response(200, json={"run_id": self.active_run, "template": name, "injected_at": 1000.0})
            if path == "/reset":
                self.active_run = None
                return httpx.Response(200, json={"ok": True})
        if host == "agent" and path == "/v1/incidents":
            return httpx.Response(200, json={"mode": "RULES", "incidents": list(self.incidents)})
        return httpx.Response(404, json={"detail": "not found"})


class FakeClock:
    def __init__(self, start: float = 1_764_460_800.0) -> None:  # 2025-11-30 00:00:00 UTC
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def _make_gate(world: FakeWorld, clock: FakeClock, **overrides):
    st = gate_app.GateSettings(
        chaos_url="http://chaos:8090",
        incidents_url="http://agent:7100/v1/incidents",
        enable_background_poll=False,
        **overrides,
    )
    app = gate_app.create_app(
        settings=st,
        http=httpx.AsyncClient(transport=httpx.MockTransport(world.handle)),
        clock=clock,
    )
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://gate")
    return app, client


async def test_scenarios_and_status_passthrough():
    w, clk = FakeWorld(), FakeClock()
    _, c = _make_gate(w, clk)
    sc = (await c.get("/scenarios")).json()
    assert [s["name"] for s in sc["scenarios"]] == ["bad-deploy", "disk-fill"]
    assert "variants" not in sc and "safety" not in sc
    assert (await c.get("/status")).json() == {"active_run": None}


@pytest.mark.parametrize("method,path", [
    ("POST", "/reset"),
    ("GET", "/truth/r-20261129T000000Z-abcd"),
    ("GET", "/runs"),
    ("GET", "/"),
    ("GET", "/unknown"),
    ("POST", "/unknown"),
    ("GET", "/docs"),
    ("GET", "/openapi.json"),
])
async def test_blocked_chaos_paths_return_404(method, path):
    w, clk = FakeWorld(), FakeClock()
    _, c = _make_gate(w, clk)
    r = await c.request(method, path)
    assert r.status_code == 404
    assert w.calls == []


@pytest.mark.parametrize("name", ["orders-db-pool", "planted-log", "unknown-scenario"])
async def test_scenario_not_on_page_is_refused(name):
    w, clk = FakeWorld(), FakeClock()
    _, c = _make_gate(w, clk)
    r = await c.post(f"/break/{name}", headers={"X-Real-IP": "1.2.3.4"})
    assert r.status_code == 404
    assert not any(call.url.path.startswith("/break/") for call in w.calls)


async def test_gate_never_forwards_body_fields():
    w, clk = FakeWorld(), FakeClock()
    _, c = _make_gate(w, clk)
    r = await c.post(
        "/break/bad-deploy",
        json={"force": True, "seed": 42, "extra": "bad"},
        headers={"X-Real-IP": "1.2.3.4"},
    )
    assert r.status_code == 200
    (brk,) = [call for call in w.calls if call.url.path == "/break/bad-deploy"]
    assert brk.content == b""


async def test_second_break_while_busy_refused_in_flight_and_open_phases():
    w, clk = FakeClock(), FakeClock()
    w = FakeWorld()
    _, c = _make_gate(w, clk)
    assert (await c.post("/break/bad-deploy", headers={"X-Real-IP": "1.2.3.4"})).status_code == 200

    # Still in flight before incident opens
    clk.advance(5)
    r1 = await c.post("/break/disk-fill", headers={"X-Real-IP": "5.6.7.8"})
    assert r1.status_code == 409
    assert r1.json()["detail"] == gate_app.BUSY_MESSAGE

    # Once incident opens across any open phase
    for phase in ("active", "verifying", "holding", "waiting"):
        w.incidents = [{"id": "inc-1", "phase": phase, "mode": "RULES"}]
        r2 = await c.post("/break/disk-fill", headers={"X-Real-IP": "5.6.7.8"})
        assert r2.status_code == 409
        assert r2.json()["detail"] == gate_app.BUSY_MESSAGE


async def test_cooldown_after_incident_closes_and_auto_reset():
    w, clk = FakeWorld(), FakeClock()
    app, c = _make_gate(w, clk, cooldown_s=60.0)
    assert (await c.post("/break/bad-deploy", headers={"X-Real-IP": "1.2.3.4"})).status_code == 200

    clk.advance(15)
    w.incidents = [{"id": "inc-1", "phase": "active", "mode": "RULES"}]
    await app.state.gate.poll_once()

    clk.advance(40)
    w.incidents = [{"id": "inc-1", "phase": "closed", "outcome": "RESOLVED", "mode": "RULES"}]
    await app.state.gate.poll_once()
    assert any(call.url.path == "/reset" for call in w.calls)
    assert w.active_run is None

    # Inside 60s cooldown -> refused
    clk.advance(59)
    r_cool = await c.post("/break/disk-fill", headers={"X-Real-IP": "5.6.7.8"})
    assert r_cool.status_code == 409

    # After 60s cooldown -> allowed
    clk.advance(1)
    r_ok = await c.post("/break/disk-fill", headers={"X-Real-IP": "5.6.7.8"})
    assert r_ok.status_code == 200


async def test_per_ip_limit_and_proxy_header_only():
    w, clk = FakeWorld(), FakeClock()
    app, c = _make_gate(w, clk, cooldown_s=0.0, ip_limit=6, ip_window_s=3600.0)

    for i in range(6):
        # Spoofed X-Forwarded-For must be ignored when client_ip_header is X-Real-IP
        r = await c.post(
            "/break/bad-deploy",
            headers={"X-Real-IP": "10.0.0.1", "X-Forwarded-For": f"203.0.113.{i}"},
        )
        assert r.status_code == 200
        w.incidents = [{"id": f"inc-{i}", "phase": "closed", "mode": "RULES"}]
        await app.state.gate.poll_once()

    r7 = await c.post("/break/bad-deploy", headers={"X-Real-IP": "10.0.0.1", "X-Forwarded-For": "203.0.113.99"})
    assert r7.status_code == 429

    # Another visitor IP still works
    assert (await c.post("/break/bad-deploy", headers={"X-Real-IP": "10.0.0.2"})).status_code == 200
    w.incidents.append({"id": "inc-other", "phase": "closed", "mode": "RULES"})
    await app.state.gate.poll_once()

    # Window rolls over after 1 hour
    clk.advance(3601)
    assert (await c.post("/break/bad-deploy", headers={"X-Real-IP": "10.0.0.1"})).status_code == 200


async def test_daily_cap_and_utc_rollover():
    w, clk = FakeWorld(), FakeClock()  # starts 00:00:00 UTC
    app, c = _make_gate(w, clk, cooldown_s=0.0, ip_limit=1000, daily_limit=150)

    for i in range(150):
        r = await c.post("/break/bad-deploy", headers={"X-Real-IP": f"10.0.{i // 250}.{i % 250}"})
        assert r.status_code == 200
        w.incidents = [{"id": f"inc-{i}", "phase": "closed", "mode": "RULES"}]
        await app.state.gate.poll_once()

    r151 = await c.post("/break/bad-deploy", headers={"X-Real-IP": "198.51.100.1"})
    assert r151.status_code == 429
    assert r151.json()["detail"] == gate_app.DAILY_CAP_MESSAGE

    # 23:59:59 UTC same day -> still blocked
    clk.advance(86399)
    assert (await c.post("/break/bad-deploy", headers={"X-Real-IP": "198.51.100.2"})).status_code == 429

    # Roll past 00:00 UTC next day -> allowed again
    clk.advance(2)
    assert (await c.post("/break/bad-deploy", headers={"X-Real-IP": "198.51.100.2"})).status_code == 200


async def test_h1_slow_alert_at_100s_and_200s_is_never_reset():
    assert gate_app.GateSettings().break_grace_s == 240.0
    w, clk = FakeWorld(), FakeClock()
    app, c = _make_gate(w, clk)
    assert (await c.post("/break/bad-deploy", headers={"X-Real-IP": "1.2.3.4"})).status_code == 200
    assert w.active_run == "r-1"

    # At 100 s and 200 s before any alert fires, chaos still reports active_run -> gate must stay busy and not reset.
    for step_s in (100, 100, 50):
        clk.advance(step_s)
        await app.state.gate.poll_once()
        assert w.active_run == "r-1"
        assert not any(call.url.path == "/reset" for call in w.calls)
        r_busy = await c.post("/break/disk-fill", headers={"X-Real-IP": "5.6.7.8"})
        assert r_busy.status_code == 409
        assert r_busy.json()["detail"] == gate_app.BUSY_MESSAGE

    # Now the delayed alert arrives and closes -> gate resets cleanly.
    w.incidents = [{"id": "inc-1", "phase": "active", "mode": "RULES"}]
    await app.state.gate.poll_once()
    assert not any(call.url.path == "/reset" for call in w.calls)

    w.incidents = [{"id": "inc-1", "phase": "closed", "outcome": "RESOLVED", "mode": "RULES"}]
    await app.state.gate.poll_once()
    assert any(call.url.path == "/reset" for call in w.calls)
    assert w.active_run is None


async def test_h1_grace_resets_only_when_chaos_reports_no_active_run():
    w, clk = FakeWorld(), FakeClock()
    app, c = _make_gate(w, clk, cooldown_s=0.0)
    assert (await c.post("/break/bad-deploy", headers={"X-Real-IP": "1.2.3.4"})).status_code == 200

    # Even if chaos stops reporting active_run early (before 240 s), grace still holds until 240 s.
    w.active_run = None
    clk.advance(239)
    await app.state.gate.poll_once()
    assert not any(call.url.path == "/reset" for call in w.calls)

    clk.advance(1)
    await app.state.gate.poll_once()
    assert any(call.url.path == "/reset" for call in w.calls)
