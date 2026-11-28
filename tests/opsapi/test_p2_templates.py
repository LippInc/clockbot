"""Part 2 contract tests, registry and templates side. Written from `specs/p2-plan.md` and
`specs/anyapp-contract.md` (sections 5, 6, 8, 9 and amendments (z10)-(z15), (z20), (z23)) alone, blind to the
builder's code.

Everything goes through `create_app(settings, http=..., clock=..., drivers=..., readings=...)` with env
`CLOCKBOT_PROFILE` pointing at a setup file, then the public routes (`/v1/check/{action}`, `/v1/ops/{action}`,
`/v1/alerts/webhook`). The fakes:
  * `FakeDriver` has the four async/sync calls of contract section 6 (`resolve`, `state`, `steps`, `check`) plus
    `bind` (W3). Its `state()` returns the TRUSTED runtime keys the contract names.
  * `FakeReadings` has `read(name) -> Value{value, state, source, at, trust}`; the Value can be used with or
    without `await`, because the contract does not say which. Unknown names read as `not_checked`.

Method of every template test: a baseline world where the action would run (`would_run` true), then ONE change
that must stop it (or start it). A test that passes only because something else was wrong cannot pass.

Open points (the contract names no call for them) are in the return note: the history seam used by the seven
tests marked HISTORY_SEAM, the way a profile-mode alert reaches the registry, and how a `Value`'s trust is typed.
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

import httpx
import pytest

from clockbot.drivers.base import DriverStep
from clockbot.opsapi import app as opsapp
from clockbot.opsapi import config

AGENT = {"X-Agent-Key": "agent-test-key"}
WEBHOOK = {"Authorization": "Bearer hook-test-token"}
T0 = 1_800_000_000.0


# ---------------------------------------------------------------------------------------------------------
# fakes
# ---------------------------------------------------------------------------------------------------------
class Clock:
    def __init__(self, t: float = T0):
        self.t = t

    def __call__(self) -> float:
        return self.t


class Trust(str):
    """A trust word that also answers `.value` and `.name`, for a caller that reads either."""
    value = property(lambda s: str(s))
    name = property(lambda s: str(s))


class Value:
    """`Value{value, state, source, at, trust}` (contract section 5). Awaitable, so `await src.read(n)` and
    `src.read(n)` both give the Value."""

    def __init__(self, value, state="ok", source="fake", at=0.0, trust="TRUSTED"):
        self.value, self.state, self.source, self.at, self.trust = value, state, source, at, Trust(trust)

    def __await__(self):
        async def _me():
            return self
        return _me().__await__()

    def __repr__(self):
        return f"Value({self.value!r}, {self.state})"


class Sample(tuple):
    """One ring sample: (at, value), also with attributes."""
    def __new__(cls, at, value):
        return super().__new__(cls, (at, value))

    at = property(lambda s: s[0])
    value = property(lambda s: s[1])
    state = "ok"
    trust = Trust("TRUSTED")
    source = "fake"


class _Recorded:
    """What an unknown readings-source call (a poll, a start) returns: nothing, awaitable or not."""
    def __await__(self):
        async def _none():
            return None
        return _none().__await__()


class FakeReadings:
    def __init__(self, clock: Clock):
        self.clock = clock
        self.values: dict[str, Value] = {}
        self.ring: dict[str, list[Sample]] = {}
        self.disk_default: float | None = 0.95
        self.calls: list[tuple[str, tuple]] = []

    def set(self, name: str, value, state: str = "ok", trust: str = "TRUSTED") -> None:
        self.values[name] = Value(value, state, at=self.clock.t, trust=trust)

    def kill(self, name: str) -> None:
        self.values[name] = Value(None, "not_checked", at=self.clock.t)

    def add_sample(self, name: str, at: float, value) -> None:
        self.ring.setdefault(name, []).append(Sample(at, value))

    def read(self, name: str) -> Value:
        self.calls.append(("read", (name,)))
        if name in self.values:
            return self.values[name]
        if name.startswith("disk.") and name.endswith(".used_ratio") and self.disk_default is not None:
            return Value(self.disk_default, at=self.clock.t)
        return Value(None, "not_checked", at=self.clock.t)

    # HISTORY_SEAM: the contract names no history call. This is the one place the seven history tests (D4 x3, z20 x4) depend on.
    def history(self, name: str, since: float | None = None, until: float | None = None):
        self.calls.append(("history", (name, since, until)))
        return [s for s in self.ring.get(name, []) if (since is None or s.at >= since) and (until is None or s.at <= until)]

    def __getattr__(self, name: str):
        if name.startswith("_"):
            raise AttributeError(name)

        def _record(*a, **kw):
            self.calls.append((name, a))
            return _Recorded()
        return _record


def target_of(service) -> str:
    p = service.platform
    for attr in ("service", "deployment", "unit"):
        v = getattr(p, attr, None)
        if v:
            return str(v)
    raise AssertionError(f"fake driver cannot name the target of {p!r}")


class FakeDriver:
    def __init__(self):
        self.states: dict[str, dict] = {}
        self.step_calls: list[tuple[str, str, dict]] = []
        self.ran: list[tuple[str, str]] = []
        self.bound: list = []

    async def resolve(self, service) -> str:
        return target_of(service)

    async def state(self, service) -> dict:
        return dict(self.states.get(target_of(service), {}))

    def steps(self, verb, target, params):
        self.step_calls.append((verb, target, dict(params)))

        async def go(token):
            self.ran.append((verb, target))
            return {"ok": True, "verb": verb, "target": target}
        return [DriverStep(name=verb, fn=go, longest_wait_s=0.0)]

    async def check(self, action, services):
        return []

    def bind(self, profile) -> None:
        self.bound.append(profile)


class Rig:
    def __init__(self, app, client, clock, readings, drivers, http_log, settings):
        self.app, self.client, self.clock, self.readings = app, client, clock, readings
        self.drivers, self.http_log, self.settings = drivers, http_log, settings
        self.n = 0

    # a runtime fact: the driver's state() and the reading source agree
    def set(self, service: str, key: str, value, state: str = "ok") -> None:
        for d in self.drivers.values():
            if service in d.states:
                d.states[service][key] = value
        self.readings.set(f"{service}.{key}", value, state)

    async def alert(self, name: str, service: str, status: str = "firing", fp: str | None = None):
        payload = {"alerts": [{"status": status, "fingerprint": fp or f"fp-{name}-{service}",
                               "labels": {"alertname": name, "service": service, "severity": "page"},
                               "annotations": {"summary": "x"}, "startsAt": "2027-01-15T08:00:00Z"}]}
        r = await self.client.post("/v1/alerts/webhook", json=payload, headers=WEBHOOK)
        assert r.status_code == 200, f"alert not accepted: {r.status_code} {r.text}"

    async def check(self, action: str, params: dict | None = None) -> dict:
        r = await self.client.post(f"/v1/check/{action}", json={"params": params or {}}, headers=AGENT)
        assert r.status_code == 200, f"/v1/check/{action} gave {r.status_code}: {r.text[:300]}"
        return r.json()

    async def would_run(self, action: str, params: dict | None = None) -> bool:
        return bool((await self.check(action, params))["would_run"])

    async def run(self, action: str, params: dict | None = None, key: str | None = None, **extra):
        self.n += 1
        body = {"params": params or {}, "incident_id": "inc-test-1",
                "idempotency_key": key or f"idem-key-{self.n:04d}", **extra}
        return await self.client.post(f"/v1/ops/{action}", json=body, headers=AGENT)


def check_named(result: dict, name: str) -> dict | None:
    return next((c for c in result["checks"] if c["name"] == name), None)


SERVICES = """\
  web: {platform: {kind: docker, project: p2t, service: web}, health: "http://web:8000/healthz", stateless: true}
  worker: {platform: {kind: docker, project: p2t, service: worker}, health: "http://worker:8000/healthz", stateless: true}
  api: {platform: {kind: k8s, namespace: prod, deployment: api}, health: "http://api:8000/healthz", stateless: true, rollback_safe: true}
  db: {platform: {kind: docker, project: p2t, service: db}, health: "tcp://db:5432", stateful: true}
"""


def profile(actions: str, top: str = "", services: str = SERVICES, readings: str = "") -> str:
    text = f"version: 1\napp: {{name: p2t}}\nservices:\n{services}"
    if readings:
        text += f"readings:\n{readings}"
    return text + f"actions:\n{actions}{top}"


@pytest.fixture
def make(tmp_path, monkeypatch):
    """make(profile_text, ...) -> Rig, a created app on that setup file with a fake driver under `docker` and `k8s`."""
    def build(text: str, *, with_readings: bool = True, rules_off_source: bool = False, services_up=("web", "worker", "api", "db"),
              k8s=("api",)) -> Rig:
        clock = Clock()
        path = tmp_path / "clockbot.yaml"
        path.write_text(text, encoding="utf-8", newline="\n")
        monkeypatch.setenv("CLOCKBOT_PROFILE", str(path))
        readings = FakeReadings(clock)
        drivers = {"docker": FakeDriver(), "k8s": FakeDriver()}
        for svc in services_up:
            kind = "k8s" if svc in k8s else "docker"
            drivers[kind].states[svc] = {}
            readings.set(f"{svc}.up", 1)
            readings.set(f"{svc}.latency_s", 0.1)
            for k, v in {"running": 1, "starts_10m": 0, "oom": 0, "memory_ratio": 0.3,
                         "last_change_at": clock.t - 86400}.items():
                drivers[kind].states[svc][k] = v
                readings.set(f"{svc}.{k}", v)
        # the k8s release facts the rollback template reads (contract section 6, 14:05 settlement)
        rel = {"release_id": "rel-2", "release_at": clock.t - 300, "previous_release_id": "rel-1",
               "previous_release_live_s": 900, "previous_release_pinned": 1, "previous_release_available": 1}
        for k, v in rel.items():
            drivers["k8s"].states.setdefault("api", {})[k] = v
            readings.set(f"api.{k}", v)
        http_log: list = []

        async def handler(req: httpx.Request) -> httpx.Response:
            http_log.append((req.method, str(req.url), req.content))
            return httpx.Response(200, json={"ok": True})

        s = config.Settings(data_dir=tmp_path / "data", log_root=tmp_path / "logs", agent_key="agent-test-key",
                            approval_token="approve-test-token", harness_key="harness-test-key",
                            webhook_token="hook-test-token", project="clockbot")
        http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        kwargs = {"readings": readings} if with_readings else {}
        app = opsapp.create_app(s, http=http, clock=clock, drivers=drivers, **kwargs)
        client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://opsapi")
        return Rig(app, client, clock, readings, drivers, http_log, s)
    return build


RESTART_DOWN = ('  restart_web: {verb: restart, targets: [web], when: [{reading: web.up, op: "==", value: 0}], '
                'mode: auto, budget: 5/h}\n')


# ---------------------------------------------------------------------------------------------------------
# start-up rules (W1, W3)
# ---------------------------------------------------------------------------------------------------------
def test_w1_a_profile_without_a_readings_source_refuses_to_start(make):
    with pytest.raises((Exception, SystemExit)) as e:
        make(profile(RESTART_DOWN), with_readings=False)
    assert "reading" in str(e.value).lower(), f"the refusal must name the readings source, got: {e.value!r}"


async def test_w3_the_registry_binds_every_driver_to_the_profile(make):
    rig = make(profile(RESTART_DOWN))
    assert rig.drivers["docker"].bound, "registry.build must call driver.bind(profile) when the driver has it"
    assert set(getattr(rig.drivers["docker"].bound[-1], "services", {})) == {"web", "worker", "api", "db"}


# ---------------------------------------------------------------------------------------------------------
# G1: the runbook gate with members and dependants
# ---------------------------------------------------------------------------------------------------------
G1_SERVICES = """\
  api: {platform: {kind: docker, project: p2t, service: api}, health: "http://api:8000/healthz", stateless: true, members: [api_a]}
  api_a: {platform: {kind: docker, project: p2t, service: api_a}, health: "http://api-a:8000/healthz", stateless: true}
  worker: {platform: {kind: docker, project: p2t, service: worker}, health: "http://worker:8000/healthz", stateless: true, depends_on: [api]}
  other: {platform: {kind: docker, project: p2t, service: other}, health: "http://other:8000/healthz", stateless: true}
"""
G1_ACTIONS = "".join(
    f'  restart_{s}: {{verb: restart, targets: [{s}], when: [{{reading: {s}.up, op: "==", value: 0}}], mode: auto, budget: 5/h}}\n'
    for s in ("api", "api_a", "worker", "other"))
G1_PROFILE = profile(G1_ACTIONS, services=G1_SERVICES,
                     top="runbooks:\n  ApiDown: [restart_api, restart_api_a, restart_worker, restart_other]\n")


async def test_g1_an_own_runbook_covers_the_service_its_members_and_its_dependants(make):
    rig = make(G1_PROFILE, services_up=("api", "api_a", "worker", "other"), k8s=())
    for s in ("api", "api_a", "worker", "other"):
        rig.set(s, "up", 0)
    await rig.alert("ApiDown", "api")
    verdict = {}
    for a in ("restart_api", "restart_api_a", "restart_worker", "restart_other"):
        gate = check_named(await rig.check(a), "runbook_allows")
        assert gate is not None, f"/v1/check/{a} has no runbook_allows check"
        verdict[a] = gate["state"]
    assert verdict == {"restart_api": "met", "restart_api_a": "met", "restart_worker": "met", "restart_other": "not_met"}


async def test_g1_a_generated_runbook_keeps_the_strict_rule(make):
    rig = make(G1_PROFILE, services_up=("api", "api_a", "worker", "other"), k8s=())
    for s in ("api", "api_a", "worker", "other"):
        rig.set(s, "up", 0)
    await rig.alert("SomethingElse", "api")  # no own runbook: generated, actions whose targets include `api`
    verdict = {a: check_named(await rig.check(a), "runbook_allows")["state"]
               for a in ("restart_api", "restart_api_a", "restart_worker", "restart_other")}
    assert verdict == {"restart_api": "met", "restart_api_a": "not_met", "restart_worker": "not_met", "restart_other": "not_met"}


# ---------------------------------------------------------------------------------------------------------
# S1: the request's checked idempotency key reaches the verb's step params
# ---------------------------------------------------------------------------------------------------------
S1_ACTIONS = (RESTART_DOWN
              + '  back_api: {verb: rollback, targets: [api], when: [{reading: api.up, op: "==", value: 0}], mode: auto, budget: 5/h}\n')


@pytest.fixture
def s1_rig(make):
    rig = make(profile(S1_ACTIONS))
    rig.set("web", "up", 0)
    rig.set("api", "up", 0)
    return rig


@pytest.mark.parametrize("action,alert_service,driver,verb", [
    ("restart_web", "web", "docker", "restart"), ("back_api", "api", "k8s", "rollback")])
async def test_s1_the_checked_key_reaches_step_params(s1_rig, action, alert_service, driver, verb):
    rig = s1_rig
    await rig.alert("Down", alert_service)
    r = await rig.run(action, key="idem-key-s1-0001")
    assert r.status_code == 200, r.text
    calls = [c for c in rig.drivers[driver].step_calls if c[0] == verb]
    assert calls, f"{verb} never reached the driver's steps(): {r.text[:300]}"
    assert calls[-1][2].get("idempotency_key") == "idem-key-s1-0001"


async def test_s1_a_key_that_fails_the_check_reaches_no_driver(s1_rig):
    await s1_rig.alert("Down", "web")
    r = await s1_rig.run("restart_web", key="bad key!")
    assert r.status_code == 422
    assert not s1_rig.drivers["docker"].step_calls


# ---------------------------------------------------------------------------------------------------------
# (z10) when replaces the built-in trigger; {service} is this run's target
# ---------------------------------------------------------------------------------------------------------
Z10_ACTIONS = (
    '  with_when: {verb: restart, targets: [web], when: [{reading: web.up, op: "==", value: 0}], mode: auto, budget: 5/h}\n'
    '  no_when: {verb: restart, targets: [web], mode: auto, budget: 5/h}\n'
    '  per_target: {verb: restart, targets: [web, worker], when: [{reading: "{service}.up", op: "==", value: 0}], mode: auto, budget: 5/h}\n')


async def test_z10_a_when_list_replaces_the_built_in_trigger(make):
    rig = make(profile(Z10_ACTIONS))
    await rig.alert("Down", "web")
    rig.set("web", "memory_ratio", 0.97)  # the built-in memory trigger is true; the `when` line (web.up) is false
    assert await rig.would_run("no_when") is True, "baseline: the built-in memory trigger must start a restart without a when list"
    assert await rig.would_run("with_when") is False, "a when list replaces the built-in trigger: memory no longer counts"
    rig.set("web", "up", 0)
    assert await rig.would_run("with_when") is True


async def test_z10_service_in_a_when_line_is_this_runs_target(make):
    rig = make(profile(Z10_ACTIONS))
    await rig.alert("Down", "web")
    await rig.alert("Down", "worker")
    rig.set("web", "up", 0)  # worker stays up
    assert await rig.would_run("per_target", {"service": "web"}) is True
    assert await rig.would_run("per_target", {"service": "worker"}) is False
    rig.set("web", "up", 1)
    rig.set("worker", "up", 0)
    assert await rig.would_run("per_target", {"service": "web"}) is False
    assert await rig.would_run("per_target", {"service": "worker"}) is True


# ---------------------------------------------------------------------------------------------------------
# (z12) the floor on the previous release's live time, and its previous_release_warm waiver
# ---------------------------------------------------------------------------------------------------------
Z12_ACTIONS = (
    '  back_default: {verb: rollback, targets: [api], when: [{reading: api.up, op: "==", value: 0}], mode: auto, budget: 5/h}\n'
    '  back_low: {verb: rollback, targets: [api], min_previous_live_s: 60, when: [{reading: api.up, op: "==", value: 0}], mode: auto, budget: 5/h}\n')


async def _rollback_rig(make):
    rig = make(profile(Z12_ACTIONS))
    await rig.alert("Down", "api")
    rig.set("api", "up", 0)
    return rig


async def test_z12_default_floor_is_600_seconds(make):
    rig = await _rollback_rig(make)
    rig.set("api", "previous_release_live_s", 600)
    assert await rig.would_run("back_default") is True, "baseline: 600 s live is enough (>= 600)"
    rig.set("api", "previous_release_live_s", 599)
    assert await rig.would_run("back_default") is False


async def test_z12_a_lower_floor_from_the_file(make):
    rig = await _rollback_rig(make)
    rig.set("api", "previous_release_live_s", 60)
    assert await rig.would_run("back_low") is True
    rig.set("api", "previous_release_live_s", 59)
    assert await rig.would_run("back_low") is False
    assert await rig.would_run("back_default") is False


async def test_z12_previous_release_warm_waives_the_floor(make):
    rig = await _rollback_rig(make)
    rig.set("api", "previous_release_live_s", 120)
    assert await rig.would_run("back_default") is False
    rig.set("api", "previous_release_warm", 0)
    assert await rig.would_run("back_default") is False, "warm 0 waives nothing"
    rig.set("api", "previous_release_warm", 1)
    assert await rig.would_run("back_default") is True
    rig.set("api", "previous_release_available", 0)
    assert await rig.would_run("back_default") is False, "previous_release_available keeps its own meaning"


# ---------------------------------------------------------------------------------------------------------
# D4 healthy_before reads only samples inside the previous release's live span   [HISTORY_SEAM]
# ---------------------------------------------------------------------------------------------------------
async def _span_rig(make):
    rig = await _rollback_rig(make)  # release_at = now - 300, previous release live 900 s: span (now-1200, now-300)
    return rig, rig.clock.t - 1200, rig.clock.t - 300


async def test_d4_healthy_samples_inside_the_span_allow_the_rollback(make):
    rig, lo, hi = await _span_rig(make)
    for at in (lo + 100, lo + 400, hi - 100):
        rig.readings.add_sample("api.up", at, 1)
    assert await rig.would_run("back_default") is True


async def test_d4_an_unhealthy_sample_inside_the_span_blocks_it(make):
    rig, lo, hi = await _span_rig(make)
    for at, v in ((lo + 100, 1), (lo + 400, 0), (hi - 100, 1)):
        rig.readings.add_sample("api.up", at, v)
    assert await rig.would_run("back_default") is False, "it was already failing before the deploy: a rollback cannot help"


async def test_d4_samples_outside_the_span_are_not_read(make):
    rig, lo, hi = await _span_rig(make)
    rig.readings.add_sample("api.up", lo - 300, 0)   # before the previous release went live
    rig.readings.add_sample("api.up", hi + 100, 0)   # after the current release began: that is the failure itself
    assert await rig.would_run("back_default") is True, "no sample inside the span = no check"


# ---------------------------------------------------------------------------------------------------------
# L1: <svc>.clockbot_restarts_1h counts the ops API's own restart jobs
# ---------------------------------------------------------------------------------------------------------
L1_ACTIONS = (RESTART_DOWN
              + '  fresh: {verb: restart, targets: [web], when: [{reading: web.up, op: "==", value: 0}, {reading: web.clockbot_restarts_1h, op: "<", value: 1}], mode: auto, budget: 5/h}\n'
              + '  again: {verb: restart, targets: [web], when: [{reading: web.up, op: "==", value: 0}, {reading: web.clockbot_restarts_1h, op: ">=", value: 1}], mode: auto, budget: 5/h}\n')


async def test_l1_the_ops_apis_own_restarts_are_counted_for_one_hour(make):
    rig = make(profile(L1_ACTIONS))
    rig.set("web", "up", 0)
    await rig.alert("Down", "web")
    assert await rig.would_run("fresh") is True
    assert await rig.would_run("again") is False
    r = await rig.run("restart_web")
    assert r.status_code == 200 and r.json().get("status") == "done", r.text
    assert await rig.would_run("fresh") is False, "one restart job is now in the log"
    assert await rig.would_run("again") is True
    rig.clock.t += 3700
    await rig.alert("Down", "web", fp="fp-late")  # the first alert has expired by now; a new one is firing
    assert await rig.would_run("fresh") is True, "an hour later the restart no longer counts"
    assert await rig.would_run("again") is False


# ---------------------------------------------------------------------------------------------------------
# N2: a dead reading reports not_checked and still blocks
# ---------------------------------------------------------------------------------------------------------
async def test_n2_a_dead_reading_is_not_checked_and_blocks(make):
    rig = make(profile(RESTART_DOWN))
    await rig.alert("Down", "web")
    rig.set("web", "up", 0)
    assert await rig.would_run("restart_web") is True
    rig.readings.kill("web.up")
    res = await rig.check("restart_web")
    assert res["would_run"] is False
    assert any(c["state"] == "not_checked" for c in res["checks"]), [(c["name"], c["state"]) for c in res["checks"]]
    r = await rig.run("restart_web")
    assert r.status_code == 409 and not rig.drivers["docker"].step_calls


# ---------------------------------------------------------------------------------------------------------
# B1: budget_scope target vs action
# ---------------------------------------------------------------------------------------------------------
B1_ACTIONS = (
    '  by_action: {verb: restart, targets: [web, worker], when: [{reading: "{service}.up", op: "==", value: 0}], mode: auto, budget: 1/h}\n'
    '  by_target: {verb: restart, targets: [web, worker], when: [{reading: "{service}.up", op: "==", value: 0}], mode: auto, budget: 1/h, budget_scope: target}\n')


async def _b1_rig(make):
    rig = make(profile(B1_ACTIONS))
    for s in ("web", "worker"):
        rig.set(s, "up", 0)
        await rig.alert("Down", s)
    return rig


@pytest.mark.parametrize("action,second_target_runs", [("by_action", False), ("by_target", True)])
async def test_b1_budget_scope(make, action, second_target_runs):
    rig = await _b1_rig(make)
    assert await rig.would_run(action, {"service": "worker"}) is True, "baseline"
    r = await rig.run(action, {"service": "web"})
    assert r.status_code == 200 and r.json().get("status") == "done", r.text
    assert await rig.would_run(action, {"service": "web"}) is False, "the same target again: budget spent in both scopes"
    assert await rig.would_run(action, {"service": "worker"}) is second_target_runs


# ---------------------------------------------------------------------------------------------------------
# (z11) compress checks rotated_files_present beside the disk ratio
# ---------------------------------------------------------------------------------------------------------
@pytest.fixture
def z11_rig(make, tmp_path):
    a, b = tmp_path / "log-web", tmp_path / "log-worker"
    for d in (a, b):
        d.mkdir()
        (d / "app.log").write_text("live", encoding="utf-8")
    (a / "app.log.1").write_text("old", encoding="utf-8")   # web has a rotated file, worker has none
    actions = (f'  trim: {{verb: compress_logs, targets: [web, worker], folder: {{web: "{a.as_posix()}", worker: "{b.as_posix()}"}}, '
               'ratio: 0.85, mode: auto}\n')
    rig = make(profile(actions))
    return rig


async def test_z11_rotated_files_present_is_checked_per_target_folder(z11_rig):
    rig = z11_rig
    await rig.alert("LogsFull", "web")
    await rig.alert("LogsFull", "worker")
    web = await rig.check("trim", {"service": "web"})
    worker = await rig.check("trim", {"service": "worker"})
    assert check_named(web, "rotated_files_present")["state"] == "met"
    assert web["would_run"] is True, "baseline: disk 0.95 over 0.85, one rotated file"
    assert check_named(worker, "rotated_files_present")["state"] == "not_met"
    assert worker["would_run"] is False


async def test_z11_the_disk_ratio_still_has_to_be_over_the_declared_ratio(z11_rig):
    rig = z11_rig
    await rig.alert("LogsFull", "web")
    rig.readings.disk_default = 0.5
    res = await rig.check("trim", {"service": "web"})
    assert check_named(res, "rotated_files_present")["state"] == "met"
    assert res["would_run"] is False


# ---------------------------------------------------------------------------------------------------------
# (z20) restart's built-in trigger agrees with the builtin rules
# ---------------------------------------------------------------------------------------------------------
Z20_ACTIONS = '  restart_worker: {verb: restart, targets: [worker], mode: auto, budget: 5/h}\n'


async def _z20_rig(make):
    rig = make(profile(Z20_ACTIONS))
    await rig.alert("Down", "worker")
    return rig


async def test_z20_baseline_a_healthy_service_is_not_restarted(make):
    rig = await _z20_rig(make)
    assert await rig.would_run("restart_worker") is False


async def test_z20_memory_at_097_is_a_trigger_on_its_own(make):
    rig = await _z20_rig(make)
    rig.set("worker", "memory_ratio", 0.97)
    assert await rig.would_run("restart_worker") is True


async def test_z20_an_oom_is_a_trigger(make):
    rig = await _z20_rig(make)
    rig.set("worker", "oom", 1)
    assert await rig.would_run("restart_worker") is True


async def test_z20_memory_high_and_rising_over_ten_minutes_is_a_trigger(make):   # HISTORY_SEAM
    rig = await _z20_rig(make)
    now = rig.clock.t
    for i in range(0, 61):  # 0.70 ten minutes ago up to 0.96 now
        rig.readings.add_sample("worker.memory_ratio", now - 600 + i * 10, 0.70 + 0.26 * i / 60)
    rig.set("worker", "memory_ratio", 0.96)
    assert await rig.would_run("restart_worker") is True


async def test_z20_memory_high_but_flat_is_not_a_trigger(make):   # HISTORY_SEAM
    rig = await _z20_rig(make)
    now = rig.clock.t
    for i in range(0, 61):
        rig.readings.add_sample("worker.memory_ratio", now - 600 + i * 10, 0.96)
    rig.set("worker", "memory_ratio", 0.96)
    assert await rig.would_run("restart_worker") is False


async def test_z20_a_held_slow_latency_is_a_trigger(make):   # HISTORY_SEAM
    rig = await _z20_rig(make)
    now = rig.clock.t
    for i in range(0, 91):  # 30 s latency, every 10 s for the last 15 minutes
        rig.readings.add_sample("worker.latency_s", now - 900 + i * 10, 30.0)
    rig.set("worker", "latency_s", 30.0)
    assert await rig.would_run("restart_worker") is True


async def test_z20_one_slow_sample_is_not_held(make):   # HISTORY_SEAM
    rig = await _z20_rig(make)
    now = rig.clock.t
    for i in range(0, 91):
        rig.readings.add_sample("worker.latency_s", now - 900 + i * 10, 0.1)
    rig.set("worker", "latency_s", 30.0)  # only the current sample is slow
    assert await rig.would_run("restart_worker") is False


# ---------------------------------------------------------------------------------------------------------
# W2: declared actions never reach a platform driver
# ---------------------------------------------------------------------------------------------------------
W2_ACTIONS = (
    '  hold: {verb: set_switch, targets: [web], http: {method: POST, url: "http://web:8000/hold", body: {on: true}}, undo: release, '
    'reversible: true, when: [{reading: db.up, op: "==", value: 0}], mode: auto}\n'
    '  release: {verb: set_switch, targets: [web], http: {method: POST, url: "http://web:8000/release", body: {on: false}}, '
    'when: [{reading: db.up, op: "==", value: 1}], mode: watch}\n'
    '  poke: {verb: run_action, targets: [web], argv: ["/usr/local/bin/poke"], undo: release, reversible: true, '
    'when: [{reading: db.up, op: "==", value: 0}], mode: auto}\n')


async def test_w2_set_switch_and_run_action_go_to_the_action_runner_not_the_driver(make):
    rig = make(profile(W2_ACTIONS))
    rig.set("db", "up", 0)
    await rig.alert("DbDown", "web")
    assert await rig.would_run("hold") is True, "baseline"
    r = await rig.run("hold")
    assert r.status_code == 200 and "job_id" in r.json(), r.text
    await rig.run("poke")
    verbs = {c[0] for d in rig.drivers.values() for c in d.step_calls}
    assert not verbs & {"set_switch", "run_action"}, f"a platform driver was asked for {verbs}"


# ---------------------------------------------------------------------------------------------------------
# R1: {action, on} runbook entries
# ---------------------------------------------------------------------------------------------------------
R1_ACTIONS = "".join(
    f'  {n}: {{verb: restart, targets: [web], when: [{{reading: web.up, op: "==", value: 0}}], mode: auto, budget: 5/h}}\n'
    for n in ("on_firing", "on_resolved", "either"))
R1_TOP = "runbooks:\n  Down: [{action: on_firing, on: firing}, {action: on_resolved, on: resolved}, either]\n"


async def test_r1_on_selects_firing_or_resolved(make):
    rig = make(profile(R1_ACTIONS, top=R1_TOP))
    rig.set("web", "up", 0)
    await rig.alert("Down", "web", "firing")
    gate = {a: check_named(await rig.check(a), "runbook_allows")["state"] for a in ("on_firing", "on_resolved", "either")}
    assert gate == {"on_firing": "met", "on_resolved": "not_met", "either": "met"}
    await rig.alert("Down", "web", "resolved")
    gate = {a: check_named(await rig.check(a), "runbook_allows")["state"] for a in ("on_firing", "on_resolved", "either")}
    assert gate == {"on_firing": "not_met", "on_resolved": "met", "either": "met"}, "a plain id keeps 'firing or recently resolved'"


# ---------------------------------------------------------------------------------------------------------
# (z23) rules: off skips rule evaluation only; the readings poll still runs
# ---------------------------------------------------------------------------------------------------------
RULES_OFF_TOP = "alerts:\n  sources: [{id: builtin, kind: builtin, rules: off}]\n"


async def test_z23_rules_off_still_polls_the_readings(make):
    rig = make(profile(RESTART_DOWN, top=RULES_OFF_TOP))
    rig.set("web", "up", 0)
    before = len(rig.readings.calls)
    async with rig.app.router.lifespan_context(rig.app):
        r = await rig.client.get("/health")
        assert r.status_code == 200
        for _ in range(130):  # the poll runs every 10 s in production; give the first round up to 13 s
            if len(rig.readings.calls) > before:
                break
            await asyncio.sleep(0.1)
    assert len(rig.readings.calls) > before, "with `rules: off` nothing polled the readings source"
    alerts = (await rig.client.get("/v1/alerts", headers=AGENT)).json()
    assert alerts["firing"] == [], "`rules: off` means no rule raises an alert, even with web.up at 0"
