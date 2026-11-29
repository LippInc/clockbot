"""SystemdDriver with a fake `run` and a fake clock: no real systemd, no sudo."""
from __future__ import annotations

import sys

import pytest

from clockbot.drivers import hostfiles
from clockbot.drivers import systemd as sd
from clockbot.drivers.base import DriverError, DriverRefused, DriverStep
from clockbot.drivers.proc import RC_TIMEOUT, default_run
from clockbot.drivers.systemd import SystemdDriver
from clockbot.opsapi.preconditions import MET, NOT_CHECKED, NOT_MET
from clockbot.opsapi.jobs import CancelToken, Cancelled, StepFailed
from clockbot.profile.schema import Action

from .fakes import JOURNAL_DENIED_REPLY, FakeClock, FakeRun, Svc, has, has_prefix, journal_denied, show

UNIT = "cb-sample-web.service"
SVC = Svc(kind="systemd", unit=UNIT)
T0 = 1_700_000_000.0
SYSTEMCTL, SUDO = "/usr/bin/systemctl", "/usr/bin/sudo"


CGROUP = "/system.slice/cb-sample-web.service"


def driver(run, clock=None):
    return SystemdDriver(run=run, clock=clock or FakeClock(T0), inactive_file=lambda cgroup: 0)


def is_state(argv) -> bool:
    """The `systemctl show` that reads a unit's state (it asks for NRestarts), not the resolve probe."""
    return any(a.startswith("--property=") and "NRestarts" in a for a in argv)


def state_reply(**over):
    """What `systemctl show` says for a healthy unit; the start-attempt stamps follow ActiveEnterTimestamp unless given."""
    props = dict(LoadState="loaded", ActiveState="active", SubState="running", Type="simple", RemainAfterExit="no",
                 NRestarts="0", Result="success", MemoryCurrent="104857600", MemoryMax="209715200",
                 ControlGroup=CGROUP, ActiveEnterTimestamp=f"@{int(T0) - 3600}")
    props.update(over)
    enter = props["ActiveEnterTimestamp"]
    props.setdefault("InactiveExitTimestamp", enter)
    props.setdefault("InactiveExitTimestampMonotonic", str(int(enter[1:]) * 1000 if enter[1:].isdigit() else 0))
    return (0, show(**props), "")


def state_run(**over):
    return FakeRun((is_state, state_reply(**over)), (journal_denied, JOURNAL_DENIED_REPLY))


# ---- resolve ----------------------------------------------------------------------------------
async def test_resolve_loaded_unit():
    run = FakeRun((has("show", UNIT, "--property=LoadState"), (0, "LoadState=loaded\n", "")))
    assert await driver(run).resolve(SVC) == UNIT
    assert run.calls[0][0] == [SYSTEMCTL, "show", UNIT, "--property=LoadState"]


@pytest.mark.parametrize("said", ["not-found", "masked", "error", ""])
async def test_resolve_names_what_systemd_said(said):
    run = FakeRun((has("show"), (0, f"LoadState={said}\n", "")))
    with pytest.raises(DriverError, match=f"LoadState is '{said}'"):
        await driver(run).resolve(SVC)


async def test_resolve_systemctl_failure_is_loud():
    run = FakeRun((has("show"), (1, "", "Failed to connect to bus")))
    with pytest.raises(DriverError, match="rc 1.*Failed to connect to bus"):
        await driver(run).resolve(SVC)


@pytest.mark.parametrize("bad", ["ssh", "web.timer", "a b.service", "x;id.service", "$(id).service", "../x.service",
                                 "-x.service", "x.service\n", "x.service ", ".service", "", "é.service"])
async def test_resolve_refuses_a_bad_unit_name_and_names_the_rule(bad):
    run = FakeRun()
    with pytest.raises(DriverError, match=r"\^\[A-Za-z0-9@\._-\]\+\\\.service\$"):
        await driver(run).resolve(Svc(kind="systemd", unit=bad))
    assert run.calls == []  # nothing is run for a refused name


async def test_resolve_refuses_another_platform_kind():
    with pytest.raises(DriverError, match="systemd"):
        await driver(FakeRun()).resolve(Svc(kind="docker"))


# ---- state ------------------------------------------------------------------------------------
async def test_state_every_key():
    run = state_run()
    got = await driver(run).state(SVC)
    assert got == {"running": 1, "acting": 0, "oom": 0, "memory_ratio": 0.5,
                   "last_change_at": T0 - 3600, "starts_10m": 0}
    argv, _ = run.calls[0]
    assert argv == [SYSTEMCTL, "show", UNIT, "--timestamp=unix", "--property=" + sd.STATE_PROPS]


@pytest.mark.parametrize("active,sub,running", [("active", "running", 1), ("active", "exited", 0),
                                                ("failed", "failed", 0), ("inactive", "dead", 0)])
async def test_state_running_needs_active_and_running(active, sub, running):
    assert (await driver(state_run(ActiveState=active, SubState=sub)).state(SVC))["running"] == running


@pytest.mark.parametrize("active,acting", [("activating", 1), ("deactivating", 1), ("reloading", 1),
                                           ("active", 0), ("failed", 0)])
async def test_state_acting(active, acting):
    assert (await driver(state_run(ActiveState=active, SubState="start")).state(SVC))["acting"] == acting


async def test_state_oom():
    assert (await driver(state_run(Result="oom-kill")).state(SVC))["oom"] == 1
    assert (await driver(state_run(Result="exit-code")).state(SVC))["oom"] == 0


GIB = 1 << 30


def driver_with_host_memory(run, total=GIB, inactive=0):
    """A driver whose host's MemTotal (bytes) is `total`, or None for a host whose meminfo cannot be read, and whose
    cgroup's `inactive_file` is `inactive` bytes, or None for a memory.stat that cannot be read."""
    return SystemdDriver(run=run, clock=FakeClock(T0), meminfo=lambda: total, inactive_file=lambda cgroup: inactive)


@pytest.mark.parametrize("limit", ["infinity", "18446744073709551615"])
async def test_state_memory_ratio_of_the_host_when_the_unit_has_no_memory_max(limit):
    """MemoryMax=infinity: MemoryCurrent over the host's MemTotal, and the state says which denominator was used."""
    got = await driver_with_host_memory(state_run(MemoryMax=limit, MemoryCurrent=str(GIB // 8))).state(SVC)
    assert got["memory_ratio"] == 0.125 and got["memory_ratio_of"] == "host"
    assert "memory_ratio_why" not in got


async def test_state_memory_ratio_of_a_set_limit_names_no_other_denominator():
    got = await driver_with_host_memory(state_run()).state(SVC)       # MemoryMax is 200 MiB in state_reply
    assert got["memory_ratio"] == 0.5 and "memory_ratio_of" not in got


async def test_state_memory_ratio_stays_out_with_a_reason_when_the_host_total_cannot_be_read():
    got = await driver_with_host_memory(state_run(MemoryMax="infinity"), total=None).state(SVC)
    assert "memory_ratio" not in got and "memory_ratio_of" not in got
    assert "MemTotal" in got["memory_ratio_why"] and "MemoryMax" in got["memory_ratio_why"]


@pytest.mark.parametrize("limit", ["", "0"])
async def test_state_memory_ratio_left_out_when_memory_max_says_nothing_usable(limit):
    got = await driver_with_host_memory(state_run(MemoryMax=limit)).state(SVC)
    assert "memory_ratio" not in got and "MemoryMax" in got["memory_ratio_why"]


@pytest.mark.parametrize("cur", ["[not set]", "18446744073709551615", ""])
async def test_state_memory_ratio_left_out_without_a_reading(cur):
    got = await driver(state_run(MemoryCurrent=cur)).state(SVC)
    assert "memory_ratio" not in got and "MemoryCurrent" in got["memory_ratio_why"]


CACHE = int(13.6 * GIB)


@pytest.mark.parametrize("limit", ["infinity", "18446744073709551615"])
async def test_state_memory_ratio_leaves_page_cache_out_for_a_unit_with_no_limit(limit):
    """A 16 GiB host, a unit with 1 GiB of its own memory and 13.6 GiB of page cache reads about 0.0625, not 0.9125."""
    run = state_run(MemoryMax=limit, MemoryCurrent=str(GIB + CACHE))
    got = await driver_with_host_memory(run, total=16 * GIB, inactive=CACHE).state(SVC)
    assert got["memory_ratio"] == pytest.approx(0.0625, abs=1e-6) and got["memory_ratio_of"] == "host"


async def test_state_memory_ratio_leaves_page_cache_out_for_a_unit_with_a_limit():
    run = state_run(MemoryMax=str(2 * GIB), MemoryCurrent=str(GIB + CACHE))
    got = await driver_with_host_memory(run, total=16 * GIB, inactive=CACHE).state(SVC)
    assert got["memory_ratio"] == pytest.approx(0.5) and "memory_ratio_of" not in got


@pytest.mark.parametrize("limit", ["infinity", str(2 * GIB)])
async def test_state_memory_ratio_is_zero_when_the_cache_is_more_than_what_the_unit_counts(limit):
    run = state_run(MemoryMax=limit, MemoryCurrent=str(GIB))
    got = await driver_with_host_memory(run, total=16 * GIB, inactive=GIB + 4096).state(SVC)
    assert got["memory_ratio"] == 0.0


@pytest.mark.parametrize("limit", ["infinity", str(2 * GIB)])
async def test_state_memory_ratio_stays_out_with_a_reason_when_memory_stat_cannot_be_read(limit):
    """Not the raw MemoryCurrent: that number counts page cache."""
    run = state_run(MemoryMax=limit, MemoryCurrent=str(GIB + CACHE))
    got = await driver_with_host_memory(run, total=16 * GIB, inactive=None).state(SVC)
    assert "memory_ratio" not in got and "memory_ratio_of" not in got
    assert "memory.stat" in got["memory_ratio_why"] and CGROUP in got["memory_ratio_why"]
    assert "page cache" in got["memory_ratio_why"]


async def test_state_asks_for_the_control_group_and_reads_memory_stat_of_that_group():
    asked = []
    run = state_run()
    d = SystemdDriver(run=run, clock=FakeClock(T0), inactive_file=lambda cgroup: asked.append(cgroup) or 0)
    await d.state(SVC)
    assert "ControlGroup" in run.calls[0][0][-1] and asked == [CGROUP]


async def test_state_without_a_control_group_says_why_the_memory_ratio_is_out():
    run = state_run(ControlGroup="")
    got = await SystemdDriver(run=run, clock=FakeClock(T0)).state(SVC)
    assert "memory_ratio" not in got and "ControlGroup" in got["memory_ratio_why"]


def test_read_inactive_file_reads_the_line_of_memory_stat(tmp_path):
    group = tmp_path / "system.slice" / "a.service"
    group.mkdir(parents=True)
    (group / "memory.stat").write_text("anon 1048576\nfile 9000\ninactive_anon 7\ninactive_file 4096\nactive_file 5\n")
    assert sd.read_inactive_file("/system.slice/a.service", root=str(tmp_path)) == 4096


@pytest.mark.parametrize("cgroup", [None, "", "system.slice/a.service", "/system.slice/../../etc", "/a b", "/a;b",
                                    "/system.slice/missing.service"])
def test_read_inactive_file_is_none_for_a_group_it_cannot_read(tmp_path, cgroup):
    (tmp_path / "memory.stat").write_text("inactive_file 1\n")
    assert sd.read_inactive_file(cgroup, root=str(tmp_path)) is None


def test_read_inactive_file_is_none_when_memory_stat_has_no_such_line(tmp_path):
    (tmp_path / "a.service").mkdir()
    (tmp_path / "a.service" / "memory.stat").write_text("anon 1\nfile 2\n")
    assert sd.read_inactive_file("/a.service", root=str(tmp_path)) is None


async def test_state_leaves_out_what_it_cannot_read():
    run = FakeRun((is_state, (0, show(LoadState="loaded", ActiveState="active", SubState="running"), "")))
    got = await driver(run).state(SVC)
    assert {k: v for k, v in got.items() if k != "memory_ratio_why"} == {"running": 1, "acting": 0}
    assert "MemoryCurrent" in got["memory_ratio_why"]


@pytest.mark.parametrize("left_out,named", [("MemoryCurrent", "MemoryCurrent"), ("MemoryMax", "MemoryMax")])
async def test_state_memory_ratio_stays_out_with_a_reason_when_systemctl_show_does_not_report_a_property(left_out, named):
    """Every path that leaves memory_ratio out sets memory_ratio_why, also this one (the property is not in the answer)."""
    props = {k: v for k, v in (line.split("=", 1) for line in state_reply()[1].splitlines()) if k != left_out}
    got = await driver(FakeRun((is_state, (0, show(**props), "")))).state(SVC)
    assert "memory_ratio" not in got
    assert named in got["memory_ratio_why"] and "did not report" in got["memory_ratio_why"]


async def test_state_never_parses_a_local_time_string():
    got = await driver(state_run(ActiveEnterTimestamp="Tue 2023-11-14 22:13:20 UTC")).state(SVC)
    assert "last_change_at" not in got


async def test_state_never_active_unit_has_no_last_change():
    got = await driver(state_run(ActiveState="inactive", SubState="dead", ActiveEnterTimestamp="")).state(SVC)
    assert got["running"] == 0 and "last_change_at" not in got


async def test_state_on_old_systemd_says_so():
    run = FakeRun((has("show"), (1, "", "systemctl: unrecognized option '--timestamp=unix'")))
    with pytest.raises(DriverError, match="systemd 248 or newer"):
        await driver(run).state(SVC)


async def test_state_systemctl_failure_is_loud():
    run = FakeRun((has("show"), (RC_TIMEOUT, "", "timed out after 10 s")))
    with pytest.raises(DriverError, match="rc 124"):
        await driver(run).state(SVC)


async def test_starts_counts_nrestarts_growth_and_forgets_after_ten_minutes():
    clock, run = FakeClock(T0), FakeRun()
    d = SystemdDriver(run=run, clock=clock)

    last_enter = [0]

    async def reading(n, enter_at):
        last_enter[0] = enter_at
        run.rules = [(is_state, state_reply(NRestarts=str(n), ActiveEnterTimestamp=f"@{enter_at}"))]
        return (await d.state(SVC))["starts_10m"]

    assert await reading(5, int(T0) - 3600) == 0              # an old crash loop is not "in the window"
    clock.t += 30
    assert await reading(7, int(clock.t) - 2) == 2            # two automatic restarts since the last reading
    clock.t += 30
    assert await reading(8, int(clock.t) - 1) == 3            # a third: crash-looping by the contract's own number
    clock.t += 30
    assert await reading(8, last_enter[0]) == 3               # nothing new (the start time is the one already seen)
    clock.t += 700
    assert await reading(8, int(clock.t) - 731) == 0          # all older than 10 minutes


async def test_starts_never_counts_a_start_nrestarts_does_not_show():
    # (z15): the platform's restarts after an exit only; an operator's `systemctl restart` or a deploy never counts
    clock, run = FakeClock(T0), FakeRun()
    d = SystemdDriver(run=run, clock=clock)
    run.rules = [(is_state, state_reply(ActiveEnterTimestamp=f"@{int(T0) - 3600}"))]
    assert (await d.state(SVC))["starts_10m"] == 0
    clock.t += 20
    run.rules = [(is_state, state_reply(ActiveEnterTimestamp=f"@{int(clock.t) - 5}"))]   # restarted by hand 5 s ago
    assert (await d.state(SVC))["starts_10m"] == 0
    clock.t += 20
    run.rules = [(is_state, state_reply(ActiveEnterTimestamp=f"@{int(clock.t) - 5}"))]   # and again
    assert (await d.state(SVC))["starts_10m"] == 0


async def test_starts_are_kept_per_unit():
    run = FakeRun((is_state, state_reply(NRestarts="2", ActiveEnterTimestamp=f"@{int(T0) - 5}")))
    d = SystemdDriver(run=run, clock=FakeClock(T0))
    assert "starts_10m" not in await d.state(SVC)                          # first sight of a looping unit: unknown
    run.rules = [(is_state, state_reply(NRestarts="0", ActiveEnterTimestamp=f"@{int(T0) - 5}"))]
    assert (await d.state(Svc(kind="systemd", unit="other.service")))["starts_10m"] == 0   # not that unit's history


async def test_default_run_is_no_shell_and_scrubbed(tmp_path):
    rc, out, err = default_run([sys.executable, "-c", "import os,sys;print(sorted(os.environ));print(sys.argv[1])",
                                "$(echo hi); id"], 20)
    assert rc == 0 and "$(echo hi); id" in out
    assert "HOME" not in out and "LANG" in out and "PATH" in out
    assert default_run([sys.executable, "-c", "import time;time.sleep(5)"], 0.3)[0] == RC_TIMEOUT
    assert default_run([str(tmp_path / "nope")], 5)[0] == 127


async def test_steps_refuse_other_verbs_and_a_missing_folder():
    d = driver(FakeRun())
    for verb in ("rollback", "scale", "run_action", "set_switch"):
        with pytest.raises(DriverError, match=f"`{verb}` is not one of them"):
            d.steps(verb, UNIT, {})
    with pytest.raises(DriverError, match="declared folder"):
        d.steps("compress_logs", UNIT, {})


# ---- check ------------------------------------------------------------------------------------
def action(verb="restart", targets=("web",), **kw):
    return Action.model_validate({"verb": verb, "targets": list(targets), **kw})


SERVICES = {"web": SVC, "cron": Svc(kind="systemd", unit="cron.service"), "db": Svc(kind="docker")}
LOADED = (has("show"), (0, "LoadState=loaded\n", ""))


def sudo_l(allowed: set[tuple[str, str]]):
    """A sudo policy: `sudo -n -l systemctl <verb> <unit>` exits 0 only for the pairs in `allowed`, else 1 (sudo's code)."""
    def reply(argv):
        i = argv.index("-l")
        verb, unit = argv[i + 2], argv[i + 3]
        return (0, " ".join(argv[i + 1:]), "") if (verb, unit) in allowed else (1, "", "Sorry, user may not run sudo")
    return (lambda argv: "-l" in argv), reply


def by_name(checks):
    return {c.name: c for c in checks}


async def test_check_restart_all_good():
    run = FakeRun(sudo_l({("restart", UNIT)}), LOADED)
    checks = await driver(run).check(action(), SERVICES)
    # the journal check is not_checked here (nobody scripted a journal: this user cannot read it); the others are met
    assert all(c.state == MET for c in checks if c.name != "journal_readable:web"), checks
    assert [c.name for c in checks] == ["target_resolves:web", "restart_allowed:web", "undeclared_restart_refused:web",
                                        "stop_refused:web", "journal_readable:web"]
    assert [c[0] for c in run.calls if "-l" in c[0]] == [
        [SUDO, "-n", "-l", SYSTEMCTL, "restart", UNIT],
        [SUDO, "-n", "-l", SYSTEMCTL, "restart", "ssh.service"],
        [SUDO, "-n", "-l", SYSTEMCTL, "stop", UNIT]]
    assert all(c[0][:3] != [SUDO, "-n", SYSTEMCTL] for c in run.calls)  # a check never runs the verb itself


async def test_check_a_forbidden_call_that_sudo_allows_is_a_failed_check_naming_it():
    run = FakeRun(sudo_l({("restart", UNIT), ("restart", "ssh.service")}), LOADED)
    got = by_name(await driver(run).check(action(), SERVICES))
    bad = got["undeclared_restart_refused:web"]
    assert bad.state == NOT_MET and "FORBIDDEN CALL ALLOWED" in bad.detail and "restart ssh.service" in bad.detail
    assert got["restart_allowed:web"].state == MET


async def test_check_a_stop_that_sudo_allows_is_a_failed_check_naming_it():
    run = FakeRun(sudo_l({("restart", UNIT), ("stop", UNIT)}), LOADED)
    bad = by_name(await driver(run).check(action(), SERVICES))["stop_refused:web"]
    assert bad.state == NOT_MET and f"stop {UNIT}" in bad.detail


async def test_check_a_user_who_may_not_restart_fails_that_check():
    run = FakeRun(sudo_l(set()), LOADED)
    got = by_name(await driver(run).check(action(), SERVICES))
    assert got["restart_allowed:web"].state == NOT_MET
    assert got["undeclared_restart_refused:web"].state == MET


async def test_check_a_unit_that_does_not_resolve():
    run = FakeRun(sudo_l({("restart", UNIT)}), (has("show"), (0, "LoadState=not-found\n", "")))
    c = by_name(await driver(run).check(action(), SERVICES))["target_resolves:web"]
    assert c.state == NOT_MET and "not-found" in c.detail


async def test_check_the_forbidden_unit_is_never_a_declared_one():
    services = {"web": Svc(kind="systemd", unit="ssh.service")}
    run = FakeRun(sudo_l({("restart", "ssh.service")}), LOADED)
    probes = [c[0][c[0].index("-l") + 3] for c in run.calls if False]
    await driver(run).check(action(), services)
    asked = [c[0][c[0].index("-l") + 3] for c in run.calls if "-l" in c[0] and c[0][c[0].index("-l") + 2] == "restart"]
    assert asked == ["ssh.service", "sshd.service"] and not probes   # the declared ssh is the target, sshd the probe


async def test_check_ignores_other_platforms_and_other_verbs():
    d = driver(FakeRun())
    assert await d.check(action(targets=("db",)), SERVICES) == []
    # a verb this driver does not run: only the unit-resolves proof, no sudo probe
    only = FakeRun(LOADED)
    got = await driver(only).check(action("run_action", argv=["/bin/true"]), SERVICES)
    assert [c.name for c in got] == ["target_resolves:web", "journal_readable:web"] and not only.ran("-l")


async def test_check_compress_logs_folder(tmp_path):
    run = FakeRun(LOADED)
    ok = by_name(await driver(run).check(action("compress_logs", folder=str(tmp_path), ratio=0.8), SERVICES))
    assert ok["folder_exists:web"].state == MET
    if hostfiles.fd_ops():
        assert [ok[n].state for n in ("folder_writable:web", "outside_symlink_refused:web")] == [MET, MET]
        assert "as uid" in ok["folder_writable:web"].detail            # it says whose write it proved
    else:
        assert ok["folder_writable:web"].state == NOT_CHECKED         # no directory file descriptors on this host
    assert not any(n.startswith("restart_allowed") for n in ok)
    gone = by_name(await driver(run).check(action("compress_logs", folder=str(tmp_path / "nope"), ratio=0.8), SERVICES))
    assert gone["folder_exists:web"].state == NOT_MET


# ---- the shared driver shape (contract section 6, settled 14:00 and 15:00) --------------------------
def test_the_names_are_the_shared_ones():
    import clockbot.drivers.base as base
    import clockbot.drivers.process as process
    import clockbot.drivers.sudoers as sudoers
    from clockbot.opsapi.jobs import Step
    from clockbot.opsapi.preconditions import Check as PreCheck
    assert sd.DriverError is base.DriverError and sd.DriverRefused is base.DriverRefused
    assert sd.DriverStep is base.DriverStep and sd.SystemClock is base.SystemClock and sd.Check is base.Check
    assert process.DriverError is base.DriverError and process.DriverRefused is base.DriverRefused
    assert process.Check is base.Check and sudoers.DriverError is base.DriverError
    assert base.Check is PreCheck and issubclass(base.DriverStep, Step)
    assert issubclass(base.DriverRefused, base.DriverError)


async def test_resolve_and_state_are_async_and_resolve_gives_the_unit_name():
    import inspect
    assert inspect.iscoroutinefunction(SystemdDriver.resolve) and inspect.iscoroutinefunction(SystemdDriver.state)
    assert inspect.iscoroutinefunction(SystemdDriver.check) and not inspect.iscoroutinefunction(SystemdDriver.steps)
    run = FakeRun((has("show", UNIT, "--property=LoadState"), (0, "LoadState=loaded\n", "")))
    got = await driver(run).resolve(SVC)
    assert got == UNIT and type(got) is str


def test_every_step_names_a_longest_wait():
    d = driver(FakeRun())
    for st in d.steps("restart", UNIT, {}):
        assert isinstance(st, DriverStep) and st.longest_wait_s > 0, st.name


def test_a_verb_the_driver_does_not_run_is_a_driver_refused_that_names_the_way_out():
    with pytest.raises(DriverRefused, match="run_action"):
        driver(FakeRun()).steps("rollback", UNIT, {})


@pytest.mark.skipif(hostfiles.fd_ops(), reason="this host has directory file descriptors")
def test_a_host_without_directory_descriptors_refuses_compress_logs_by_name(tmp_path):
    with pytest.raises(DriverRefused, match="directory file descriptors"):
        driver(FakeRun()).steps("compress_logs", UNIT, {}, folder=str(tmp_path))
