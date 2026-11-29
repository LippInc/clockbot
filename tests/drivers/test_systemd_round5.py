"""Round 5: oom when the kill is gone before any reading (journal, or an honest "not known"), the restart step's counter
on every outcome, the real path in the grant line, and the count of rotated files.

Every test here failed on the round-4 code (the return note pastes the failing lines)."""
from __future__ import annotations

import json
import os

import pytest

from clockbot.drivers import hostfiles as hf
from clockbot.drivers import sudoers
from clockbot.drivers.base import DriverError
from clockbot.drivers.systemd import SystemdDriver
from clockbot.opsapi.jobs import CancelToken, StepFailed
from clockbot.opsapi.preconditions import MET, NOT_CHECKED, NOT_MET

from .fakes import FakeClock, FakeRun
from .test_systemd_review_fixes import FakeUnit, shows, unix
from .test_systemd_unit import SERVICES, SVC, T0, UNIT, LOADED, action, by_name, driver, state_reply, sudo_l

JOURNALCTL = "/usr/bin/journalctl"
DENIED = (1, "", "No journal files were opened due to insufficient permissions.")
NL = chr(10)


def is_journal(argv) -> bool:
    return argv[0] == JOURNALCTL


def entry(t: float, result: str = "oom-kill") -> str:
    """One `journalctl -o json` line, as systemd 259 writes the unit's own `Failed with result` message."""
    return json.dumps({"MESSAGE": f"{UNIT}: Failed with result '{result}'.", "UNIT_RESULT": result, "UNIT": UNIT,
                       "__REALTIME_TIMESTAMP": str(int(t * 1_000_000)), "_PID": "1"})


def journal_driver(journal, clock=None, **over):
    """A driver on a fake systemctl (state_reply(**over), changed with d.reply) and a fake journalctl: `journal` is a
    reply tuple or a callable argv -> reply tuple."""
    clock = clock or FakeClock(T0)
    run = FakeRun()
    d = SystemdDriver(run=run, clock=clock)
    calls = []

    def jr(argv):
        calls.append(argv)
        return journal(argv) if callable(journal) else journal

    def set_reply(**more):
        run.rules = [(is_journal, jr), (shows, state_reply(**{**over, **more}))]
    d.reply, d.journal_calls = set_reply, calls
    set_reply()
    return d, clock


QUIET = dict(Result="success", NRestarts="0", ActiveEnterTimestamp=unix(T0 - 3600), InactiveExitTimestamp=unix(T0 - 3600))


# ---- N3-M1 (1): the journal, when the ops user can read it ----------------------------------------------------------
async def test_known_bad_a_default_restartsec_oom_kill_between_two_readings_is_found_in_the_journal():
    # VERIFIED on systemd 259 with RestartSec at its default (100 ms): every poll read Result=success, OOMKills and
    # ExecMainStatus were 0, only the journal kept the unit's `Failed with result 'oom-kill'`
    kill_at = T0 + 3
    d, clock = journal_driver(lambda argv: (0, entry(kill_at) + NL, ""), **QUIET)
    assert (await d.state(SVC))["oom"] == 0
    clock.t += 5
    d.reply(NRestarts="1", ActiveEnterTimestamp=unix(T0 + 3), InactiveExitTimestamp=unix(T0 + 3))
    assert (await d.state(SVC))["oom"] == 1                  # latched from the entry's own time
    clock.t = kill_at + 599
    assert (await d.state(SVC))["oom"] == 1
    clock.t = kill_at + 601
    assert (await d.state(SVC))["oom"] == 0                  # 600 s from the entry, then it clears


async def test_the_journal_is_asked_for_that_unit_only_the_oom_entries_since_the_last_reading():
    d, clock = journal_driver((0, "", ""), **QUIET)
    await d.state(SVC)
    assert d.journal_calls == []                             # first sight of a unit that never restarted: no need
    clock.t += 7
    await d.state(SVC)
    assert d.journal_calls == []                             # nothing restarted: no question
    clock.t += 7
    d.reply(NRestarts="1", ActiveEnterTimestamp=unix(clock.t - 1), InactiveExitTimestamp=unix(clock.t - 1))
    since = int(T0 + 7) - 1
    await d.state(SVC)
    assert d.journal_calls == [[JOURNALCTL, "-u", UNIT, "UNIT_RESULT=oom-kill", "-o", "json", "--no-pager",
                                "--since", f"@{since}", "-n", "50"]]


async def test_a_journal_with_no_oom_entry_is_an_honest_zero():
    d, clock = journal_driver((0, "", ""), **QUIET)
    await d.state(SVC)
    clock.t += 5
    d.reply(NRestarts="1", ActiveEnterTimestamp=unix(clock.t - 1), InactiveExitTimestamp=unix(clock.t - 1))
    assert (await d.state(SVC))["oom"] == 0                  # the journal answered and holds no kill: 0 is known


async def test_junk_lines_and_other_results_in_the_journal_answer_are_ignored():
    text = NL.join(["-- No entries --", "not json", entry(T0 + 2, "exit-code"), "{}", "[1]",
                    json.dumps({"UNIT_RESULT": "oom-kill", "__REALTIME_TIMESTAMP": "nope"})])
    d, clock = journal_driver((0, text, ""), **QUIET)
    await d.state(SVC)
    clock.t += 5
    d.reply(NRestarts="1", ActiveEnterTimestamp=unix(clock.t - 1), InactiveExitTimestamp=unix(clock.t - 1))
    assert (await d.state(SVC))["oom"] == 0


async def test_first_sight_of_a_restarted_unit_reads_the_journal_back_over_the_window():
    kill_at = T0 - 40
    d, clock = journal_driver(lambda argv: (0, entry(kill_at), ""), Result="success", NRestarts="1",
                              ActiveEnterTimestamp=unix(T0 - 39), InactiveExitTimestamp=unix(T0 - 39))
    assert (await d.state(SVC))["oom"] == 1                  # a fresh driver no longer has to have seen the kill
    assert d.journal_calls[0][d.journal_calls[0].index("--since") + 1] == f"@{int(T0 - 600)}"


# ---- N3-M1 (2): no journal access -> not known, never a confident 0 -----------------------------------------------------
async def test_known_bad_without_journal_access_a_rise_in_nrestarts_leaves_oom_out_for_600_s():
    d, clock = journal_driver(DENIED, **QUIET)
    assert (await d.state(SVC))["oom"] == 0                  # nothing restarted: a real 0
    clock.t += 5
    restarted = clock.t
    d.reply(NRestarts="1", ActiveEnterTimestamp=unix(restarted - 1), InactiveExitTimestamp=unix(restarted - 1))
    got = await d.state(SVC)
    assert "oom" not in got and got["running"] == 1          # the other readings are still there
    assert d.why_left_out(UNIT) == {"oom": "journal_unreadable"}
    clock.t = restarted + 599
    assert "oom" not in await d.state(SVC)
    clock.t = restarted + 601
    assert (await d.state(SVC))["oom"] == 0                  # the 600 s are over: the unit is not in doubt any more
    assert d.why_left_out(UNIT) == {}


async def test_unreadable_journal_and_no_rise_in_nrestarts_is_a_plain_zero():
    d, clock = journal_driver(DENIED, Result="success", NRestarts="3", ActiveEnterTimestamp=unix(T0 - 3600),
                              InactiveExitTimestamp=unix(T0 - 3600))
    assert (await d.state(SVC))["oom"] == 0                  # first sight, old start: nothing to doubt
    clock.t += 5
    assert (await d.state(SVC))["oom"] == 0


@pytest.mark.parametrize("reply", [
    DENIED,
    (0, "Hint: You are currently not seeing messages from other users and the system." + NL, ""),
    (0, "", "No journal files were opened due to insufficient permissions."),
    (124, "", "timed out after 10 s"),
    (127, "", "could not start /usr/bin/journalctl"),
])
async def test_every_way_the_journal_can_fail_to_answer_is_unreadable(reply):
    d, clock = journal_driver(reply, **QUIET)
    await d.state(SVC)
    clock.t += 5
    d.reply(NRestarts="2", ActiveEnterTimestamp=unix(clock.t - 1), InactiveExitTimestamp=unix(clock.t - 1))
    assert "oom" not in await d.state(SVC)


async def test_first_sight_of_a_restarted_unit_without_journal_access_leaves_oom_out():
    d, _ = journal_driver(DENIED, Result="success", NRestarts="2", ActiveEnterTimestamp=unix(T0 - 5),
                          InactiveExitTimestamp=unix(T0 - 5))
    assert "oom" not in await d.state(SVC)


async def test_a_result_of_oom_kill_is_still_read_without_any_journal_and_beats_the_doubt():
    d, clock = journal_driver(DENIED, **QUIET)
    await d.state(SVC)
    clock.t += 5
    d.reply(NRestarts="1", Result="oom-kill", ActiveState="activating", SubState="auto-restart")
    assert (await d.state(SVC))["oom"] == 1
    assert d.journal_calls == []                             # Result already says it: no question to the journal


async def test_the_journalctl_setting_must_be_named_journalctl():
    for bad in ("/bin/bash", "/usr/bin/journalctl.sh", "journalctl", "/usr/bin/journal*"):
        with pytest.raises(DriverError):
            SystemdDriver(journalctl=bad)
    SystemdDriver(journalctl="/bin/journalctl")


# ---- check(): can the ops user read the journal? -------------------------------------------------------------------------
async def test_check_says_when_the_ops_user_can_read_the_journal_and_names_the_group_when_it_cannot():
    run = FakeRun(sudo_l({("restart", UNIT)}), LOADED, (is_journal, (0, entry(T0) + NL, "")))
    got = by_name(await driver(run).check(action(), SERVICES))
    assert got["journal_readable:web"].state == MET
    assert [c for c, _ in run.calls if is_journal(c)] == [[JOURNALCTL, "-u", UNIT, "-o", "json", "--no-pager", "-n", "1"]]
    run = FakeRun(sudo_l({("restart", UNIT)}), LOADED, (is_journal, DENIED))
    c = by_name(await driver(run).check(action(), SERVICES))["journal_readable:web"]
    assert c.state == NOT_CHECKED and "systemd-journal" in c.detail and "oom" in c.detail
    run = FakeRun(sudo_l({("restart", UNIT)}), LOADED, (is_journal, (0, "", "")))
    assert by_name(await driver(run).check(action(), SERVICES))["journal_readable:web"].state == NOT_CHECKED


# ---- N3-L1: the counter on every outcome of a restart that ran -----------------------------------------------------------
def _nrestarts(fake, n):
    fake.run.add(is_journal, DENIED)                         # no journal access in these tests: the counter is the point
    fake.run.add(lambda argv: "NRestarts" in " ".join(argv) and shows(argv),
                 state_reply(NRestarts=str(n), ActiveEnterTimestamp=unix(T0 - 3600), InactiveExitTimestamp=unix(T0 - 3600)))


async def test_a_restart_that_sudo_allowed_but_whose_start_job_failed_zeroes_the_remembered_count():
    clock = FakeClock(T0)
    fake = FakeUnit(clock, restart=lambda argv: (1, "", "Job for cb-sample-web.service failed because the control process "
                                                          "exited with error code."))
    d = driver(fake.run, clock)
    _nrestarts(fake, 4)
    assert (await d.state(SVC))["starts_10m"] == 0           # remembered: 4
    s1, _ = d.steps("restart", UNIT, {})
    _nrestarts(fake, 0)                                      # systemd reset the counter when it ran the restart
    with pytest.raises(StepFailed, match="Job for"):
        await s1.fn(CancelToken())
    clock.t += 5
    _nrestarts(fake, 4)                                      # and the unit looped 4 times since
    assert (await d.state(SVC))["starts_10m"] == 4           # not hidden behind the old 4


async def test_a_sudo_refusal_leaves_the_remembered_count_alone():
    clock = FakeClock(T0)
    fake = FakeUnit(clock, restart=lambda argv: (1, "", "sudo: a password is required"))
    d = driver(fake.run, clock)
    _nrestarts(fake, 5)
    assert (await d.state(SVC))["starts_10m"] == 0           # remembered: 5 (an old loop)
    s1, _ = d.steps("restart", UNIT, {})
    with pytest.raises(StepFailed, match="refused or failed"):
        await s1.fn(CancelToken())                           # sudo ran nothing: NRestarts is still 5
    clock.t += 5
    assert (await d.state(SVC))["starts_10m"] == 0           # still 5, so no new restart: zeroing here would read 5


async def test_a_failed_restart_whose_counter_cannot_be_read_errs_high():
    clock = FakeClock(T0)
    fake = FakeUnit(clock, restart=lambda argv: (1, "", "Failed to connect to bus"))
    d = driver(fake.run, clock)
    _nrestarts(fake, 5)
    await d.state(SVC)
    s1, _ = d.steps("restart", UNIT, {})
    fake.run.add(lambda argv: "NRestarts" in " ".join(argv) and shows(argv), (1, "", "Failed to connect to bus"))
    with pytest.raises(StepFailed):
        await s1.fn(CancelToken())
    clock.t += 5
    _nrestarts(fake, 5)
    assert (await d.state(SVC))["starts_10m"] == 5           # unknown whether it reset: counted from 0, never hidden


# ---- N3-L3: the reset-failed line -----------------------------------------------------------------------------------------
async def test_a_result_reset_by_reset_failed_and_a_start_by_hand_later_latches_nothing():
    d, clock = journal_driver(DENIED, NRestarts="0", ActiveEnterTimestamp=unix(T0 - 3600),
                              InactiveExitTimestamp=unix(T0 - 3600))
    d.reply(Result="oom-kill", ActiveState="failed", SubState="failed")
    assert (await d.state(SVC))["oom"] == 1
    clock.t += 5
    d.reply(Result="success", ActiveState="inactive", SubState="dead")        # reset-failed
    assert (await d.state(SVC))["oom"] == 0
    clock.t += 5
    d.reply(Result="success", ActiveState="active", SubState="running", ActiveEnterTimestamp=unix(clock.t),
            InactiveExitTimestamp=unix(clock.t))                              # a start by hand
    assert (await d.state(SVC))["oom"] == 0                  # not the start that followed a kill: no latch


# ---- N3-L4: a file with a leftover .gz.tmp is not counted -----------------------------------------------------------------
def test_a_rotated_file_with_a_leftover_gz_tmp_is_not_counted_and_check_names_it(tmp_path):
    folder = tmp_path / "logs"
    folder.mkdir()
    for n in ("a.log.1", "b.log.2"):
        (folder / n).write_bytes(b"x" * 40)
    (folder / "a.log.1.gz.tmp").write_bytes(b"half")
    assert hf.rotated_files(str(folder)) == ["b.log.2"]
    assert hf.verdict(os.lstat(folder / "a.log.1"), False, tmp_present=True)[0] == "skipped"
    got = {c.name: c for c in hf.check_folder("web", str(folder), "systemd")}
    assert got["folder_leftovers:web"].state == NOT_MET and "a.log.1.gz.tmp" in got["folder_leftovers:web"].detail


def test_a_folder_with_no_leftover_has_a_met_leftover_check(tmp_path):
    folder = tmp_path / "logs"
    folder.mkdir()
    (folder / "a.log.1").write_bytes(b"x")
    got = {c.name: c for c in hf.check_folder("web", str(folder), "systemd")}
    assert got["folder_leftovers:web"].state == MET


# ---- N3-L2: the real path goes into the grant line, a link in a folder someone else owns is refused ---------------------
linux_root = pytest.mark.skipif(not hasattr(os, "geteuid") or os.geteuid() != 0, reason="needs root: ownership checks")
needs_systemctl = pytest.mark.skipif(not os.path.exists("/usr/bin/systemctl"), reason="no /usr/bin/systemctl on this host (a slim container)")


def _scratch():
    import tempfile
    return tempfile.mkdtemp(prefix="p6b-r5-", dir=os.path.expanduser("~"))


@linux_root
@needs_systemctl
def test_known_bad_a_path_through_a_symlink_in_a_folder_the_ops_user_owns_is_refused():
    import shutil
    base = _scratch()
    try:
        os.chmod(base, 0o755)
        home = os.path.join(base, "opshome")
        os.mkdir(home, 0o755)
        os.symlink("/usr/bin", os.path.join(home, "bin"))        # a real systemctl behind a link the ops user could repoint
        path = os.path.join(home, "bin", "systemctl")
        sudoers.grant_systemctl(path)                       # root owns the folder and the link: fine
        os.chown(home, 994, 0)
        with pytest.raises(DriverError, match="opshome"):
            sudoers.grant_systemctl(path)
        os.chown(home, 0, 0)
        os.chown(os.path.join(home, "bin"), 994, 0, follow_symlinks=False)
        with pytest.raises(DriverError, match="opshome"):
            sudoers.grant_systemctl(path)                   # a link the ops user owns can be repointed
    finally:
        shutil.rmtree(base, ignore_errors=True)


@linux_root
@needs_systemctl
def test_the_grant_line_carries_the_real_path_not_the_path_that_was_given():
    import shutil
    import subprocess
    import sys
    from pathlib import Path
    base = _scratch()
    try:
        os.chmod(base, 0o755)
        os.symlink("/usr/bin", os.path.join(base, "bin"))
        given = os.path.join(base, "bin", "systemctl")
        real = os.path.realpath("/usr/bin/systemctl")
        assert sudoers.grant_systemctl(given) == real
        out = subprocess.run([sys.executable, "-m", "clockbot.drivers.sudoers",
                              str(Path(__file__).parent / "fixtures" / "systemd-two.yaml"), "--user", "cbops",
                              "--systemctl", given], capture_output=True, text=True, cwd=Path(__file__).parents[2])
        assert out.returncode == 0, out.stderr
        lines = [ln for ln in out.stdout.splitlines() if ln and not ln.startswith("#")]
        assert lines == [f"cbops ALL=(root) NOPASSWD: {real} restart cb-sample-web.service"]
        assert base not in out.stdout                            # the path as given never reaches the file
    finally:
        shutil.rmtree(base, ignore_errors=True)


@linux_root
def test_a_link_named_systemctl_that_leads_to_another_program_is_refused():
    import shutil
    base = _scratch()
    try:
        os.chmod(base, 0o755)
        os.symlink("/bin/sh", os.path.join(base, "systemctl"))
        with pytest.raises(DriverError, match="systemctl"):
            sudoers.grant_systemctl(os.path.join(base, "systemctl"))
    finally:
        shutil.rmtree(base, ignore_errors=True)
