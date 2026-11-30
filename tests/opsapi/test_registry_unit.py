"""Unit tests of the ops API's registry, readings reader and verb templates (contract sections 1, 5, 6, 9).

Each test builds the pieces directly from a setup file written to tmp_path and a fake driver and readings source
of its own, so a template is judged on the readings it is given and nothing else. A few tests start the whole app
on a second kind of platform (k8s) to run the verbs the other lane's file does not reach.
"""
from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass

import httpx
import pytest

from clockbot.opsapi import app as opsapp
from clockbot.opsapi import config, registry as reg
from clockbot.opsapi.jobs import Step
from clockbot.opsapi.oplog import OpsLog
from clockbot.opsapi.preconditions import MET, NOT_CHECKED, NOT_MET
from clockbot.opsapi.readings import NoReadings, Reader, Trust, Value
from clockbot.profile import ProfileError, load

AGENT = {"X-Agent-Key": "agent-test-key"}
TOKEN = {"X-Approval-Token": "approve-test-token"}
WEBHOOK = {"Authorization": "Bearer hook-test-token"}
NOW = 1_800_000_000.0

PROFILE = """version: 1
app: {name: notes, description: "A small notes app.", hold_s: 30}
services:
  api:
    platform: {kind: k8s, namespace: prod, deployment: api}
    health: "http://api:8000/healthz"
    depends_on: [db]
    stateless: true
    rollback_safe: true
  db:
    platform: {kind: docker, project: notes, service: db}
    health: "tcp://db:5432"
    stateful: true
alerts:
  sources:
    - {id: am, kind: alertmanager, secret_env: AM_TOKEN, service_label: app_part}
actions:
  restart_api: {verb: restart, targets: [api], mode: auto, budget: 2/h}
  rollback_api: {verb: rollback, targets: [api], mode: auto, budget: 1/h}
  scale_api: {verb: scale, targets: [api], mode: ask, min_replicas: 1, max_replicas: 4}
  squeeze: {verb: compress_logs, targets: [db], folder: /var/log/notes, ratio: 0.8, mode: auto}
  flip:
    verb: set_switch
    targets: [api]
    http: {method: POST, url_env: FLIP_URL, body: {mode: "{mode}", fixed: x}}
    params: {mode: {enum: [read_only, normal]}}
    undo: flip_back
    reversible: true
    when: [{reading: db.up, op: "==", value: 0, for_s: 30}]
    mode: ask
  flip_back:
    verb: set_switch
    targets: [api]
    http: {method: POST, url_env: FLIP_URL, body: {mode: normal}}
    when: [{reading: db.up, op: "==", value: 1}]
    mode: watch
  announce: {verb: page, mode: auto}
runbooks:
  Slow: [rollback_api, restart_api, flip]
"""


def _loader_takes_replicas() -> bool:
    """Loader amendment (o): `check_request` knows the `replicas` param of a scale action (lane/p0-loader)."""
    from clockbot.profile import check_request
    a = load_text(PROFILE).actions["scale_api"]
    return check_request(a, {"replicas": "3"}) == []


def load_text(text):
    import tempfile, pathlib
    with tempfile.TemporaryDirectory() as d:
        f = pathlib.Path(d) / "clockbot.yaml"
        f.write_text(text, encoding="utf-8")
        return load(f)


needs_replicas_param = pytest.mark.skipif(not _loader_takes_replicas(),
                                          reason="needs loader amendment (o): the scale action's `replicas` param")


class Clock:
    def __init__(self):
        self.t = NOW

    def __call__(self):
        return self.t


class Readings:
    """Readings set by name; `trust` and `broken` change how one of them reads."""

    def __init__(self, clock):
        self.clock, self.values, self.untrusted, self.broken, self.dead = clock, {}, set(), set(), set()
        self.is_async = False

    def read(self, name):
        if name in self.broken:
            raise RuntimeError("source blew up")
        if name in self.values and name not in self.dead:
            v = Value(self.values[name], "ok", "test", self.clock(),
                      Trust.UNTRUSTED if name in self.untrusted else Trust.TRUSTED)
        else:
            v = Value(None, "not_checked", "test", self.clock())
        if self.is_async:
            async def later():
                return v
            return later()
        return v


class Driver:
    def __init__(self, kind):
        self.kind, self.state_map, self.steps_calls, self.fail_resolve, self.fail_steps = kind, {}, [], False, False
        self.state_raises = False

    @staticmethod
    def _id(service):
        """The profile's Service object (contract section 6) to this fake's id: the deployment or service name."""
        return getattr(service.platform, "deployment", None) or service.platform.service

    async def resolve(self, service):
        if self.fail_resolve:
            raise LookupError("no such deployment")
        return f"{self.kind}:{self._id(service)}"

    def state(self, service):
        if self.state_raises:
            raise RuntimeError("platform unreachable")
        return dict(self.state_map.get(self._id(service), {}))

    async def steps(self, verb, target, params):
        if self.fail_steps:
            raise RuntimeError("boom")
        self.steps_calls.append((verb, target, params))

        async def go(token):
            return {"verb": verb}
        return [Step("go", go)]

    def check(self, action):
        return []


@dataclass
class World:
    profile: object
    registry: reg.Registry
    readings: Readings
    k8s: Driver
    docker: Driver
    clock: Clock
    log: OpsLog

    def set(self, **kw):
        for k, v in kw.items():
            self.readings.values[k.replace("__", ".")] = v

    async def prepare_raw(self, action, params):
        """The template on params as given (the request check is `check_request`, tested in tests/profile)."""
        p = await self.registry.prepare(self.registry.get(action), params)
        return {c.name: c for c in p.checks}, p

    async def prepare(self, action, params=None):
        entry = self.registry.get(action)
        params = entry.parse_params(params or {})
        p = await self.registry.prepare(entry, params)
        return {c.name: c for c in p.checks}, p


def world(tmp_path, text=PROFILE) -> World:
    tmp_path.mkdir(parents=True, exist_ok=True)
    path = tmp_path / "clockbot.yaml"
    path.write_text(text, encoding="utf-8")
    profile = load(path)
    clock = Clock()
    readings = Readings(clock)
    k8s, docker = Driver("k8s"), Driver("docker")
    log = OpsLog(tmp_path / "data", clock)
    registry = reg.build(profile, {"k8s": k8s, "docker": docker}, Reader(readings, clock), clock, log)
    return World(profile, registry, readings, k8s, docker, clock, log)


def healthy(w: World):
    for svc in ("api", "db"):
        w.set(**{f"{svc}__up": 1, f"{svc}__memory_ratio": 0.2, f"{svc}__oom": 0, f"{svc}__starts_10m": 0})


def states(checks: dict) -> dict:
    return {n: c.state for n, c in checks.items()}


# ---- the reader ---------------------------------------------------------------------------------------------

async def test_a_reading_is_usable_only_when_ok_trusted_and_a_number():
    clock = Clock()
    src = Readings(clock)
    r = Reader(src, clock)
    src.values.update(a=1, b=0.5, c="text", d=True)
    src.untrusted.add("b")
    assert (await r.get("a")).usable and (await r.get("a")).value == 1
    assert not (await r.get("b")).usable and "not trusted" in (await r.get("b")).why
    assert not (await r.get("c")).usable and "not a number" in (await r.get("c")).why
    assert not (await r.get("d")).usable, "a boolean is not a reading"
    gone = await r.get("missing")
    assert not gone.usable and gone.why == "not checked"
    src.broken.add("a")
    assert not (await r.get("a")).usable, "a source that raises reads not_checked"
    src.broken.clear()
    src.is_async = True
    assert (await r.get("a")).usable, "an async source works too"


def test_trust_compares_equal_to_the_strings():
    assert Trust.TRUSTED == "TRUSTED" and Trust.UNTRUSTED == "UNTRUSTED" and Trust.TRUSTED != "UNTRUSTED"


async def test_the_default_readings_source_reads_everything_as_not_checked():
    r = Reader(NoReadings(Clock()), Clock())
    assert not (await r.get("api.up")).usable


async def test_held_needs_samples_that_cover_the_whole_span():
    clock = Clock()
    src = Readings(clock)
    src.values["x"] = 1
    r = Reader(src, clock)
    await r.get("x")
    assert r.held("x", lambda v: v == 1, 60)[0] is False  # one sample, no span
    clock.t += 30
    await r.get("x")
    assert r.held("x", lambda v: v == 1, 60) == (False, "only 30 s of samples, 60 s needed")
    clock.t += 30   # samples at 0, 30, 60: no gap over MAX_SAMPLE_GAP_S, and one at the start of the span
    await r.get("x")
    assert r.held("x", lambda v: v == 1, 60)[0] is True
    src.values["x"] = 0
    clock.t += 5
    await r.get("x")
    ok, why = r.held("x", lambda v: v == 1, 60)
    assert ok is False and why.startswith("it did not hold")


# ---- restart ------------------------------------------------------------------------------------------------

async def test_restart_reads_met_when_one_trigger_fails_and_nothing_blocks(tmp_path):
    w = world(tmp_path)
    healthy(w)
    w.set(api__latency_s=0.1)  # z20: the trigger reads latency too; this world never set it
    for trigger in ({"api__up": 0}, {"api__memory_ratio": 0.97}, {"api__oom": 1}):  # z20: memory alone triggers at the 0.97 ceiling
        w.set(**trigger)
        checks, _ = await w.prepare("restart_api")
        assert set(states(checks).values()) == {MET}, trigger
        healthy(w)


async def test_restart_known_bad_each_block_alone_reads_not_met(tmp_path):
    w = world(tmp_path)
    w.set(api__latency_s=0.1)  # z20: the trigger reads latency too; this world never set it
    cases = {
        "no trigger": ({}, "trigger"),
        "memory just under": ({"api__up": 1, "api__memory_ratio": 0.8999}, "trigger"),  # z20: just under MemoryHigh above 0.90
        "crash loop": ({"api__up": 0, "api__starts_10m": 3}, "not_crash_looping"),
        "dependency down": ({"api__up": 0, "db__up": 0}, "dependencies_healthy"),
    }
    for label, (change, blocked) in cases.items():
        healthy(w)
        w.set(**change)
        checks, _ = await w.prepare("restart_api")
        assert checks[blocked].state == NOT_MET, label
        assert [n for n, c in checks.items() if c.state != MET] == [blocked], label
    healthy(w)
    w.set(api__up=0)
    w.k8s.state_map["api"] = {"acting": True}
    checks, _ = await w.prepare("restart_api")
    assert [n for n, c in checks.items() if c.state != MET] == ["platform_idle"]


async def test_restart_with_a_dead_reading_says_not_checked_and_never_met(tmp_path):
    w = world(tmp_path)
    healthy(w)
    w.set(api__up=0)
    for name in ("api__starts_10m", "db__up"):
        w.readings.dead.add(name.replace("__", "."))
        checks, _ = await w.prepare("restart_api")
        blocked = "not_crash_looping" if name.startswith("api") else "dependencies_healthy"
        assert checks[blocked].state == NOT_CHECKED and "not checked" in checks[blocked].detail, name  # N2: dead reads not_checked
        w.readings.dead.clear()
    # a dead trigger source alone is also not met, and says so
    healthy(w)
    for n in ("api.up", "api.memory_ratio", "api.oom"):
        w.readings.dead.add(n)
    checks, _ = await w.prepare("restart_api")
    assert checks["trigger"].state == NOT_CHECKED and "not checked" in checks["trigger"].detail  # N2: not_checked, still blocks


async def test_restart_trusts_only_trusted_readings(tmp_path):
    w = world(tmp_path)
    healthy(w)
    w.set(api__up=0)
    w.readings.untrusted.add("api.up")
    checks, _ = await w.prepare("restart_api")
    assert checks["trigger"].state == NOT_CHECKED, "an untrusted 'down' reading is not a trigger"  # N2: not_checked, still blocks


async def test_a_driver_that_cannot_report_its_state_or_resolve_blocks_the_run(tmp_path):
    w = world(tmp_path)
    healthy(w)
    w.set(api__up=0)
    w.k8s.state_raises = True
    checks, _ = await w.prepare("restart_api")
    assert checks["platform_idle"].state == NOT_CHECKED and "not checked" in checks["platform_idle"].detail  # N2: not_checked, still blocks
    w.k8s.state_raises = False
    w.k8s.fail_resolve = True
    checks, _ = await w.prepare("restart_api")
    assert checks["target_resolves"].state == NOT_MET and "no such deployment" in checks["target_resolves"].detail


# ---- rollback -----------------------------------------------------------------------------------------------

def rollback_world(w: World, **state):
    healthy(w)
    w.set(api__up=0)
    w.k8s.state_map["api"] = {"release_at": NOW - 300, "previous_release_live_s": 3600, "previous_release_pinned": 1,
                              "previous_release_available": 1, "previous_release_id": "rel-41", **state}


async def test_rollback_reads_met_in_a_good_world_and_hands_the_checked_release_to_the_steps(tmp_path):
    w = world(tmp_path)
    rollback_world(w)
    checks, p = await w.prepare("rollback_api")
    assert set(states(checks).values()) == {MET}, states(checks)
    assert p.step_params == {"previous_release_id": "rel-41"}


@pytest.mark.parametrize("what,change,blocked", [
    ("old deploy", {"release_at": NOW - 5000}, "deploy_in_window"),
    ("short-lived previous", {"previous_release_live_s": 599}, "previous_live_long_enough"),
    ("moving tag", {"previous_release_pinned": 0}, "previous_release_pinned"),
    ("not available on this plan", {"previous_release_available": 0}, "previous_release_available"),
])
async def test_rollback_known_bad_each_block_alone_reads_not_met(tmp_path, what, change, blocked):
    w = world(tmp_path)
    rollback_world(w, **change)
    checks, _ = await w.prepare("rollback_api")
    assert [n for n, c in checks.items() if c.state != MET] == [blocked], what


async def test_rollback_a_release_time_in_the_future_is_not_in_the_window(tmp_path):
    w = world(tmp_path)
    rollback_world(w, release_at=NOW + 600)
    checks, _ = await w.prepare("rollback_api")
    assert checks["deploy_in_window"].state == NOT_MET


async def test_rollback_not_failing_now_is_not_met(tmp_path):
    w = world(tmp_path)
    rollback_world(w)
    w.set(api__up=1)
    checks, _ = await w.prepare("rollback_api")
    assert [n for n, c in checks.items() if c.state != MET] == ["failing_now"]


@pytest.mark.parametrize("key,blocked", [("release_at", "deploy_in_window"),
                                         ("previous_release_live_s", "previous_live_long_enough"),
                                         ("previous_release_pinned", "previous_release_pinned"),
                                         ("previous_release_available", "previous_release_available")])
async def test_rollback_a_key_the_driver_left_out_reads_not_checked_never_met(tmp_path, key, blocked):
    w = world(tmp_path)
    rollback_world(w)
    del w.k8s.state_map["api"][key]
    checks, _ = await w.prepare("rollback_api")
    assert [n for n, c in checks.items() if c.state != MET] == [blocked]
    assert checks[blocked].state == NOT_CHECKED and "not checked" in checks[blocked].detail  # N2: not_checked, still blocks
    w.k8s.state_raises = True  # no state at all
    checks, _ = await w.prepare("rollback_api")
    assert all(checks[n].state == NOT_CHECKED for n in ("deploy_in_window", "previous_live_long_enough",
                                                      "previous_release_pinned", "previous_release_available"))  # N2: no state reads not_checked


async def test_rollback_wants_the_service_healthy_before_the_release_where_samples_reach_back(tmp_path):
    w = world(tmp_path)
    rollback_world(w, release_at=NOW + 10)  # the release went live 10 s after the first sample below
    w.set(api__up=0)
    await w.prepare("rollback_api")  # first sample (down) at NOW: before the release
    w.clock.t += 20
    checks, _ = await w.prepare("rollback_api")
    assert "healthy_before" not in checks  # D4: the reads this process took are not tick samples; a source with no count gives no check
    w2 = world(tmp_path / "b")
    rollback_world(w2, release_at=NOW + 10)
    w2.set(api__up=1)
    await w2.prepare("rollback_api")
    w2.set(api__up=0)
    w2.clock.t += 20
    checks, _ = await w2.prepare("rollback_api")
    assert "healthy_before" not in checks  # D4: same, the healthy-then-down world too (the span tests are in test_p2_templates)
    w3 = world(tmp_path / "c")
    rollback_world(w3)
    checks, _ = await w3.prepare("rollback_api")
    assert "healthy_before" not in checks, "no samples from before the release: nothing to compare"


# ---- scale --------------------------------------------------------------------------------------------------

async def test_scale_needs_saturation_and_room_and_asks_the_driver_for_the_requested_count(tmp_path):
    w = world(tmp_path)
    healthy(w)
    w.set(api__memory_ratio=0.9)
    w.k8s.state_map["api"] = {"replicas": 2}
    checks, p = await w.prepare_raw("scale_api", {"replicas": "3"})
    assert set(states(checks).values()) == {MET}
    assert p.step_params == {"replicas": 3, "min_replicas": 1, "max_replicas": 4}
    w.k8s.state_map["api"] = {"replicas": 3}
    checks, _ = await w.prepare_raw("scale_api", {"replicas": "3"})
    assert checks["room_to_scale"].state == NOT_MET, "the target is the count it already has"
    w.k8s.state_map["api"] = {}
    checks, _ = await w.prepare_raw("scale_api", {"replicas": "3"})
    assert checks["room_to_scale"].state == NOT_CHECKED and "not checked" in checks["room_to_scale"].detail  # N2: not_checked, still blocks
    w.k8s.state_map["api"] = {"replicas": 2}
    w.set(api__memory_ratio=0.5)
    checks, _ = await w.prepare_raw("scale_api", {"replicas": "3"})
    assert checks["saturation_high"].state == NOT_MET


# ---- set_switch, run_action ---------------------------------------------------------------------------------

async def test_a_when_line_reads_the_trusted_reading_and_for_s_needs_the_samples(tmp_path):
    w = world(tmp_path)
    w.set(db__up=0)
    checks, p = await w.prepare("flip", {"mode": "read_only"})
    when = [c for n, c in checks.items() if n.startswith("when")][0]
    assert when.state == NOT_CHECKED, "db.up is 0 now, but not yet for 30 s"
    w.clock.t += 31
    checks, _ = await w.prepare("flip", {"mode": "read_only"})
    assert [c for n, c in checks.items() if n.startswith("when")][0].state == MET
    w.set(db__up=1)
    w.clock.t += 1
    checks, _ = await w.prepare("flip", {"mode": "read_only"})
    assert [c for n, c in checks.items() if n.startswith("when")][0].state == NOT_MET
    w.set(db__up=0)  # it broke the span inside the last 30 s: not met until a clean 30 s has passed
    w.clock.t += 1
    checks, _ = await w.prepare("flip", {"mode": "read_only"})
    assert [c for n, c in checks.items() if n.startswith("when")][0].state == NOT_MET
    w.clock.t += 31
    checks, _ = await w.prepare("flip", {"mode": "read_only"})
    assert [c for n, c in checks.items() if n.startswith("when")][0].state == MET


async def test_a_when_line_on_an_untrusted_or_dead_reading_is_not_met(tmp_path):
    w = world(tmp_path)
    w.set(db__up=1)
    w.readings.untrusted.add("db.up")
    checks, _ = await w.prepare("flip_back")
    assert [c for n, c in checks.items() if n.startswith("when")][0].state == NOT_CHECKED  # N2: an untrusted reading reads not_checked
    w.readings.untrusted.clear()
    checks, _ = await w.prepare("flip_back")
    assert [c for n, c in checks.items() if n.startswith("when")][0].state == MET
    w.readings.dead.add("db.up")
    checks, _ = await w.prepare("flip_back")
    when = [c for n, c in checks.items() if n.startswith("when")][0]
    assert when.state == NOT_CHECKED and "not checked" in when.detail  # N2: not_checked, still blocks


async def test_params_fill_only_a_whole_token_and_only_from_the_checked_value(tmp_path):
    w = world(tmp_path)
    w.set(db__up=0)
    _, p = await w.prepare("flip", {"mode": "read_only"})
    spec = p.step_params["_action"]
    assert spec["http"]["body"] == {"mode": "read_only", "fixed": "x"} and spec["http"]["url_env"] == "FLIP_URL"
    assert spec["undo"] == "flip_back"
    entry = w.registry.get("flip")
    from clockbot.opsapi.verbs import _fill
    assert _fill({"a": "x{mode}", "b": ["{mode}", "{other}"], "c": 3}, {"mode": "m"}) == {
        "a": "x{mode}", "b": ["m", "{other}"], "c": 3}
    with pytest.raises(reg.ParamsRefused):
        entry.parse_params({"mode": "read_only; rm -rf /"})


# ---- compress_logs ------------------------------------------------------------------------------------------

async def test_compress_logs_needs_the_disk_over_the_ratio(tmp_path, monkeypatch):  # z11: monkeypatch
    w = world(tmp_path)
    from clockbot.drivers import hostfiles  # z11: rotated_files_present reads the host folder
    monkeypatch.setattr(hostfiles, "rotated_files", lambda folder: ["notes.log.1"])  # z11: one rotated file there
    from clockbot.readings import mounts
    monkeypatch.setattr(mounts, "folder_problem", lambda folder: None)  # the folder is one the ops API can write
    w.set(**{"disk./var/log/notes.used_ratio": 0.9})
    checks, p = await w.prepare("squeeze")
    assert set(states(checks).values()) == {MET}
    assert "folder_writable" in checks and "target_resolves" not in checks
    assert p.step_params["_action"]["folder"] == "/var/log/notes"
    w.set(**{"disk./var/log/notes.used_ratio": 0.8})  # not over
    checks, _ = await w.prepare("squeeze")
    assert [n for n, c in checks.items() if c.state != MET] == ["folder_disk_over_ratio"]
    w.set(**{"disk./var/log/notes.used_ratio": 0.95})
    w.readings.dead.add("disk./var/log/notes.used_ratio")
    checks, _ = await w.prepare("squeeze")
    assert checks["folder_disk_over_ratio"].state == NOT_CHECKED and "not checked" in checks["folder_disk_over_ratio"].detail  # N2: not_checked, still blocks


# ---- the registry and the gate ------------------------------------------------------------------------------

def test_one_entry_per_action_with_the_files_verb_mode_and_targets(tmp_path):
    w = world(tmp_path)
    assert {a: (e.verb, e.mode, e.targets) for a, e in w.registry.entries.items()} == {
        "restart_api": ("restart", "auto", ("api",)), "rollback_api": ("rollback", "auto", ("api",)),
        "scale_api": ("scale", "ask", ("api",)), "squeeze": ("compress_logs", "auto", ("db",)),
        "flip": ("set_switch", "ask", ("api",)), "flip_back": ("set_switch", "watch", ("api",)),
        "announce": ("page", "auto", ())}
    assert w.registry.get("nope") is None and w.registry.get("restart_service") is None


def test_a_kind_with_no_driver_fails_the_build_naming_the_kind(tmp_path):
    path = tmp_path / "c.yaml"
    path.write_text(PROFILE, encoding="utf-8")
    clock = Clock()
    with pytest.raises(ProfileError) as ei:
        reg.build(load(path), {"docker": Driver("docker")}, Reader(Readings(clock), clock), clock,
                  OpsLog(tmp_path / "d", clock))
    text = "\n".join(str(r) for r in ei.value.reasons)
    assert "`k8s`" in text and "restart_api" in text and "docker" in text
    assert "squeeze" not in text, "an action whose kind has a driver is not named"
    with pytest.raises(ProfileError) as ei:
        reg.build(load(path), reg.default_drivers(), Reader(Readings(clock), clock), clock,
                  OpsLog(tmp_path / "d", clock))
    assert "no driver for platform kind `k8s`" in str(ei.value) and "none" in str(ei.value)


def _am_alert(fp: str, name: str, service: str, status: str = "firing", t: float = 1_800_000_000.0):
    """One record as the file's alertmanager source `am` (service_label app_part) gives it to the alert book."""
    from clockbot.alerts.record import Alert, make_id
    return Alert(id=make_id("am", fp, t), source="am", name=name, status=status, severity="page", fingerprint=fp,
                 service=service, starts_at=t, ends_at=None, labels={"alertname": name, "app_part": service},
                 annotations={})


async def test_the_gate_needs_an_alert_on_the_service_whose_runbook_lists_the_action(tmp_path):
    # Part 2's legacy lane: on the alert book the app keeps (clockbot.alerts), the only one now.
    from clockbot.alerts.book import AlertBook
    w = world(tmp_path)
    book = AlertBook()
    entry = w.registry.get("restart_api")

    def gate(book):
        return w.registry.gate(entry, {}, book)
    assert gate(book).state == NOT_MET
    book.ingest([_am_alert("f1", "Slow", "api")], w.clock())
    assert gate(book).state == MET
    book2 = AlertBook()  # the same alert, naming db: its runbook lists restart_api, but not for db
    book2.ingest([_am_alert("f2", "Slow", "db")], w.clock())
    assert gate(book2).state == MET  # G1: an alert's own runbook covers its dependants, and api depends on db
    book3 = AlertBook()  # a different alert on api: no runbook of its own, so the service's actions
    book3.ingest([_am_alert("f3", "Other", "api")], w.clock())
    assert gate(book3).state == MET
    assert w.registry.gate(w.registry.get("squeeze"), {}, book3).state == NOT_MET  # squeeze targets db
    book3.ingest([_am_alert("f3", "Other", "api", status="resolved")], w.clock())
    assert gate(book3).state == MET, "recently resolved still counts"
    w.clock.t += config.ALERT_RECENT_S + 1
    assert gate(book3).state == NOT_MET, "resolved long ago does not"


UNDO_PROFILE = PROFILE.replace("  Slow: [rollback_api, restart_api, flip]\n",
                               "  Slow: [rollback_api, restart_api, {action: flip, on: firing},"
                               " {action: flip_back, on: resolved}]\n")


async def test_an_undo_entry_is_released_up_to_undo_recent_s_after_its_alert_resolved(tmp_path):
    """A hold's undo (`on: resolved`) must still run when the dependency comes back 15 to 30 minutes after the alert
    cleared: ALERT_RECENT_S (900 s) was shorter than the agent's hold (1800 s), so the undo was refused and the hold
    handed over at 30 min. Only that entry gets UNDO_RECENT_S; `any` entries keep ALERT_RECENT_S and their old
    detail. Red on the old gate (flip_back NOT_MET at +16 min)."""
    from clockbot.alerts.book import AlertBook
    assert UNDO_PROFILE != PROFILE, "the runbook line to replace is gone"
    assert config.UNDO_RECENT_S >= 1800 + 600, "past the agent's longest hold plus its verify time"
    w = world(tmp_path, UNDO_PROFILE)
    book = AlertBook()
    undo, other = w.registry.get("flip_back"), w.registry.get("restart_api")

    def gate(e):
        return w.registry.gate(e, {}, book)
    book.ingest([_am_alert("f1", "Slow", "api")], w.clock())
    assert gate(undo).state == NOT_MET, "a firing alert does not release an `on: resolved` entry"
    assert gate(other).state == MET
    book.ingest([_am_alert("f1", "Slow", "api", status="resolved")], w.clock())
    assert gate(undo).state == MET and gate(other).state == MET
    w.clock.t += config.ALERT_RECENT_S + 60  # 16 min after it resolved
    got = gate(undo)
    assert got.state == MET and got.value == ["Slow"], got
    o = gate(other)
    assert o.state == NOT_MET and o.detail == "no alert is firing or recently resolved", o
    assert w.registry.gate(w.registry.get("flip"), {}, book).state == NOT_MET, "an `on: firing` entry: no"
    w.clock.t = NOW + config.UNDO_RECENT_S + 1  # past the undo window too
    assert gate(undo).state == NOT_MET
    assert gate(undo).detail == "no alert is firing or recently resolved"


async def test_a_listed_source_carrying_the_test_source_id_still_releases_nothing(tmp_path):
    """LOW-1: the `not is_test` filter in `_gate_alerts` only does work when the file's listed set holds the test
    source's id (reachable only by copying a declared source: the loader refuses the dotted id). Without the filter
    this test is red: the test alert releases restart_api."""
    from clockbot.alerts import testalert
    from clockbot.alerts.book import AlertBook as FileAlertBook
    w = world(tmp_path)
    twin = w.profile.alerts.sources[0].model_copy(update={"id": testalert.TEST_SOURCE})  # skips ID_RE validation
    # the profile is frozen; the registry holds this same object, so set the attribute under its guard:
    object.__setattr__(w.profile, "alerts", w.profile.alerts.model_copy(
        update={"sources": list(w.profile.alerts.sources) + [twin]}))
    assert testalert.TEST_SOURCE in {s.id for s in w.profile.alerts.sources}
    t = w.clock.t
    book = FileAlertBook()
    book.ingest([testalert.make("api", t)], t)
    got = w.registry._gate_alerts(book, t)
    assert got == [], f"the mark wins over a listed source: {got}"
    gate = w.registry.gate(w.registry.get("restart_api"), {}, book)
    assert gate.state == NOT_MET, gate
    assert "a setup test alert: it releases nothing" in gate.detail, gate.detail


def test_budget_counts_this_actions_own_attempts_in_its_window(tmp_path):
    w = world(tmp_path)
    entry = w.registry.get("rollback_api")  # 1/h
    rows = w.registry.budget_checks(entry, w.log)
    assert [c.name for c in rows] == ["budget", "day_cap"] and rows[0].state == MET
    w.log.append("job_started", job_id="j1", op="rollback_api", verb="rollback", params={})
    w.log.append("job_started", job_id="j2", op="restart_api", verb="restart", params={})
    rows = w.registry.budget_checks(entry, w.log)
    assert rows[0].state == NOT_MET and rows[0].value == 1, "only its own attempt counts"
    assert w.registry.budget_checks(w.registry.get("restart_api"), w.log)[0].state == MET  # 1 of 2
    w.clock.t += 3601
    assert w.registry.budget_checks(entry, w.log)[0].state == MET, "outside the window"


def test_an_action_named_page_does_not_mix_with_the_page_sinks_entries(tmp_path):
    w = world(tmp_path)
    w.log.append("job_started", job_id="page-1", op="page", params={"kind": "fyi"})  # the page sink's own entry
    assert w.log.attempts("page", 3600, action=True) == 0
    w.log.append("job_started", job_id="j", op="page", verb="restart", params={})
    assert w.log.attempts("page", 3600, action=True) == 1
    assert w.log.mutations_today() == 1, "a page is not a change, an action named page is"


# ---- the whole app on a platform that is not docker ---------------------------------------------------------

@dataclass
class Rig:
    client: httpx.AsyncClient
    w: World
    app: object


def app_rig(tmp_path, monkeypatch, text=PROFILE) -> Rig:
    w = world(tmp_path, text)
    monkeypatch.setenv("CLOCKBOT_PROFILE", str(tmp_path / "clockbot.yaml"))
    monkeypatch.setenv("AM_TOKEN", "hook-test-token")
    s = config.Settings(data_dir=tmp_path / "run", log_root=tmp_path / "logs", agent_key="agent-test-key",
                        approval_token="approve-test-token", harness_key="h", webhook_token="hook-test-token")
    out = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200, json={})))
    app = opsapp.create_app(s, http=out, clock=w.clock, drivers={"k8s": w.k8s, "docker": w.docker},
                            readings=w.readings)
    return Rig(httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://ops"), w, app)


async def fire(r: Rig, name="Slow", part="api", status="firing"):
    resp = await r.client.post("/v1/alerts/webhook", headers=WEBHOOK, json={"alerts": [{
        "status": status, "fingerprint": f"fp-{name}-{part}", "labels": {"alertname": name, "app_part": part},
        "startsAt": "2027-01-15T08:00:00Z"}]})
    assert resp.status_code == 200


async def op(r: Rig, action, params=None, key="idem-key-0001", **kw):
    return await r.client.post(f"/v1/ops/{action}", headers=AGENT, json={
        "params": params or {}, "incident_id": "inc-t-1", "idempotency_key": key, **kw})


async def test_rollback_runs_in_auto_on_the_driver_of_its_target_and_logs_its_verb(tmp_path, monkeypatch):
    r = app_rig(tmp_path, monkeypatch)
    rollback_world(r.w)
    await fire(r)
    resp = await op(r, "rollback_api")
    assert resp.status_code == 200 and resp.json()["status"] == "done", resp.text
    assert r.w.k8s.steps_calls == [("rollback", "k8s:api", {"previous_release_id": "rel-41",
                                                                "idempotency_key": "idem-key-0001"})]  # S1: the checked key reaches the steps
    start = [e for e in (await r.client.get("/v1/oplog")).json()["entries"] if e["kind"] == "job_started"][0]
    assert start["op"] == "rollback_api" and start["verb"] == "rollback" and start["mode"] == "auto"
    again = await op(r, "rollback_api", key="idem-key-0002")  # the budget is 1/h
    assert again.status_code == 409 and again.json()["reason"] == "precondition_not_met"
    assert len(r.w.k8s.steps_calls) == 1


@needs_replicas_param
async def test_scale_in_ask_runs_only_with_an_approval_and_the_driver_gets_the_requested_count(tmp_path, monkeypatch):
    r = app_rig(tmp_path, monkeypatch)
    healthy(r.w)
    r.w.set(api__memory_ratio=0.93)
    r.w.k8s.state_map["api"] = {"replicas": 2}
    await fire(r)
    want = {"replicas": "3"}
    assert (await op(r, "scale_api", want)).json()["reason"] == "approval_required"
    ask = await r.client.post("/v1/approvals", headers=AGENT, json={
        "incident_id": "inc-t-1", "op": "scale_api", "params": want, "question": "q", "pick": "p"})
    aid = ask.json()["id"]
    await r.client.post(f"/v1/approvals/{aid}/decide", headers=TOKEN, json={"decision": "approve"})
    resp = await op(r, "scale_api", want, key="idem-key-0002", approval_id=aid)
    assert resp.status_code == 200, resp.text
    assert r.w.k8s.steps_calls == [("scale", "k8s:api", {"replicas": 3, "min_replicas": 1, "max_replicas": 4,
                                                             "idempotency_key": "idem-key-0002"})]  # S1: the checked key reaches the steps


async def test_a_switch_gets_its_filled_in_command_and_a_page_action_never_runs(tmp_path, monkeypatch):
    r = app_rig(tmp_path, monkeypatch)
    from clockbot.actions.run import ActionRunner  # W2: a declared action runs on the action runner
    sent = []  # W2

    def answer(req):  # W2
        sent.append(req)
        return httpx.Response(200, json={})
    monkeypatch.setenv("FLIP_URL", "http://api:8000/flip")  # W2: this world never set the action's URL variable
    monkeypatch.setattr(ActionRunner, "default_client",  # W2: its calls go to this fake
                        staticmethod(lambda: httpx.AsyncClient(transport=httpx.MockTransport(answer))))
    r.w.set(db__up=0)
    await fire(r)
    r.w.clock.t += 31
    await r.client.post("/v1/check/flip", headers=AGENT, json={"params": {"mode": "read_only"}})  # takes a sample
    r.w.clock.t += 31
    ask = await r.client.post("/v1/approvals", headers=AGENT, json={
        "incident_id": "inc-t-1", "op": "flip", "params": {"mode": "read_only"}, "question": "q", "pick": "p"})
    aid = ask.json()["id"]
    await r.client.post(f"/v1/approvals/{aid}/decide", headers=TOKEN, json={"decision": "approve"})
    blocked = await op(r, "flip", {"mode": "read_only"}, approval_id=aid, wait_s=2)  # W2: wait for the call
    assert blocked.status_code == 200, blocked.text
    assert r.w.k8s.steps_calls == [] and len(sent) == 1, blocked.text  # W2: the action runner sent it, no driver
    assert sent[0].method == "POST" and str(sent[0].url) == "http://api:8000/flip"  # W2
    assert json.loads(sent[0].content) == {"mode": "read_only", "fixed": "x"}  # W2: the filled-in command
    page = await op(r, "announce", key="idem-key-0003")
    assert page.status_code == 409 and page.json()["reason"] == "precondition_not_met"
    assert [c["name"] for c in page.json()["checks"] if c["state"] != "met"] == ["runbook_allows", "page_action"] or \
        "page_action" in [c["name"] for c in page.json()["checks"]]
    assert r.w.k8s.steps_calls == [] and len(sent) == 1  # W2: the page action sent nothing either


async def test_a_driver_that_cannot_build_steps_is_a_loud_refusal_and_no_job_starts(tmp_path, monkeypatch):
    r = app_rig(tmp_path, monkeypatch)
    rollback_world(r.w)
    await fire(r)
    r.w.k8s.fail_steps = True
    resp = await op(r, "rollback_api")
    assert resp.status_code == 502 and resp.json()["reason"] == "driver_error"
    assert "job_started" not in [e["kind"] for e in (await r.client.get("/v1/oplog")).json()["entries"]]


async def test_reload_naming_a_kind_with_no_driver_is_422_and_keeps_the_table(tmp_path, monkeypatch):
    r = app_rig(tmp_path, monkeypatch)
    text = PROFILE.replace("squeeze: {verb: compress_logs, targets: [db]",
                           "squeeze: {verb: compress_logs, targets: [db]").replace(
        "kind: docker, project: notes, service: db}\n    health", "kind: systemd, unit: db}\n    health")
    (tmp_path / "clockbot.yaml").write_text(text, encoding="utf-8")
    resp = await r.client.post("/v1/reload", headers=TOKEN)
    assert resp.status_code == 422 and resp.json()["reason"] == "profile_invalid"
    assert any("`systemd`" in x["message"] for x in resp.json()["reasons"])
    assert set((await r.client.get("/v1/state")).json()["profile"]["mode_table"]) >= {"restart_api"}


async def test_the_alert_log_names_the_service_the_file_maps_it_to(tmp_path, monkeypatch):
    r = app_rig(tmp_path, monkeypatch)
    await fire(r, part="api")
    await fire(r, name="Other", part="ghost")
    rows = [e for e in (await r.client.get("/v1/oplog")).json()["entries"] if e["kind"] == "alert"]
    assert [(e["alertname"], e["service"]) for e in rows] == [("Slow", "api"), ("Other", None)]


def test_a_missing_setup_file_stops_the_start_naming_the_file_and_not_its_folder(tmp_path, monkeypatch):
    monkeypatch.setenv("CLOCKBOT_PROFILE", str(tmp_path / "secret-folder" / "gone.yaml"))
    s = config.Settings(data_dir=tmp_path / "run", log_root=tmp_path / "logs")
    with pytest.raises(ProfileError) as ei:
        opsapp.create_app(s, http=httpx.AsyncClient(), drivers={})
    text = str(ei.value)
    assert "gone.yaml" in text and "secret-folder" not in text


# ---- the refusal reasons of section 9, each in its place ----------------------------------------------------

async def test_every_refusal_reason_appears_in_the_order_section_9_gives(tmp_path, monkeypatch):
    """One action, one world at a time: each reason shows only when every earlier gate is open. (`busy` and the
    replay-before-lockdown order are in test_profile_ops.py.)"""
    r = app_rig(tmp_path, monkeypatch)
    healthy(r.w)
    r.w.set(api__up=0)  # restart_api's evidence reads met once an alert fires
    gone = await op(r, "nope")
    assert (gone.status_code, gone.json()["reason"]) == (404, "unknown_op")
    bad = await op(r, "restart_api", {"service": "api"})
    assert (bad.status_code, bad.json()["reason"]) == (422, "bad_params")
    await r.client.post("/v1/lockdown", json={})
    lock = await op(r, "flip", {"mode": "read_only"}, key="idem-key-0010")
    assert lock.json()["reason"] == "lockdown"
    assert (await r.client.post("/v1/unlock", headers=TOKEN, json={})).status_code == 200
    watch = await op(r, "flip_back", key="idem-key-0011")
    assert watch.json()["reason"] == "mode_watch" and watch.json()["allow_cmd"].endswith("allow flip_back ask")
    ask = await op(r, "flip", {"mode": "read_only"}, key="idem-key-0012")
    assert ask.json()["reason"] == "approval_required"
    badap = await op(r, "restart_api", key="idem-key-0013", approval_id="ap-00000000")
    assert badap.json()["reason"] == "approval_invalid"
    no_gate = await op(r, "restart_api", key="idem-key-0014")
    assert no_gate.json()["reason"] == "precondition_not_met"
    assert [c["name"] for c in no_gate.json()["checks"] if c["state"] != "met"] == ["runbook_allows"]
    await fire(r)
    ok = await op(r, "restart_api", key="idem-key-0015", wait_s=0)
    assert ok.status_code == 200 and ok.json()["status"] in ("running", "done")
    await asyncio.sleep(0.05)
    assert json.loads((await op(r, "restart_api", key="idem-key-0015")).text)["job_id"] == ok.json()["job_id"]
