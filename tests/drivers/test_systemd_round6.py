"""Round 6: OOMKills under OOMPolicy=continue, the journal question after a counter reset, an unlistable folder, and one
function for the systemctl path a grant line may name.

Every test here failed on the round-5 code (the return note pastes the failing lines)."""
from __future__ import annotations

import os

import pytest

from clockbot.drivers import hostfiles as hf
from clockbot.drivers import sudoers
from clockbot.drivers.base import DriverError
from clockbot.opsapi.preconditions import NOT_CHECKED, NOT_MET

from .test_systemd_review_fixes import unix
from .test_systemd_round5 import NL, QUIET, entry, journal_driver
from .test_systemd_unit import SVC, T0, UNIT


# ---- N5-L1: a child killed for memory while the unit goes on (OOMPolicy=continue) -----------------------------------
# MEASURED on systemd 259: ActiveState=active, Result=success, NRestarts=0, OOMKills=1, and the journal says "The kernel
# OOM killer killed some processes in this unit". No restart, no UNIT_RESULT entry: only OOMKills shows it.
async def test_known_bad_a_child_killed_for_memory_under_oompolicy_continue_reads_oom_1():
    d, clock = journal_driver((0, "", ""), OOMKills="0", **QUIET)
    assert (await d.state(SVC))["oom"] == 0
    clock.t += 5
    kill_seen = clock.t
    d.reply(OOMKills="1")                                    # active, success, no restart: the counter is the only sign
    assert (await d.state(SVC))["oom"] == 1
    assert d.journal_calls == []                             # no restart, so no journal question; the counter is enough
    clock.t = kill_seen + 599
    assert (await d.state(SVC))["oom"] == 1
    clock.t = kill_seen + 601
    assert (await d.state(SVC))["oom"] == 0                  # 600 s from the reading that saw it rise


async def test_a_second_kill_inside_the_window_starts_a_new_window():
    d, clock = journal_driver((0, "", ""), OOMKills="0", **QUIET)
    await d.state(SVC)
    clock.t += 5
    d.reply(OOMKills="1")
    await d.state(SVC)
    clock.t += 400
    d.reply(OOMKills="2")
    assert (await d.state(SVC))["oom"] == 1
    second = clock.t
    clock.t = second + 599
    assert (await d.state(SVC))["oom"] == 1
    clock.t = second + 601
    assert (await d.state(SVC))["oom"] == 0


async def test_oomkills_that_stays_the_same_or_falls_after_a_restart_latches_nothing_new():
    d, clock = journal_driver((0, "", ""), OOMKills="1", **QUIET)
    await d.state(SVC)                                       # first sight, old start: not known (N6-L2), nothing latched
    clock.t += 5
    assert "oom" not in await d.state(SVC)                   # still 1: nothing new, still not known
    d.reply(OOMKills="0")                                    # the unit was started again: the counter went back
    clock.t += 5
    assert (await d.state(SVC))["oom"] == 0


async def test_first_sight_with_oomkills_and_a_start_inside_the_window_reads_oom_1_a_kill_since_that_start():
    d, clock = journal_driver((0, "", ""), OOMKills="1", Result="success", NRestarts="0",
                              ActiveEnterTimestamp=unix(T0 - 30), InactiveExitTimestamp=unix(T0 - 30))
    assert (await d.state(SVC))["oom"] == 1


async def test_a_missing_oomkills_property_changes_nothing():
    d, clock = journal_driver((0, "", ""), OOMKills="", **QUIET)
    assert (await d.state(SVC))["oom"] == 0
    clock.t += 5
    d.reply(OOMKills="[not set]")
    assert (await d.state(SVC))["oom"] == 0


def test_oomkills_is_one_of_the_properties_asked_for():
    from clockbot.drivers import systemd as sd
    assert "OOMKills" in sd.STATE_PROPS.split(",")
    assert "InactiveExitTimestampMonotonic" in sd.STATE_PROPS.split(",")      # N8-L2: the start stamp the restart test reads


# ---- N5-L2: the journal is asked after a counter reset and a new loop -------------------------------------------------
async def test_known_bad_the_journal_is_asked_after_a_reset_and_a_new_loop_that_is_lower_than_before():
    kill_at = T0 + 3
    d, clock = journal_driver(lambda argv: (0, entry(kill_at) + NL, ""), Result="success", NRestarts="5",
                              ActiveEnterTimestamp=unix(T0 - 3600), InactiveExitTimestamp=unix(T0 - 3600))
    assert (await d.state(SVC))["oom"] == 0                  # remembered: 5
    assert d.journal_calls == []
    clock.t += 5
    # a deploy stopped and started the unit (NRestarts back to 0), the new release was OOM-killed and restarted twice
    d.reply(NRestarts="2", ActiveEnterTimestamp=unix(T0 + 4), InactiveExitTimestamp=unix(T0 + 4))
    assert (await d.state(SVC))["oom"] == 1                  # 2 is lower than 5 but above 0: a reset, then a loop
    assert len(d.journal_calls) == 1


async def test_a_counter_that_fell_to_zero_is_a_reset_with_no_loop_and_asks_nothing():
    d, clock = journal_driver((0, "", ""), Result="success", NRestarts="5", ActiveEnterTimestamp=unix(T0 - 3600),
                              InactiveExitTimestamp=unix(T0 - 3600))
    await d.state(SVC)
    clock.t += 5
    d.reply(NRestarts="0")
    assert (await d.state(SVC))["oom"] == 0
    assert d.journal_calls == []


# ---- N5-L3: a folder that cannot be listed is not "no leftover" ------------------------------------------------------------
def test_known_bad_a_folder_that_cannot_be_listed_does_not_read_as_no_leftover(tmp_path, monkeypatch):
    folder = tmp_path / "logs"
    folder.mkdir()
    real = os.listdir

    def deny(path=".", *a, **k):
        if str(path) == os.path.realpath(folder):
            raise PermissionError(13, "Permission denied")
        return real(path, *a, **k)

    monkeypatch.setattr(hf.os, "listdir", deny)
    got = {c.name: c for c in hf.check_folder("web", str(folder), "systemd")}
    c = got["folder_leftovers:web"]
    assert c.state == NOT_CHECKED and "Permission denied" in c.detail and "leftover" in c.detail


def test_a_folder_that_can_be_listed_still_reads_met_when_clean_and_not_met_with_a_leftover(tmp_path):
    folder = tmp_path / "logs"
    folder.mkdir()
    assert {c.name: c.state for c in hf.check_folder("web", str(folder), "systemd")}["folder_leftovers:web"] == "met"
    (folder / "a.log.1.gz.tmp").write_bytes(b"x")
    assert {c.name: c.state for c in hf.check_folder("web", str(folder), "systemd")}["folder_leftovers:web"] == NOT_MET


# ---- (2a): one function for the path a grant line may name ----------------------------------------------------------------
def test_grant_systemctl_is_the_one_public_way_and_the_two_steps_are_private():
    assert callable(sudoers.grant_systemctl)
    assert not hasattr(sudoers, "check_systemctl_file") and not hasattr(sudoers, "resolved_systemctl")
    assert "grant" in sudoers.grant_systemctl.__doc__ and "every" in sudoers.grant_systemctl.__doc__


@pytest.mark.parametrize("bad", ["/usr/bin/system*", "/bin/bash", "systemctl", "/nowhere-p6b/bin/systemctl", "", None])
def test_grant_systemctl_refuses_what_the_two_steps_refused(bad):
    with pytest.raises(DriverError):
        sudoers.grant_systemctl(bad)


def test_the_cli_goes_through_grant_systemctl_and_writes_what_it_returns(monkeypatch, capsys):
    from pathlib import Path
    seen = []

    def fake(path):
        seen.append(path)
        return "/opt/x/systemctl"

    monkeypatch.setattr(sudoers, "grant_systemctl", fake)
    fixture = Path(__file__).parent / "fixtures" / "systemd-two.yaml"
    assert sudoers.main([str(fixture), "--user", "cbops", "--systemctl", "/somewhere/systemctl"]) == 0
    assert seen == ["/somewhere/systemctl"]
    assert "NOPASSWD: /opt/x/systemctl restart cb-sample-web.service" in capsys.readouterr().out
    seen.clear()
    assert sudoers.main([str(fixture), "--user", "cbops"]) == 0
    assert seen == []                                        # the default path is the known constant: nothing to resolve


linux_root = pytest.mark.skipif(not hasattr(os, "geteuid") or os.geteuid() != 0, reason="needs root: ownership checks")
needs_systemctl = pytest.mark.skipif(not os.path.exists("/usr/bin/systemctl"), reason="no /usr/bin/systemctl on this host (a slim container)")


@linux_root
@needs_systemctl
def test_grant_systemctl_on_the_real_one_returns_its_real_path_and_a_cbops_owned_folder_is_refused():
    import shutil
    import tempfile
    real = os.path.realpath("/usr/bin/systemctl")
    assert sudoers.grant_systemctl("/usr/bin/systemctl") == real
    assert sudoers.grant_systemctl("/bin/systemctl") == real
    base = tempfile.mkdtemp(prefix="p6b-r6-", dir=os.path.expanduser("~"))
    try:
        os.chmod(base, 0o755)
        home = os.path.join(base, "opshome")
        os.mkdir(home, 0o755)
        os.symlink("/usr/bin", os.path.join(home, "bin"))
        assert sudoers.grant_systemctl(os.path.join(home, "bin", "systemctl")) == real
        os.chown(home, 994, 0)
        with pytest.raises(DriverError, match="opshome"):
            sudoers.grant_systemctl(os.path.join(home, "bin", "systemctl"))
    finally:
        shutil.rmtree(base, ignore_errors=True)


def test_nothing_but_grant_systemctl_calls_the_two_steps():
    """Structural: the two private steps are called in exactly one place, inside grant_systemctl, in sudoers.py."""
    import re
    from pathlib import Path
    root = Path(__file__).parents[2]
    hits = []
    for f in list((root / "clockbot").rglob("*.py")) + list((root / "tools").rglob("*.py")):
        for n, line in enumerate(f.read_text(encoding="utf-8").splitlines(), 1):
            if re.search(r"\b_?(check_systemctl_file|resolved_systemctl)\b", line) and not line.lstrip().startswith(("#", '"""', "def ")):
                hits.append((f.name, line.strip()))
    assert sorted(hits) == [("sudoers.py", "_check_systemctl_file(path)"), ("sudoers.py", "return _resolved_systemctl(path)")], hits


# ---- N6-L1: a restart and a new kill, both between two readings ------------------------------------------------------------
async def test_known_bad_a_hand_restart_and_a_new_child_kill_between_two_readings_read_oom_1():
    started = T0 - 30
    d, clock = journal_driver((0, "", ""), OOMKills="1", Result="success", NRestarts="0",
                              ActiveEnterTimestamp=unix(started), InactiveExitTimestamp=unix(started))
    assert (await d.state(SVC))["oom"] == 1                  # a kill since that start: latched
    clock.t += 700                                           # the latch is over
    assert (await d.state(SVC))["oom"] == 0
    clock.t += 5
    # by hand: restarted (OOMKills back to 0), and a child killed again (back to 1), all between two readings
    d.reply(OOMKills="1", ActiveEnterTimestamp=unix(clock.t - 2), InactiveExitTimestamp=unix(clock.t - 2))
    assert (await d.state(SVC))["oom"] == 1                  # a newer start: compare against 0, not the remembered 1


async def test_a_newer_start_with_oomkills_0_or_a_same_start_with_the_same_count_latches_nothing():
    d, clock = journal_driver((0, "", ""), OOMKills="0", **QUIET)
    await d.state(SVC)
    clock.t += 5
    d.reply(OOMKills="0", ActiveEnterTimestamp=unix(clock.t - 1), InactiveExitTimestamp=unix(clock.t - 1))
    assert (await d.state(SVC))["oom"] == 0
    d.reply(OOMKills="2", ActiveEnterTimestamp=unix(clock.t - 1), InactiveExitTimestamp=unix(clock.t - 1))
    assert (await d.state(SVC))["oom"] == 1                  # same start, the count rose: a kill
    clock.t += 700
    assert (await d.state(SVC))["oom"] == 0                  # same start, same count: nothing new


# ---- N6-L2: first sight of a unit with kills behind it and an old start: not known ----------------------------------------
async def test_known_bad_first_sight_with_oomkills_and_a_start_older_than_the_window_is_not_a_guess_of_0():
    d, clock = journal_driver((0, "", ""), OOMKills="1", **QUIET)         # started an hour ago, one child killed since
    got = await d.state(SVC)
    assert "oom" not in got                                  # the kill could have been 5 minutes ago: not 0
    assert d.why_left_out(UNIT) == {"oom": "oomkills_before_first_reading"}
    clock.t += 599
    assert "oom" not in await d.state(SVC)
    clock.t += 2                                             # 600 s on, any kill from before the first reading is out of the window
    assert (await d.state(SVC))["oom"] == 0
    assert d.why_left_out(UNIT) == {}


async def test_the_unknown_ends_early_at_a_restart_and_a_rise_in_it_reads_1():
    d, clock = journal_driver((0, "", ""), OOMKills="1", **QUIET)
    assert "oom" not in await d.state(SVC)
    clock.t += 5
    d.reply(OOMKills="2")                                    # a kill after the first reading: seen
    assert (await d.state(SVC))["oom"] == 1
    d2, clock2 = journal_driver((0, "", ""), OOMKills="1", **QUIET)
    assert "oom" not in await d2.state(SVC)
    clock2.t += 5
    d2.reply(OOMKills="0", ActiveEnterTimestamp=unix(clock2.t - 1), InactiveExitTimestamp=unix(clock2.t - 1))
    assert (await d2.state(SVC))["oom"] == 0                 # restarted with no kill since: known, 0
    assert d2.why_left_out(UNIT) == {}


async def test_first_sight_with_oomkills_0_and_an_old_start_is_a_known_0():
    d, clock = journal_driver((0, "", ""), OOMKills="0", **QUIET)
    assert (await d.state(SVC))["oom"] == 0
    assert d.why_left_out(UNIT) == {}


# ---- N6-L3: a reading without OOMKills changes nothing ---------------------------------------------------------------------
async def test_known_bad_a_missing_oomkills_does_not_forget_the_count():
    d, clock = journal_driver((0, "", ""), OOMKills="1", Result="success", NRestarts="0",
                              ActiveEnterTimestamp=unix(T0 - 30), InactiveExitTimestamp=unix(T0 - 30))
    assert (await d.state(SVC))["oom"] == 1                  # latched at first sight (a start inside the window)
    clock.t += 700
    d.reply(OOMKills="")                                     # a reading without the property
    assert (await d.state(SVC))["oom"] == 0
    d.reply(OOMKills="1")                                    # the same count again: no rise, nothing new, nothing unknown
    clock.t += 5
    assert (await d.state(SVC))["oom"] == 0
    assert d.why_left_out(UNIT) == {}


# ---- N7-L1: a restart inside the same second as the last start --------------------------------------------------------------
async def test_known_bad_a_restart_in_the_same_second_with_the_same_count_reads_oom_1():
    started = unix(T0 - 30)                                   # whole seconds: both starts carry the same stamp
    same = dict(Result="success", NRestarts="0", ActiveEnterTimestamp=started, InactiveExitTimestamp=started)
    d, clock = journal_driver((0, "", ""), OOMKills="1", InactiveExitTimestampMonotonic="5000000100", **same)
    assert (await d.state(SVC))["oom"] == 1                  # a kill since that start
    clock.t += 700
    assert (await d.state(SVC))["oom"] == 0                  # the latch is over
    clock.t += 5
    # restarted by hand 0.4 s later (the same wall-clock second), a child killed again: the count shows 1 once more
    d.reply(OOMKills="1", InactiveExitTimestampMonotonic="5000400100")
    assert (await d.state(SVC))["oom"] == 1


async def test_the_same_monotonic_start_and_the_same_count_latches_nothing_and_no_monotonic_falls_back_to_the_seconds():
    started = unix(T0 - 30)
    same = dict(Result="success", NRestarts="0", ActiveEnterTimestamp=started, InactiveExitTimestamp=started)
    d, clock = journal_driver((0, "", ""), OOMKills="1", InactiveExitTimestampMonotonic="5000000100", **same)
    await d.state(SVC)
    clock.t += 700
    assert (await d.state(SVC))["oom"] == 0                  # nothing changed: no new latch
    # a reading with no monotonic stamp (an older systemd): the whole-second start still tells a newer start
    d.reply(OOMKills="1", InactiveExitTimestampMonotonic="", ActiveEnterTimestamp=unix(clock.t - 1),
            InactiveExitTimestamp=unix(clock.t - 1))
    assert (await d.state(SVC))["oom"] == 1


# ---- N8-L1: a reboot (the monotonic clock starts again) ---------------------------------------------------------------------
async def test_known_bad_after_a_reboot_a_smaller_monotonic_stamp_and_a_later_start_with_oomkills_1_reads_oom_1():
    started = unix(T0 - 30)
    d, clock = journal_driver((0, "", ""), OOMKills="1", Result="success", NRestarts="0", ActiveEnterTimestamp=started,
                              InactiveExitTimestamp=started, InactiveExitTimestampMonotonic="900000000000")
    assert (await d.state(SVC))["oom"] == 1                  # a kill since that start: latched
    clock.t += 700
    assert (await d.state(SVC))["oom"] == 0                  # the latch is over; remembered: count 1, start T0-30, mono 9e11
    clock.t += 5
    # the host rebooted: the monotonic clock began again (a much smaller stamp), the wall clock went on (a later start), and a
    # child was killed again (count 1 again): the whole-second start is the fallback and must still say "a newer start"
    later = unix(clock.t - 2)
    d.reply(OOMKills="1", ActiveEnterTimestamp=later, InactiveExitTimestamp=later, InactiveExitTimestampMonotonic="30000000")
    assert (await d.state(SVC))["oom"] == 1
