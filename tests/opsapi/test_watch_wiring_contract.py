"""Part 5 contract tests for the ops API wiring of the built-in rules (through `create_app`).

Written blind: from the design map (4.1-4.7 and 1.4), the lead's calls (p5-common.md) and the
contract section 9 (`create_app(settings, http=None, ..., drivers=None, readings=None)`, the start
env `CLOCKBOT_PROFILE`). Nothing here reads the builder's code. The worlds are fakes: a real
`ReadingsSource` over an httpx MockTransport with a fake driver for the probes and the driver state,
a second MockTransport for everything the ops API itself calls (the agent), a fake clock.

Known-bads covered (each a test that goes red when the wiring is wrong):
  H6  a builtin ServiceDown releases restart_web's runbook gate (an alert in a book the gate never
      reads fails it); the forward and /v1/alerts carry `labels.service` and a top-level `service`;
      /v1/alerts keeps every legacy key; an alert reaches the agent only after its `alert` log line
      (builtin and a webhook source alike).
  H7  with `rules: off` the readings poll still runs and the restart template reads live readings,
      while no rule is evaluated.
  M3  a restart with a firing builtin line: no forward at start, one forward at the first fresh MET.
  M4  a reload with the rule off withdraws the alert at once: the gate reads NOT_MET, no resolve.
  M5  a second free service in one workspace is not probed without `free_hours: accept`.
  Also: a harness reset clears the watch state; legacy mode never expires an alert (z16).

The profile-mode start of `create_app` is built by part 2; until it merges these tests fail at
`make_app` with a plain message naming the missing `drivers`/`readings` parameters.
"""
from __future__ import annotations

import asyncio
import dataclasses
import inspect
import json
import re
import time

import httpx
import pytest

from clockbot.opsapi import app as opsapp
from clockbot.opsapi import config
from clockbot.profile import load
from clockbot.readings import NOT_CHECKED, OK, ReadingsSource

AGENT = {"X-Agent-Key": "agent-test-key"}
TOKEN = {"X-Approval-Token": "approve-test-token"}
HARNESS = {"X-Harness-Key": "harness-test-key"}

LEGACY_KEYS = {"alertname", "fingerprint", "labels", "status", "starts_at", "ends_at", "annotations",
               "first_seen", "last_seen", "resolved_seen"}
NEW_KEYS = {"source", "id", "severity", "service"}


# ---- fakes -----------------------------------------------------------------------------------

class FakeClock:
    def __init__(self, now=1_800_000_000.0):
        self.now = now

    def __call__(self):
        return self.now


class DockerDriver:
    """A docker-kind driver: live state, nothing to do. `resolve` and `steps` are here so a registry
    that resolves a target before it builds steps finds what it asks for."""

    def __init__(self):
        self.state_dict = {"running": True, "starts_10m": 0, "oom": False, "memory_ratio": 0.4,
                           "last_change_at": 1_799_000_000.0, "acting": False}

    async def state(self, service):
        return dict(self.state_dict)

    async def resolve(self, service):
        return service.platform.service

    def steps(self, verb, target, params):
        return []

    async def check(self, action, services):
        return []


class RenderDriver(DockerDriver):
    """Render facts by service, matched on the id the file gives (`srv-...`)."""

    def __init__(self, facts):
        super().__init__()
        self.facts = facts

    async def free_plan_facts(self, service):
        fact = self.facts[service.platform.service]
        if isinstance(fact, Exception):
            raise fact
        return fact


class Probes:
    """The health pages: one mode per host, a call count per host."""

    def __init__(self):
        self.mode: dict[str, str] = {}
        self.calls: dict[str, int] = {}

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        host = request.url.host
        self.calls[host] = self.calls.get(host, 0) + 1
        if self.mode.get(host, "up") == "refused":
            raise httpx.ConnectError("refused", request=request) from ConnectionRefusedError(111, "refused")
        return httpx.Response(200, text="ok")


class Outside:
    """Everything the ops API itself calls: the agent (recorded), and the probes when the app builds its own source."""

    def __init__(self, probes=None):
        self.probes = probes
        self.agent: list[tuple[str, dict]] = []
        self.holder: dict = {}
        self.alert_lines_at_forward: list[int] = []

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        host, path = request.url.host, request.url.path
        if host == "agent":
            body = {}
            if request.content:
                body = json.loads(request.content)
            self.agent.append((path, body))
            app = self.holder.get("app")
            if app is not None and path == "/intake/alerts":
                self.alert_lines_at_forward.append(
                    sum(1 for e in app.state.log.entries() if e["kind"] == "alert"))
            return httpx.Response(200, json={"ok": True})
        if self.probes is not None:
            return await self.probes(request)
        return httpx.Response(404)

    def forwarded(self):
        return [a for path, body in self.agent if path == "/intake/alerts" for a in body.get("alerts", [])]


PROFILE = """version: 1
app: {{name: notes}}
services:
  web:
    platform: {{kind: docker, project: notes, service: web}}
    health: "http://web:8000/healthz"
    stateless: true
actions:
  restart_web: {{verb: restart, targets: [web], mode: ask, budget: 2/h}}
alerts:
  sources:
    - id: builtin
      kind: builtin
      rules: {rules}
{extra_sources}"""

AM_SOURCE = "    - {id: am, kind: alertmanager, secret_env: AM_TOKEN}\n"


class Env:
    """One ops API in profile mode with its fakes."""

    def __init__(self):
        self.clock = FakeClock()
        self.probes = Probes()
        self.outside = Outside()
        self.driver = DockerDriver()
        self.app = None
        self.client = None
        self.src = None
        self.profile = None
        self.path = None
        self.t = self.clock.now - 10.0
        self.lifespan = None

    async def tick(self, n=1):
        for _ in range(n):
            self.t += 10.0
            self.clock.now = self.t
            await self.src.tick(self.t)
            await asyncio.sleep(0.02)                  # let the fire-and-forget forward run

    async def get(self, path, **kw):
        return await self.client.get(path, headers=AGENT, **kw)

    async def alerts(self):
        return (await self.get("/v1/alerts")).json()

    async def check_restart(self):
        r = await self.client.post("/v1/check/restart_web", json={}, headers=AGENT)
        assert r.status_code == 200, r.text
        return r.json()

    def oplog(self, kind):
        return [e for e in self.app.state.log.entries() if e["kind"] == kind]

    async def close(self):
        if self.lifespan is not None:
            await self.lifespan.__aexit__(None, None, None)
        if self.client is not None:
            await self.client.aclose()


def make_settings(tmp_path, profile_path):
    base = dict(data_dir=tmp_path / "data", log_root=tmp_path / "logs", platform_key="pk", project="clockbot",
                agent_key="agent-test-key", approval_token="approve-test-token",
                harness_key="harness-test-key", webhook_token="hook-test-token")
    (tmp_path / "logs").mkdir(exist_ok=True)
    fields = {f.name for f in dataclasses.fields(config.Settings)}
    for name in ("profile", "profile_path", "profile_file"):
        if name in fields:
            base[name] = profile_path
    return config.Settings(**base)


async def make_app(tmp_path, monkeypatch, text, *, drivers=None, inject=True, env=None, probe_clock=None):
    """Build the ops API on `text`. With `inject` the test owns the readings source and drives its
    ticks; without it the app builds its own."""
    sig = inspect.signature(opsapp.create_app).parameters
    for name in ("drivers", "readings"):
        if name not in sig:
            pytest.fail(f"create_app has no `{name}` parameter (contract section 9): profile mode is not on this base")
    e = env or Env()
    e.path = tmp_path / "clockbot.yaml"
    e.path.write_text(text, encoding="utf-8")
    monkeypatch.setenv("CLOCKBOT_PROFILE", str(e.path))
    monkeypatch.setenv("AM_TOKEN", "am-secret-1234")
    e.profile = load(e.path)
    drivers = drivers or {"docker": e.driver}
    probe_http = httpx.AsyncClient(transport=httpx.MockTransport(e.probes))
    if inject:
        e.src = ReadingsSource(e.profile, drivers, probe_http, clock=e.clock)
    else:
        # create_app refuses a setup file without `readings` (W1): the launcher builds the source and hands
        # it over (clockbot/opsapi/launch.py). Build one the same way, on the real clock, and never tick or
        # run it here: the app must start its poll itself (z23).
        e.src = ReadingsSource(e.profile, drivers, probe_http)
    e.outside.probes = e.probes
    http = httpx.AsyncClient(transport=httpx.MockTransport(e.outside))
    settings = make_settings(tmp_path, e.path)
    kw = dict(http=http, clock=e.clock, drivers=drivers)
    kw["readings"] = e.src
    e.app = opsapp.create_app(settings, **kw)
    e.outside.holder["app"] = e.app
    e.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=e.app), base_url="http://opsapi")
    e.lifespan = e.app.router.lifespan_context(e.app)
    await e.lifespan.__aenter__()
    await asyncio.sleep(0.05)
    return e


def gate_check(body):
    rows = [c for c in body["checks"] if "runbook" in c["name"].lower()]
    assert rows, f"no runbook gate check among {[c['name'] for c in body['checks']]}"
    return rows[0]


async def kill_and_wait(e, *, limit=14):
    e.probes.mode["web"] = "refused"
    for _ in range(limit):
        await e.tick()
        if [a for a in (await e.alerts())["firing"] if a["alertname"] == "ServiceDown"]:
            return
    pytest.fail("no builtin ServiceDown reached /v1/alerts after the kill")


# =============================================================================================
# H6: one book, one door
# =============================================================================================

async def test_a_builtin_service_down_releases_restart_webs_gate_and_the_agent_hears_it(tmp_path, monkeypatch):
    e = await make_app(tmp_path, monkeypatch, PROFILE.format(rules="on", extra_sources=""))
    try:
        await e.tick(7)
        before = gate_check(await e.check_restart())
        assert before["state"] != "met", "the gate was met with no alert at all"
        await kill_and_wait(e)
        after = gate_check(await e.check_restart())
        assert after["state"] == "met", after            # known-bad: the alert is in a book the gate never reads
        forwarded = [a for a in e.outside.forwarded() if a.get("alertname") == "ServiceDown"]
        assert len(forwarded) == 1, f"{len(forwarded)} forwards of one firing alert"
        a = forwarded[0]
        assert a["labels"]["service"] == "web", a        # known-bad: forwarded without labels.service
        assert a["service"] == "web"
        assert a["status"] == "firing"
    finally:
        await e.close()


async def test_alerts_route_keeps_every_legacy_key_and_adds_source_id_severity_service(tmp_path, monkeypatch):
    e = await make_app(tmp_path, monkeypatch, PROFILE.format(rules="on", extra_sources=""))
    try:
        await e.tick(7)
        await kill_and_wait(e)
        body = await e.alerts()
        assert set(body) == {"firing", "recently_resolved"}
        a = [x for x in body["firing"] if x["alertname"] == "ServiceDown"][0]
        assert LEGACY_KEYS <= set(a), sorted(LEGACY_KEYS - set(a))
        assert NEW_KEYS <= set(a), sorted(NEW_KEYS - set(a))
        assert a["service"] == "web" and a["labels"]["service"] == "web"
        assert a["fingerprint"] == "builtin:builtin/ServiceDown/web"       # the book key, per source
        assert a["source"] == "builtin" and a["severity"] == "critical"
        assert re.match(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d", a["starts_at"]), a["starts_at"]
    finally:
        await e.close()


async def test_every_alert_has_its_alert_log_line_before_the_agent_hears_of_it(tmp_path, monkeypatch):
    e = await make_app(tmp_path, monkeypatch, PROFILE.format(rules="on", extra_sources=AM_SOURCE))
    try:
        await e.tick(7)
        await kill_and_wait(e)                                       # a builtin alert
        payload = {"alerts": [{"status": "firing", "fingerprint": "fp-am-1",
                               "labels": {"alertname": "HighErrorRate", "service": "web", "severity": "page"},
                               "annotations": {"summary": "x"}, "startsAt": "2027-01-15T08:00:00Z"}]}
        r = await e.client.post("/v1/alerts/in/am", json=payload, headers={"Authorization": "Bearer am-secret-1234"})
        assert r.status_code == 200, r.text
        await asyncio.sleep(0.05)
        assert len(e.outside.alert_lines_at_forward) >= 2
        # at the time of the n-th forward the log already held at least n `alert` lines
        for n, seen in enumerate(e.outside.alert_lines_at_forward, 1):
            assert seen >= n, f"forward {n} went out when the log held {seen} alert lines"   # known-bad: a path that skips the log
        lines = e.oplog("alert")
        assert {"source", "key", "id", "name", "status", "fingerprint", "service", "starts_at", "ends_at"} <= set(lines[0])
        assert {ln["source"] for ln in lines} == {"builtin", "am"}
    finally:
        await e.close()


# =============================================================================================
# H7: rules off still polls
# =============================================================================================

async def test_with_rules_off_the_restart_template_still_reads_live_readings_and_no_rule_runs(tmp_path, monkeypatch):
    e = await make_app(tmp_path, monkeypatch, PROFILE.format(rules="off", extra_sources=""))
    try:
        await e.tick(7)
        e.probes.mode["web"] = "refused"
        await e.tick(14)
        body = await e.alerts()
        assert body["firing"] == [] and body["recently_resolved"] == []      # no rule was evaluated
        checks = (await e.check_restart())["checks"]
        silent = [c["name"] for c in checks if "runbook" not in c["name"].lower() and c["state"] == "not_checked"]
        assert not silent, f"template checks read not_checked with rules off: {silent}"   # known-bad
        assert e.src.read("web.up").state == OK and e.src.read("web.up").value == 0
    finally:
        await e.close()


async def test_the_app_starts_the_readings_poll_at_start_even_with_rules_off(tmp_path, monkeypatch):
    """No source is injected: the app builds its own and must run it at start-up (z23). The first
    probe arrives within one poll period (10 s)."""
    e = Env()
    e.outside.probes = e.probes
    await make_app(tmp_path, monkeypatch, PROFILE.format(rules="off", extra_sources=""), inject=False, env=e)
    try:
        deadline = time.monotonic() + 13.0
        while e.probes.calls.get("web", 0) < 1 and time.monotonic() < deadline:
            await asyncio.sleep(0.2)
        assert e.probes.calls.get("web", 0) >= 1, "rules: off and nothing probed web: the poll did not start"
    finally:
        await e.close()


# =============================================================================================
# M3: a restart while firing
# =============================================================================================

async def test_a_restart_with_a_firing_builtin_line_forwards_nothing_at_start_and_once_at_the_first_fresh_met(tmp_path, monkeypatch):
    first = await make_app(tmp_path, monkeypatch, PROFILE.format(rules="on", extra_sources=""))
    try:
        await first.tick(7)
        await kill_and_wait(first)
        old_id = [a for a in (await first.alerts())["firing"] if a["alertname"] == "ServiceDown"][0]["id"]
        sent = len(first.outside.forwarded())
    finally:
        await first.close()
    # Clockbot restarts: a new app on the same data dir, the service still down, empty rings.
    second = Env()
    second.clock.now = first.clock.now + 20.0
    second.t = second.clock.now - 10.0
    second.probes.mode["web"] = "refused"
    await make_app(tmp_path, monkeypatch, PROFILE.format(rules="on", extra_sources=""), env=second)
    try:
        # restored into the book, never forwarded at start
        assert [a for a in (await second.alerts())["firing"] if a["alertname"] == "ServiceDown"], \
            "the firing builtin alert was not put back from the job log"
        assert second.outside.forwarded() == [], "forwarded at start"                  # known-bad
        assert second.oplog("alert_restored"), "no alert_restored log line"
        await second.tick(2)
        assert second.outside.forwarded() == [], "forwarded before a fresh sample could prove it"
        await second.tick(10)
        fwd = [a for a in second.outside.forwarded() if a.get("alertname") == "ServiceDown"]
        assert len(fwd) == 1, f"{len(fwd)} forwards after the restart: want exactly one"   # known-bad: never
        assert fwd[0]["id"] == old_id
        assert len(second.oplog("alert_reforwarded")) == 1
        assert not [a for a in second.outside.forwarded() if a.get("status") == "resolved"]
    finally:
        await second.close()


# =============================================================================================
# M4: a reload with the rule off
# =============================================================================================

async def test_a_reload_with_the_rule_off_withdraws_the_alert_at_once_and_sends_no_resolve(tmp_path, monkeypatch):
    e = await make_app(tmp_path, monkeypatch, PROFILE.format(rules="on", extra_sources=""))
    try:
        await e.tick(7)
        await kill_and_wait(e)
        assert gate_check(await e.check_restart())["state"] == "met"
        e.path.write_text(PROFILE.format(rules="\n        ServiceDown: off", extra_sources=""), encoding="utf-8")
        r = await e.client.post("/v1/reload", headers=TOKEN)
        assert r.status_code == 200, r.text
        await e.tick(2)
        firing = [a for a in (await e.alerts())["firing"] if a["alertname"] == "ServiceDown"]
        assert firing == [], "a switched-off rule's alert stayed in the book"
        assert gate_check(await e.check_restart())["state"] != "met", "the gate still read MET after the rule went off"
        withdrawn = e.oplog("alert_withdrawn")
        assert withdrawn and withdrawn[0]["why"] == "rule_off", withdrawn
        assert not [a for a in e.outside.forwarded() if a.get("status") == "resolved"], "a resolve was forwarded"
    finally:
        await e.close()


# =============================================================================================
# M5: free hours
# =============================================================================================

FREE = """version: 1
app: {{name: notes}}
services:
  alpha:
    platform: {{kind: render, service: srv-aaa}}
    health: "http://alpha:8000/healthz"
  beta:
    platform: {{kind: render, service: srv-bbb}}
    health: "http://beta:8000/healthz"
  gamma:
    platform: {{kind: render, service: srv-ccc}}
    health: "http://gamma:8000/healthz"
  delta:
    platform: {{kind: render, service: srv-ddd}}
    health: "http://delta:8000/healthz"
  solo:
    platform: {{kind: render, service: srv-eee}}
    health: "http://solo:8000/healthz"
  unk:
    platform: {{kind: render, service: srv-fff}}
    health: "http://unk:8000/healthz"
alerts:
  sources:
    - {{id: builtin, kind: builtin, rules: on{accept}}}
"""

FACTS = {
    "srv-aaa": {"free": True, "workspace": "ws1", "free_in_workspace": 3},    # a second free service beside it
    "srv-bbb": {"free": True, "workspace": "ws1", "free_in_workspace": 3},
    "srv-ccc": {"free": False, "workspace": "ws1", "free_in_workspace": 3},   # paid: never affected
    "srv-ddd": {"free": True, "workspace": "ws2", "free_in_workspace": 1},    # the only free one: probed
    "srv-eee": {"free": True, "workspace": "ws3", "free_in_workspace": 2},    # declared once, one more undeclared
    "srv-fff": RuntimeError("the plan could not be read"),                    # unknown facts
}


async def free_hours_world(tmp_path, monkeypatch, accept):
    e = Env()
    driver = RenderDriver(dict(FACTS))
    text = FREE.format(accept=", free_hours: accept" if accept else "")
    await make_app(tmp_path, monkeypatch, text, drivers={"render": driver}, env=e)
    await asyncio.sleep(0.2)
    await e.tick()
    return e


async def test_a_second_free_service_in_one_workspace_is_not_probed_without_accept(tmp_path, monkeypatch):
    e = await free_hours_world(tmp_path, monkeypatch, accept=False)
    try:
        calls = e.probes.calls
        for sid in ("alpha", "beta", "solo", "unk"):
            assert calls.get(sid, 0) == 0, f"{sid} was probed"      # known-bad: counting declared services only (solo)
            v = e.src.read(f"{sid}.up")
            assert v.state == NOT_CHECKED and v.why == "free_hours", (sid, v)
        for sid in ("gamma", "delta"):
            assert calls.get(sid, 0) == 1, f"{sid} (paid, or alone in its workspace) must be probed"
            assert e.src.read(f"{sid}.up").state == OK
        refused = " ".join(str(x) for x in e.oplog("probe_refused"))
        for sid in ("alpha", "beta", "solo", "unk"):
            assert sid in refused, f"no probe_refused log line names {sid}"
        # Map 4.6: unknown facts mean not probed until read, and the skip is set before the first tick, so the
        # start-up tick names every guarded service. A paid or lone service is only held back until its facts
        # are read: the checks above (probed once, up ok) are what must hold for gamma and delta.
        later = [x for x in e.oplog("probe_refused") if x["service"] in ("gamma", "delta")]
        assert len(later) <= 2, later          # at most the one start-up line each, never re-logged
    finally:
        await e.close()


async def test_free_hours_accept_probes_every_service(tmp_path, monkeypatch):
    e = await free_hours_world(tmp_path, monkeypatch, accept=True)
    try:
        for sid in ("alpha", "beta", "gamma", "delta", "solo", "unk"):
            # the app's own poll ticks at start (z23) and the test ticks once more: at least one probe each
            assert e.probes.calls.get(sid, 0) >= 1, sid
        assert e.oplog("probe_refused") == []
    finally:
        await e.close()


# =============================================================================================
# harness reset and legacy
# =============================================================================================

async def test_a_harness_reset_clears_the_watch_state(tmp_path, monkeypatch):
    e = await make_app(tmp_path, monkeypatch, PROFILE.format(rules="on", extra_sources=""))
    try:
        await e.tick(7)
        await kill_and_wait(e)
        old = [a for a in (await e.alerts())["firing"] if a["alertname"] == "ServiceDown"][0]
        r = await e.client.post("/harness/reset", json={"epoch": "e-reset-1"}, headers=HARNESS)
        assert r.status_code == 200, r.text
        assert (await e.alerts())["firing"] == [], "the book survived a harness reset"
        await e.tick(6)
        again = [a for a in (await e.alerts())["firing"] if a["alertname"] == "ServiceDown"]
        assert again, "the rule never fired again after the reset"
        assert again[0]["id"] != old["id"], "the tracker kept its state across a harness reset"   # known-bad
    finally:
        await e.close()


async def test_legacy_mode_never_expires_an_alert(tmp_path, monkeypatch):
    monkeypatch.delenv("CLOCKBOT_PROFILE", raising=False)
    clock = FakeClock()
    s = config.Settings(data_dir=tmp_path / "data", log_root=tmp_path / "logs", platform_key="pk",
                        project="clockbot", agent_key="agent-test-key", approval_token="approve-test-token",
                        harness_key="harness-test-key", webhook_token="hook-test-token")
    (tmp_path / "logs").mkdir()
    outside = Outside()
    app = opsapp.create_app(s, http=httpx.AsyncClient(transport=httpx.MockTransport(outside)), clock=clock)
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://opsapi")
    payload = {"alerts": [{"status": "firing", "fingerprint": "fp-legacy",
                           "labels": {"alertname": "HighErrorRate", "service": "shop", "severity": "page"},
                           "annotations": {"summary": "x"}, "startsAt": "2027-01-15T08:00:00Z"}]}
    r = await client.post("/v1/alerts/webhook", json=payload, headers={"Authorization": "Bearer hook-test-token"})
    assert r.status_code == 200
    clock.now += 20 * 3600.0                         # twenty hours, far past any resolve_after
    body = (await client.get("/v1/alerts", headers=AGENT)).json()
    assert [a["alertname"] for a in body["firing"]] == ["HighErrorRate"], body
    await client.aclose()
