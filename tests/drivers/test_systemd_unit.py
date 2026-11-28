"""SystemdDriver with a fake `run` and a fake clock: no real systemd, no sudo."""
from __future__ import annotations

import gzip
import os
import stat
import sys

import pytest

from clockbot.drivers import systemd as sd
from clockbot.drivers.base import DriverError, DriverRefused, DriverStep
from clockbot.drivers.proc import RC_TIMEOUT, default_run
from clockbot.drivers.systemd import SystemdDriver
from clockbot.opsapi.preconditions import MET, NOT_CHECKED, NOT_MET
from clockbot.opsapi.jobs import CancelToken, Cancelled, StepFailed
from clockbot.profile.schema import Action

from .fakes import FakeClock, FakeRun, Svc, has, has_prefix, show

UNIT = "cb-sample-web.service"
SVC = Svc(kind="systemd", unit=UNIT)
T0 = 1_700_000_000.0
STATE_PROP = "--property=ActiveState,SubState,NRestarts"
STAMP_PROP = "--property=ActiveState,SubState,ActiveEnterTimestamp,ActiveEnterTimestampMonotonic"
SYSTEMCTL, SUDO = "/usr/bin/systemctl", "/usr/bin/sudo"


def driver(run, clock=None):
    return SystemdDriver(run=run, clock=clock or FakeClock(T0))


def state_reply(**over):
    props = dict(ActiveState="active", SubState="running", NRestarts="0", Result="success",
                 MemoryCurrent="104857600", MemoryMax="209715200", ActiveEnterTimestamp=f"@{int(T0) - 3600}")
    props.update(over)
    return (0, show(**props), "")


def state_run(**over):
    return FakeRun((has_prefix(STATE_PROP), state_reply(**over)))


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
    assert argv == [SYSTEMCTL, "show", UNIT, "--timestamp=unix",
                    "--property=ActiveState,SubState,NRestarts,Result,MemoryCurrent,MemoryMax,ActiveEnterTimestamp"]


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


@pytest.mark.parametrize("limit", ["infinity", "18446744073709551615", "", "0"])
async def test_state_memory_ratio_left_out_without_a_limit(limit):
    assert "memory_ratio" not in await driver(state_run(MemoryMax=limit)).state(SVC)


@pytest.mark.parametrize("cur", ["[not set]", "18446744073709551615", ""])
async def test_state_memory_ratio_left_out_without_a_reading(cur):
    assert "memory_ratio" not in await driver(state_run(MemoryCurrent=cur)).state(SVC)


async def test_state_leaves_out_what_it_cannot_read():
    run = FakeRun((has_prefix(STATE_PROP), (0, show(ActiveState="active", SubState="running"), "")))
    assert await driver(run).state(SVC) == {"running": 1, "acting": 0}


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


async def test_starts_first_reading_counts_the_start_inside_the_window():
    assert (await driver(state_run(ActiveEnterTimestamp=f"@{int(T0) - 100}")).state(SVC))["starts_10m"] == 1
    assert (await driver(state_run(ActiveEnterTimestamp=f"@{int(T0) - 601}")).state(SVC))["starts_10m"] == 0


async def test_starts_counts_nrestarts_growth_and_forgets_after_ten_minutes():
    clock, run = FakeClock(T0), FakeRun()
    d = SystemdDriver(run=run, clock=clock)

    last_enter = [0]

    async def reading(n, enter_at):
        last_enter[0] = enter_at
        run.rules = [(has_prefix(STATE_PROP), state_reply(NRestarts=str(n), ActiveEnterTimestamp=f"@{enter_at}"))]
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


async def test_starts_counts_a_manual_restart_that_nrestarts_does_not_show():
    clock, run = FakeClock(T0), FakeRun()
    d = SystemdDriver(run=run, clock=clock)
    run.rules = [(has_prefix(STATE_PROP), state_reply(ActiveEnterTimestamp=f"@{int(T0) - 3600}"))]
    assert (await d.state(SVC))["starts_10m"] == 0
    clock.t += 20
    run.rules = [(has_prefix(STATE_PROP), state_reply(ActiveEnterTimestamp=f"@{int(clock.t) - 5}"))]
    assert (await d.state(SVC))["starts_10m"] == 1


async def test_starts_are_kept_per_unit():
    run = FakeRun((has_prefix(STATE_PROP), state_reply(ActiveEnterTimestamp=f"@{int(T0) - 5}")))
    d = SystemdDriver(run=run, clock=FakeClock(T0))
    assert (await d.state(SVC))["starts_10m"] == 1
    assert (await d.state(Svc(kind="systemd", unit="other.service")))["starts_10m"] == 1


async def test_default_run_is_no_shell_and_scrubbed(tmp_path):
    rc, out, err = default_run([sys.executable, "-c", "import os,sys;print(sorted(os.environ));print(sys.argv[1])",
                                "$(echo hi); id"], 20)
    assert rc == 0 and "$(echo hi); id" in out
    assert "HOME" not in out and "LANG" in out and "PATH" in out
    assert default_run([sys.executable, "-c", "import time;time.sleep(5)"], 0.3)[0] == RC_TIMEOUT
    assert default_run([str(tmp_path / "nope")], 5)[0] == 127


# ---- restart steps ----------------------------------------------------------------------------
class FakeSystemd:
    """One unit: `restart` makes it go through `activating` for `slow` polls, then active with a new stamp
    (a new unix second, or only a new monotonic stamp when `same_second`)."""

    def __init__(self, clock, slow=2, comes_back=True, restart_reply=(0, "", ""), same_second=False):
        self.clock, self.slow, self.comes_back, self.restart_reply = clock, slow, comes_back, restart_reply
        self.same_second = same_second
        self.stamp, self.mono = int(T0) - 3600, 5_000_000
        self.active, self.sub, self.polls = "active", "running", None
        self.run = FakeRun((has("restart"), self._restart), (has_prefix(STAMP_PROP), self._show))

    def _restart(self, argv):
        if self.restart_reply[0] == 0:
            self.polls = 0
        return self.restart_reply

    def _show(self, argv):
        if self.polls is not None:
            self.polls += 1
            if self.polls <= self.slow:
                self.active, self.sub = "activating", "start"
            elif not self.comes_back:
                self.active, self.sub = "failed", "failed"
            elif self.polls == self.slow + 1:
                self.active, self.sub = "active", "running"
                if not self.same_second:
                    self.stamp = int(self.clock.t)
                self.mono += 9_000_000
        return (0, show(ActiveState=self.active, SubState=self.sub, ActiveEnterTimestamp=f"@{self.stamp}",
                        ActiveEnterTimestampMonotonic=self.mono), "")


async def run_steps(steps, token=None):
    token = token or CancelToken()
    return [await s.fn(token) for s in steps]


async def test_restart_two_steps_and_the_exact_sudo_command():
    clock = FakeClock(T0)
    fake = FakeSystemd(clock)
    steps = driver(fake.run, clock).steps("restart", UNIT, {})
    assert [s.name for s in steps] == ["restart", "wait_running"]
    out = await run_steps(steps)
    assert fake.run.ran("restart") == [[SUDO, "-n", SYSTEMCTL, "restart", UNIT]]
    restart_call = next(c for c in fake.run.calls if "restart" in c[0])
    assert restart_call[1] == 100.0  # the run timeout of the one uninterruptible step
    assert out[1]["running_after_s"] == 2.0 and clock.sleeps == 2


async def test_restart_same_second_start_is_seen_through_the_monotonic_stamp():
    clock = FakeClock(T0)
    fake = FakeSystemd(clock, slow=0, same_second=True)
    out = await run_steps(driver(fake.run, clock).steps("restart", UNIT, {}))
    assert out[1]["running_after_s"] == 0.0


async def test_restart_running_with_the_old_start_time_is_not_restarted_yet():
    clock = FakeClock(T0)
    fake = FakeSystemd(clock, slow=0, same_second=True)
    fake.mono = 5_000_000
    fake.run.add(has_prefix(STAMP_PROP), (0, show(ActiveState="active", SubState="running",
                                                  ActiveEnterTimestamp=f"@{fake.stamp}",
                                                  ActiveEnterTimestampMonotonic=5_000_000), ""))
    s1, s2 = driver(fake.run, clock).steps("restart", UNIT, {})
    await s1.fn(CancelToken())
    with pytest.raises(StepFailed, match="not running with a new start time"):
        await s2.fn(CancelToken())


async def test_restart_unit_that_never_comes_back_fails_after_60_s():
    clock = FakeClock(T0)
    fake = FakeSystemd(clock, comes_back=False)
    s1, s2 = driver(fake.run, clock).steps("restart", UNIT, {})
    await s1.fn(CancelToken())
    with pytest.raises(StepFailed, match=r"cb-sample-web.service is not running with a new start time 60 s .*failed"):
        await s2.fn(CancelToken())
    assert clock.t - T0 >= 60 and clock.sleeps == 60


async def test_restart_refused_by_sudo_fails_step_one_and_names_the_command():
    clock = FakeClock(T0)
    fake = FakeSystemd(clock, restart_reply=(1, "", "sudo: a password is required"))
    s1, s2 = driver(fake.run, clock).steps("restart", UNIT, {})
    with pytest.raises(StepFailed, match=r"sudo systemctl restart cb-sample-web.service.*password is required"):
        await s1.fn(CancelToken())


async def test_restart_that_outlives_its_timeout_fails_step_one():
    clock = FakeClock(T0)
    fake = FakeSystemd(clock, restart_reply=(RC_TIMEOUT, "", "timed out after 100 s"))
    s1, _ = driver(fake.run, clock).steps("restart", UNIT, {})
    with pytest.raises(StepFailed, match="did not return within 100 s"):
        await s1.fn(CancelToken())


async def test_restart_is_not_attempted_when_the_start_time_cannot_be_read_first():
    run = FakeRun((has_prefix(STAMP_PROP), (1, "", "Failed to connect to bus")))
    s1, _ = driver(run).steps("restart", UNIT, {})
    with pytest.raises(StepFailed, match="not restarting"):
        await s1.fn(CancelToken())
    assert run.ran("restart") == []


async def test_kill_between_step_one_and_two_runs_nothing_more():
    clock = FakeClock(T0)
    fake = FakeSystemd(clock)
    s1, s2 = driver(fake.run, clock).steps("restart", UNIT, {})
    token = CancelToken()
    await s1.fn(token)
    n = len(fake.run.calls)
    token.cancel()
    with pytest.raises(Cancelled):
        await s2.fn(token)
    assert len(fake.run.calls) == n  # not one more command after the kill


async def test_kill_during_the_wait_is_seen_at_the_next_second():
    clock = FakeClock(T0)
    fake = FakeSystemd(clock, comes_back=False)
    token = CancelToken()
    clock.on_sleep = lambda n: token.cancel() if n == 4 else None
    s1, s2 = driver(fake.run, clock).steps("restart", UNIT, {})
    await s1.fn(token)
    with pytest.raises(Cancelled):
        await s2.fn(token)
    assert clock.sleeps == 4


async def test_steps_refuse_other_verbs_and_a_missing_folder():
    d = driver(FakeRun())
    for verb in ("rollback", "scale", "run_action", "set_switch"):
        with pytest.raises(DriverError, match=f"`{verb}` is not one of them"):
            d.steps(verb, UNIT, {})
    with pytest.raises(DriverError, match="declared folder"):
        d.steps("compress_logs", UNIT, {})


# ---- compress_logs ----------------------------------------------------------------------------
def make_logs(folder, names=("app.log", "app.log.1", "app.log.2", "app.log.10", "syslog.3")):
    folder.mkdir(exist_ok=True)
    for n in names:
        (folder / n).write_bytes((n * 400).encode())
    return folder


def compress(folder):
    return driver(FakeRun()).steps("compress_logs", UNIT, {}, folder=str(folder))


def listing(folder):
    return sorted(p.name for p in folder.iterdir())


async def test_compress_rotated_files_only(tmp_path):
    folder = make_logs(tmp_path / "logs")
    (folder / "old.log.1.gz").write_bytes(b"already")
    (folder / "notes.txt").write_text("x")
    (folder / "x.log.12").write_text("twelve " * 50)
    (folder / "keep.0").write_text("zero is not a rotation")
    (folder / "subdir.1").mkdir()
    steps = compress(folder)
    assert [s.name for s in steps] == ["compress:app.log.1", "compress:app.log.10", "compress:app.log.2",
                                       "compress:syslog.3", "compress:x.log.12"]
    out = await run_steps(steps)
    assert all(o["bytes_after"] < o["bytes_before"] for o in out)
    assert listing(folder) == ["app.log", "app.log.1.gz", "app.log.10.gz", "app.log.2.gz", "keep.0", "notes.txt",
                               "old.log.1.gz", "subdir.1", "syslog.3.gz", "x.log.12.gz"]
    assert gzip.decompress((folder / "app.log.1.gz").read_bytes()) == ("app.log.1" * 400).encode()
    assert (folder / "app.log").read_bytes() == ("app.log" * 400).encode()      # the live file, untouched
    assert (folder / "old.log.1.gz").read_bytes() == b"already"
    assert stat.S_IMODE((folder / "app.log.1.gz").stat().st_mode) == stat.S_IMODE((folder / "app.log").stat().st_mode)


async def test_compress_never_overwrites_a_gz_that_is_already_there(tmp_path):
    folder = make_logs(tmp_path / "logs", ("app.log", "app.log.1"))
    (folder / "app.log.1.gz").write_bytes(b"someone else's copy")
    out = await run_steps(compress(folder))
    assert out[0]["skipped"] == "a .gz copy already exists"
    assert (folder / "app.log.1.gz").read_bytes() == b"someone else's copy"
    assert (folder / "app.log.1").exists()          # the original stays: that copy was not made by us


def fake_symlink(monkeypatch, name, real_target=None):
    """Make `name` look like a symlink (no real_target) or resolve elsewhere (real_target): the account running
    these tests may not be allowed to create a real symlink (Windows)."""
    real_lstat, real_realpath = os.lstat, os.path.realpath

    def lstat(path, *a, **k):
        st = real_lstat(path, *a, **k)
        if os.path.basename(str(path)) == name and real_target is None:
            return os.stat_result((stat.S_IFLNK | 0o777,) + tuple(st)[1:])
        return st

    def realpath(path, *a, **k):
        if os.path.basename(str(path)) == name and real_target is not None:
            return real_target
        return real_realpath(path, *a, **k)

    monkeypatch.setattr(sd.os, "lstat", lstat)
    monkeypatch.setattr(sd.os.path, "realpath", realpath)


async def test_compress_refuses_a_symlink(tmp_path, monkeypatch):
    folder = make_logs(tmp_path / "logs", ("app.log", "app.log.1", "app.log.2"))
    steps = compress(folder)
    fake_symlink(monkeypatch, "app.log.1")
    out = await run_steps(steps)
    assert out[0] == {"file": "app.log.1", "refused": "is a symlink"}
    assert out[1]["file"] == "app.log.2" and "bytes_after" in out[1]   # the next file is still done
    assert (folder / "app.log.1").exists() and not (folder / "app.log.1.gz").exists()


async def test_compress_refuses_a_real_path_outside_the_folder(tmp_path, monkeypatch):
    folder = make_logs(tmp_path / "logs", ("app.log", "app.log.1"))
    steps = compress(folder)
    fake_symlink(monkeypatch, "app.log.1", real_target=str(tmp_path / "elsewhere" / "app.log.1"))
    out = await run_steps(steps)
    assert out[0] == {"file": "app.log.1", "refused": "its real path is outside the declared folder"}
    assert not (folder / "app.log.1.gz").exists() and (folder / "app.log.1").exists()


async def test_compress_refuses_a_real_symlink_out_of_the_folder(tmp_path):
    folder = tmp_path / "logs"
    folder.mkdir()
    secret = tmp_path / "secret.txt"
    secret.write_text("do not touch")
    try:
        os.symlink(secret, folder / "app.log.1")
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"this account cannot create symlinks: {exc}")
    (folder / "app.log.2").write_text("fine")
    out = await run_steps(compress(folder))
    assert out[0]["refused"] == "is a symlink"
    assert secret.read_text() == "do not touch" and not (tmp_path / "secret.txt.gz").exists()
    assert not (folder / "app.log.1.gz").exists()


async def test_compress_kill_between_files(tmp_path):
    folder = make_logs(tmp_path / "logs", ("app.log", "app.log.1", "app.log.2", "app.log.3"))
    steps = compress(folder)
    token = CancelToken()
    await steps[0].fn(token)
    token.cancel()
    for s in steps[1:]:
        with pytest.raises(Cancelled):
            await s.fn(token)
    assert listing(folder) == ["app.log", "app.log.1.gz", "app.log.2", "app.log.3"]


async def test_compress_a_file_that_changes_while_it_is_compressed_is_left_alone(tmp_path, monkeypatch):
    folder = make_logs(tmp_path / "logs", ("app.log", "app.log.1"))
    steps = compress(folder)
    real_open = gzip.open

    def grow_then_open(path, *a, **k):  # the writer comes back between the write and the size check
        with open(folder / "app.log.1", "ab") as f:
            f.write(b"more")
        return real_open(path, *a, **k)

    monkeypatch.setattr(sd.gzip, "open", grow_then_open)
    with pytest.raises(StepFailed, match="changed while being compressed"):
        await steps[0].fn(CancelToken())
    assert listing(folder) == ["app.log", "app.log.1"]      # no .gz, no .tmp, original kept


async def test_compress_a_leftover_tmp_is_not_deleted_by_us(tmp_path):
    folder = make_logs(tmp_path / "logs", ("app.log", "app.log.1"))
    (folder / "app.log.1.gz.tmp").write_bytes(b"someone's")
    with pytest.raises(StepFailed, match="leftover"):
        await compress(folder)[0].fn(CancelToken())
    assert (folder / "app.log.1.gz.tmp").read_bytes() == b"someone's" and (folder / "app.log.1").exists()


async def test_compress_on_a_filesystem_without_hard_links(tmp_path, monkeypatch):
    folder = make_logs(tmp_path / "logs", ("app.log", "app.log.1"))
    steps = compress(folder)

    def no_link(*a, **k):
        raise PermissionError("no hard links here")

    monkeypatch.setattr(sd.os, "link", no_link)
    out = await run_steps(steps)
    assert "bytes_after" in out[0] and listing(folder) == ["app.log", "app.log.1.gz"]


async def test_compress_a_folder_that_is_not_a_directory(tmp_path):
    with pytest.raises(DriverError, match="not a directory"):
        compress(tmp_path / "missing")


async def test_compress_no_rotated_files_is_no_steps(tmp_path):
    assert compress(make_logs(tmp_path / "logs", ("app.log", "app.log.gz", "app.log.1.gz.tmp"))) == []


# ---- check ------------------------------------------------------------------------------------
def action(verb="restart", targets=("web",), **kw):
    return Action.model_validate({"verb": verb, "targets": list(targets), **kw})


SERVICES = {"web": SVC, "cron": Svc(kind="systemd", unit="cron.service"), "db": Svc(kind="docker")}
LOADED = (has("show"), (0, "LoadState=loaded\n", ""))


def sudo_l(allowed: set[tuple[str, str]]):
    """A sudo policy: `sudo -n -l systemctl <verb> <unit>` exits 0 only for the pairs in `allowed`."""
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
    assert all(c.state == MET for c in checks), checks
    assert [c.name for c in checks] == ["web: unit resolves", "web: the ops user may restart the unit",
                                        "web: sudo refuses restart of ssh.service",
                                        f"web: sudo refuses stop of {UNIT}"]
    assert [c[0] for c in run.calls if "-l" in c[0]] == [
        [SUDO, "-n", "-l", SYSTEMCTL, "restart", UNIT],
        [SUDO, "-n", "-l", SYSTEMCTL, "restart", "ssh.service"],
        [SUDO, "-n", "-l", SYSTEMCTL, "stop", UNIT]]
    assert all(c[0][:3] != [SUDO, "-n", SYSTEMCTL] for c in run.calls)  # a check never runs the verb itself


async def test_check_a_forbidden_call_that_sudo_allows_is_a_failed_check_naming_it():
    run = FakeRun(sudo_l({("restart", UNIT), ("restart", "ssh.service")}), LOADED)
    got = by_name(await driver(run).check(action(), SERVICES))
    bad = got["web: sudo refuses restart of ssh.service"]
    assert bad.state != MET and "FORBIDDEN CALL ALLOWED" in bad.detail and "restart ssh.service" in bad.detail
    assert got["web: the ops user may restart the unit"].state == MET


async def test_check_a_stop_that_sudo_allows_is_a_failed_check_naming_it():
    run = FakeRun(sudo_l({("restart", UNIT), ("stop", UNIT)}), LOADED)
    bad = by_name(await driver(run).check(action(), SERVICES))[f"web: sudo refuses stop of {UNIT}"]
    assert bad.state != MET and f"stop {UNIT}" in bad.detail


async def test_check_a_user_who_may_not_restart_fails_that_check():
    run = FakeRun(sudo_l(set()), LOADED)
    got = by_name(await driver(run).check(action(), SERVICES))
    assert got["web: the ops user may restart the unit"].state == NOT_MET
    assert got["web: sudo refuses restart of ssh.service"].state == MET


async def test_check_a_unit_that_does_not_resolve():
    run = FakeRun(sudo_l({("restart", UNIT)}), (has("show"), (0, "LoadState=not-found\n", "")))
    c = by_name(await driver(run).check(action(), SERVICES))["web: unit resolves"]
    assert c.state != MET and "not-found" in c.detail


async def test_check_the_forbidden_unit_is_never_a_declared_one():
    services = {"web": Svc(kind="systemd", unit="ssh.service")}
    run = FakeRun(sudo_l({("restart", "ssh.service")}), LOADED)
    names = [c.name for c in await driver(run).check(action(), services)]
    assert "web: sudo refuses restart of sshd.service" in names


async def test_check_ignores_other_platforms_and_other_verbs():
    d = driver(FakeRun())
    assert await d.check(action(targets=("db",)), SERVICES) == []
    # a verb this driver does not run: only the unit-resolves proof, no sudo probe
    only = FakeRun(LOADED)
    got = await driver(only).check(action("run_action", argv=["/bin/true"]), SERVICES)
    assert [c.name for c in got] == ["web: unit resolves"] and not only.ran("-l")


async def test_check_compress_logs_folder(tmp_path):
    run = FakeRun(LOADED)
    ok = await driver(run).check(action("compress_logs", folder=str(tmp_path), ratio=0.8), SERVICES)
    assert all(c.state == MET for c in ok), ok
    assert not any(c.name.endswith("may restart the unit") for c in ok)
    gone = await driver(run).check(action("compress_logs", folder=str(tmp_path / "nope"), ratio=0.8), SERVICES)
    assert by_name(gone)["web: declared folder exists"].state == NOT_MET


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
