"""Shared pieces of the p2-core tests (no tests here).

`Src47` is a readings source built to map v2 section 4.7, with the semantics of the readings package as built on
lane/p5-5a (3dc110a, `clockbot/readings/ring.py` and `source.py`), which is not on this base yet:
- `read(name)` is sync and answers the newest sample at most 30 s old, else not_checked;
- `async refresh(names, now)` reads the named readings fresh (the values the test set), stamped `now`; those samples
  enter `held` and `read`, never `count`, `value_at` or `tick_times`;
- `held(name, op, value, for_s, now)` answers "MET", "NOT_MET" or "not_checked": a sample at or before the window's
  start must cover it, no gap over two poll periods up to `now`, a proven violation anywhere is NOT_MET;
- `count(name, op, value, start, end) -> (hits, ticks)` over the tick samples stamped in `(start, end]`;
- `value_at(name, t) -> Value | None`: the last tick sample at or before `t`, at most `2 x poll_s` older;
- `tick_times(start, end)`: the ticks in `(start, end]`;
- `async run(stop_event)`: the poll (here: it records that it ran and waits for the stop).
"""
from __future__ import annotations

import asyncio
import operator
from pathlib import Path

import httpx
import pytest

from clockbot.drivers.base import DriverStep
from clockbot.opsapi import app as opsapp
from clockbot.opsapi import config
from clockbot.readings.value import Value

REPO = Path(__file__).resolve().parents[2]
AGENT = {"X-Agent-Key": "agent-test-key"}
TOKEN = {"X-Approval-Token": "approve-test-token"}
T0 = 1_800_000_000.0
POLL = 10.0
OPS = {"==": operator.eq, "!=": operator.ne, "<": operator.lt, "<=": operator.le, ">": operator.gt, ">=": operator.ge}
AM_SECRET = "am-secret-p2-core-0001"


class Clock:
    def __init__(self, t: float = T0):
        self.t = t

    def __call__(self) -> float:
        return self.t


def _num(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


class Src47:
    def __init__(self, clock: Clock):
        self.clock = clock
        self.current: dict[str, tuple] = {}          # name -> (value, state, trust): what a fresh read gives now
        self.whys: dict[str, str] = {}               # name -> the not_checked reason a test planted (kill's why)
        self.samples: dict[str, list[tuple]] = {}    # name -> [(at, Value, tick)]
        self.ticks: set[float] = set()
        self.refreshed: list[list[str]] = []
        self.runs = 0

    # ---- what the test sets ------------------------------------------------------------------------
    def set(self, name: str, value, state: str = "ok", trust: str = "TRUSTED", why: str | None = None) -> None:
        self.current[name] = (value, state, trust)
        if why is None:
            self.whys.pop(name, None)
        else:
            self.whys[name] = why      # set before the sample is recorded, so the sample carries it too
        self._add(name, self.clock.t, tick=True)
        self.ticks.add(self.clock.t)

    def kill(self, name: str, why: str | None = None) -> None:
        """Mark the reading not checked; `why` plants the reason the source said so (e.g. probe.py's `http 500`)."""
        self.set(name, None, "not_checked", why=why)

    def series(self, name: str, points) -> None:
        """Tick samples at `now - ago` for each (ago, value), in place of the reading's earlier samples; the last one
        is the current value."""
        self.samples[name] = []
        for ago, v in points:
            at = self.clock.t - ago
            self.samples.setdefault(name, []).append((at, self._value(name, v, "ok", "TRUSTED", at), True))
            self.ticks.add(at)
        self.samples[name].sort(key=lambda s: s[0])
        self.current[name] = (points[-1][1], "ok", "TRUSTED")

    def _value(self, name, v, state, trust, at) -> Value:
        return Value(value=v if state == "ok" else None, state=state, source="fake", at=at, trust=trust, name=name,
                     why=self.whys.get(name))

    def _add(self, name: str, at: float, tick: bool) -> None:
        v, state, trust = self.current[name]
        self.samples.setdefault(name, []).append((at, self._value(name, v, state, trust, at), tick))
        self.samples[name].sort(key=lambda s: s[0])

    # ---- the 4.7 surface ---------------------------------------------------------------------------
    def read(self, name: str) -> Value:
        now = self.clock()
        pts = self.samples.get(name)
        if not pts:
            return Value(None, "not_checked", "ring", now, "TRUSTED", name, "no samples")
        at, v, _ = pts[-1]
        if now - at > 30.0:
            return Value(None, "not_checked", "fake", now, "TRUSTED", name, "stale")
        return v

    async def refresh(self, names, now: float) -> dict:
        names = list(names)
        self.refreshed.append(names)
        out = {}
        for n in names:
            if n in self.current:
                self._add(n, now, tick=False)
                out[n] = self.samples[n][-1][1]
        return out

    def held(self, name: str, op: str, value, for_s: float, now: float | None = None) -> str:
        now = self.clock() if now is None else now
        start = now - for_s
        pts = [(at, v) for at, v, _ in self.samples.get(name, [])]
        before = [p for p in pts if p[0] <= start]
        if not before:
            return "not_checked"
        span = [before[-1]] + [p for p in pts if p[0] > start]
        times = [at for at, _ in span] + [now]
        if any(b - a > 2 * POLL for a, b in zip(times, times[1:])):
            return "not_checked"
        unknown = False
        for _, v in span:
            if v.state != "ok" or not _num(v.value):
                unknown = True
            elif not OPS[op](v.value, value):
                return "NOT_MET"
        return "not_checked" if unknown else "MET"

    def count(self, name: str, op: str, value, start: float, end: float) -> tuple[int, int]:
        hits = sum(1 for at, v, tick in self.samples.get(name, [])
                   if tick and start < at <= end and v.state == "ok" and _num(v.value) and OPS[op](v.value, value))
        return hits, len(self.tick_times(start, end))

    def value_at(self, name: str, t: float):
        best = None
        for at, v, tick in self.samples.get(name, []):
            if tick and at <= t:
                best = (at, v)
        if best is None or t - best[0] > 2 * POLL:
            return None
        return best[1]

    def tick_times(self, start: float, end: float) -> list[float]:
        return sorted(t for t in self.ticks if start < t <= end)

    async def run(self, stop_event) -> None:
        self.runs += 1
        await stop_event.wait()


def target_of(service) -> str:
    p = service.platform
    for attr in ("service", "deployment", "unit"):
        v = getattr(p, attr, None)
        if v:
            return str(v)
    return "?"


class Drv:
    """A platform driver to contract section 6, with `bind` (W3)."""

    def __init__(self):
        self.states: dict[str, dict] = {}
        self.step_calls: list[tuple] = []
        self.ran: list[tuple] = []
        self.bound: list = []
        self.resolved: list[str] = []
        self.stated: list[str] = []

    async def resolve(self, service) -> str:
        self.resolved.append(target_of(service))
        return target_of(service)

    async def state(self, service) -> dict:
        self.stated.append(target_of(service))
        return dict(self.states.get(target_of(service), {}))

    def steps(self, verb, target, params):
        self.step_calls.append((verb, target, dict(params)))

        async def go(token):
            self.ran.append((verb, target))
            return {"ok": True}
        return [DriverStep(name=verb, fn=go, longest_wait_s=0.0)]

    async def check(self, action, services):
        return []

    def bind(self, profile) -> None:
        self.bound.append(profile)


class Rig:
    def __init__(self, app, client, clock, src, drivers, settings, path):
        self.app, self.client, self.clock, self.src, self.drivers = app, client, clock, src, drivers
        self.settings, self.path = settings, path
        self.n = 0

    def up(self, *services, kind="docker") -> None:
        for svc in services:
            self.src.set(f"{svc}.up", 1)
            self.src.set(f"{svc}.latency_s", 0.1)
            for k, v in {"running": 1, "starts_10m": 0, "oom": 0, "memory_ratio": 0.3}.items():
                self.src.set(f"{svc}.{k}", v)
            self.drivers[kind].states.setdefault(svc, {})

    async def alert(self, name, service, status="firing", fp=None, source="am", secret=AM_SECRET):
        payload = {"version": "4", "status": status, "alerts": [{
            "status": status, "fingerprint": fp or f"fp-{name}-{service}",
            "labels": {"alertname": name, "service": service}, "annotations": {},
            "startsAt": "2027-01-15T08:00:00Z"}]}
        r = await self.client.post(f"/v1/alerts/in/{source}", json=payload, headers={"Authorization": f"Bearer {secret}"})
        assert r.status_code == 200, r.text
        return r

    async def check(self, action, params=None) -> dict:
        r = await self.client.post(f"/v1/check/{action}", json={"params": params or {}}, headers=AGENT)
        assert r.status_code == 200, r.text
        return r.json()

    async def would_run(self, action, params=None) -> bool:
        return bool((await self.check(action, params))["would_run"])

    async def run(self, action, params=None, key=None, **extra):
        self.n += 1
        body = {"params": params or {}, "incident_id": "inc-p2core-1",
                "idempotency_key": key or f"idem-p2core-{self.n:04d}", **extra}
        return await self.client.post(f"/v1/ops/{action}", json=body, headers=AGENT)

    async def entries(self) -> list[dict]:
        return (await self.client.get("/v1/oplog")).json()["entries"]


def named(result: dict, name: str) -> dict | None:
    return next((c for c in result["checks"] if c["name"] == name), None)


SERVICES = """\
  web: {platform: {kind: docker, project: p2c, service: web}, health: "http://web:8000/healthz", stateless: true}
  worker: {platform: {kind: docker, project: p2c, service: worker}, health: "http://worker:8000/healthz", stateless: true}
  db: {platform: {kind: docker, project: p2c, service: db}, health: "tcp://db:5432", stateful: true}
"""
AM = "{id: am, kind: alertmanager, secret_env: P2C_AM_TOKEN, service_label: service}"


def profile_text(actions: str, services: str = SERVICES, top: str = "", readings: str = "", sources: str = AM) -> str:
    text = f"version: 1\napp: {{name: p2c}}\nservices:\n{services}"
    if readings:
        text += f"readings:\n{readings}"
    return text + f"actions:\n{actions}alerts:\n  sources: [{sources}]\n{top}"


@pytest.fixture
def make(tmp_path, monkeypatch):
    """make(text, folder="cfg", actions=None, ...) -> Rig on that setup file, Src47 readings and a Drv per kind."""
    def build(text: str, *, folder: str = "cfg", kinds=("docker", "k8s"), actions=None, env_extra=None,
              with_readings=True, http_handler=None) -> Rig:
        clock = Clock()
        d = tmp_path / folder
        d.mkdir(parents=True, exist_ok=True)
        path = d / "clockbot.yaml"
        path.write_text(text, encoding="utf-8", newline="\n")
        monkeypatch.setenv("CLOCKBOT_PROFILE", str(path))
        monkeypatch.setenv("P2C_AM_TOKEN", AM_SECRET)
        for k, v in (env_extra or {}).items():
            monkeypatch.setenv(k, v)
        src = Src47(clock)
        drivers = {k: Drv() for k in kinds}
        s = config.Settings(data_dir=tmp_path / f"data-{folder}", log_root=tmp_path / "logs", agent_key="agent-test-key",
                            approval_token="approve-test-token", harness_key="harness-test-key",
                            webhook_token="hook-test-token", project="p2c")
        http = httpx.AsyncClient(transport=httpx.MockTransport(http_handler or (lambda r: httpx.Response(200, json={}))))
        kw = {"readings": src} if with_readings else {}
        app = opsapp.create_app(s, http=http, clock=clock, drivers=drivers, actions=actions, **kw)
        client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://opsapi")
        return Rig(app, client, clock, src, drivers, s, path)
    return build


async def settle_jobs(rig: Rig, rounds: int = 50) -> None:
    for _ in range(rounds):
        if not rig.app.state.runner.busy:
            return
        await asyncio.sleep(0.02)
