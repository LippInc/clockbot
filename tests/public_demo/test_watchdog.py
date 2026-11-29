"""Unit tests for the public demo watchdog."""
from __future__ import annotations

import importlib.util
import sys
from datetime import datetime, timezone
from pathlib import Path

import httpx

GATE_DIR = Path(__file__).resolve().parents[2] / "deploy" / "public-demo" / "gate"


def _load_watchdog():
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
    if "gate.watchdog" not in sys.modules:
        spec = importlib.util.spec_from_file_location("gate.watchdog", GATE_DIR / "watchdog.py")
        mod = importlib.util.module_from_spec(spec)
        sys.modules["gate.watchdog"] = mod
        spec.loader.exec_module(mod)
    return sys.modules["gate.watchdog"]


wd_mod = _load_watchdog()


class FakeStack:
    def __init__(self) -> None:
        self.incidents: list[dict] = []
        self.quiet: bool = True
        self.errors: dict = {}
        self.active_run: str | None = None
        self.resets: int = 0

    def handle(self, req: httpx.Request) -> httpx.Response:
        host, path = req.url.host, req.url.path
        if host == "dashboard" and path == "/api/incidents":
            return httpx.Response(200, json={"mode": "RULES", "incidents": list(self.incidents)})
        if host == "dashboard" and path == "/api/status":
            return httpx.Response(200, json={"errors": dict(self.errors), "headline": {"quiet": self.quiet}})
        if host == "chaos" and path == "/status":
            return httpx.Response(200, json={"active_run": self.active_run})
        if host == "chaos" and path == "/reset":
            self.resets += 1
            self.active_run = None
            self.quiet = True
            self.errors = {}
            return httpx.Response(200, json={"ok": True})
        return httpx.Response(404)


class FakeClock:
    def __init__(self, ts: float) -> None:
        self.now = ts

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def _make_wd(stack: FakeStack, clock: FakeClock):
    st = wd_mod.WatchdogSettings()
    http = httpx.AsyncClient(transport=httpx.MockTransport(stack.handle))
    return wd_mod.Watchdog(st, http, clock=clock)


async def test_watchdog_resets_only_after_20m_idle_and_unhealthy():
    start = datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc).timestamp()
    stack, clk = FakeStack(), FakeClock(start)
    wd = _make_wd(stack, clk)

    # Healthy after 30 minutes -> no reset
    clk.advance(1800)
    assert await wd.step() == "ok"
    assert stack.resets == 0

    # Unhealthy, but incident open -> no reset and refreshes last_open_at
    stack.quiet = False
    stack.incidents = [{"id": "inc-1", "phase": "active", "mode": "RULES"}]
    assert await wd.step() == "open"
    assert stack.resets == 0

    # Incident closes, still unhealthy at +10 min -> not yet 20 min
    stack.incidents = [{"id": "inc-1", "phase": "closed", "mode": "RULES"}]
    clk.advance(600)
    assert await wd.step() == "ok"
    assert stack.resets == 0

    # +10 min more (20 min idle + unhealthy) -> resets
    clk.advance(600)
    assert await wd.step() == "unhealthy_reset"
    assert stack.resets == 1


async def test_watchdog_daily_0400_utc_reset_when_idle():
    t0 = datetime(2026, 12, 1, 3, 50, tzinfo=timezone.utc).timestamp()
    stack, clk = FakeStack(), FakeClock(t0)
    wd = _make_wd(stack, clk)

    assert await wd.step() == "ok"
    assert stack.resets == 0

    # 04:00 UTC, busy -> skipped
    clk.advance(600)
    stack.incidents = [{"id": "inc-1", "phase": "active", "mode": "RULES"}]
    assert await wd.step() == "open"
    assert stack.resets == 0

    # 04:10 UTC, now idle -> runs daily reset once
    clk.advance(600)
    stack.incidents = [{"id": "inc-1", "phase": "closed", "mode": "RULES"}]
    assert await wd.step() == "daily_reset"
    assert stack.resets == 1

    # 04:20 UTC same day -> does not repeat
    clk.advance(600)
    assert await wd.step() == "ok"
    assert stack.resets == 1

    # Next day 04:00 UTC -> runs again
    clk.advance(23 * 3600 + 40 * 60)
    assert await wd.step() == "daily_reset"
    assert stack.resets == 2


async def test_m1_fresh_break_after_20m_idle_is_not_reset():
    # 03:40 UTC -> +20 min hits 04:00 UTC too, exercising both reset rules while active_run is set.
    start = datetime(2026, 12, 1, 3, 40, tzinfo=timezone.utc).timestamp()
    stack, clk = FakeStack(), FakeClock(start)
    wd = _make_wd(stack, clk)

    # 20 minutes idle, then a fresh break 20 s ago (unhealthy, no incident opened yet).
    clk.advance(1180)
    stack.active_run = "r-fresh"
    stack.quiet = False
    clk.advance(20)
    assert await wd.step() == "busy"
    assert stack.resets == 0
