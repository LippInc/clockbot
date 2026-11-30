"""The systemd driver's `start`: the unit's `Result` it reads, the one sudo line it runs, and what it never does.

A fake systemd (`FakeUnit`) answers `systemctl show` for the properties asked and `sudo -n systemctl start` by bringing the
unit up, and records every command: the step must run `start` (never `restart`, never `stop`) and nothing when the unit
already runs or its record changed since the check.
"""
from __future__ import annotations

import pytest

from clockbot.drivers import systemd as sd
from clockbot.drivers.base import DriverError
from clockbot.drivers.systemd import START_VERIFY_S, SystemdDriver
from clockbot.opsapi.jobs import CancelToken, StepFailed
from clockbot.opsapi.preconditions import MET, NOT_CHECKED, NOT_MET

from .fakes import FakeClock, Svc

UNIT = "cb-sample-web.service"
SVC = Svc(kind="systemd", unit=UNIT)
T0 = 1_700_000_000.0
SYSTEMCTL, SUDO = "/usr/bin/systemctl", "/usr/bin/sudo"


class FakeUnit:
    """`run(argv, timeout_s)` for one unit. `props` are what `systemctl show` reports; a `sudo -n systemctl start` brings it up
    (`comes_up`) with a new ExecMainStartTimestamp, and every argv is on record in `calls`."""

    def __init__(self, clock: FakeClock, **props):
        self.clock = clock
        self.calls: list[list[str]] = []
        self.comes_up = True
        self.start_rc = 0
        self.sudo_allows = {("start", UNIT): 0}
        self.props = dict(LoadState="loaded", ActiveState="failed", SubState="failed", Type="simple", RemainAfterExit="no",
                          NRestarts="0", Result="exit-code", MemoryCurrent="104857600", MemoryMax="209715200",
                          ControlGroup="/system.slice/" + UNIT, ActiveEnterTimestamp=f"@{int(T0) - 7200}",
                          InactiveEnterTimestamp=f"@{int(T0) - 60}", InactiveExitTimestamp=f"@{int(T0) - 7200}",
                          InactiveExitTimestampMonotonic="7000000", ExecMainStartTimestamp=f"@{int(T0) - 7200}",
                          ExecMainStartTimestampMonotonic="7000000", OOMKills="0",
                          ExecMainCode="1", ExecMainStatus="1")
        self.props.update(props)

    def running(self, **over):
        self.props.update(ActiveState="active", SubState="running", Result="success", **over)

    def __call__(self, argv, timeout_s):
        self.calls.append(list(argv))
        if argv[0].endswith("journalctl"):
            return 1, "", "No journal files were opened due to insufficient permissions."
        if argv[0] == SYSTEMCTL and argv[1] == "show":
            asked = next(a for a in argv if a.startswith("--property=")).split("=", 1)[1].split(",")
            return 0, "".join(f"{k}={self.props.get(k, '')}\n" for k in asked), ""
        if argv[:3] == [SUDO, "-n", "-l"]:
            key = (argv[4], argv[5])
            return (self.sudo_allows.get(key, 1), "", "") if key in self.sudo_allows else (1, "", "not allowed")
        if argv[:3] == [SUDO, "-n", SYSTEMCTL] and argv[3] == "start":
            if self.start_rc == 0 and self.comes_up:
                self.running(ExecMainStartTimestamp=f"@{int(self.clock.t)}", ExecMainStartTimestampMonotonic="9000000",
                             InactiveExitTimestamp=f"@{int(self.clock.t)}")
            return self.start_rc, "", "Job for x failed" if self.start_rc else ""
        raise AssertionError(f"unexpected command: {argv}")

    def ran(self, *words):
        return [c for c in self.calls if all(w in c for w in words)]

    def mutating(self):
        return [c for c in self.calls if c[:3] == [SUDO, "-n", SYSTEMCTL]]


@pytest.fixture
def env(monkeypatch):
    clock = FakeClock(T0)

    async def token_sleep(self, seconds):
        await clock.sleep(seconds)
        self.check()

    monkeypatch.setattr(CancelToken, "sleep", token_sleep)
    unit = FakeUnit(clock)
    d = SystemdDriver(run=unit, clock=clock, inactive_file=lambda cgroup: 0)
    return type("Env", (), {"clock": clock, "unit": unit, "driver": d})


async def run_steps(steps):
    token = CancelToken()
    return [await s.fn(token) for s in steps]


# ---- the record --------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("result", ["oom-kill", "exit-code", "signal", "core-dump", "watchdog", "success", "timeout"])
async def test_the_record_carries_the_units_result(env, result):
    env.unit.props["Result"] = result
    rec = await env.driver.start_record(SVC)
    assert rec["source"] == "systemd" and rec["result"] == result and rec["running"] is False
    assert rec["finished_at"] == T0 - 60 and rec["seen_running"] is False


async def test_the_record_carries_the_main_process_exit_code_and_status(env):
    env.unit.props.update(Result="signal", ExecMainCode="2", ExecMainStatus="11")
    rec = await env.driver.start_record(SVC)
    assert rec["exec_code"] == 2 and rec["exec_status"] == 11
    env.unit.props.update(ExecMainCode="", ExecMainStatus="")           # unreadable: None, never a guessed 0
    rec = await env.driver.start_record(SVC)
    assert rec["exec_code"] is None and rec["exec_status"] is None


async def test_a_running_unit_is_running_in_the_record(env):
    env.unit.running()
    assert (await env.driver.start_record(SVC))["running"] is True


@pytest.mark.parametrize("active,sub", [("activating", "auto-restart"), ("deactivating", "stop-sigterm"), ("reloading", "reload")])
async def test_a_unit_systemd_is_changing_counts_as_not_stopped(env, active, sub):
    env.unit.props.update(ActiveState=active, SubState=sub)
    assert (await env.driver.start_record(SVC))["running"] is True


async def test_a_unit_that_is_not_loaded_raises(env):
    env.unit.props["LoadState"] = "masked"
    with pytest.raises(DriverError, match="LoadState"):
        await env.driver.start_record(SVC)


async def test_the_record_is_one_show_and_state_does_not_carry_it(env):
    before = len(env.unit.calls)
    await env.driver.start_record(SVC)
    assert len(env.unit.calls) - before == 1
    env.unit.running()
    st = await env.driver.state(SVC)
    assert not {"result", "exit_code", "seen_running", "finished_at"} & set(st)


async def test_seen_running_is_remembered_from_state(env):
    assert (await env.driver.start_record(SVC))["seen_running"] is False
    env.unit.running()
    await env.driver.state(SVC)                     # a tick reads it running
    env.unit.props.update(ActiveState="failed", SubState="failed", Result="exit-code")
    assert (await env.driver.start_record(SVC))["seen_running"] is True


# ---- the step ----------------------------------------------------------------------------------------------------------
async def test_the_step_runs_one_sudo_start_and_never_restart_or_stop(env):
    rec = await env.driver.start_record(SVC)
    steps = env.driver.steps("start", UNIT, {"expect_finished_at": rec["finished_at"]})
    assert [s.name for s in steps] == ["start", "wait_running"]
    out = await run_steps(steps)
    assert env.unit.mutating() == [[SUDO, "-n", SYSTEMCTL, "start", UNIT]]
    assert out[1]["unit"] == UNIT


async def test_known_bad_a_unit_that_is_running_at_step_time_gets_no_command(env):
    env.unit.running()                                # it came back between the check and the step
    with pytest.raises(StepFailed, match="is active again"):
        await run_steps(env.driver.steps("start", UNIT, {}))
    assert env.unit.mutating() == []


async def test_known_bad_a_unit_systemd_is_restarting_gets_no_command(env):
    env.unit.props.update(ActiveState="activating", SubState="auto-restart")
    with pytest.raises(StepFailed, match="is activating again"):
        await run_steps(env.driver.steps("start", UNIT, {}))
    assert env.unit.mutating() == []


async def test_known_bad_a_result_that_is_success_at_step_time_gets_no_command(env):
    """A person ran `systemctl stop` between the check and the step: Result is success now. No start."""
    env.unit.props["Result"] = "success"
    with pytest.raises(StepFailed, match="Result is no longer a crash"):
        await run_steps(env.driver.steps("start", UNIT, {}))
    assert env.unit.mutating() == []


@pytest.mark.parametrize("result,status,stateful,why", [
    ("exit-code", "143", False, "a normal stop"), ("exit-code", "130", False, "a normal stop"),
    ("signal", "9", False, "KILL"), ("exit-code", "1", True, "narrow"), ("signal", "9", True, "narrow"),
    ("exit-code", "", False, "unreadable"), ("signal", "", True, "unreadable")])
async def test_known_bad_a_status_that_is_no_crash_at_step_time_gets_no_command(env, result, status, stateful, why):
    """The step judges the exit record again just before the call, with the same rule as the check (database or not): a
    JVM-style clean stop (exit 143), a `systemctl kill -s KILL`, a database that only exited, an unreadable status."""
    env.unit.props.update(Result=result, ExecMainStatus=status, ExecMainCode="2" if result == "signal" else "1")
    with pytest.raises(StepFailed, match="no longer a crash|not a crash|cannot be read"):
        await run_steps(env.driver.steps("start", UNIT, {"stateful": stateful}))
    assert env.unit.mutating() == []


@pytest.mark.parametrize("result,status,stateful", [("exit-code", "1", False), ("signal", "11", True), ("signal", "11", False),
                                                    ("oom-kill", "9", True), ("core-dump", "11", True)])
async def test_a_crash_at_step_time_is_started(env, result, status, stateful):
    env.unit.props.update(Result=result, ExecMainStatus=status, ExecMainCode="2" if result != "exit-code" else "1")
    await run_steps(env.driver.steps("start", UNIT, {"stateful": stateful}))
    assert env.unit.mutating() == [[SUDO, "-n", SYSTEMCTL, "start", UNIT]]


async def test_the_step_reads_the_exit_status_in_its_one_show(env):
    await run_steps(env.driver.steps("start", UNIT, {}))
    shows = env.unit.ran("show")
    assert shows and all("ExecMainStatus" in c[-1] and "ExecMainCode" in c[-1] for c in shows[:1])


async def test_a_unit_that_stopped_again_after_the_check_is_not_started(env):
    rec = await env.driver.start_record(SVC)
    env.unit.props["InactiveEnterTimestamp"] = f"@{int(T0) - 1}"
    with pytest.raises(StepFailed, match="stopped again after the exit that was checked"):
        await run_steps(env.driver.steps("start", UNIT, {"expect_finished_at": rec["finished_at"]}))
    assert env.unit.mutating() == []


async def test_a_oneshot_without_remain_after_exit_is_not_started(env):
    env.unit.props.update(Type="oneshot", RemainAfterExit="no", ActiveState="inactive", SubState="dead")
    with pytest.raises(StepFailed, match="Type=oneshot"):
        await run_steps(env.driver.steps("start", UNIT, {}))
    assert env.unit.mutating() == []


async def test_a_refused_or_failed_start_is_a_failed_step(env):
    env.unit.start_rc = 1
    with pytest.raises(StepFailed, match=r"refused or failed \(rc 1\)"):
        await run_steps(env.driver.steps("start", UNIT, {}))


async def test_a_unit_that_does_not_come_up_fails_within_60_seconds_naming_the_wait(env):
    env.unit.comes_up = False
    t0 = env.clock.t
    with pytest.raises(StepFailed, match=rf"does not serve {START_VERIFY_S:g} s after the start"):
        await run_steps(env.driver.steps("start", UNIT, {}))
    assert START_VERIFY_S <= env.clock.t - t0 < START_VERIFY_S + 3


async def test_a_template_instance_nobody_declared_is_refused():
    d = SystemdDriver(run=FakeUnit(FakeClock(T0)), clock=FakeClock(T0), inactive_file=lambda cgroup: 0)
    with pytest.raises(DriverError, match="no service of the setup file declares"):
        d.steps("start", "api@x.service", {})


def test_other_verbs_are_still_refused():
    from clockbot.drivers.base import DriverRefused
    d = SystemdDriver(run=FakeUnit(FakeClock(T0)), clock=FakeClock(T0), inactive_file=lambda cgroup: 0)
    with pytest.raises(DriverRefused):
        d.steps("rollback", UNIT, {})


# ---- the setup check ---------------------------------------------------------------------------------------------------
async def test_a_start_action_proves_the_start_grant_and_that_stop_and_other_units_are_refused(env):
    action = type("A", (), {"verb": "start", "targets": ["web"]})()
    checks = await env.driver.check(action, {"web": SVC})
    by = {c.name: c.state for c in checks}
    assert by[f"start_allowed:web"] == MET
    assert by["undeclared_start_refused:web"] == MET and by["stop_refused:web"] == MET
    assert not any(n.startswith("restart_allowed") for n in by)
    asked = [c[3:] for c in env.unit.calls if c[:3] == [SUDO, "-n", "-l"]]
    assert asked[0][1:] == ["start", UNIT] and ["stop", UNIT] in [a[1:] for a in asked]


async def test_a_missing_start_grant_reads_not_met(env):
    env.unit.sudo_allows = {}
    action = type("A", (), {"verb": "start", "targets": ["web"]})()
    by = {c.name: c.state for c in await env.driver.check(action, {"web": SVC})}
    assert by["start_allowed:web"] == NOT_MET


async def test_a_restart_action_still_checks_what_it_did(env):
    env.unit.sudo_allows = {("restart", UNIT): 0}
    action = type("A", (), {"verb": "restart", "targets": ["web"]})()
    names = [c.name for c in await env.driver.check(action, {"web": SVC})]
    assert "restart_allowed:web" in names and "start_allowed:web" not in names
