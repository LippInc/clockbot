"""Contract tests for the ops API when it reads its actions from a setup file (contract section 9).

Written from the contract alone, before and blind to the build. The setup file is written to tmp_path; the app
is built with an injected fake driver (platform kind "docker") and an injected fake readings source. Every
refusal test asserts the same three things: the status and reason, that no job started, and that the fake
driver was never asked for steps. Open points (details the contract does not give) are kept out of the
assertions and listed in the return note of this lane.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

import httpx
import pytest
import yaml

from clockbot.opsapi import app as opsapp
from clockbot.opsapi import config
from clockbot.opsapi.jobs import Step

AGENT = {"X-Agent-Key": "agent-test-key"}
TOKEN = {"X-Approval-Token": "approve-test-token"}
WEBHOOK = {"Authorization": "Bearer hook-test-token"}
REPO = Path(__file__).resolve().parents[2]


# ---- the setup file ---------------------------------------------------------------------------------------

def make_profile(*, restart_web_mode="auto", level_mode="watch", include_level=True, extra_actions="",
                 app_extra="") -> str:
    """The test app: two Docker services, actions in each mode, one with two targets, one with enum params,
    one alert runbook. (Not the sandbox, not any real app.)"""
    level = f"""
  set_level:
    verb: set_switch
    targets: [web]
    http: {{method: POST, url_env: LEVEL_URL, body: {{level: "{{level}}"}}}}
    params: {{level: {{enum: [info, debug]}}}}
    when: [{{reading: db.up, op: "==", value: 0}}]
    mode: {level_mode}
""" if include_level else ""
    return f"""version: 1
app: {{name: notes, description: "A small notes app for the ops API tests.", hold_s: 30{app_extra}}}
services:
  web:
    platform: {{kind: docker, project: notes, service: web}}
    health: "http://web:8000/healthz"
    depends_on: [db]
    stateless: true
  db:
    platform: {{kind: docker, project: notes, service: db}}
    health: "tcp://db:5432"
    stateful: true
impact:
  - {{reading: web.up, op: "==", value: 1}}
alerts:
  sources:
    - {{id: am, kind: alertmanager, secret_env: AM_TOKEN, service_label: service}}
actions:
  restart_web: {{verb: restart, targets: [web], mode: {restart_web_mode}, budget: 2/h}}
  restart_any: {{verb: restart, targets: [web, db], mode: ask, budget: 3/h}}
  maint_on:
    verb: set_switch
    targets: [web]
    http: {{method: POST, url_env: MAINT_URL, body: {{enabled: true}}}}
    undo: maint_off
    reversible: true
    when: [{{reading: db.up, op: "==", value: 0}}]
    mode: ask
  maint_off:
    verb: set_switch
    targets: [web]
    http: {{method: POST, url_env: MAINT_URL, body: {{enabled: false}}}}
    when: [{{reading: db.up, op: "==", value: 1, for_s: 60}}]
    mode: watch
{level}{extra_actions}runbooks:
  HighErrorRate: [maint_on, restart_web, restart_any]
page: {{kind: ntfy, url_env: NTFY_URL}}
"""


MODES = {"restart_web": "auto", "restart_any": "ask", "maint_on": "ask", "maint_off": "watch", "set_level": "watch"}
VERBS_OF = {"restart_web": "restart", "restart_any": "restart", "maint_on": "set_switch",
            "maint_off": "set_switch", "set_level": "set_switch"}
BROKEN_SECRET = "sk-" + "a1b2c3d4" * 5  # token-shaped test text, not a real secret
BROKEN_EXTRA = f"""  bad_verb: {{verb: teleport, targets: [web], mode: watch}}
  bad_target: {{verb: restart, targets: [ghost], mode: watch}}
"""


def sha_of(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


# ---- the fakes ------------------------------------------------------------------------------------------

class _Await:
    """Makes a plain value also awaitable, so the tests do not depend on whether a driver or readings method is
    sync or async (contract sections 5 and 6 do not say)."""

    def __await__(self):
        yield from ()
        return self


class AwList(_Await, list):
    pass


class AwDict(_Await, dict):
    pass


class Target(_Await, str):
    """What the fake driver's resolve() returns; the service it names is the last part."""


def service_of(target) -> str:
    return str(target).split(":")[-1]


@dataclass
class Value(_Await):
    value: object
    state: str
    source: str
    at: float
    trust: str = "TRUSTED"

    def as_dict(self) -> dict:
        return {"value": self.value, "state": self.state, "source": self.source, "at": self.at, "trust": self.trust}


class FakeReadings:
    """Readings the test sets by name. Anything not set, or set dead, reads not_checked, never a number."""

    def __init__(self, clock):
        self.clock = clock
        self.values: dict[str, object] = {}
        self.asked: list[str] = []

    def set(self, name: str, value) -> None:
        self.values[name] = value

    def dead(self, name: str) -> None:
        self.values.pop(name, None)

    def read(self, name: str, *a, **kw) -> Value:
        self.asked.append(name)
        if name in self.values:
            return Value(self.values[name], "ok", "fake", self.clock())
        return Value(None, "not_checked", "fake", self.clock())


@dataclass
class StepsCall:
    verb: str
    target: object
    params: dict


class FakeDriver:
    """Records every steps() call; the steps it returns record when they run. `hold` makes the middle step wait
    until the test sets the event (a job that is still running)."""

    kind = "docker"

    def __init__(self, readings: FakeReadings):
        self.readings = readings
        self.steps_calls: list[StepsCall] = []
        self.ran: list[str] = []
        self.hold: asyncio.Event | None = None

    @staticmethod
    def _id(service):
        return getattr(service.platform, "deployment", None) or service.platform.service

    def resolve(self, service):
        """`service` is the profile's Service object (contract section 6); this fake's ids are the docker names."""
        return Target(f"target:{self._id(service)}")

    def state(self, service):
        r = self.readings.values
        service = self._id(service)
        return AwDict({k: r[f"{service}.{k}"] for k in ("running", "starts_10m", "oom", "memory_ratio",
                                                         "last_change_at") if f"{service}.{k}" in r})

    def steps(self, verb: str, target, params: dict):
        self.steps_calls.append(StepsCall(verb, target, dict(params)))

        async def first(token) -> dict:
            self.ran.append("first")
            return {}

        async def hold(token) -> dict:
            self.ran.append("hold")
            if self.hold is not None:
                await self.hold.wait()
            return {}

        async def last(token) -> dict:
            self.ran.append("last")
            return {}

        return AwList([Step("first", first), Step("hold", hold), Step("last", last)])

    def check(self, action):
        return AwList()


@dataclass
class Rig:
    app: object
    client: httpx.AsyncClient
    driver: FakeDriver
    readings: FakeReadings
    clock: object
    settings: config.Settings
    path: Path
    http_calls: list = field(default_factory=list)
    _n: int = 0

    def key(self) -> str:
        self._n += 1
        return f"idem-key-{self._n:04d}"


class Clock:
    def __init__(self):
        self.t = 1_800_000_000.0

    def __call__(self):
        return self.t


def build(tmp_path: Path, monkeypatch, text: str | None = None, env_value: str | None = None,
          sub: str = "app", unset: bool = False) -> Rig:
    """Write the setup file, point CLOCKBOT_PROFILE at it and build the app with the fakes injected."""
    root = tmp_path / sub
    path = root / "setup" / "clockbot.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(make_profile() if text is None else text, encoding="utf-8")
    if unset:
        monkeypatch.delenv("CLOCKBOT_PROFILE", raising=False)
    else:
        monkeypatch.setenv("CLOCKBOT_PROFILE", env_value if env_value is not None else str(path))
    monkeypatch.setenv("AM_TOKEN", "hook-test-token")  # the alert source's secret_env, same test value as the webhook
    clock = Clock()
    readings = FakeReadings(clock)
    driver = FakeDriver(readings)
    calls: list = []

    async def handler(req: httpx.Request) -> httpx.Response:
        calls.append((req.method, f"{req.url.host}{req.url.path}"))
        return httpx.Response(200, json={})

    s = config.Settings(data_dir=root / "data", log_root=root / "logs", platform_key="pk", project="clockbot",
                        agent_key="agent-test-key", approval_token="approve-test-token",
                        harness_key="harness-test-key", webhook_token="hook-test-token")
    out = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    app = opsapp.create_app(s, http=out, clock=clock, drivers={"docker": driver}, readings=readings)
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://opsapi")
    return Rig(app, client, driver, readings, clock, s, path, calls)


@pytest.fixture
def rig(tmp_path, monkeypatch) -> Rig:
    return build(tmp_path, monkeypatch)


# ---- worlds the readings can be in ------------------------------------------------------------------------

def healthy(r: Rig) -> None:
    now = r.clock()
    for svc in ("web", "db"):
        for name, v in (("up", 1), ("latency_s", 0.1), ("running", 1), ("starts_10m", 0), ("oom", 0),
                        ("memory_ratio", 0.2), ("last_change_at", now - 7200)):
            r.readings.set(f"{svc}.{name}", v)


def web_failing(r: Rig) -> None:
    """web is down, slow, out of memory and was not just restarted; db is fine: a restart of web is justified."""
    healthy(r)
    r.readings.set("web.up", 0)
    r.readings.set("web.latency_s", 9.0)
    r.readings.set("web.memory_ratio", 0.95)
    r.readings.set("web.oom", 1)


# ---- helpers ----------------------------------------------------------------------------------------------

def body(params=None, key="idem-key-9999", **kw) -> dict:
    return {"params": params or {}, "incident_id": "inc-test-1", "idempotency_key": key, **kw}


async def run(r: Rig, action: str, params=None, **kw) -> httpx.Response:
    kw.setdefault("key", r.key())
    key = kw.pop("key")
    return await r.client.post(f"/v1/ops/{action}", json=body(params, key, **kw), headers=AGENT)


async def alert(r: Rig, name="HighErrorRate", service="web", status="firing", fp=None) -> None:
    payload = {"alerts": [{"status": status, "fingerprint": fp or f"fp-{name}-{service}",
                           "labels": {"alertname": name, "service": service, "severity": "page"},
                           "annotations": {"summary": "x"}, "startsAt": "2027-01-15T08:00:00Z"}]}
    resp = await r.client.post("/v1/alerts/webhook", json=payload, headers=WEBHOOK)
    assert resp.status_code == 200, resp.text


async def entries(r: Rig) -> list[dict]:
    return (await r.client.get("/v1/oplog")).json()["entries"]


async def kinds(r: Rig) -> list[str]:
    return [e["kind"] for e in await entries(r)]


def states(resp: httpx.Response) -> dict[str, str]:
    return {c["name"]: c["state"] for c in resp.json()["checks"]}


async def approved(r: Rig, action: str, params=None) -> str:
    ask = await r.client.post("/v1/approvals", json={"incident_id": "inc-test-1", "op": action,
                                                     "params": params or {}, "question": "may I?", "pick": "yes"},
                              headers=AGENT)
    assert ask.status_code == 200, ask.text
    aid = ask.json()["id"]
    d = await r.client.post(f"/v1/approvals/{aid}/decide", json={"decision": "approve"}, headers=TOKEN)
    assert d.status_code == 200, d.text
    return aid


async def approval_used(r: Rig, aid: str) -> bool:
    return (await r.client.get(f"/v1/approvals/{aid}")).json()["used"]


async def assert_nothing_ran(r: Rig) -> None:
    assert r.driver.steps_calls == [], "the driver was asked for steps"
    assert "job_started" not in await kinds(r), "a job was started"


async def settle(r: Rig, job_id: str) -> dict:
    for _ in range(300):
        j = (await r.client.get(f"/v1/jobs/{job_id}", headers=AGENT)).json()
        if j["status"] != "running":
            return j
        await asyncio.sleep(0.01)
    raise AssertionError("the job never finished")


async def start_held_job(r: Rig) -> str:
    """A restart_web job that is still running: its middle step waits for r.driver.hold."""
    web_failing(r)
    await alert(r)
    r.driver.hold = asyncio.Event()
    resp = await run(r, "restart_web", wait_s=0)
    assert resp.status_code == 200 and resp.json()["status"] == "running", resp.text
    return resp.json()["job_id"]


async def release(r: Rig, job_id: str) -> dict:
    r.driver.hold.set()
    return await settle(r, job_id)


# ---- the fakes and the file themselves (checked so a bad fake cannot make a test pass) -------------------------

def test_the_test_profile_is_valid_yaml_with_every_kind_of_action_the_brief_names():
    doc = yaml.safe_load(make_profile())
    assert {a["mode"] for a in doc["actions"].values()} == {"watch", "ask", "auto"}
    assert any(len(a["targets"]) == 2 for a in doc["actions"].values())
    assert any("params" in a for a in doc["actions"].values())
    assert list(doc["runbooks"]) == ["HighErrorRate"]
    assert {doc["services"][s]["platform"]["kind"] for s in doc["services"]} == {"docker"}
    # A YAML key `on` is read as the boolean True by yaml.safe_load; the file must not carry one.
    assert yaml.safe_load("body: {on: true}") == {"body": {True: True}}
    assert all(True not in a.get("http", {}).get("body", {}) for a in doc["actions"].values())


async def test_fake_readings_never_invent_a_number():
    clock = Clock()
    rd = FakeReadings(clock)
    assert rd.read("web.up").state == "not_checked" and rd.read("web.up").value is None
    rd.set("web.up", 1)
    assert rd.read("web.up").state == "ok" and rd.read("web.up").value == 1
    assert (await rd.read("web.up")).value == 1  # also works when the caller awaits it
    rd.dead("web.up")
    assert rd.read("web.up").state == "not_checked"


async def test_fake_driver_records_every_steps_call_and_every_step_that_runs():
    clock = Clock()
    d = FakeDriver(FakeReadings(clock))
    assert d.steps_calls == [] and d.ran == []
    steps = await d.steps("restart", "target:web", {"service": "web"})
    assert [c.verb for c in d.steps_calls] == ["restart"] and service_of(d.steps_calls[0].target) == "web"
    assert d.ran == []  # nothing runs until the job runs the steps
    for st in steps:
        await st.fn(None)
    assert d.ran == ["first", "hold", "last"]


# ---- start ------------------------------------------------------------------------------------------------

async def test_start_with_a_good_file_logs_config_loaded_and_state_shows_the_profile(rig):
    cl = [e for e in await entries(rig) if e["kind"] == "config_loaded"]
    assert len(cl) == 1
    assert cl[0]["why"] == "start" and cl[0]["sha256"] == sha_of(rig.path) and cl[0]["mode_table"] == MODES
    st = (await rig.client.get("/v1/state")).json()
    assert st["profile"]["sha256"] == sha_of(rig.path)
    assert st["profile"]["mode_table"] == MODES
    assert str(rig.path.parent) not in json.dumps(st), "the state shows more than the file's name"
    assert "lockdown" in st and "epoch" in st  # what it showed before is still there


def _broken_text() -> str:
    return make_profile(extra_actions=BROKEN_EXTRA, app_extra=f', api_key: "{BROKEN_SECRET}"')


def test_start_with_a_broken_file_fails_and_names_every_reason(tmp_path, monkeypatch, capsys):
    from clockbot.profile import ProfileError
    with pytest.raises((ProfileError, SystemExit)) as ei:
        build(tmp_path, monkeypatch, text=_broken_text())
    exc = ei.value
    out = capsys.readouterr()
    text = str(exc) + out.out + out.err
    if isinstance(exc, ProfileError):
        assert len(exc.reasons) >= 2
        text += " ".join(f"{r.path} {r.message}" for r in exc.reasons)
    assert "bad_verb" in text and "bad_target" in text, text
    assert BROKEN_SECRET not in text


def test_the_process_exits_non_zero_with_one_reason_per_line_and_never_falls_back_to_legacy(tmp_path):
    path = tmp_path / "clockbot.yaml"
    path.write_text(_broken_text(), encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if k in ("PATH", "SYSTEMROOT", "TEMP", "TMP", "HOME")}
    env.update(CLOCKBOT_PROFILE=str(path), DATA_DIR=str(tmp_path / "data"), LOG_ROOT=str(tmp_path / "logs"))
    try:
        p = subprocess.run([sys.executable, "-m", "clockbot.opsapi"], cwd=REPO, env=env, capture_output=True,
                           text=True, timeout=12)
    except subprocess.TimeoutExpired:
        pytest.fail("the ops API kept running with a broken setup file (a silent fallback or a ignored file)")
    assert p.returncode != 0
    lines = (p.stdout + p.stderr).splitlines()
    verb_lines = [ln for ln in lines if "bad_verb" in ln]
    target_lines = [ln for ln in lines if "bad_target" in ln]
    assert verb_lines and target_lines, p.stdout + p.stderr
    assert not set(verb_lines) & set(target_lines), "two reasons share a line"
    assert BROKEN_SECRET not in p.stdout + p.stderr


@pytest.mark.parametrize("value", ["legacy", None])
async def test_legacy_or_unset_keeps_todays_op_table(tmp_path, monkeypatch, value):
    r = build(tmp_path, monkeypatch, env_value=value, unset=value is None)
    bad = await r.client.post("/v1/ops/switch_back", json=body({"to_color": "green"}), headers=AGENT)
    assert bad.status_code == 422 and bad.json()["reason"] == "bad_params"  # a legacy op, validated as before
    gone = await r.client.post("/v1/ops/restart_web", json=body(), headers=AGENT)
    assert gone.status_code == 404 and gone.json()["reason"] == "unknown_op"  # an id only the test file has


# ---- the action registry, /v1/check, params ---------------------------------------------------------------

@pytest.mark.parametrize("action", sorted(MODES))
async def test_check_reports_mode_and_verb_next_to_todays_fields(rig, action):
    params = {"service": "web"} if action == "restart_any" else {"level": "info"} if action == "set_level" else {}
    r = await rig.client.post(f"/v1/check/{action}", json={"params": params}, headers=AGENT)
    assert r.status_code == 200, r.text
    j = r.json()
    assert j["mode"] == MODES[action] and j["verb"] == VERBS_OF[action]
    for today in ("params", "would_run", "lockdown", "checks"):
        assert today in j
    await assert_nothing_ran(rig)


async def test_check_needs_the_agent_key_and_knows_only_the_files_ids(rig):
    assert (await rig.client.post("/v1/check/restart_web", json={})).status_code == 401
    for gone in ("switch_back", "restart_service", "set_flag", "compress_logs", "rollback", "scale", "delete"):
        r = await rig.client.post(f"/v1/check/{gone}", json={}, headers=AGENT)
        assert r.status_code == 404, gone


async def test_check_refuses_bad_params_like_the_op_does(rig):
    r = await rig.client.post("/v1/check/set_level", json={"params": {"level": "trace"}}, headers=AGENT)
    assert r.status_code == 422
    r = await rig.client.post("/v1/check/restart_any", json={"params": {}}, headers=AGENT)
    assert r.status_code == 422


async def test_the_implicit_service_param_is_an_enum_of_the_targets(rig):
    for params in ({}, {"service": "payments"}, {"service": "web; rm -rf /"}, {"service": "WEB"}, {"service": 1},
                   {"service": ["web"]}, {"service": "web", "extra": "x"}):
        r = await run(rig, "restart_any", params)
        assert r.status_code == 422 and r.json()["reason"] == "bad_params", params
    for svc in ("web", "db"):  # both declared targets pass validation and meet the mode gate (ask, no approval)
        r = await run(rig, "restart_any", {"service": svc})
        assert r.status_code == 409 and r.json()["reason"] == "approval_required", svc
    await assert_nothing_ran(rig)


async def test_a_single_target_action_takes_no_service_and_nothing_adds_a_target(rig):
    web_failing(rig)
    await alert(rig)
    for params in ({"service": "db"}, {"service": "web"}, {"targets": ["db"]}, {"target": "db"}):
        r = await run(rig, "restart_web", params)
        assert r.status_code == 422 and r.json()["reason"] == "bad_params", params
    for extra in ({"targets": ["db"]}, {"target": "db"}, {"service": "db"}, {"action": "restart_any"}):
        r = await rig.client.post("/v1/ops/restart_web", json={**body(key=rig.key()), **extra}, headers=AGENT)
        assert r.status_code == 422, extra
    await assert_nothing_ran(rig)


async def test_enum_params_refuse_any_off_list_value_and_nothing_adds_a_value(rig):
    for params in ({"level": "trace"}, {"level": "DEBUG"}, {"level": "debug "}, {"level": "info; rm"}, {"level": ""},
                   {"level": 1}, {"level": None}, {"level": ["debug"]}, {}, {"level": "debug", "extra": "x"},
                   {"other": "debug"}):
        r = await run(rig, "set_level", params)
        assert r.status_code == 422 and r.json()["reason"] == "bad_params", params
    for ok in ("info", "debug"):  # on the list: past validation, stopped by the mode gate (watch)
        r = await run(rig, "set_level", {"level": ok})
        assert r.status_code == 409 and r.json()["reason"] == "mode_watch", ok
    await assert_nothing_ran(rig)


async def test_an_unknown_action_id_is_404_unknown_op_whatever_the_body_says(rig):
    for action in ("nope", "switch_back", "delete", "Restart_web", "restart_web%20"):
        r = await rig.client.post(f"/v1/ops/{action}", json={"bogus": 1}, headers=AGENT)
        assert r.status_code == 404 and r.json()["reason"] == "unknown_op", action
    assert ("refused", "unknown_op") in [(e["kind"], e.get("reason")) for e in await entries(rig)]
    await assert_nothing_ran(rig)


async def test_ops_still_need_the_agent_key(rig):
    for h in ({}, {"X-Agent-Key": "wrong"}, {"X-Agent-Key": ""}):
        r = await rig.client.post("/v1/ops/restart_web", json=body(), headers=h)
        assert r.status_code == 401


# ---- run_op order: unknown id -> bad params -> idempotency replay -> op lock -> lockdown -> busy -> mode
#      -> checks -> job ----------------------------------------------------------------------------------------

async def test_bad_params_beat_lockdown(rig):
    assert (await rig.client.post("/v1/lockdown", json={"by": "t"})).status_code == 200
    r = await run(rig, "set_level", {"level": "trace"})
    assert r.status_code == 422 and r.json()["reason"] == "bad_params"


async def test_a_replayed_key_beats_lockdown_and_returns_the_first_answer(rig):
    web_failing(rig)
    await alert(rig)
    first = await run(rig, "restart_web", key="idem-key-first")
    assert first.status_code == 200 and first.json()["status"] == "done"
    await rig.client.post("/v1/lockdown", json={"by": "t"})
    again = await rig.client.post("/v1/ops/restart_web", json=body(key="idem-key-first"), headers=AGENT)
    assert again.status_code == 200 and again.json()["job_id"] == first.json()["job_id"]
    assert len(rig.driver.steps_calls) == 1


async def test_bad_params_beat_a_replayed_key(rig):
    web_failing(rig)
    await alert(rig)
    assert (await run(rig, "restart_web", key="idem-key-first")).status_code == 200
    r = await rig.client.post("/v1/ops/restart_web", json=body({"service": "db"}, "idem-key-first"), headers=AGENT)
    assert r.status_code == 422 and r.json()["reason"] == "bad_params"


@pytest.mark.parametrize("action,params", [("set_level", {"level": "info"}), ("restart_any", {"service": "web"}),
                                           ("restart_web", {})])
async def test_lockdown_beats_busy_and_mode(rig, action, params):
    job_id = await start_held_job(rig)
    await rig.client.post("/v1/lockdown", json={"by": "t"})
    r = await run(rig, action, params)
    assert r.status_code == 409 and r.json()["reason"] == "lockdown"  # not busy, not mode_watch, not approval_required
    await release(rig, job_id)


@pytest.mark.parametrize("action,params", [("set_level", {"level": "info"}), ("restart_any", {"service": "web"}),
                                           ("restart_web", {})])
async def test_lockdown_beats_mode_when_idle_too(rig, action, params):
    await rig.client.post("/v1/lockdown", json={"by": "t"})
    r = await run(rig, action, params)
    assert r.status_code == 409 and r.json()["reason"] == "lockdown"
    await assert_nothing_ran(rig)


@pytest.mark.parametrize("action,params", [("set_level", {"level": "info"}), ("restart_any", {"service": "web"}),
                                           ("restart_web", {})])
async def test_busy_beats_mode_and_checks(rig, action, params):
    job_id = await start_held_job(rig)
    n_calls = len(rig.driver.steps_calls)
    r = await run(rig, action, params)
    assert r.status_code == 409 and r.json()["reason"] == "busy"
    assert len(rig.driver.steps_calls) == n_calls
    assert (await release(rig, job_id))["status"] == "done"


async def test_mode_beats_checks_in_watch_whether_the_checks_are_met_or_not(rig):
    for db_up in (1, 0):  # the evidence of set_level is "db is down"
        rig.readings.set("db.up", db_up)
        r = await run(rig, "set_level", {"level": "debug"})
        assert r.status_code == 409 and r.json()["reason"] == "mode_watch", db_up
    await assert_nothing_ran(rig)


@pytest.mark.parametrize("world", ["met", "not_met", "dead"])
async def test_mode_beats_checks_in_ask(rig, world):
    if world == "met":
        web_failing(rig)
        await alert(rig)
    elif world == "not_met":
        healthy(rig)
        await alert(rig)
    r = await run(rig, "restart_any", {"service": "web"})
    assert r.status_code == 409 and r.json()["reason"] == "approval_required"
    assert r.json()["checks"]
    await assert_nothing_ran(rig)


async def test_checks_come_before_the_job_in_auto(rig):
    healthy(rig)  # nothing is failing
    await alert(rig)
    r = await run(rig, "restart_web")
    assert r.status_code == 409 and r.json()["reason"] == "precondition_not_met"
    await assert_nothing_ran(rig)


# ---- mode watch -------------------------------------------------------------------------------------------

@pytest.mark.parametrize("action,params", [("set_level", {"level": "debug"}), ("maint_off", {})])
async def test_watch_refuses_with_the_checks_and_the_command_to_allow_it(rig, action, params):
    rig.readings.set("db.up", 1)
    r1 = await run(rig, action, params)
    assert r1.status_code == 409 and r1.json()["reason"] == "mode_watch"
    j = r1.json()
    assert j["allow_cmd"] == f"python tools/setup.py allow {action} ask"
    assert isinstance(j["checks"], list) and j["checks"]
    rig.readings.set("db.up", 0)
    r2 = await run(rig, action, params)
    assert r2.json()["reason"] == "mode_watch"
    assert states(r1) != states(r2), "the checks were not evaluated: they read the same whatever the evidence says"


async def test_watch_logs_op_refused_with_the_checks_and_creates_no_job_no_call_no_approval(rig):
    rig.readings.set("db.up", 0)
    r = await run(rig, "set_level", {"level": "info"})
    assert r.json()["reason"] == "mode_watch"
    refused = [e for e in await entries(rig) if e["kind"] == "op_refused"]
    assert len(refused) == 1 and refused[0]["checks"] == r.json()["checks"]
    assert "set_level" in json.dumps(refused[0])
    await assert_nothing_ran(rig)
    assert (await rig.client.get("/v1/approvals")).json()["pending"] == []


async def test_an_approval_does_not_lift_watch(rig):
    aid = await approved(rig, "set_level", {"level": "info"})
    rig.readings.set("db.up", 0)
    await alert(rig)
    r = await run(rig, "set_level", {"level": "info"}, approval_id=aid)
    assert r.status_code == 409 and r.json()["reason"] == "mode_watch"
    assert await approval_used(rig, aid) is False
    await assert_nothing_ran(rig)


# ---- mode ask ---------------------------------------------------------------------------------------------

async def test_ask_without_an_approval_is_refused_with_the_checks(rig):
    web_failing(rig)
    await alert(rig)
    r = await run(rig, "restart_any", {"service": "web"})
    assert r.status_code == 409 and r.json()["reason"] == "approval_required"
    assert r.json()["checks"] and "allow_cmd" not in r.json()
    await assert_nothing_ran(rig)


async def test_ask_with_a_pending_or_wrong_approval_is_refused_and_not_consumed(rig):
    web_failing(rig)
    await alert(rig)
    ask = await rig.client.post("/v1/approvals", json={"incident_id": "inc-test-1", "op": "restart_any",
                                                       "params": {"service": "web"}, "question": "q", "pick": "p"},
                                headers=AGENT)
    aid = ask.json()["id"]
    r = await run(rig, "restart_any", {"service": "web"}, approval_id=aid)  # still pending
    assert r.status_code == 409 and r.json()["reason"] == "approval_invalid"
    await rig.client.post(f"/v1/approvals/{aid}/decide", json={"decision": "approve"}, headers=TOKEN)
    r = await run(rig, "restart_any", {"service": "db"}, approval_id=aid)  # approved for web, asked for db
    assert r.status_code == 409 and r.json()["reason"] == "approval_invalid"
    r = await run(rig, "restart_web", approval_id=aid)  # approved for another action
    assert r.status_code == 409 and r.json()["reason"] == "approval_invalid"
    assert await approval_used(rig, aid) is False
    await assert_nothing_ran(rig)


async def test_ask_with_an_approval_and_evidence_that_reads_met_runs_once(rig):
    web_failing(rig)
    await alert(rig)
    aid = await approved(rig, "restart_any", {"service": "web"})
    r = await run(rig, "restart_any", {"service": "web"}, approval_id=aid)
    assert r.status_code == 200 and r.json()["status"] == "done", r.text
    assert [(c.verb, service_of(c.target)) for c in rig.driver.steps_calls] == [("restart", "web")]
    assert rig.driver.ran == ["first", "hold", "last"]
    assert await approval_used(rig, aid) is True
    again = await run(rig, "restart_any", {"service": "web"}, approval_id=aid)
    assert again.status_code == 409 and again.json()["reason"] == "approval_invalid"
    assert len(rig.driver.steps_calls) == 1


async def test_ask_with_an_approval_but_failing_evidence_is_refused_and_the_approval_stays_usable(rig):
    healthy(rig)  # the approval was asked for, but web is fine now
    await alert(rig)
    aid = await approved(rig, "restart_any", {"service": "web"})
    r = await run(rig, "restart_any", {"service": "web"}, approval_id=aid)
    assert r.status_code == 409 and r.json()["reason"] == "precondition_not_met"
    st = states(r)
    assert st["runbook_allows"] == "met"
    assert [n for n, s in st.items() if s != "met"], "no check reads not met, yet the run was refused"
    assert await approval_used(rig, aid) is False
    await assert_nothing_ran(rig)
    web_failing(rig)  # the evidence now reads met: the same approval releases the run
    ok = await run(rig, "restart_any", {"service": "web"}, approval_id=aid)
    assert ok.status_code == 200 and ok.json()["status"] == "done", ok.text
    assert await approval_used(rig, aid) is True
    assert [c.verb for c in rig.driver.steps_calls] == ["restart"]


async def test_an_approval_with_a_when_check_that_reads_unmet_is_refused_too(rig):
    rig.readings.set("db.up", 1)  # maint_on needs "db is down"
    await alert(rig)
    aid = await approved(rig, "maint_on")
    r = await run(rig, "maint_on", approval_id=aid)
    assert r.status_code == 409 and r.json()["reason"] == "precondition_not_met"
    assert states(r)["runbook_allows"] == "met"
    assert await approval_used(rig, aid) is False
    await assert_nothing_ran(rig)


async def test_an_approval_with_a_dead_reading_is_refused_never_released(rig):
    web_failing(rig)
    await alert(rig)
    aid = await approved(rig, "restart_any", {"service": "web"})
    for name in ("web.up", "web.memory_ratio", "web.oom", "web.latency_s", "web.running", "web.starts_10m"):
        rig.readings.dead(name)
    r = await run(rig, "restart_any", {"service": "web"}, approval_id=aid)
    assert r.status_code == 409 and r.json()["reason"] == "precondition_not_met"
    assert await approval_used(rig, aid) is False
    await assert_nothing_ran(rig)


async def test_an_approval_releases_only_the_runbook_gate(rig):
    web_failing(rig)  # evidence reads met; no alert is firing, so the runbook gate alone is not met
    plain = await rig.client.post("/v1/check/restart_any", json={"params": {"service": "web"}}, headers=AGENT)
    assert states(plain)["runbook_allows"] == "not_met"
    aid = await approved(rig, "restart_any", {"service": "web"})
    r = await run(rig, "restart_any", {"service": "web"}, approval_id=aid)
    assert r.status_code == 200 and r.json()["status"] == "done", r.text
    assert [c.verb for c in rig.driver.steps_calls] == ["restart"]


# ---- mode auto --------------------------------------------------------------------------------------------

async def test_auto_runs_when_the_alert_and_the_evidence_agree(rig):
    web_failing(rig)
    await alert(rig)
    r = await run(rig, "restart_web")
    assert r.status_code == 200 and r.json()["status"] == "done", r.text
    assert [(c.verb, service_of(c.target)) for c in rig.driver.steps_calls] == [("restart", "web")]
    assert rig.driver.ran == ["first", "hold", "last"]
    assert (await kinds(rig)).count("job_started") == 1


async def test_auto_without_an_alert_is_refused_on_the_runbook_gate(rig):
    web_failing(rig)
    r = await run(rig, "restart_web")
    assert r.status_code == 409 and r.json()["reason"] == "precondition_not_met"
    assert states(r)["runbook_allows"] == "not_met"
    await assert_nothing_ran(rig)


async def test_auto_with_an_alert_but_a_healthy_service_is_refused_on_the_evidence(rig):
    healthy(rig)
    await alert(rig)
    r = await run(rig, "restart_web")
    assert r.status_code == 409 and r.json()["reason"] == "precondition_not_met"
    st = states(r)
    assert st["runbook_allows"] == "met" and [n for n, s in st.items() if s != "met"]
    await assert_nothing_ran(rig)


async def test_auto_with_dead_readings_is_refused_and_never_reads_as_met(rig):
    await alert(rig)  # no reading is set at all: every source is dead
    r = await run(rig, "restart_web")
    assert r.status_code == 409 and r.json()["reason"] == "precondition_not_met"
    assert set(states(r).values()) != {"met"}
    await assert_nothing_ran(rig)


async def test_auto_budget_is_the_files_two_per_hour_and_an_approval_cannot_lift_it(rig):
    web_failing(rig)
    await alert(rig)
    assert [(await run(rig, "restart_web")).status_code for _ in range(2)] == [200, 200]
    third = await run(rig, "restart_web")
    assert third.status_code == 409 and third.json()["reason"] == "precondition_not_met"
    assert states(third)["budget"] == "not_met"
    aid = await approved(rig, "restart_web")
    r = await run(rig, "restart_web", approval_id=aid)
    assert r.status_code == 409 and r.json()["reason"] == "precondition_not_met"
    assert states(r)["budget"] == "not_met"
    assert await approval_used(rig, aid) is False
    assert len(rig.driver.steps_calls) == 2


async def test_auto_with_an_approval_still_needs_the_evidence(rig):
    healthy(rig)
    aid = await approved(rig, "restart_web")
    r = await run(rig, "restart_web", approval_id=aid)  # no alert (gate released) but web is healthy
    assert r.status_code == 409 and r.json()["reason"] == "precondition_not_met"
    assert await approval_used(rig, aid) is False
    web_failing(rig)
    ok = await run(rig, "restart_web", approval_id=aid)
    assert ok.status_code == 200, ok.text


async def test_the_gate_is_bound_to_the_service_the_alert_names(rig):
    await alert(rig, "HighErrorRate", "web")
    web = await rig.client.post("/v1/check/restart_any", json={"params": {"service": "web"}}, headers=AGENT)
    db = await rig.client.post("/v1/check/restart_any", json={"params": {"service": "db"}}, headers=AGENT)
    assert states(web)["runbook_allows"] == "met"
    assert states(db)["runbook_allows"] == "not_met"  # no alert is routed to db


async def test_an_alert_without_its_own_runbook_uses_the_services_actions_only(rig):
    await alert(rig, "SomethingElse", "db")  # no runbook of its own: every action whose targets include db
    for action, params, want in (("restart_any", {"service": "db"}, "met"), ("restart_any", {"service": "web"}, "not_met"),
                                 ("restart_web", {}, "not_met"), ("maint_on", {}, "not_met")):
        r = await rig.client.post(f"/v1/check/{action}", json={"params": params}, headers=AGENT)
        assert states(r)["runbook_allows"] == want, (action, params)


async def test_an_alert_naming_no_declared_service_allows_nothing(rig):
    await alert(rig, "HighErrorRate", "ghost")
    for action, params in (("restart_web", {}), ("restart_any", {"service": "web"}), ("maint_on", {})):
        r = await rig.client.post(f"/v1/check/{action}", json={"params": params}, headers=AGENT)
        assert states(r)["runbook_allows"] == "not_met", action


# ---- kill and lockdown ------------------------------------------------------------------------------------

@pytest.mark.parametrize("action,params", [("set_level", {"level": "info"}), ("restart_any", {"service": "web"}),
                                           ("restart_web", {})])
async def test_lockdown_works_with_no_token_in_every_mode_and_unlock_still_needs_one(rig, action, params):
    r = await rig.client.post("/v1/lockdown", json={"by": "t"})  # no headers at all
    assert r.status_code == 200 and r.json()["locked"] is True
    assert (await rig.client.get("/v1/state")).json()["lockdown"]["locked"] is True
    assert (await run(rig, action, params)).json()["reason"] == "lockdown"
    assert (await rig.client.post("/v1/unlock", json={"by": "x"})).status_code == 401
    assert (await rig.client.post("/v1/unlock", json={"by": "x"}, headers=AGENT)).status_code == 401
    assert (await rig.client.post("/v1/unlock", json={"by": "x"}, headers=TOKEN)).status_code == 200
    assert (await run(rig, action, params)).json()["reason"] != "lockdown"


@pytest.mark.parametrize("action,params", [("set_level", {"level": "info"}), ("restart_any", {"service": "web"}),
                                           ("restart_web", {})])
async def test_kill_works_with_no_token_in_every_mode(rig, action, params):
    r = await rig.client.post("/v1/kill", json={"by": "t"})  # no headers at all
    assert r.status_code == 200 and r.json()["locked"] is True
    assert (await rig.client.get("/v1/state")).json()["lockdown"]["locked"] is True
    assert (await run(rig, action, params)).json()["reason"] == "lockdown"
    assert any(p.endswith("/control/kill") for _, p in rig.http_calls)
    await assert_nothing_ran(rig)


async def test_kill_cancels_a_running_auto_job_between_steps(rig):
    job_id = await start_held_job(rig)
    for _ in range(50):
        if "hold" in rig.driver.ran:
            break
        await asyncio.sleep(0.01)
    assert "hold" in rig.driver.ran
    r = await rig.client.post("/v1/kill", json={"by": "t"})
    assert r.status_code == 200
    j = (await rig.client.get(f"/v1/jobs/{job_id}", headers=AGENT)).json()
    assert j["status"] == "cancelled"
    assert "last" not in rig.driver.ran
    assert (await run(rig, "restart_web")).json()["reason"] == "lockdown"


async def test_kill_denies_a_pending_approval_in_a_profile_too(rig):
    ask = await rig.client.post("/v1/approvals", json={"incident_id": "inc-test-1", "op": "restart_any",
                                                       "params": {"service": "web"}, "question": "q", "pick": "p"},
                                headers=AGENT)
    aid = ask.json()["id"]
    await rig.client.post("/v1/kill", json={"by": "t"})
    assert (await rig.client.get(f"/v1/approvals/{aid}")).json()["status"] == "denied"


# ---- reload -----------------------------------------------------------------------------------------------

async def reload(r: Rig, headers=TOKEN) -> httpx.Response:
    return await r.client.post("/v1/reload", headers=headers)


@pytest.mark.parametrize("headers", [{}, AGENT, {"X-Approval-Token": "wrong"}, {"X-Approval-Token": ""}])
async def test_reload_needs_the_approval_token(rig, headers):
    old = sha_of(rig.path)
    rig.path.write_text(make_profile(level_mode="ask"), encoding="utf-8")
    r = await reload(rig, headers)
    assert r.status_code == 401
    st = (await rig.client.get("/v1/state")).json()["profile"]
    assert st["sha256"] == old and st["mode_table"] == MODES  # nothing was read


async def test_reload_during_a_running_job_is_busy_and_changes_nothing(rig):
    old = sha_of(rig.path)
    job_id = await start_held_job(rig)
    rig.path.write_text(make_profile(level_mode="ask"), encoding="utf-8")
    r = await reload(rig)
    assert r.status_code == 409 and "busy" in r.text
    st = (await rig.client.get("/v1/state")).json()["profile"]
    assert st["sha256"] == old and st["mode_table"] == MODES
    await release(rig, job_id)
    assert (await reload(rig)).status_code == 200  # once the job is over it goes through
    assert (await rig.client.get("/v1/state")).json()["profile"]["mode_table"]["set_level"] == "ask"


async def test_reload_of_a_broken_file_is_422_with_every_reason_and_keeps_the_old_modes(rig):
    old = sha_of(rig.path)
    web_failing(rig)
    await alert(rig)
    rig.path.write_text(_broken_text(), encoding="utf-8")
    r = await reload(rig)
    assert r.status_code == 422
    assert "bad_verb" in r.text and "bad_target" in r.text, r.text
    assert BROKEN_SECRET not in r.text
    st = (await rig.client.get("/v1/state")).json()["profile"]
    assert st["sha256"] == old and st["mode_table"] == MODES
    chk = await rig.client.post("/v1/check/restart_web", json={}, headers=AGENT)
    assert chk.json()["mode"] == "auto"
    assert (await rig.client.post("/v1/check/bad_verb", json={}, headers=AGENT)).status_code == 404
    assert (await run(rig, "restart_web")).status_code == 200  # the old table still decides
    shas = [e.get("sha256") for e in await entries(rig) if e["kind"] == "config_loaded"]
    assert shas == [old], "a load that did not happen was logged"


async def test_reload_of_a_good_file_swaps_the_mode_table_and_the_action_list(rig):
    old = sha_of(rig.path)
    new_text = make_profile(restart_web_mode="ask", include_level=False,
                            extra_actions="  restart_db: {verb: restart, targets: [db], mode: watch}\n")
    rig.path.write_text(new_text, encoding="utf-8")
    r = await reload(rig)
    assert r.status_code == 200, r.text
    new = sha_of(rig.path)
    assert new != old
    table = {"restart_web": "ask", "restart_any": "ask", "maint_on": "ask", "maint_off": "watch", "restart_db": "watch"}
    st = (await rig.client.get("/v1/state")).json()["profile"]
    assert st["sha256"] == new and st["mode_table"] == table
    assert (await rig.client.post("/v1/check/restart_web", json={}, headers=AGENT)).json()["mode"] == "ask"
    assert (await rig.client.post("/v1/check/restart_db", json={}, headers=AGENT)).json()["mode"] == "watch"
    assert (await rig.client.post("/v1/check/set_level", json={"params": {"level": "info"}},
                                  headers=AGENT)).status_code == 404  # gone from the file, gone from the API
    assert (await run(rig, "set_level", {"level": "info"})).json()["reason"] == "unknown_op"
    assert (await run(rig, "restart_web")).json()["reason"] == "approval_required"  # the new mode is in force
    assert (await run(rig, "restart_db")).json()["reason"] == "mode_watch"
    web_failing(rig)
    await alert(rig)
    assert (await run(rig, "restart_web")).json()["reason"] == "approval_required"
    cl = [e for e in await entries(rig) if e["kind"] == "config_loaded"]
    assert [e["why"] for e in cl] == ["start", "reload"]
    assert cl[1]["sha256"] == new and cl[1]["previous_sha256"] == old and cl[1]["mode_table"] == table
    assert cl[0]["sha256"] == old


async def test_reload_keeps_the_alert_book_the_idempotency_keys_and_the_budget_history(rig):
    web_failing(rig)
    await alert(rig)
    first = await run(rig, "restart_web", key="idem-key-first")
    second = await run(rig, "restart_web", key="idem-key-second")
    assert first.status_code == second.status_code == 200
    rig.path.write_text(make_profile(level_mode="ask", restart_web_mode="auto"), encoding="utf-8")
    assert (await reload(rig)).status_code == 200
    # the alert book: the alert that fired before is still firing
    firing = (await rig.client.get("/v1/alerts", headers=AGENT)).json()["firing"]
    assert [a["fingerprint"].split(":", 1)[1] for a in firing] == ["fp-HighErrorRate-web"]  # P5-7: the book key
    # idempotency keys: a replay answers with the first run and runs nothing
    again = await rig.client.post("/v1/ops/restart_web", json=body(key="idem-key-first"), headers=AGENT)
    assert again.status_code == 200 and again.json()["job_id"] == first.json()["job_id"]
    assert again.json()["status"] == first.json()["status"]
    assert len(rig.driver.steps_calls) == 2
    # the budget history: two runs in the last hour are still two runs
    third = await run(rig, "restart_web")
    assert third.status_code == 409 and states(third)["budget"] == "not_met"
    assert len(rig.driver.steps_calls) == 2


async def test_a_replayed_key_after_a_reload_that_changes_the_mode_still_gets_the_first_answer(rig):
    web_failing(rig)
    await alert(rig)
    first = await run(rig, "restart_web", key="idem-key-first")
    assert first.status_code == 200
    rig.path.write_text(make_profile(restart_web_mode="watch"), encoding="utf-8")
    assert (await reload(rig)).status_code == 200
    again = await rig.client.post("/v1/ops/restart_web", json=body(key="idem-key-first"), headers=AGENT)
    assert again.status_code == 200 and again.json()["job_id"] == first.json()["job_id"]
    fresh = await run(rig, "restart_web")
    assert fresh.status_code == 409 and fresh.json()["reason"] == "mode_watch"
    assert len(rig.driver.steps_calls) == 1


async def test_reload_does_not_touch_lockdown(rig):
    await rig.client.post("/v1/lockdown", json={"by": "t"})
    rig.path.write_text(make_profile(level_mode="ask"), encoding="utf-8")
    assert (await reload(rig)).status_code == 200
    assert (await rig.client.get("/v1/state")).json()["lockdown"]["locked"] is True
    assert (await run(rig, "set_level", {"level": "info"})).json()["reason"] == "lockdown"
