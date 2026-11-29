"""The `start` verb through the ops API on systemd: the unit's `Result` decides, the checks are the same as on Docker.

Result=success (a clean `systemctl stop`) is refused and pages; oom-kill, exit-code, signal, core-dump and watchdog run;
anything else is refused. Same guard set as `test_start_verb.py` (G1 to G9), one baseline plus one change each.
"""
from __future__ import annotations

import httpx
import pytest

from clockbot.drivers.systemd import SystemdDriver
from clockbot.opsapi import app as opsapp
from clockbot.opsapi import config
from clockbot.opsapi.jobs import CancelToken
from clockbot.opsapi.preconditions import MET, NOT_CHECKED, NOT_MET
from clockbot.profile import load

from ..drivers.fakes import FakeClock
from ..drivers.test_systemd_start import SUDO, SYSTEMCTL, FakeUnit, T0 as UT0
from .test_p2_templates import AGENT, DEFAULT_ALERTS, SOURCE_ENV, SOURCE_SECRET, Clock, FakeReadings, Rig, check_named

PROFILE = f"""\
version: 1
app: {{name: st}}
services:
  db: {{platform: {{kind: systemd, unit: db.service}}, stateful: true}}
  web: {{platform: {{kind: systemd, unit: web.service}}, stateless: true}}
actions:
  start_db: {{verb: start, targets: [db], mode: auto, budget: 1/h}}
  start_web: {{verb: start, targets: [web], mode: auto, budget: 1/h}}
{DEFAULT_ALERTS}"""


@pytest.fixture
def make(tmp_path, monkeypatch):
    def build():
        clock, dclock = Clock(UT0), FakeClock(UT0)

        async def token_sleep(self, seconds):
            await dclock.sleep(seconds)
            self.check()

        monkeypatch.setattr(CancelToken, "sleep", token_sleep)
        units = {sid: FakeUnit(dclock) for sid in ("db", "web")}
        for sid, u in units.items():
            u.sudo_allows = {("start", f"{sid}.service"): 0}

        def run(argv, timeout_s):
            sid = next(s for s in units if f"{s}.service" in argv) if any(f"{s}.service" in argv for s in units) else "db"
            return units[sid](argv, timeout_s)
        driver = SystemdDriver(run=run, clock=dclock, inactive_file=lambda cgroup: 0)
        path = tmp_path / "clockbot.yaml"
        path.write_text(PROFILE, encoding="utf-8", newline="\n")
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
        app = opsapp.create_app(s, http=http, clock=clock, drivers={"systemd": driver}, readings=readings)
        rig = Rig(app, httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://opsapi"), clock, readings,
                  {"systemd": driver}, [], s)
        rig.units, rig.driver, rig.profile = units, driver, profile

        async def saw_running(sid):
            u = units[sid]
            was = dict(u.props)
            u.running()
            await driver.state(profile.services[sid])
            u.props.clear()
            u.props.update(was)
        rig.saw_running = saw_running
        return rig
    return build


async def world(make, sid="db", result="oom-kill"):
    rig = make()
    rig.units[sid].props["Result"] = result
    await rig.saw_running(sid)
    rig.readings.set(f"{sid}.running", 0)
    await rig.alert("ServiceDown", sid)
    return rig


def st(c, name):
    return check_named(c, name)["state"]


def starts(rig, sid):
    return [c for c in rig.units[sid].mutating()]


async def test_an_oom_killed_unit_is_started_unasked(make):
    rig = await world(make, "db", "oom-kill")
    c = await rig.check("start_db")
    assert c["would_run"] is True, [(x["name"], x["state"], x["detail"]) for x in c["checks"]]
    assert c["plan"] == {"service": "db", "crash": "systemd Result oom-kill"}
    body = (await rig.run("start_db")).json()
    assert body["status"] == "done" and [s["step"] for s in body["steps"]] == ["start", "wait_running"], body
    assert starts(rig, "db") == [[SUDO, "-n", SYSTEMCTL, "start", "db.service"]]


@pytest.mark.parametrize("result,sid,runs", [
    ("oom-kill", "db", True), ("exit-code", "db", True), ("signal", "db", True), ("core-dump", "web", True),
    ("watchdog", "web", True), ("success", "db", False), ("success", "web", False), ("timeout", "db", False),
    ("resources", "web", False), ("start-limit-hit", "db", False), ("protocol", "web", False)])
async def test_g2_the_result_table(make, result, sid, runs):
    rig = await world(make, sid, result)
    c = await rig.check(f"start_{sid}")
    assert (st(c, "crashed") == MET) is runs and c["would_run"] is runs, check_named(c, "crashed")


async def test_known_bad_g2_a_clean_stop_result_success_is_refused_and_pages(make):
    rig = await world(make, "db", "success")
    r = await rig.run("start_db")
    assert r.status_code == 409 and r.json()["reason"] == "precondition_not_met"
    assert starts(rig, "db") == []


async def test_g1_a_running_unit_is_not_started(make):
    rig = await world(make, "db", "exit-code")
    rig.units["db"].running()
    c = await rig.check("start_db")
    assert c["would_run"] is False and st(c, "not_running") == NOT_MET
    assert starts(rig, "db") == []


async def test_g1_a_unit_that_comes_back_between_the_check_and_the_step_gets_no_command(make):
    rig = await world(make, "db", "exit-code")
    assert (await rig.check("start_db"))["would_run"] is True
    rig.units["db"].running()                          # it started itself after the check
    r = await rig.run("start_db")
    assert r.status_code == 409                        # the run re-checks first
    assert starts(rig, "db") == []


async def test_g3_a_unit_never_seen_running_is_not_started(make):
    rig = make()
    rig.units["db"].props["Result"] = "exit-code"
    rig.readings.set("db.running", 0)
    await rig.alert("ServiceDown", "db")
    c = await rig.check("start_db")
    assert c["would_run"] is False and st(c, "seen_running") == NOT_MET and st(c, "crashed") == MET


async def test_g4_the_second_start_within_the_hour_is_refused(make):
    rig = await world(make, "db", "exit-code")
    assert (await rig.run("start_db")).json()["status"] == "done"
    rig.units["db"].props.update(ActiveState="failed", SubState="failed", Result="exit-code")
    c = await rig.check("start_db")
    assert c["would_run"] is False and st(c, "budget") == NOT_MET and st(c, "crashed") == MET


async def test_g5_a_crash_loop_is_not_started(make):
    rig = await world(make, "db", "exit-code")
    rig.readings.set("db.starts_10m", 3)
    c = await rig.check("start_db")
    assert c["would_run"] is False and st(c, "not_crash_looping") == NOT_MET


async def test_g6_a_unit_systemd_is_already_restarting_is_left_alone(make):
    rig = await world(make, "db", "exit-code")
    rig.units["db"].props.update(ActiveState="activating", SubState="auto-restart")
    c = await rig.check("start_db")
    assert c["would_run"] is False and st(c, "not_running") == NOT_MET and st(c, "platform_idle") == NOT_MET


async def test_g7_a_unit_that_does_not_come_up_fails_the_step_by_name(make):
    rig = await world(make, "db", "exit-code")
    rig.units["db"].comes_up = False
    body = (await rig.run("start_db")).json()
    assert body["status"] == "failed" and "does not serve 60 s after the start" in str(body), body
    assert [s["step"] for s in body["steps"]][:2] == ["start", "wait_running"]


async def test_g9_lockdown_refuses_it(make):
    rig = await world(make, "db", "exit-code")
    assert (await rig.client.post("/v1/lockdown", json={"by": "t", "reason": "x"}, headers=AGENT)).status_code == 200
    r = await rig.run("start_db")
    assert r.status_code == 409 and r.json()["reason"] == "lockdown" and starts(rig, "db") == []


async def test_an_unreadable_unit_is_not_a_crash(make):
    rig = await world(make, "db", "exit-code")
    rig.units["db"].props["LoadState"] = "masked"
    c = await rig.check("start_db")
    assert c["would_run"] is False and st(c, "crashed") == NOT_CHECKED and st(c, "not_running") == NOT_CHECKED
