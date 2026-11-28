"""The review fixes of the systemd driver: crash-loop count, masked units, target check, honest restart, checks.

Every test here failed on the code before its fix (the return note pastes the failing lines)."""
from __future__ import annotations

import asyncio
import threading
import time

import httpx
import pytest

from clockbot.drivers import systemd as sd
from clockbot.drivers.base import DriverError
from clockbot.drivers.systemd import SystemdDriver
from clockbot.opsapi.jobs import CancelToken, Cancelled, StepFailed
from clockbot.opsapi.preconditions import MET, NOT_CHECKED, NOT_MET

from .fakes import JOURNAL_DENIED_REPLY, FakeClock, FakeRun, Svc, has, has_prefix, journal_denied, show
from .test_systemd_unit import (SERVICES, SUDO, SVC, SYSTEMCTL, T0, UNIT, LOADED, action, by_name, driver, state_reply,
                                sudo_l)



def shows(argv) -> bool:
    """A `systemctl show` that asks for ActiveState (the state reading and the restart steps), not the resolve probe."""
    return "show" in argv and any(a.startswith("--property=") and "ActiveState" in a for a in argv)


def state_driver(clock=None, **over):
    """A driver whose `systemctl show` answers state_reply(**over); change `d.reply` between readings."""
    clock = clock or FakeClock(T0)
    run = FakeRun()
    d = SystemdDriver(run=run, clock=clock)

    def set_reply(**more):
        merged = {**over, **more}
        run.rules = [(journal_denied, JOURNAL_DENIED_REPLY), (shows, state_reply(**merged))]
    d.reply = set_reply
    set_reply()
    return d, clock


def unix(t: float) -> str:
    return f"@{int(t)}"


# ---- H3: a crash loop seen for the first time is not a count of one --------------------------------
async def test_first_sight_of_a_crash_loop_leaves_starts_out_not_one():
    d, clock = state_driver(NRestarts="8", ActiveEnterTimestamp=unix(T0 - 3), InactiveExitTimestamp=unix(T0 - 3),
                            InactiveExitTimestampMonotonic="900")
    assert "starts_10m" not in await d.state(SVC)       # 8 restarts and a start 3 s ago: not known, not 1
    assert "starts_10m" not in await d.state(SVC)       # and not on the second reading of the same driver
    assert (await d.state(SVC))["running"] == 1          # the other readings are still there


async def test_first_sight_with_no_restarts_behind_it_is_zero_a_start_by_hand_is_not_a_restart():
    d, _ = state_driver(NRestarts="0", ActiveEnterTimestamp=unix(T0 - 100), InactiveExitTimestamp=unix(T0 - 100))
    assert (await d.state(SVC))["starts_10m"] == 0


async def test_first_sight_with_an_old_last_start_is_zero_even_after_restarts():
    d, _ = state_driver(NRestarts="8", ActiveEnterTimestamp=unix(T0 - 601), InactiveExitTimestamp=unix(T0 - 601))
    assert (await d.state(SVC))["starts_10m"] == 0


async def test_first_sight_of_a_unit_that_hit_its_start_limit_reads_its_restarts_and_drops_to_zero_when_they_are_old():
    # (z24) a failed unit with restarts and a start inside the window has given up: max(ring, NRestarts), not left out
    d, clock = state_driver(ActiveState="failed", SubState="failed", Result="start-limit-hit", NRestarts="5",
                            ActiveEnterTimestamp=unix(T0 - 3600), InactiveExitTimestamp=unix(T0 - 20))
    assert (await d.state(SVC))["starts_10m"] == 5
    clock.t += 300
    assert (await d.state(SVC))["starts_10m"] == 5
    clock.t += 301                                       # its last start is now older than the window
    assert (await d.state(SVC))["starts_10m"] == 0


async def test_the_count_comes_back_once_the_latest_start_is_older_than_the_window():
    d, clock = state_driver(NRestarts="8", ActiveEnterTimestamp=unix(T0 - 100), InactiveExitTimestamp=unix(T0 - 100))
    assert "starts_10m" not in await d.state(SVC)
    clock.t += 501                                       # the one start it saw is now 601 s old
    assert (await d.state(SVC))["starts_10m"] == 0


async def test_the_last_start_is_the_later_of_the_two_timestamps():
    # never reached active (ActiveEnter an hour ago) but a start attempt 5 s ago: still a recent start
    d, _ = state_driver(NRestarts="3", ActiveEnterTimestamp=unix(T0 - 3600), InactiveExitTimestamp=unix(T0 - 5),
                        InactiveExitTimestampMonotonic="900")
    assert "starts_10m" not in await d.state(SVC)


async def test_a_driver_that_watched_the_loop_for_ten_minutes_gives_the_count():
    d, clock = state_driver(NRestarts="8", ActiveEnterTimestamp=unix(T0 - 3), InactiveExitTimestamp=unix(T0 - 3),
                            InactiveExitTimestampMonotonic="1000")
    assert "starts_10m" not in await d.state(SVC)
    n = 8
    for i in range(1, 22):                               # a restart every 30 s for 10.5 minutes
        clock.t += 30
        n += 1
        d.reply(NRestarts=str(n), ActiveEnterTimestamp=unix(clock.t - 1), InactiveExitTimestamp=unix(clock.t - 1),
                InactiveExitTimestampMonotonic=str(1000 + i))
        got = await d.state(SVC)
    assert got["starts_10m"] == 21                       # the restarts of the last 10 minutes, one per NRestarts step


async def test_a_bump_counts_once_and_the_start_after_it_or_a_start_by_hand_adds_nothing():
    d, clock = state_driver(NRestarts="0", ActiveEnterTimestamp=unix(T0 - 3600), InactiveExitTimestamp=unix(T0 - 3600))
    assert (await d.state(SVC))["starts_10m"] == 0
    clock.t += 5
    d.reply(NRestarts="1", ActiveEnterTimestamp=unix(T0 - 3600), InactiveExitTimestamp=unix(T0 - 3600))
    assert (await d.state(SVC))["starts_10m"] == 1
    clock.t += 5
    d.reply(NRestarts="1", ActiveEnterTimestamp=unix(clock.t), InactiveExitTimestamp=unix(clock.t))   # the start it announced
    assert (await d.state(SVC))["starts_10m"] == 1
    clock.t += 5
    d.reply(NRestarts="1", ActiveEnterTimestamp=unix(clock.t - 1), InactiveExitTimestamp=unix(clock.t - 1))   # by hand
    assert (await d.state(SVC))["starts_10m"] == 1


# ---- N-M1: NRestarts goes back to 0 (systemctl stop, stop + reset-failed, remove + add) --------------------------
async def test_a_counter_that_went_back_down_is_a_new_counter_a_deploy_into_the_start_limit_is_counted():
    # an old crash loop left NRestarts at 8; a deploy (stop, start) reset it; the new release looped 5 times into its
    # start limit between two readings: 5 restarts, not "no growth because 5 is not above 8"
    d, clock = state_driver(NRestarts="8", ActiveEnterTimestamp=unix(T0 - 3600), InactiveExitTimestamp=unix(T0 - 3600))
    assert (await d.state(SVC))["starts_10m"] == 0
    clock.t += 10
    d.reply(NRestarts="5", ActiveState="failed", SubState="failed", Result="exit-code",
            ActiveEnterTimestamp=unix(clock.t - 4), InactiveExitTimestamp=unix(clock.t - 4))
    assert (await d.state(SVC))["starts_10m"] == 5
    for _ in range(3):                                   # and it stays 5 while nothing new happens
        clock.t += 60
        assert (await d.state(SVC))["starts_10m"] == 5


async def test_a_reset_to_zero_adds_nothing_and_later_restarts_count_from_the_new_counter():
    d, clock = state_driver(NRestarts="3", ActiveEnterTimestamp=unix(T0 - 3600), InactiveExitTimestamp=unix(T0 - 3600))
    assert (await d.state(SVC))["starts_10m"] == 0
    clock.t += 10
    d.reply(NRestarts="0")                               # systemctl stop
    assert (await d.state(SVC))["starts_10m"] == 0
    clock.t += 10
    d.reply(NRestarts="2")
    assert (await d.state(SVC))["starts_10m"] == 2


async def test_a_unit_that_is_no_longer_loaded_forgets_what_the_driver_saw_of_it():
    d, clock = state_driver(NRestarts="8", ActiveEnterTimestamp=unix(T0 - 3600), InactiveExitTimestamp=unix(T0 - 3600))
    await d.state(SVC)
    clock.t += 5
    d.reply(LoadState="not-found")
    with pytest.raises(DriverError):
        await d.state(SVC)
    clock.t += 5
    d.reply(NRestarts="5", ActiveState="activating", SubState="auto-restart", ActiveEnterTimestamp=unix(clock.t - 3),
            InactiveExitTimestamp=unix(clock.t - 3))     # the unit is back, new and looping: first sight again
    assert "starts_10m" not in await d.state(SVC)


async def test_a_missing_nrestarts_inside_the_window_is_not_a_guess():
    run = FakeRun((shows,
                   (0, show(LoadState="loaded", ActiveState="active", SubState="running",
                            ActiveEnterTimestamp=unix(T0 - 3), InactiveExitTimestamp=unix(T0 - 3)), "")))
    assert "starts_10m" not in await SystemdDriver(run=run, clock=FakeClock(T0)).state(SVC)


# ---- M1: a unit that is not loaded has no readings -------------------------------------------------
@pytest.mark.parametrize("load", ["masked", "not-found", "error", "bad-setting", ""])
async def test_state_of_a_unit_that_is_not_loaded_raises_and_never_returns_zeros(load):
    d, _ = state_driver(LoadState=load, ActiveState="inactive", SubState="dead", Result="success")
    with pytest.raises(DriverError, match="unit not loaded"):
        await d.state(SVC)


# ---- M2: steps() checks the target again -----------------------------------------------------------
@pytest.mark.parametrize("bad", ["p6bfix-glob*.service", "cb-*", "*", "x?.service", "[ab].service", "-x.service",
                                 "x.service\n", "a b.service", "x;id.service", "a,b.service", "../x.service", "",
                                 "x.timer", None, 7])
@pytest.mark.parametrize("verb,kw", [("restart", {}), ("compress_logs", {"folder": "/var/log/x"})])
def test_steps_refuse_a_target_that_is_not_a_declared_unit_name_before_any_call(bad, verb, kw):
    run = FakeRun()
    with pytest.raises(DriverError, match=r"unit name"):
        driver(run).steps(verb, bad, {}, **kw)
    assert run.calls == []


async def test_a_template_instance_is_a_target_only_when_the_setup_file_declared_it():
    d = driver(FakeRun(LOADED))
    with pytest.raises(DriverError, match="declared"):
        d.steps("restart", "web@one.service", {})
    d.steps("restart", UNIT, {})                          # a plain unit name needs no earlier call
    inst = Svc(kind="systemd", unit="web@one.service")
    assert await d.resolve(inst) == "web@one.service"
    assert [s.name for s in d.steps("restart", "web@one.service", {})] == ["restart", "wait_running"]
    with pytest.raises(DriverError, match="declared"):
        d.steps("restart", "web@two.service", {})


# ---- M3 + M4: restart that reports honestly --------------------------------------------------------
class FakeUnit:
    """One unit. A restart makes it `activating` for `slow` polls, then active with a new start stamp."""

    def __init__(self, clock, slow=2, comes_back=True, restart=None, same_second=False, kind="simple",
                 remain="no", exec_changes=True):
        self.clock, self.slow, self.comes_back, self.same_second = clock, slow, comes_back, same_second
        self.exec_changes = exec_changes
        self.restart_fn = restart or (lambda argv: (0, "", ""))
        self.stamp, self.mono = int(T0) - 3600, 5_000_000
        self.active, self.sub, self.polls, self.kind, self.remain = "active", "running", None, kind, remain
        self.run = FakeRun((has("restart"), self._restart), (shows, self._show), (journal_denied, JOURNAL_DENIED_REPLY))

    def _restart(self, argv):
        reply = self.restart_fn(argv)
        if reply[0] == 0:
            self.polls = 0
        return reply

    def _show(self, argv):
        if self.polls is not None:
            self.polls += 1
            if self.polls <= self.slow:
                self.active, self.sub = "activating", "start"
            elif not self.comes_back:
                self.active, self.sub = "failed", "failed"
            elif self.polls == self.slow + 1:
                self.active = "active"
                self.sub = "exited" if self.kind == "oneshot" else "running"
                if self.exec_changes:
                    if not self.same_second:
                        self.stamp = int(self.clock.t)
                    self.mono += 9_000_000
        return (0, show(LoadState="loaded", ActiveState=self.active, SubState=self.sub, Type=self.kind,
                        RemainAfterExit=self.remain, ExecMainStartTimestamp=f"@{self.stamp}",
                        ExecMainStartTimestampMonotonic=self.mono, ActiveEnterTimestamp=f"@{self.stamp}"), "")


def health_client(*statuses):
    """An http client whose health URL answers the given statuses in turn (the last one repeats)."""
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        code = statuses[min(len(seen), len(statuses)) - 1]
        if isinstance(code, Exception):
            raise code
        return httpx.Response(code)
    return httpx.AsyncClient(transport=httpx.MockTransport(handler)), seen


async def test_restart_sends_the_same_sudo_argv_and_its_result_names_the_limit():
    clock = FakeClock(T0)
    fake = FakeUnit(clock)
    steps = driver(fake.run, clock).steps("restart", UNIT, {})
    out = [await s.fn(CancelToken()) for s in steps]
    assert fake.run.ran("restart") == [[SUDO, "-n", SYSTEMCTL, "restart", UNIT]]     # one exact line in sudoers
    assert out[0]["limit_s"] == 100.0 and out[1]["limit_s"] == 60.0


async def test_the_restart_child_is_polled_and_a_kill_stops_the_wait_and_says_systemd_finishes_it(monkeypatch):
    monkeypatch.setattr(sd, "POLL_S", 0.05)
    clock = FakeClock(T0)
    gate = threading.Event()
    fake = FakeUnit(clock, restart=lambda argv: (gate.wait(10), (0, "", ""))[1])      # sudo blocks until released
    s1, _ = driver(fake.run, clock).steps("restart", UNIT, {})
    token = CancelToken()
    task = asyncio.ensure_future(s1.fn(token))
    await asyncio.sleep(0.2)
    assert not task.done()                                  # still waiting on the child
    t0 = time.monotonic()
    token.cancel()
    out = await asyncio.wait_for(task, 2)
    assert time.monotonic() - t0 < 0.5                       # it stopped waiting within a poll, not at the 100 s limit
    assert out["restart"] == "restart requested before the kill; systemd finishes it"
    gate.set()


async def test_a_kill_that_also_cancels_the_task_still_records_the_restart_note(monkeypatch):
    monkeypatch.setattr(sd, "POLL_S", 0.05)
    clock = FakeClock(T0)
    gate = threading.Event()
    fake = FakeUnit(clock, restart=lambda argv: (gate.wait(10), (0, "", ""))[1])
    s1, _ = driver(fake.run, clock).steps("restart", UNIT, {})
    token = CancelToken()
    task = asyncio.ensure_future(s1.fn(token))
    await asyncio.sleep(0.2)
    token.cancel()                                           # what JobRunner.kill does: token first, then the task
    task.cancel()
    out = await asyncio.wait_for(task, 2)
    assert out["restart"] == "restart requested before the kill; systemd finishes it"
    gate.set()


def test_the_cancel_check_slice_is_at_most_a_second_and_both_steps_name_it():
    assert sd.POLL_S <= 1.0
    steps = driver(FakeRun()).steps("restart", UNIT, {})
    assert [s.longest_wait_s for s in steps] == [sd.POLL_S, sd.POLL_S]


async def test_step_two_with_a_declared_health_waits_until_it_answers_ok():
    clock = FakeClock(T0)
    fake = FakeUnit(clock, slow=0)
    http, seen = health_client(httpx.ConnectError("refused"), 503, 200)
    steps = SystemdDriver(run=fake.run, clock=clock, http=http).steps("restart", UNIT, {},
                                                                    health="http://127.0.0.1:18080/")
    await steps[0].fn(CancelToken())
    out = await steps[1].fn(CancelToken())
    assert len(seen) == 3 and out["served_after_s"] == 2.0 and out["limit_s"] == 60.0
    assert "health" in out["how"] and "200" in out["how"]


async def test_step_two_fails_naming_the_limit_when_the_health_never_answers():
    clock = FakeClock(T0)
    fake = FakeUnit(clock, slow=0)
    http, _ = health_client(503)
    s1, s2 = SystemdDriver(run=fake.run, clock=clock, http=http).steps("restart", UNIT, {},
                                                                     health="http://127.0.0.1:18080/")
    await s1.fn(CancelToken())
    with pytest.raises(StepFailed, match=r"does not serve 60 s after the restart.*503"):
        await s2.fn(CancelToken())
    assert clock.t - T0 >= 60


async def test_step_two_never_echoes_the_health_url_query():
    clock = FakeClock(T0)
    fake = FakeUnit(clock, slow=0)
    http, _ = health_client(503)
    s1, s2 = SystemdDriver(run=fake.run, clock=clock, http=http).steps(
        "restart", UNIT, {}, health="http://127.0.0.1:18080/up?token=canary-5d41402a")
    await s1.fn(CancelToken())
    with pytest.raises(StepFailed) as err:
        await s2.fn(CancelToken())
    assert "canary" not in str(err.value)


async def test_step_two_without_health_needs_active_running_and_a_new_exec_main_start():
    clock = FakeClock(T0)
    fake = FakeUnit(clock, slow=1, same_second=True)
    out = [await s.fn(CancelToken()) for s in driver(fake.run, clock).steps("restart", UNIT, {})]
    assert out[1]["served_after_s"] == 1.0 and "ExecMainStartTimestamp" in out[1]["how"]


async def test_step_two_a_new_active_enter_time_without_a_new_exec_main_start_is_not_serving():
    clock = FakeClock(T0)
    fake = FakeUnit(clock, slow=0, exec_changes=False)
    s1, s2 = driver(fake.run, clock).steps("restart", UNIT, {})
    await s1.fn(CancelToken())
    with pytest.raises(StepFailed, match="does not serve 60 s"):
        await s2.fn(CancelToken())


async def test_step_two_unit_that_never_comes_back_fails_after_the_limit():
    clock = FakeClock(T0)
    fake = FakeUnit(clock, comes_back=False)
    s1, s2 = driver(fake.run, clock).steps("restart", UNIT, {})
    await s1.fn(CancelToken())
    with pytest.raises(StepFailed, match=r"cb-sample-web.service does not serve 60 s after the restart.*failed"):
        await s2.fn(CancelToken())
    assert clock.sleeps == 60


async def test_step_two_a_kill_is_seen_at_the_next_second():
    clock = FakeClock(T0)
    fake = FakeUnit(clock, comes_back=False)
    token = CancelToken()
    clock.on_sleep = lambda n: token.cancel() if n == 4 else None
    s1, s2 = driver(fake.run, clock).steps("restart", UNIT, {})
    await s1.fn(token)
    with pytest.raises(Cancelled):
        await s2.fn(token)
    assert clock.sleeps == 4


# ---- L9: a oneshot unit ---------------------------------------------------------------------------------
@pytest.mark.parametrize("over,want", [
    (dict(Type="oneshot", RemainAfterExit="yes", ActiveState="active", SubState="exited"), {"running": 1}),
    (dict(Type="oneshot", RemainAfterExit="yes", ActiveState="inactive", SubState="dead"), {"running": 0}),
    (dict(Type="oneshot", RemainAfterExit="no", ActiveState="inactive", SubState="dead"), "left out"),
    (dict(Type="oneshot", RemainAfterExit="no", ActiveState="activating", SubState="start"), "left out"),
    (dict(Type="simple", ActiveState="active", SubState="running"), {"running": 1}),
])
async def test_a_oneshot_units_running_comes_from_active_state_and_remain_after_exit(over, want):
    d, _ = state_driver(**over)
    got = await d.state(SVC)
    if want == "left out":
        assert "running" not in got and "acting" in got
    else:
        assert got["running"] == want["running"]


async def test_a_oneshot_that_remains_after_exit_counts_as_serving_after_a_restart():
    clock = FakeClock(T0)
    fake = FakeUnit(clock, slow=1, kind="oneshot", remain="yes")
    out = [await s.fn(CancelToken()) for s in driver(fake.run, clock).steps("restart", UNIT, {})]
    assert out[1]["served_after_s"] == 1.0


async def test_a_oneshot_without_remain_after_exit_is_refused_before_any_restart_is_sent():
    clock = FakeClock(T0)
    fake = FakeUnit(clock, kind="oneshot", remain="no")
    s1, _ = driver(fake.run, clock).steps("restart", UNIT, {})
    with pytest.raises(StepFailed, match="oneshot.*RemainAfterExit"):
        await s1.fn(CancelToken())
    assert fake.run.ran("restart") == []


# ---- L8: the old-systemd message --------------------------------------------------------------------------
@pytest.mark.parametrize("text", ["systemctl: unrecognized option '--timestamp=unix'", "Invalid value: unix.",
                                  "Invalid value: unix2."])
async def test_old_systemd_error_texts_all_get_the_systemd_248_message(text):
    run = FakeRun((has("show"), (1, "", text)))
    with pytest.raises(DriverError, match="systemd 248 or newer"):
        await driver(run).state(SVC)


# ---- L7 and L10: check -------------------------------------------------------------------------------------
async def test_forbidden_probe_that_could_not_run_is_not_checked_and_a_refusal_is_rc_one_only():
    def run_with(rc):
        return FakeRun((lambda argv: "-l" in argv and "restart" in argv and UNIT not in argv, (rc, "", "")),
                       (lambda argv: "-l" in argv and UNIT in argv and "restart" in argv, (0, "", "")),
                       (lambda argv: "-l" in argv and "stop" in argv, (rc, "", "")), LOADED)
    for rc, want in ((1, MET), (124, NOT_CHECKED), (127, NOT_CHECKED), (0, NOT_MET)):
        got = by_name(await driver(run_with(rc)).check(action(), SERVICES))
        forbidden = [c for n, c in got.items() if n.startswith("undeclared_restart_refused") or n.startswith("stop_refused")]
        assert [c.state for c in forbidden] == [want, want], (rc, forbidden)


async def test_may_restart_probe_is_not_met_on_rc_one_and_not_checked_when_it_could_not_run():
    for rc, want in ((0, MET), (1, NOT_MET), (124, NOT_CHECKED), (127, NOT_CHECKED)):
        run = FakeRun((lambda argv: "-l" in argv, (rc, "", "")), LOADED)
        got = by_name(await driver(run).check(action(), SERVICES))
        assert got["restart_allowed:web"].state == want, rc


async def test_the_forbidden_restart_is_never_a_name_the_file_declares():
    services = {"a": Svc(kind="systemd", unit="ssh.service"), "b": Svc(kind="systemd", unit="sshd.service")}
    seen = []

    def reply(argv):
        seen.append(argv[argv.index("-l") + 3])
        return (1, "", "")
    run = FakeRun((lambda argv: "-l" in argv, reply), LOADED)
    await driver(run).check(action(targets=("a",)), services)
    probe = [u for u in seen if u.endswith(".service")][:2]
    assert len(probe) == 2                                   # may-restart of the unit, then the forbidden restart
    assert probe[1].startswith("clockbot-probe-") and probe[1] not in ("ssh.service", "sshd.service")


async def test_check_names_are_the_machine_names():
    run = FakeRun(sudo_l({("restart", UNIT)}), LOADED)
    got = [c.name for c in await driver(run).check(action(), SERVICES)]
    assert got == ["target_resolves:web", "restart_allowed:web", "undeclared_restart_refused:web", "stop_refused:web",
                   "journal_readable:web"]
    assert all(c.source == "systemd" for c in await driver(run).check(action(), SERVICES))


# ---- the restart tests that stay as they were, on the new fake -------------------------------------------------
async def test_restart_refused_by_sudo_fails_step_one_and_names_the_command():
    clock = FakeClock(T0)
    fake = FakeUnit(clock, restart=lambda argv: (1, "", "sudo: a password is required"))
    s1, _ = driver(fake.run, clock).steps("restart", UNIT, {})
    with pytest.raises(StepFailed, match=r"sudo systemctl restart cb-sample-web.service.*password is required"):
        await s1.fn(CancelToken())


async def test_restart_that_outlives_its_timeout_fails_step_one_and_says_systemd_may_still_be_at_it():
    clock = FakeClock(T0)
    fake = FakeUnit(clock, restart=lambda argv: (sd.RC_TIMEOUT, "", "timed out after 100 s"))
    s1, _ = driver(fake.run, clock).steps("restart", UNIT, {})
    with pytest.raises(StepFailed, match="did not return within 100 s; systemd may still be restarting it"):
        await s1.fn(CancelToken())


async def test_restart_is_not_attempted_when_the_start_time_cannot_be_read_first():
    run = FakeRun((shows, (1, "", "Failed to connect to bus")))
    s1, _ = driver(run).steps("restart", UNIT, {})
    with pytest.raises(StepFailed, match="not restarting"):
        await s1.fn(CancelToken())
    assert run.ran("restart") == []


async def test_a_kill_between_step_one_and_two_runs_nothing_more():
    clock = FakeClock(T0)
    fake = FakeUnit(clock)
    s1, s2 = driver(fake.run, clock).steps("restart", UNIT, {})
    token = CancelToken()
    await s1.fn(token)
    n = len(fake.run.calls)
    token.cancel()
    with pytest.raises(Cancelled):
        await s2.fn(token)
    assert len(fake.run.calls) == n                         # not one more command after the kill


async def test_a_kill_before_step_one_starts_sends_no_restart():
    clock = FakeClock(T0)
    fake = FakeUnit(clock)
    s1, _ = driver(fake.run, clock).steps("restart", UNIT, {})
    token = CancelToken()
    token.cancel()
    with pytest.raises(Cancelled):
        await s1.fn(token)
    assert fake.run.calls == []


async def test_a_unit_that_restarts_inside_the_same_second_is_seen_through_the_monotonic_stamp():
    clock = FakeClock(T0)
    fake = FakeUnit(clock, slow=0, same_second=True)
    out = [await s.fn(CancelToken()) for s in driver(fake.run, clock).steps("restart", UNIT, {})]
    assert out[1]["served_after_s"] == 0.0


async def test_the_unit_name_in_every_argv_is_the_checked_target():
    clock = FakeClock(T0)
    fake = FakeUnit(clock)
    for st in driver(fake.run, clock).steps("restart", UNIT, {}):
        await st.fn(CancelToken())
    for argv, _ in fake.run.calls:
        assert UNIT in argv and not any(a.startswith("-") and a not in ("-n", "--timestamp=unix") and "--property" not in a
                                        for a in argv[1:])


async def test_a_failed_unit_with_restarts_reads_them_whatever_result_systemd_names():
    # systemd 259 says Result=exit-code, not start-limit-hit, for a unit that ran into its start limit
    d, clock = state_driver(ActiveState="failed", SubState="failed", Result="exit-code", NRestarts="5",
                            ActiveEnterTimestamp=unix(T0 - 4), InactiveExitTimestamp=unix(T0 - 4))
    assert (await d.state(SVC))["starts_10m"] == 5
    clock.t += 601
    assert (await d.state(SVC))["starts_10m"] == 0


async def test_a_start_limit_hit_with_no_restart_counted_is_unknown_too():
    d, _ = state_driver(ActiveState="failed", SubState="failed", Result="start-limit-hit", NRestarts="0",
                        ActiveEnterTimestamp=unix(T0 - 3600), InactiveExitTimestamp=unix(T0 - 4),
                        InactiveExitTimestampMonotonic="900")
    assert "starts_10m" not in await d.state(SVC)


# ---- N-L3: only a kill is swallowed -------------------------------------------------------------------------------------------------
async def test_a_task_cancel_that_is_not_a_kill_is_passed_on_by_restart_step_one(monkeypatch):
    monkeypatch.setattr(sd, "POLL_S", 0.05)
    clock = FakeClock(T0)
    gate = threading.Event()
    fake = FakeUnit(clock, restart=lambda argv: (gate.wait(10), (0, "", ""))[1])
    s1, _ = driver(fake.run, clock).steps("restart", UNIT, {})
    token = CancelToken()                                   # not set: the loop is shutting down, nobody pressed kill
    task = asyncio.ensure_future(s1.fn(token))
    await asyncio.sleep(0.2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 2)
    gate.set()


# ---- N2-M1 (z24): a reset the counter hides ------------------------------------------------------------------------------------
async def test_known_bad_last_read_5_a_deploy_reset_it_and_the_new_release_looped_5_times_reads_5():
    # VERIFIED on systemd 259: a unit with StartLimitBurst=5 ends `failed`, `Result=exit-code`, NRestarts=5
    d, clock = state_driver(NRestarts="5", ActiveEnterTimestamp=unix(T0 - 3600), InactiveExitTimestamp=unix(T0 - 3600))
    assert (await d.state(SVC))["starts_10m"] == 0
    clock.t += 10
    d.reply(NRestarts="5", ActiveState="failed", SubState="failed", Result="exit-code",
            ActiveEnterTimestamp=unix(clock.t - 3), InactiveExitTimestamp=unix(clock.t - 3))
    assert (await d.state(SVC))["starts_10m"] == 5
    clock.t += 120
    assert (await d.state(SVC))["starts_10m"] == 5          # still inside the window: still 5, not 1 and not 0


async def test_a_fresh_driver_on_a_failed_unit_with_recent_restarts_does_not_leave_the_key_out():
    d, _ = state_driver(NRestarts="5", ActiveState="failed", SubState="failed", Result="exit-code",
                        ActiveEnterTimestamp=unix(T0 - 3), InactiveExitTimestamp=unix(T0 - 3))
    assert (await d.state(SVC))["starts_10m"] == 5


async def test_a_failed_unit_whose_last_start_is_old_is_not_counted_and_one_with_no_restarts_reads_zero():
    d, _ = state_driver(NRestarts="5", ActiveState="failed", SubState="failed", Result="exit-code",
                        ActiveEnterTimestamp=unix(T0 - 900), InactiveExitTimestamp=unix(T0 - 900))
    assert (await d.state(SVC))["starts_10m"] == 0
    d2, _ = state_driver(NRestarts="0", ActiveState="failed", SubState="failed", Result="exit-code",
                         ActiveEnterTimestamp=unix(T0 - 3), InactiveExitTimestamp=unix(T0 - 3))
    assert (await d2.state(SVC))["starts_10m"] == 0         # failed on its first start: the platform restarted nothing


async def test_failed_state_reads_the_larger_of_the_ring_and_nrestarts():
    d, clock = state_driver(NRestarts="0", ActiveEnterTimestamp=unix(T0 - 3600), InactiveExitTimestamp=unix(T0 - 3600))
    await d.state(SVC)
    for n in (1, 2, 3, 4, 5, 6, 7):                          # watched, so the ring holds 7
        clock.t += 5
        d.reply(NRestarts=str(n), ActiveEnterTimestamp=unix(clock.t - 1), InactiveExitTimestamp=unix(clock.t - 1))
        await d.state(SVC)
    clock.t += 5
    d.reply(NRestarts="4", ActiveState="failed", SubState="failed", Result="exit-code",
            ActiveEnterTimestamp=unix(clock.t - 1), InactiveExitTimestamp=unix(clock.t - 1))   # reset, then 4 more
    assert (await d.state(SVC))["starts_10m"] == 11         # ring 7 + 4 new: the ring is larger than NRestarts here


async def test_a_reading_with_no_count_keeps_the_last_count():
    d, clock = state_driver(NRestarts="5", ActiveEnterTimestamp=unix(T0 - 3600), InactiveExitTimestamp=unix(T0 - 3600))
    await d.state(SVC)
    clock.t += 5
    d.reply(NRestarts="")                                    # systemctl printed no count this time
    assert (await d.state(SVC))["starts_10m"] == 0
    clock.t += 5
    d.reply(NRestarts="7", ActiveEnterTimestamp=unix(clock.t - 1), InactiveExitTimestamp=unix(clock.t - 1))
    assert (await d.state(SVC))["starts_10m"] == 2           # 7 - 5, not 7 (the 5 was kept through the empty reading)


async def test_the_drivers_own_restart_sets_the_remembered_count_to_zero_so_a_loop_after_it_counts_from_zero():
    clock = FakeClock(T0)
    fake = FakeUnit(clock, slow=0)
    d = driver(fake.run, clock)
    fake.run.add(lambda argv: "NRestarts" in " ".join(argv),
                 state_reply(NRestarts="5", ActiveEnterTimestamp=unix(T0 - 3600), InactiveExitTimestamp=unix(T0 - 3600)))
    assert (await d.state(SVC))["starts_10m"] == 0           # remembered: 5
    s1, _ = d.steps("restart", UNIT, {})
    await s1.fn(CancelToken())                               # systemd resets NRestarts to 0 now
    clock.t += 10
    fake.run.add(lambda argv: "NRestarts" in " ".join(argv),
                 state_reply(NRestarts="5", ActiveState="activating", SubState="auto-restart",
                             ActiveEnterTimestamp=unix(clock.t - 2), InactiveExitTimestamp=unix(clock.t - 2)))
    assert (await d.state(SVC))["starts_10m"] == 5           # 5 new ones after Clockbot's restart: not "5 is not above 5"


async def test_a_restart_that_was_killed_or_timed_out_also_resets_the_remembered_count(monkeypatch):
    monkeypatch.setattr(sd, "POLL_S", 0.05)
    clock = FakeClock(T0)
    gate = threading.Event()
    fake = FakeUnit(clock, restart=lambda argv: (gate.wait(10), (0, "", ""))[1])
    d = driver(fake.run, clock)
    fake.run.add(lambda argv: "NRestarts" in " ".join(argv),
                 state_reply(NRestarts="5", ActiveEnterTimestamp=unix(T0 - 3600), InactiveExitTimestamp=unix(T0 - 3600)))
    await d.state(SVC)
    s1, _ = d.steps("restart", UNIT, {})
    token = CancelToken()
    task = asyncio.ensure_future(s1.fn(token))
    await asyncio.sleep(0.2)
    token.cancel()
    await asyncio.wait_for(task, 2)
    gate.set()
    clock.t += 10
    fake.run.add(lambda argv: "NRestarts" in " ".join(argv),
                 state_reply(NRestarts="5", ActiveEnterTimestamp=unix(clock.t - 2), InactiveExitTimestamp=unix(clock.t - 2)))
    assert (await d.state(SVC))["starts_10m"] == 5


# ---- round 4: oom survives the automatic restart that follows an OOM kill (z22) ------------------------------------------------
# MEASURED on systemd 259 (Ubuntu 26.04), a unit with MemoryMax=30M, Restart=on-failure, RestartSec=3 that allocates past
# the limit: Result=oom-kill while `activating (auto-restart)`, then Result=success, ExecMainStatus=0 as soon as it is
# `active (running)` again. So Result resets on the start that follows, and the driver latches oom for 600 s.
OOM = dict(Result="oom-kill", ActiveState="activating", SubState="auto-restart")


async def test_known_bad_an_oom_killed_unit_restarted_30_s_ago_reads_oom_1():
    d, clock = state_driver(NRestarts="0", ActiveEnterTimestamp=unix(T0 - 3600), InactiveExitTimestamp=unix(T0 - 3600))
    d.reply(**OOM)
    assert (await d.state(SVC))["oom"] == 1                  # killed, waiting for its restart
    clock.t += 4
    start = clock.t
    d.reply(NRestarts="1", Result="success", ActiveEnterTimestamp=unix(start), InactiveExitTimestamp=unix(start))
    assert (await d.state(SVC))["oom"] == 1                  # Result is already success again: the latch holds it
    clock.t += 26                                            # the start was 26 s ago
    assert (await d.state(SVC))["oom"] == 1
    clock.t = start + 599
    assert (await d.state(SVC))["oom"] == 1
    clock.t = start + 601
    assert (await d.state(SVC))["oom"] == 0                  # 600 s from the start, then it clears


async def test_a_second_oom_kill_inside_the_latch_starts_a_new_window():
    d, clock = state_driver(NRestarts="0", ActiveEnterTimestamp=unix(T0 - 3600), InactiveExitTimestamp=unix(T0 - 3600))
    d.reply(**OOM)
    await d.state(SVC)
    clock.t += 4
    d.reply(Result="success", ActiveEnterTimestamp=unix(clock.t), InactiveExitTimestamp=unix(clock.t))
    await d.state(SVC)
    clock.t += 400
    d.reply(**OOM)
    assert (await d.state(SVC))["oom"] == 1
    clock.t += 4
    second = clock.t
    d.reply(Result="success", ActiveEnterTimestamp=unix(second), InactiveExitTimestamp=unix(second))
    await d.state(SVC)
    clock.t = second + 599
    assert (await d.state(SVC))["oom"] == 1                  # 600 s from the second start, not from the first
    clock.t = second + 601
    assert (await d.state(SVC))["oom"] == 0


async def test_oom_with_no_start_after_the_kill_does_not_latch_a_reset_failed_is_not_a_start():
    d, clock = state_driver(NRestarts="0", ActiveEnterTimestamp=unix(T0 - 3600), InactiveExitTimestamp=unix(T0 - 3600))
    d.reply(Result="oom-kill", ActiveState="failed", SubState="failed")
    assert (await d.state(SVC))["oom"] == 1
    clock.t += 5
    d.reply(Result="success", ActiveState="inactive", SubState="dead")      # reset-failed: no start followed
    assert (await d.state(SVC))["oom"] == 0


async def test_a_unit_that_never_oomed_reads_zero_and_a_missing_result_is_left_out_unless_latched():
    d, clock = state_driver(Result="success")
    assert (await d.state(SVC))["oom"] == 0
    d2, clock2 = state_driver(Result="")
    assert "oom" not in await d2.state(SVC)
    d2.reply(**OOM)
    await d2.state(SVC)
    clock2.t += 4
    d2.reply(Result="", ActiveEnterTimestamp=unix(clock2.t), InactiveExitTimestamp=unix(clock2.t))
    assert (await d2.state(SVC))["oom"] == 1                 # latched: still known, whatever Result says now


async def test_the_oom_latch_is_kept_per_unit_and_dropped_when_the_unit_is_not_loaded():
    d, clock = state_driver(NRestarts="0", ActiveEnterTimestamp=unix(T0 - 3600), InactiveExitTimestamp=unix(T0 - 3600))
    d.reply(**OOM)
    await d.state(SVC)
    d.reply(Result="success", ActiveState="active", SubState="running")
    clock.t += 4
    other = Svc(kind="systemd", unit="other.service")
    assert (await d.state(other))["oom"] == 0                # another unit never saw an oom-kill: nothing latched for it
    d3, clock3 = state_driver(NRestarts="0", ActiveEnterTimestamp=unix(T0 - 3600), InactiveExitTimestamp=unix(T0 - 3600))
    d3.reply(**OOM)
    await d3.state(SVC)
    d3.reply(LoadState="not-found")
    with pytest.raises(DriverError):
        await d3.state(SVC)
    clock3.t += 4
    d3.reply(Result="success", ActiveEnterTimestamp=unix(clock3.t), InactiveExitTimestamp=unix(clock3.t))
    assert (await d3.state(SVC))["oom"] == 0                 # a new unit of the same name carries nothing over


async def test_the_own_restart_step_does_not_clear_the_oom_latch():
    clock = FakeClock(T0)
    fake = FakeUnit(clock, slow=0)
    d = driver(fake.run, clock)
    fake.run.add(lambda argv: "NRestarts" in " ".join(argv), state_reply(**OOM, NRestarts="1"))
    assert (await d.state(SVC))["oom"] == 1
    clock.t += 4
    fake.run.add(lambda argv: "NRestarts" in " ".join(argv),
                 state_reply(Result="success", ActiveEnterTimestamp=unix(clock.t), InactiveExitTimestamp=unix(clock.t)))
    s1, _ = d.steps("restart", UNIT, {})
    await s1.fn(CancelToken())
    clock.t += 5
    assert (await d.state(SVC))["oom"] == 1
