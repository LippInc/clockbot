"""The `start` verb through the ops API: a real Docker driver over a fake Docker, the real checks, the real gate and budget.

What it proves (G-numbers are the design's guards): G1 not running (at check time here, at step time in
`tests/drivers/test_docker_start.py`), G2 crashed (read from the platform's exit record; a clean stop pages), G3 seen
running, G4 one start per hour, G5 not crash-looping, G6 platform idle, G7 healthy within 60 s or the step fails and names
itself, G9 lockdown refuses it, and that the loader lets `mode: auto` through for a database (the ceiling is these checks).
Each guard has a baseline world where the action runs and ONE change that stops it.
"""
from __future__ import annotations

import httpx
import pytest

from clockbot.opsapi import app as opsapp
from clockbot.opsapi import config
from clockbot.opsapi.crash import crash_verdict
from clockbot.opsapi.jobs import CancelToken
from clockbot.opsapi.preconditions import MET, NOT_CHECKED, NOT_MET
from clockbot.drivers.docker import DockerDriver
from clockbot.profile import ProfileError, load

from ..drivers.test_docker_start import StartDocker, crashed
from ..drivers.test_docker_unit import FakeClock, declared
from .test_p2_templates import AGENT, DEFAULT_ALERTS, SOURCE_ENV, SOURCE_SECRET, Clock, FakeReadings, Rig, check_named

SERVICES = """\
  web: {platform: {kind: docker, project: st, service: web}, health: "http://web:8000/healthz", stateless: true}
  db: {platform: {kind: docker, project: st, service: db}, stateful: true}
  cache: {platform: {kind: docker, project: st, service: cache}}
"""
ACTIONS = """\
  start_web: {verb: start, targets: [web], mode: auto, budget: 1/h}
  start_db: {verb: start, targets: [db], mode: auto, budget: 1/h}
  start_cache: {verb: start, targets: [cache], mode: watch}
"""


def text(actions: str = ACTIONS, services: str = SERVICES) -> str:
    return f"version: 1\napp: {{name: st}}\nservices:\n{services}actions:\n{actions}{DEFAULT_ALERTS}"


@pytest.fixture
def make(tmp_path, monkeypatch):
    def build(profile_text: str = text(), seen=("web", "db", "cache")):
        clock, dclock = Clock(), FakeClock()

        async def token_sleep(self, seconds):
            await dclock.sleep(seconds)
            self.check()

        monkeypatch.setattr(CancelToken, "sleep", token_sleep)
        docker = StartDocker(dclock)
        driver = declared(DockerDriver("http://dockguard:2375", httpx.AsyncClient(transport=httpx.MockTransport(docker.handler)), dclock))
        driver._key_of.PAIRS = (("st", "web"), ("st", "db"), ("st", "cache"))
        path = tmp_path / "clockbot.yaml"
        path.write_text(profile_text, encoding="utf-8", newline="\n")
        monkeypatch.setenv("CLOCKBOT_PROFILE", str(path))
        monkeypatch.setenv(SOURCE_ENV, SOURCE_SECRET)
        readings = FakeReadings(clock)
        profile = load(path)
        for sid in profile.services:
            readings.set(f"{sid}.starts_10m", 0)
        s = config.Settings(data_dir=tmp_path / "data", log_root=tmp_path / "logs", agent_key="agent-test-key",
                            approval_token="approve-test-token", harness_key="harness-test-key",
                            webhook_token="hook-test-token", project="clockbot")
        http = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"ok": True})))
        app = opsapp.create_app(s, http=http, clock=clock, drivers={"docker": driver}, readings=readings)
        rig = Rig(app, httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://opsapi"), clock, readings,
                  {"docker": driver}, [], s)
        rig.docker, rig.driver, rig.dclock, rig.profile = docker, driver, dclock, profile
        rig.names = {"web": "st-web-1", "db": "st-db-1", "cache": "st-cache-1"}

        async def saw_running(*ids):
            """A tick saw each service running (the driver's own memory, as `state()` does), and it then went down."""
            for sid in ids:
                c = docker.containers[rig.names[sid]]
                was = dict(c["state"])
                c["state"].update(Running=True, Status="running")
                await driver.state(profile.services[sid])
                c["state"].update(was)
        rig.saw_running = saw_running

        def crash(sid, code=139, oom=False, **kw):
            c = crashed(docker, rig.names[sid], service=sid, code=code, oom=oom, **kw)
            c["labels"] = {"com.docker.compose.project": "st", "com.docker.compose.service": sid, "com.docker.compose.oneoff": "False"}
            return c
        rig.crash = crash
        return rig
    return build


async def down(rig, sid):
    """The service is down for Clockbot's other readings too, and its ServiceDown alert fires."""
    rig.readings.set(f"{sid}.running", 0)
    rig.readings.set(f"{sid}.up", 0)
    await rig.alert("ServiceDown", sid)


async def world(make, sid="db", **crash):
    """The baseline: `sid` crashed, Clockbot saw it running before, the alert fires: the start would run."""
    rig = make()
    rig.crash(sid, **crash)
    await rig.saw_running(sid)
    await down(rig, sid)
    return rig


def state_of(result: dict, name: str) -> str:
    return check_named(result, name)["state"]


# ---- the baseline and the guard that stops it -------------------------------------------------------------------------
async def test_an_oom_killed_database_is_started_unasked_and_comes_back(make):
    rig = await world(make, "db", code=137, oom=True)
    checks = await rig.check("start_db")
    assert checks["would_run"] is True, [(c["name"], c["state"], c["detail"]) for c in checks["checks"]]
    assert {c["name"] for c in checks["checks"]} >= {"runbook_allows", "target_resolves", "not_running", "crashed", "seen_running",
                                                      "not_crash_looping", "platform_idle", "budget", "day_cap"}
    r = await rig.run("start_db")
    body = r.json()
    assert r.status_code == 200 and body["status"] == "done", body
    assert [s["step"] for s in body["steps"]] == ["start", "wait_running"]
    assert rig.docker.containers["st-db-1"]["state"]["Running"] is True
    assert [c for c in rig.docker.calls if c[0] == "POST"] == [("POST", "/containers/st-db-1/start")]


async def test_a_database_that_exited_139_is_started(make):
    rig = await world(make, "db", code=139)
    assert (await rig.check("start_db"))["would_run"] is True


async def test_a_web_app_that_exited_1_is_started_and_waits_for_its_health_page(make):
    rig = await world(make, "web", code=1)
    body = (await rig.run("start_web")).json()
    assert body["status"] == "done" and [s["step"] for s in body["steps"]] == ["start", "wait_running", "wait_healthy"], body


async def test_the_plan_names_the_crash_for_the_report(make):
    rig = await world(make, "db", code=137, oom=True)
    assert (await rig.check("start_db"))["plan"] == {"service": "db", "crash": "OOM-killed"}
    rig2 = await world(make, "web", code=3)
    assert (await rig2.check("start_web"))["plan"]["crash"] == "exit 3"


async def test_known_bad_g2_a_clean_stop_exit_0_is_refused_and_pages(make):
    """`docker compose stop db` (a backup, a restore, maintenance) ends in exit 0: crashed is not met, nothing is started."""
    rig = await world(make, "db", code=0)
    c = await rig.check("start_db")
    assert c["would_run"] is False and state_of(c, "crashed") == NOT_MET
    r = await rig.run("start_db")
    assert r.status_code == 409 and r.json()["reason"] == "precondition_not_met"
    assert [c for c in rig.docker.calls if c[0] == "POST"] == []


@pytest.mark.parametrize("sid,code,oom,runs", [
    ("db", 0, False, False), ("db", 1, False, False), ("db", 2, False, False), ("db", 137, False, False),
    ("db", 143, False, False), ("db", 134, False, True), ("db", 135, False, True), ("db", 136, False, True),
    ("db", 139, False, True), ("db", 1, True, True), ("db", 137, True, True),
    ("web", 0, False, False), ("web", 130, False, False), ("web", 143, False, False), ("web", 137, False, False),
    ("web", 1, False, True), ("web", 2, False, True), ("web", 139, False, True), ("web", 137, True, True),
    ("web", 0, True, True)])
async def test_g2_the_exit_record_table(make, sid, code, oom, runs):
    rig = await world(make, sid, code=code, oom=oom)
    c = await rig.check(f"start_{sid}")
    assert (state_of(c, "crashed") == MET) is runs, (sid, code, oom, check_named(c, "crashed"))
    assert c["would_run"] is runs


async def test_g2_a_record_that_cannot_be_read_is_not_a_crash(make):
    rig = await world(make, "db", code=139)
    rig.docker.fail_all = True       # Docker answers 500 to everything
    c = await rig.check("start_db")
    assert c["would_run"] is False and state_of(c, "crashed") == NOT_CHECKED and state_of(c, "not_running") == NOT_CHECKED


async def test_g1_a_running_service_is_never_started(make):
    rig = await world(make, "db", code=139)
    rig.docker.containers["st-db-1"]["state"].update(Running=True, Status="running")
    c = await rig.check("start_db")
    assert c["would_run"] is False and state_of(c, "not_running") == NOT_MET
    r = await rig.run("start_db")
    assert r.status_code == 409 and not [x for x in rig.docker.calls if x[0] == "POST"]


async def test_g3_a_service_clockbot_never_saw_running_is_not_started(make):
    rig = make()
    rig.crash("db", code=139)                    # it was already down when Clockbot started: never seen running
    await down(rig, "db")
    c = await rig.check("start_db")
    assert c["would_run"] is False and state_of(c, "seen_running") == NOT_MET
    assert state_of(c, "crashed") == MET         # only that one guard stopped it


async def test_g4_the_second_start_within_the_hour_is_refused(make):
    rig = await world(make, "db", code=139)
    assert (await rig.run("start_db")).json()["status"] == "done"
    c = rig.docker.containers["st-db-1"]
    c["state"].update(Running=False, Status="exited", ExitCode=139, OOMKilled=False, FinishedAt="2027-01-01T00:00:00.000000000Z")
    await down(rig, "db")
    after = await rig.check("start_db")
    assert after["would_run"] is False and state_of(after, "budget") == NOT_MET and state_of(after, "crashed") == MET
    assert len([x for x in rig.docker.calls if x[0] == "POST"]) == 1
    rig.clock.t += 3601                          # an hour later the budget is open again
    assert state_of(await rig.check("start_db"), "budget") == MET


async def test_g4_a_start_that_failed_still_uses_the_one_try(make):
    rig = await world(make, "db", code=139)
    rig.docker.starts_ignored = True             # Docker says 204, the container never comes up
    body = (await rig.run("start_db")).json()
    assert body["status"] == "failed" and "is not running with a new start time" in str(body), body
    assert state_of(await rig.check("start_db"), "budget") == NOT_MET


async def test_g5_a_crash_loop_is_not_started(make):
    rig = await world(make, "db", code=139)
    rig.readings.set("db.starts_10m", 3)
    c = await rig.check("start_db")
    assert c["would_run"] is False and state_of(c, "not_crash_looping") == NOT_MET
    rig.readings.set("db.starts_10m", 2)
    assert (await rig.check("start_db"))["would_run"] is True


async def test_g5_an_unknown_start_count_blocks_too(make):
    rig = await world(make, "db", code=139)
    rig.readings.kill("db.starts_10m")
    c = await rig.check("start_db")
    assert c["would_run"] is False and state_of(c, "not_crash_looping") == NOT_CHECKED


async def test_g6_a_platform_that_is_already_changing_the_service_is_left_alone(make):
    rig = await world(make, "db", code=139)
    rig.docker.containers["st-db-1"]["state"].update(Restarting=True, Status="restarting")
    c = await rig.check("start_db")
    assert c["would_run"] is False and state_of(c, "platform_idle") == NOT_MET   # Docker's restart policy has it


async def test_g7_a_service_that_does_not_come_back_healthy_fails_the_step_by_name(make):
    rig = await world(make, "web", code=1)
    rig.docker.health_ok = False
    body = (await rig.run("start_web")).json()
    assert body["status"] == "failed", body
    assert "wait_healthy" in str(body) and "does not answer healthy 60 s after the start" in str(body)


async def test_g9_lockdown_refuses_the_start(make):
    rig = await world(make, "db", code=139)
    r = await rig.client.post("/v1/lockdown", json={"by": "test", "reason": "x"}, headers=AGENT)
    assert r.status_code == 200
    r = await rig.run("start_db")
    assert r.status_code == 409 and r.json()["reason"] == "lockdown"
    assert not [x for x in rig.docker.calls if x[0] == "POST"]


async def test_a_watch_mode_start_only_reports(make):
    rig = make()
    rig.crash("cache", code=1)
    await rig.saw_running("cache")
    await down(rig, "cache")
    c = await rig.check("start_cache")
    assert c["would_run"] is False and c["mode"] == "watch" and state_of(c, "crashed") == MET
    assert (await rig.run("start_cache")).json()["reason"] == "mode_watch"


async def test_the_start_is_released_only_by_an_alert_on_its_own_service(make):
    rig = make()
    rig.crash("db", code=139)
    await rig.saw_running("db")
    await down(rig, "web")                       # an alert on another service
    assert state_of(await rig.check("start_db"), "runbook_allows") == NOT_MET


# ---- the pure judge --------------------------------------------------------------------------------------------------
def rec(**kw):
    return {"source": "docker", "status": "exited", "exit_code": 139, "oom_killed": False, "finished_at": 1.0, **kw}


@pytest.mark.parametrize("record,database,state", [
    (rec(), True, MET), (rec(exit_code=0), True, NOT_MET), (rec(exit_code=137, oom_killed=True), True, MET),
    (rec(exit_code=137), False, NOT_MET), (rec(exit_code=1), False, MET), (rec(exit_code=1), True, NOT_MET),
    (rec(status="running"), False, NOT_MET), (rec(status="created", finished_at=None), False, NOT_MET),
    (rec(finished_at=None), True, NOT_MET), (rec(exit_code=None), True, NOT_CHECKED), (rec(oom_killed=None), True, NOT_CHECKED),
    (None, True, NOT_CHECKED), ({}, False, NOT_CHECKED), (rec(exit_code=True), False, NOT_CHECKED),
    (rec(exit_code=256), False, NOT_MET), (rec(exit_code=-1), False, NOT_MET),
    ({"source": "systemd", "result": "oom-kill"}, False, MET), ({"source": "systemd", "result": "success"}, False, NOT_MET),
    ({"source": "systemd", "result": "timeout"}, False, NOT_MET), ({"source": "systemd", "result": None}, False, NOT_CHECKED),
    ({"source": "systemd", "result": "exit-code", "exec_status": 1}, False, MET)])
def test_crash_verdict(record, database, state):
    assert crash_verdict(record, database)[0] == state


def sysrec(result, status=None, code=None):
    return {"source": "systemd", "result": result, "exec_code": code, "exec_status": status}


# systemd's exit record: Result plus the main process's ExecMainStatus (an exit code, or a signal number). Result=exit-code
# is also what a JVM-style service gives on a clean `systemctl stop` (it exits 143 on SIGTERM), and Result=signal with
# signal 9 is `systemctl kill -s KILL`; neither is a crash. A database (stateful) runs only on the same narrow list as Docker.
@pytest.mark.parametrize("record,database,state", [
    (sysrec("exit-code", 1, 1), False, MET), (sysrec("exit-code", 2, 1), False, MET), (sysrec("exit-code", 255, 1), False, MET),
    (sysrec("exit-code", 143, 1), False, NOT_MET), (sysrec("exit-code", 130, 1), False, NOT_MET),
    (sysrec("exit-code", 0, 1), False, NOT_MET),
    (sysrec("signal", 9, 2), False, NOT_MET), (sysrec("signal", 11, 2), False, MET), (sysrec("signal", 6, 2), False, MET),
    (sysrec("oom-kill", 9, 2), False, MET), (sysrec("core-dump", 11, 3), False, MET), (sysrec("watchdog", 6, 2), False, MET),
    (sysrec("exit-code", None), False, NOT_CHECKED), (sysrec("signal", None), False, NOT_CHECKED),
    (sysrec("exit-code", "143"), False, NOT_CHECKED), (sysrec("signal", True), False, NOT_CHECKED),
    (sysrec("oom-kill", None), False, MET), (sysrec("success", 0, 1), False, NOT_MET),
    (sysrec("exit-code", 1, 1), True, NOT_MET), (sysrec("exit-code", 143, 1), True, NOT_MET),
    (sysrec("exit-code", 139, 1), True, NOT_MET), (sysrec("signal", 9, 2), True, NOT_MET),
    (sysrec("signal", 15, 2), True, NOT_MET), (sysrec("signal", 1, 2), True, NOT_MET),
    (sysrec("signal", 6, 2), True, MET), (sysrec("signal", 7, 2), True, MET), (sysrec("signal", 8, 2), True, MET),
    (sysrec("signal", 11, 2), True, MET), (sysrec("oom-kill", 9, 2), True, MET), (sysrec("core-dump", 11, 3), True, MET),
    (sysrec("watchdog", 6, 2), True, MET), (sysrec("exit-code", None), True, NOT_CHECKED),
    (sysrec("signal", None), True, NOT_CHECKED)])
def test_g2_systemd_crash_verdict_reads_the_exit_status(record, database, state):
    assert crash_verdict(record, database)[0] == state


def test_crash_verdict_never_passes_on_an_empty_input():
    assert crash_verdict({}, True)[0] != MET and crash_verdict(None, False)[0] != MET


# ---- the loader ---------------------------------------------------------------------------------------------------------
def test_auto_is_allowed_on_a_stateful_service_with_no_word(tmp_path):
    f = tmp_path / "clockbot.yaml"
    f.write_text(text(), encoding="utf-8", newline="\n")
    p = load(f)
    assert p.actions["start_db"].mode == "auto" and p.services["db"].stateful and not p.services["db"].stateless


def test_restart_still_needs_stateless_for_auto(tmp_path):
    f = tmp_path / "clockbot.yaml"
    f.write_text(text(actions="  restart_db: {verb: restart, targets: [db], mode: auto}\n"), encoding="utf-8", newline="\n")
    with pytest.raises(ProfileError) as e:
        load(f)
    assert "needs `stateless: true`" in str(e.value.reasons)


@pytest.mark.parametrize("action,why", [
    ("{verb: start, targets: [db], mode: auto, when: [{reading: db.up, op: \"==\", value: 0}]}", "when"),
    ("{verb: start, targets: [db], mode: auto, folder: /x}", "folder")])
def test_a_start_takes_no_trigger_of_the_files_own(tmp_path, action, why):
    f = tmp_path / "clockbot.yaml"
    f.write_text(text(actions=f"  s: {action}\n"), encoding="utf-8", newline="\n")
    with pytest.raises(ProfileError) as e:
        load(f)
    assert why in str(e.value.reasons)


def test_a_start_on_a_platform_the_driver_cannot_start_is_refused(tmp_path):
    f = tmp_path / "clockbot.yaml"
    f.write_text(text(services="  api: {platform: {kind: k8s, namespace: p, deployment: api}}\n",
                      actions="  s: {verb: start, targets: [api], mode: auto}\n"), encoding="utf-8", newline="\n")
    with pytest.raises(ProfileError):
        load(f)


def test_a_start_with_no_budget_gets_one_an_hour():
    from clockbot.opsapi.verbs import parse_budget
    assert parse_budget(None, "start") == (1, 3600)
