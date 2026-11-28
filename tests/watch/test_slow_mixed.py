"""Tests for clockbot/watch/slow_mixed.py: SlowResponses trigger B, on both sides of each number,
against a fake view built to the map's section 4.7 (the same fake `test_triggers.py` uses; it is
copied here because `tests/watch` is not a package).

A tick is written as one letter:
    F  fast and up   (up 1, latency 0.3)
    S  slow and up   (up 1, latency 3.0, above the 2.0 default)
    D  down          (up 0, latency not_checked: a timeout)
    U  unknown       (up and latency both not_checked: a blind tick)
    M  missing       (no sample at all)
`ticks("FFSD")` ends at NOW, so the last letter is the newest tick.

Each known-bad named in the brief is a test that goes red when the guard it names is removed
(shown in the lane return note).
"""
from __future__ import annotations

import hashlib
import json
import math
import operator
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from clockbot.readings import MET, NOT_MET, Rings, not_checked, ok
from clockbot.watch import slow_mixed, triggers
from clockbot.watch.slow_mixed import slow_b

NOT_CHECKED = "not_checked"
POLL = 10.0
NOW = 100000.0
LONG = "F" * 40  # the quiet history before a pattern: 400 s of fast, up ticks

_OPS = {"==": operator.eq, "!=": operator.ne, "<": operator.lt, "<=": operator.le,
        ">": operator.gt, ">=": operator.ge}


# ---- fakes (section 4.7, as in test_triggers.py) --------------------------------------------

class FakeView:
    def __init__(self):
        self.rings = Rings(keep_s=900.0)
        self.schedule: list[float] = []
        self.tick_samples: dict[str, dict[float, object]] = {}

    def tick(self, t: float, readings: dict) -> None:
        self.schedule.append(t)
        for name, v in readings.items():
            if v is MISSING:
                continue
            sample = not_checked(name, "probe", "x", t) if v is None else ok(name, v, "runtime", t)
            self.rings.append(sample)
            self.tick_samples.setdefault(name, {})[t] = sample

    def read_through(self, t: float, name: str, v: float) -> None:
        """A sample between ticks: it enters `held`, never `count`."""
        self.rings.append(ok(name, v, "runtime", t))

    def held(self, name, op, value, for_s, now):
        return self.rings.held(name, op, value, for_s, now, poll_s=POLL)

    def tick_times(self, start, end):
        return [t for t in self.schedule if start < t <= end]

    def count(self, name, op, value, start, end):
        ticks = self.tick_times(start, end)
        samples = self.tick_samples.get(name, {})
        hits = 0
        for t in ticks:
            s = samples.get(t)
            if s is not None and s.state == "ok" and isinstance(s.value, (int, float)) \
                    and _OPS[op](s.value, value):
                hits += 1
        return hits, len(ticks)

    def value_at(self, name, t):
        samples = [(at, s) for at, s in self.tick_samples.get(name, {}).items() if at <= t]
        if not samples:
            return None
        at, s = max(samples, key=lambda p: p[0])
        return s if t - at <= 2 * POLL else None


MISSING = object()


@dataclass
class FakeTarget:
    rule: str = "SlowResponses"
    target: str = "web"
    service: str | None = "web"
    settings: dict = field(default_factory=dict)
    health: bool = True
    lines: tuple = ()


class FakeCtx:
    def __init__(self, window_start=None):
        self.window = window_start
        self.asked: list[str] = []

    def window_start(self, rule):
        self.asked.append(rule)
        return self.window(rule) if callable(self.window) else self.window

    def starts_10m(self, t):
        return 0

    def not_met_since(self, rule, target):
        return None


_SAMPLE = {
    "F": (1, 0.3), "S": (1, 3.0), "D": (0, None), "U": (None, None), "M": (MISSING, MISSING),
}


def ticks(pattern: str, svc: str = "web", fast=0.3, slow=3.0, history: str = LONG,
          step: float = POLL) -> FakeView:
    """`history` then `pattern`, one letter per tick `step` seconds apart (10 by default), the
    last letter at NOW."""
    view = FakeView()
    word = history + pattern
    t = NOW - step * (len(word) - 1)
    for ch in word:
        up, lat = _SAMPLE[ch]
        lat = {0.3: fast, 3.0: slow}.get(lat, lat) if ch in "FS" else lat
        view.tick(t, {f"{svc}.up": up, f"{svc}.latency_s": lat})
        t += step
    return view


def target(**settings) -> FakeTarget:
    return FakeTarget(settings=settings)


def b(pattern, ctx=None, down_for_s=None, history=LONG, **settings):
    return slow_b(target(**settings), ticks(pattern, history=history), ctx or FakeCtx(), NOW,
                  down_for_s=down_for_s)


def a(pattern, **settings):
    """Trigger A, for the cases A owns."""
    return triggers.fire(target(**settings), ticks(pattern), FakeCtx(), NOW)


# ---- the four cases of the map's sim --------------------------------------------------------

def test_case1_a_pure_slow_page_is_not_b_and_a_owns_it_at_60_s():
    # 20 s in: A has not held 60 s yet, and B must stay quiet too
    assert b("SSS") == NOT_MET
    assert a("SSS") == NOT_MET
    # 6 slow ticks: A holds 60 s; B still has no down tick and stays NOT_MET
    assert a("SSSSSSS") == MET
    assert b("SSSSSSS") == NOT_MET
    assert b("S" * 30) == NOT_MET


def test_case2_a_fast_page_half_down_is_not_b():
    # 3 of the last 6 ticks down (half the window), none slow: only ServiceDown's to say
    assert b("FDFDFD") == NOT_MET
    assert b("DFDFDF") == NOT_MET
    # the same page with no hold-off and a long flap is ServiceDown B's, not this rule's
    assert b("FD" * 6) == NOT_MET


def test_case3_a_slow_page_with_timeouts_fires_b():
    assert b("SDSDSD") == MET
    assert b("DSDSDS") == MET
    # about 20 s after onset the window already holds three bad ticks, one of each kind
    assert b("SDS") == MET
    # A sees none of it: a timed-out tick breaks the slow reading, so A is NOT_MET
    assert a("SDSDSD") == NOT_MET


def test_case4_neither_servicedown_trigger_may_be_met():
    # down for the last 20 s: ServiceDown A is MET, so B stands down
    assert triggers.down_a(ticks("SSSDDD"), "web.up", 20, NOW) == MET
    assert b("SSSDDD") == NOT_MET
    # one tick short of A: the same slow-then-down page fires B
    assert triggers.down_a(ticks("SSSSDD"), "web.up", 20, NOW) == NOT_MET
    assert b("SSSSDD") == MET
    # 6 of the last 12 ticks down: ServiceDown B is MET (and so is the count below)
    assert triggers.down_b(ticks("SDSDSDSDSDSD"), "web.up", FakeCtx(), NOW) == MET
    assert b("SDSDSDSDSDSD") == NOT_MET
    # 5 of 12: ServiceDown B is NOT_MET, B fires
    assert b("FSDSDSDSDSDS") == MET  # 5 down ticks in 12


def test_case4_the_service_down_for_s_is_the_services_own():
    # three down ticks end the page: ServiceDown A with its default 20 s is MET
    assert b("SSSDDD") == NOT_MET
    # the file sets ServiceDown for_s to 40: three down ticks are not 40 s, so B may fire
    assert b("SSSDDD", down_for_s=40) == MET
    assert b("SSSDDD", down_for_s=20) == NOT_MET


def test_the_as_written_variant_would_fire_on_the_first_two_cases():
    """Why the slow tick and the down tick are both required (the sim's V4): without them,
    bad ticks >= half the window fires on both."""
    def as_written(pattern):
        view = ticks(pattern)
        slow, n = view.count("web.latency_s", ">", 2.0, NOW - 60, NOW)
        down, _ = view.count("web.up", "==", 0, NOW - 60, NOW)
        raw, _ = view.count("web.up", "==", 0, NOW - 120, NOW)
        return slow + down >= math.ceil(n / 2) and raw < 6
    assert as_written("S" * 8) is True       # case 1: fires on a pure slow page
    assert as_written("FDFDFD") is True      # case 2: fires on a fast flapping page
    assert as_written("SDSDSD") is True      # and on the case it should
    assert b("S" * 8) == NOT_MET and b("FDFDFD") == NOT_MET


# ---- the window -----------------------------------------------------------------------------

def test_the_window_is_for_s_and_ends_at_now():
    # for_s 60 = the last 6 ticks. Bad ticks before the window do not count.
    assert b("SDSDSD" + "FFFFFF") == NOT_MET
    assert b("SDSDSD" + "FFFFFF", for_s=120) == MET   # a 12-tick window sees them
    # a shorter for_s: 3 ticks
    assert b("FFFSDS", for_s=30) == MET
    assert b("FFSDFF", for_s=30) == NOT_MET


def test_half_the_ticks_rounded_up_on_both_sides_of_each_size():
    # 6 ticks: 3 bad is half (MET), 2 bad is not
    assert b("SDFFFF") == NOT_MET and b("SDSFFF") == MET
    assert b("FFFSDS") == MET and b("FFFFSD") == NOT_MET
    # an odd full window: for_s 50 is 5 ticks, half is 2.5 rounded up to 3
    assert b("FFFFSD", for_s=50) == NOT_MET and b("FFFSDS", for_s=50) == MET
    # a hold-off cut the window to 5 ticks: half is still 3 (of the full 6), not 2.5 rounded up
    cut = FakeCtx(window_start=NOW - 50)
    assert b("FFFFSD", ctx=cut) == NOT_MET   # window (NOW-50, NOW] = 5 ticks, 2 bad
    assert b("FFFSDS", ctx=FakeCtx(window_start=NOW - 50)) == MET  # 3 bad
    # cut to 4 ticks: half is still 3. (Round 1 pinned 2 here and read FFFFSD as MET; M1.)
    cut4 = FakeCtx(window_start=NOW - 40)
    assert b("FFFFSD", ctx=cut4) == NOT_MET
    assert b("FFFFFS", ctx=cut4) == NOT_MET  # one bad tick, and it is not down too
    assert b("FFFSDS", ctx=cut4) == MET      # 3 bad of the 4


def test_r3_l2_the_full_window_rounds_up_on_the_tick_grid():
    """for_s 45 is legal: 4.5 ticks round up to 5, half is 2.5 rounded up to 3. (A floor would
    make it 4 ticks and a need of 2: FFFFSD, two bad ticks, would fire.)"""
    assert b("FFFFSD", for_s=45) == NOT_MET
    assert b("FFFSDS", for_s=45) == MET
    # on a fresh ring only the grid count sets the need (the window holds 3 or 4 ticks): 5 ticks,
    # need 3, so two bad ticks do not fire. (With a floor, 4 ticks and a need of 2 would.)
    assert b("FSD", for_s=45, history="") == NOT_MET
    assert b("FFSD", for_s=45, history="") == NOT_MET
    assert b("SDS", for_s=45, history="") == MET
    # the neighbours: 40 s is 4 ticks (need 2), 50 s is 5 ticks (need 3)
    assert b("FFFFSD", for_s=40) == MET and b("FFFFSD", for_s=50) == NOT_MET


def test_r3_l1_a_crowded_window_never_needs_less_than_half_of_its_ticks():
    """After a clock step back of 9-10 s the window holds 7 ticks for a while (the old ticks
    stay), and a source with a poll under 10 s holds more. Half of what is really there."""
    # 7 ticks in the last 60 s (stamped 9.5 s apart), 3 bad: need is 4
    crowded = ticks("FFFFSDS", history="", step=9.5)
    assert len(crowded.tick_times(NOW - 60, NOW)) == 7
    assert slow_b(target(), crowded, FakeCtx(), NOW) == NOT_MET
    four_bad = ticks("FFFSDSD", history="", step=9.5)   # 4 bad of 7, newest down
    assert slow_b(target(), four_bad, FakeCtx(), NOW, down_for_s=40) == MET
    # a 5 s poll: 12 ticks in 60 s, 3 bad of 12 is a quarter; need is 6
    fast_poll = ticks("FFFFFFFFFSDS", history="", step=5.0)
    assert len(fast_poll.tick_times(NOW - 60, NOW)) == 12
    assert slow_b(target(), fast_poll, FakeCtx(), NOW) == NOT_MET
    six_bad = ticks("FFFFFFSDSDSD", history="", step=5.0)
    assert slow_b(target(), six_bad, FakeCtx(), NOW, down_for_s=20) == MET
    # the normal grid is unchanged: 6 ticks, need 3
    assert b("FFFSDS") == MET


def test_m1_right_after_a_hold_off_b_needs_as_many_bad_ticks_as_in_normal_running():
    """One slow tick and one timeout 20-40 s after a hold-off ended is deploy noise, not a page."""
    for pattern, ended in (("FFFFSD", 20), ("FFFSDF", 30), ("FFFFSD", 30), ("FFFFFD", 20)):
        normal = b(pattern)
        after = b(pattern, ctx=FakeCtx(window_start=NOW - ended))
        assert normal == NOT_MET, pattern
        assert after == NOT_MET, (pattern, ended)
    # a window of 2 ticks (hold-off ended 20 s ago) cannot hold 3 bad ticks: never MET
    assert b("SD", ctx=FakeCtx(window_start=NOW - 20), history="FFFF") == NOT_MET
    # and with enough bad ticks after the hold-off it still fires
    assert b("FFSDSD", ctx=FakeCtx(window_start=NOW - 40)) == MET   # 4 ticks, 4 bad


def test_r2_m1_a_short_history_never_lowers_the_need():
    """Right after Clockbot starts (or a clock step clears the ring) only a few ticks exist; the
    watch-start hold-off ends at the first tick. One slow tick plus one timeout in the first
    30-40 s is no page."""
    for pattern, ended in (("FSD", 20), ("FSDF", 30), ("FFSD", 20), ("FSD", None), ("SD", 10)):
        ctx = FakeCtx(window_start=None if ended is None else NOW - ended)
        assert b(pattern, ctx=ctx, history="") == NOT_MET, (pattern, ended)
        # the same last ticks on a long history: the same answer
        assert b(pattern, ctx=FakeCtx(window_start=ctx.window)) == NOT_MET, (pattern, ended)
    # a short history that does hold half the full window still fires
    assert b("SDS", history="") == MET
    # a short history that could still reach it through unknown ticks is not proven
    assert b("SUD", history="") == NOT_CHECKED


def test_the_window_starts_after_the_hold_off_ended():
    """H1: boot ticks (down) before the hold-off ended are not in the window. After it, a page
    that is slow and not failing is A's, not B's."""
    boot_then_slow = "DDDSSS"
    ended = FakeCtx(window_start=NOW - 30)
    assert b(boot_then_slow, ctx=ended) == NOT_MET
    assert ended.asked.count("SlowResponses") >= 1
    # the same ticks with no hold-off window read as a mixed page
    assert b(boot_then_slow) == MET


def test_the_servicedown_window_is_asked_for_too():
    ctx = FakeCtx()
    b("SDSDSD", ctx=ctx)
    assert "ServiceDown" in ctx.asked and "SlowResponses" in ctx.asked


def test_for_s_zero_leaves_no_window_and_b_stays_out():
    assert b("SDSDSD", for_s=0) == NOT_MET
    assert b("D", for_s=0) == NOT_MET
    assert b("S", for_s=0) == NOT_MET


def test_a_hold_off_that_ended_at_the_newest_tick_leaves_no_window():
    assert b("SDSDSD", ctx=FakeCtx(window_start=NOW)) == NOT_MET


def test_a_for_s_shorter_than_a_tick_reads_the_newest_tick_only():
    assert b("SDSDSD", for_s=5) == NOT_MET  # one tick can be slow or down, not both


# ---- the slow tick (strictly above above_s) -------------------------------------------------

def test_a_tick_is_slow_only_strictly_above_above_s():
    # latency exactly at 2.0 is not slow; 2.0 + a hair is
    at = ticks("SDSDSD", slow=2.0)
    assert slow_b(target(), at, FakeCtx(), NOW) == NOT_MET
    over = ticks("SDSDSD", slow=2.0001)
    assert slow_b(target(), over, FakeCtx(), NOW) == MET


def test_above_s_setting_moves_the_line():
    assert b("SDSDSD", above_s=3.5) == NOT_MET   # 3.0 is no longer slow
    assert b("SDSDSD", above_s=2.9) == MET
    assert b("SDSDSD", above_s=0.2) == MET and b("FDFDFD", above_s=0.2) == MET


def test_the_tick_must_be_slow_and_the_tick_must_be_down():
    assert b("SSSSSS") == NOT_MET   # no down tick
    assert b("DDDDDF") == NOT_MET   # no slow tick (and ServiceDown's besides)
    assert b("SSSSSD") == MET       # one of each, the rest slow
    assert b("SDDDDD") == NOT_MET   # ServiceDown A is MET here


# ---- not_checked ----------------------------------------------------------------------------

def test_unknown_ticks_are_never_proof_either_way():
    # one slow, one down, four blind: could be MET or NOT_MET, so not_checked
    assert b("SDUUUU") == NOT_CHECKED
    assert b("UUUUSD") == NOT_CHECKED
    # a tick with no sample at all is the same
    assert b("SDMMMM") == NOT_CHECKED
    # unknown ticks that could still bring the bad ticks to half: not proven either way
    assert b("SDFFUU") == NOT_CHECKED   # 2 bad + 2 unknown = 4 >= 3
    assert b("SDFFFU") == NOT_CHECKED   # 2 bad + 1 unknown = 3 >= 3
    # not even all the unknown ticks as bad ones reach half: NOT_MET is proven
    assert b("SFFFUF") == NOT_MET       # 1 bad + 1 unknown = 2 < 3


def test_r2_l1_a_skipped_tick_is_not_read_as_the_tick_before_it():
    """`value_at` answers the last sample within two polls, so a missing tick would re-read the
    one before it: a sample counts for a tick only when stamped exactly at it."""
    assert b("SDMFFF") == NOT_CHECKED


def test_the_newest_tick_must_be_proven():
    assert b("SDSDSU") == NOT_CHECKED
    assert b("SDSDSM") == NOT_CHECKED
    assert b("SDSDSD") == MET


def test_a_blind_window_cannot_fire():
    assert b("UUUUUU") == NOT_CHECKED
    assert b("MMMMMM") == NOT_CHECKED


def test_enough_proven_bad_ticks_fire_even_with_unknown_ones_in_the_window():
    assert b("SDSUFF") == MET           # 3 bad of 6, one unknown elsewhere
    assert b("SDUSUS") == MET           # 3 bad, 2 unknown


def test_a_read_through_down_sample_is_not_a_down_tick():
    view = ticks("SSSSSS")
    for t in (NOW - 55, NOW - 35, NOW - 15):
        view.read_through(t, "web.up", 0)
    assert slow_b(target(), view, FakeCtx(), NOW) == NOT_MET


# ---- ServiceDown's 120 s count is read with the same eyes ----------------------------------

def test_fewer_than_six_of_twelve_ticks_down():
    # exact boundary through a window that holds all 12: 5 down is allowed, 6 is not
    five = "FSDSDSDSDSDS"   # 5 D
    six = "SDSDSDSDSDSD"    # 6 D, the newest tick down
    assert b(five, for_s=120) == MET
    assert b(six, for_s=120) == NOT_MET


def test_the_120_s_count_is_ServiceDowns_own_whatever_its_hold_off_window_says():
    """Six down ticks in the last 120 s keep B out even when ServiceDown's own window (cut by
    a hold-off) no longer shows them: the count over 120 s is read as the table gives it."""
    six_old = "DSDSDSDSDSDS"   # 6 down ticks in the 12; ServiceDown's cut window shows only the newest
    only_sd_cut = FakeCtx(window_start=lambda rule: NOW - 30 if rule == "ServiceDown" else None)
    assert b(six_old, ctx=only_sd_cut, for_s=120) == NOT_MET
    five_old = "SSDSDSDSDSDS"   # 5 down ticks
    assert b(five_old, ctx=only_sd_cut, for_s=120) == MET
    # and apart from the B window: at the default for_s 60 (6 ticks) the 120 s count still counts
    assert b(six_old, ctx=only_sd_cut) == NOT_MET
    assert b(five_old, ctx=only_sd_cut) == MET


def test_l2_a_down_tick_that_carries_a_latency_counts_once():
    """No probe makes `up 0` with a latency today; if one did, the tick is down, not also slow."""
    view = FakeView()
    word, t = LONG + "FFFXFX", NOW - POLL * (len(LONG) + 5)
    for ch in word:
        if ch == "X":
            view.tick(t, {"web.up": 0, "web.latency_s": 3.0})
        else:
            up, lat = _SAMPLE[ch]
            view.tick(t, {"web.up": up, "web.latency_s": lat})
        t += POLL
    assert slow_b(target(), view, FakeCtx(), NOW) == NOT_MET   # 2 bad ticks of 6
    # three such ticks are three down ticks: half the window, but no slow tick at all
    view2 = FakeView()
    t = NOW - POLL * (len(LONG) + 5)
    for ch in LONG + "FFFXXX":
        up, lat = (0, 3.0) if ch == "X" else _SAMPLE[ch]
        view2.tick(t, {"web.up": up, "web.latency_s": lat})
        t += POLL
    assert slow_b(target(), view2, FakeCtx(), NOW) == NOT_MET


def test_down_ticks_with_unknown_ticks_are_not_proven_below_six():
    # 5 proven down ticks and one unknown tick of the 12: the unknown one could be the sixth
    assert b("SDSDSDSDSDUS", for_s=120) == NOT_CHECKED


# ---- the guards the contract does allow -----------------------------------------------------

def test_a_target_of_another_rule_is_refused_by_name():
    with pytest.raises(ValueError, match="slow_b judges SlowResponses targets, got 'ServiceDown'"):
        slow_b(FakeTarget(rule="ServiceDown"), ticks("SDSDSD"), FakeCtx(), NOW)


def test_a_target_with_no_service_is_refused_by_name():
    with pytest.raises(ValueError, match="SlowResponses needs a service"):
        slow_b(FakeTarget(service=None), ticks("SDSDSD"), FakeCtx(), NOW)


@pytest.mark.parametrize("bad", [None, True, float("nan"), "2"])
def test_a_setting_that_is_not_a_number_is_refused_by_name(bad):
    with pytest.raises(ValueError, match="SlowResponses setting 'above_s' must be a number"):
        slow_b(target(above_s=bad), ticks("SDSDSD"), FakeCtx(), NOW)
    with pytest.raises(ValueError, match="SlowResponses setting 'for_s' must be a number"):
        slow_b(target(for_s=bad), ticks("SDSDSD"), FakeCtx(), NOW)


@pytest.mark.parametrize("bad", [True, float("inf"), "20"])
def test_a_down_for_s_that_is_not_a_number_is_refused_by_name(bad):
    with pytest.raises(ValueError, match="down_for_s must be a number"):
        slow_b(target(), ticks("SDSDSD"), FakeCtx(), NOW, down_for_s=bad)


def test_the_answer_is_always_one_of_the_three():
    for pattern in ("SDSDSD", "SSSSSS", "UUUUUU", "SDUUUU", "FDFDFD", "SSSDDD", ""):
        assert b(pattern) in (MET, NOT_MET, NOT_CHECKED)


# ---- every number is the committed table's --------------------------------------------------

REPO = Path(__file__).resolve().parents[2]
DEFAULTS_COMMIT = "8fc206a"


def defaults_table() -> dict:
    """`evals/p5-defaults.json` from the working tree, else from the commit that added it."""
    path = REPO / "evals" / "p5-defaults.json"
    if path.is_file():
        return json.loads(path.read_text(encoding="utf-8"))
    out = subprocess.run(["git", "show", f"{DEFAULTS_COMMIT}:evals/p5-defaults.json"],
                         cwd=REPO, capture_output=True, check=True)
    return json.loads(out.stdout.decode("utf-8"))


def test_the_table_hashes_to_its_own_sha256():
    t = defaults_table()
    body = json.dumps({"rules": t["rules"], "service_keys": t["service_keys"]},
                      sort_keys=True, separators=(",", ":")).encode("utf-8")
    assert hashlib.sha256(body).hexdigest() == t["sha256"] == \
        "39b65e1131950385b255e199529f870dce1c7efd2a6faa852432de5b2ba8ca65"


def test_every_number_slow_b_uses_is_the_tables():
    rules = defaults_table()["rules"]
    slow, down = rules["SlowResponses"], rules["ServiceDown"]
    assert slow_mixed.B_MIN_FRACTION == slow["fixed"]["b_min_fraction"]
    assert slow["fixed"]["b_needs_slow_tick"] is True and slow["fixed"]["b_needs_down_tick"] is True
    # the ServiceDown numbers it borrows come from triggers' FIXED, which the table pins
    assert triggers.FIXED["ServiceDown"]["b_window_s"] == down["fixed"]["b_window_s"]
    assert triggers.FIXED["ServiceDown"]["b_min_down"] == down["fixed"]["b_min_down"]
    assert triggers.DEFAULTS["ServiceDown"]["for_s"] == down["settings"]["for_s"]["default"]
    assert triggers.DEFAULTS["SlowResponses"] == {k: v["default"] for k, v in slow["settings"].items()}
