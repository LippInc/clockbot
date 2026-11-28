"""Tests for clockbot/watch/triggers.py: every rule's fire and clear test, on both sides of each
number, against a fake view built to the map's section 4.7.

The fake view keeps its samples in the real `Rings` (so `held` is the product's own proof) and
adds `count`, `value_at` and `tick_times` as section 4.7 defines them: ticks fall every 10 s,
`count` sees tick samples only, `value_at` answers the last tick sample at or before `t`, at
most two poll periods old.

Each known-bad named in the lane's brief is a test that goes red when the guard it names is
removed (shown in the lane return note).
"""
from __future__ import annotations

import hashlib
import json
import operator
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from clockbot.readings import MET, NOT_MET, Rings, not_checked, ok
from clockbot.watch import triggers
from clockbot.watch.triggers import clear, fire

NOT_CHECKED = "not_checked"
POLL = 10.0
NOW = 100000.0
B_TICKS = triggers.FIXED["ServiceDown"]["b_ticks"]  # ticks in a full trigger B window
MISSING = object()  # a tick that carries no sample for this reading

_OPS = {"==": operator.eq, "!=": operator.ne, "<": operator.lt, "<=": operator.le,
        ">": operator.gt, ">=": operator.ge}


# ---- fakes (section 4.7) --------------------------------------------------------------------

class FakeView:
    def __init__(self):
        self.rings = Rings(keep_s=900.0)
        self.schedule: list[float] = []
        self.tick_samples: dict[str, dict[float, object]] = {}

    def tick(self, t: float, readings: dict) -> None:
        """One scheduled tick at `t`: a number is an ok sample, None is not_checked, MISSING is
        no sample at all."""
        self.schedule.append(t)
        for name, v in readings.items():
            if v is MISSING:
                continue
            sample = not_checked(name, "probe", "x", t) if v is None else ok(name, v, "runtime", t)
            self.rings.append(sample)
            self.tick_samples.setdefault(name, {})[t] = sample

    def read_through(self, t: float, name: str, v: float) -> None:
        """A sample taken between ticks: it enters `held`, never `count`."""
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


@dataclass
class FakeTarget:
    rule: str
    target: str = "web"
    service: str | None = "web"
    settings: dict = field(default_factory=dict)
    health: bool = True
    lines: tuple = ()


@dataclass(frozen=True)
class Line:
    reading: str
    op: str
    value: float
    for_s: int = 0  # an impact line's own for_s (schema `Condition`); 0 = the owner wrote none


class FakeCtx:
    def __init__(self, tracker=0, window_start=None, not_met_since=None):
        self.tracker = tracker
        self.window = window_start
        self.since = not_met_since
        self.since_asked: list[tuple[str, str]] = []

    def window_start(self, rule):
        return self.window

    def starts_10m(self, t):
        return self.tracker(t) if callable(self.tracker) else self.tracker

    def not_met_since(self, rule, target):
        self.since_asked.append((rule, target))
        return self.since


def seed(view: FakeView, secs: int, series: dict, now: float = NOW) -> FakeView:
    """Ticks from `now - secs` to `now` every 10 s; each series value is a number, None,
    MISSING or a function of the tick time."""
    t = now - secs
    while t <= now:
        view.tick(t, {name: (f(t) if callable(f) else f) for name, f in series.items()})
        t += POLL
    return view


def const(name, value, secs=900, now=NOW):
    return seed(FakeView(), secs, {name: value}, now)


def tgt(rule, **kw):
    return FakeTarget(rule=rule, **kw)


# ---- the test double itself -----------------------------------------------------------------

def test_fake_view_count_ignores_read_through_and_value_at_is_the_tick_sample():
    v = seed(FakeView(), 60, {"web.up": 1})
    v.read_through(NOW - 5, "web.up", 0)
    assert v.count("web.up", "==", 0, NOW - 60, NOW) == (0, 6)
    assert v.count("web.up", "==", 1, NOW - 60, NOW) == (6, 6)
    assert v.value_at("web.up", NOW - 5).at == NOW - 10
    assert v.value_at("web.up", NOW + 30) is None  # older than two polls


# ---- R1 ServiceDown -------------------------------------------------------------------------

def down_for(secs_down, name="web.up", total=300):
    """Up, then down for the last `secs_down` seconds (ticks every 10 s)."""
    return seed(FakeView(), total, {name: lambda t: 0 if t > NOW - secs_down - 1 else 1})


def test_r1_trigger_a_needs_the_whole_for_s():
    sd = tgt("ServiceDown")
    assert fire(sd, down_for(20), FakeCtx(), NOW) == MET      # 3 down ticks = 20 s held
    assert fire(sd, down_for(10), FakeCtx(), NOW) == NOT_MET  # 2 down ticks: not yet
    assert fire(tgt("ServiceDown", settings={"for_s": 40}), down_for(30), FakeCtx(), NOW) == NOT_MET
    assert fire(tgt("ServiceDown", settings={"for_s": 40}), down_for(40), FakeCtx(), NOW) == MET


def test_r1_a_service_with_no_health_reads_running():
    sd = tgt("ServiceDown", health=False)
    assert fire(sd, down_for(20, name="web.running"), FakeCtx(), NOW) == MET
    assert fire(sd, down_for(20, name="web.up"), FakeCtx(), NOW) == NOT_CHECKED  # wrong reading


def flapping(down_ticks, total_ticks=B_TICKS):
    """`down_ticks` of the last `total_ticks` ticks down, spread so no 3 are in a row."""
    pattern = {6: [1, 0] * 6, 5: [1, 0, 1, 0, 1, 0, 1, 0, 1, 0, 1, 1]}[down_ticks]
    assert len(pattern) == total_ticks
    v = FakeView()
    ticks = [NOW - 10 * i for i in range(total_ticks - 1, -1, -1)]
    # a long good history first, so trigger A has nothing to hold
    for t in range(int(NOW) - 300, int(ticks[0]), 10):
        v.tick(float(t), {"web.up": 1})
    for t, up in zip(ticks, pattern):
        v.tick(t, {"web.up": up})
    return v


def test_r1_trigger_b_six_of_twelve_fires_a_flapper_and_five_does_not():
    sd = tgt("ServiceDown")
    assert fire(sd, flapping(6), FakeCtx(), NOW) == MET
    assert fire(sd, flapping(5), FakeCtx(), NOW) == NOT_MET


def test_r1_known_bad_one_checked_down_tick_out_of_one_does_not_fire_b():
    # the hold-off ended one tick ago (a good probe at NOW - 10), and this tick reads down:
    # B's window holds one tick, 1 of 1 down. A fraction rule would fire; the count of 6 must not.
    v = seed(FakeView(), 300, {"web.up": lambda t: 0 if t == NOW else 1})
    assert fire(tgt("ServiceDown"), v, FakeCtx(window_start=NOW - 10), NOW) == NOT_MET


def test_r1_known_bad_a_75_second_boot_window_does_not_fire_b():
    boot_start = NOW - 120
    v = seed(FakeView(), 300, {"web.up": lambda t: 0 if boot_start <= t < boot_start + 75 else 1})
    first_good = boot_start + 80
    assert fire(tgt("ServiceDown"), v, FakeCtx(window_start=first_good), NOW) == NOT_MET
    # without the hold-off end the boot's down ticks are inside the window: 7 of 12
    assert v.count("web.up", "==", 0, NOW - 120, NOW)[0] >= 6


def test_r1_the_b_window_cannot_start_before_the_hold_off_end_even_when_older_samples_are_down():
    v = seed(FakeView(), 300, {"web.up": lambda t: 0 if t < NOW - 30 else 1})
    assert fire(tgt("ServiceDown"), v, FakeCtx(window_start=NOW - 30), NOW) == NOT_MET


def test_r1_b_counts_tick_samples_only():
    # five down ticks of twelve, with a down read-through sample between every pair of ticks
    pattern = [1, 0, 1, 0, 1, 0, 1, 0, 1, 0, 1, 1]
    v = FakeView()
    for t in range(int(NOW) - 300, int(NOW) - 110, 10):
        v.tick(float(t), {"web.up": 1})
    for i, up in enumerate(pattern):
        t = NOW - 10 * (11 - i)
        v.tick(t, {"web.up": up})
        if i < 11:
            v.read_through(t + 5, "web.up", 0)
    assert v.count("web.up", "==", 0, NOW - 120, NOW) == (5, B_TICKS)
    assert fire(tgt("ServiceDown"), v, FakeCtx(), NOW) == NOT_MET


def test_r1_not_checked_ticks_are_not_down_ticks():
    sd = tgt("ServiceDown")
    blind = seed(FakeView(), 300, {"web.up": None})
    assert fire(sd, blind, FakeCtx(), NOW) == NOT_CHECKED
    # 4 down + 1 unknown + 7 up: even all unknown cannot make 6 -> proven NOT_MET
    pattern = [1, 0, 1, 0, 1, 0, None, 1, 0, 1, 1, 1]
    v = FakeView()
    for i, up in enumerate(pattern):
        v.tick(NOW - 10 * (11 - i), {"web.up": up})
    assert fire(sd, v, FakeCtx(), NOW) == NOT_MET
    # 5 down + 2 unknown: the unknown could be down -> not_checked, never MET
    pattern = [1, 0, 1, 0, None, 0, None, 1, 0, 1, 0, 1]
    v = FakeView()
    for i, up in enumerate(pattern):
        v.tick(NOW - 10 * (11 - i), {"web.up": up})
    assert fire(sd, v, FakeCtx(), NOW) == NOT_CHECKED


def test_r1_clear_needs_60_seconds_up():
    sd = tgt("ServiceDown")
    assert clear(sd, seed(FakeView(), 300, {"web.up": 1}), FakeCtx(), NOW) == MET
    five_up = seed(FakeView(), 300, {"web.up": lambda t: 1 if t > NOW - 55 else 0})
    assert clear(sd, five_up, FakeCtx(), NOW) == NOT_MET
    assert clear(sd, seed(FakeView(), 300, {"web.up": None}), FakeCtx(), NOW) == NOT_CHECKED
    assert clear(sd, seed(FakeView(), 50, {"web.up": 1}), FakeCtx(), NOW) == NOT_CHECKED


# ---- R2 SlowResponses (trigger A) -----------------------------------------------------------

def test_r2_slow_fires_above_the_limit_over_the_whole_for_s_and_not_at_the_limit():
    sr = tgt("SlowResponses")
    assert fire(sr, const("web.latency_s", 2.5), FakeCtx(), NOW) == MET
    assert fire(sr, const("web.latency_s", 2.0), FakeCtx(), NOW) == NOT_MET  # `>`, not `>=`
    assert fire(sr, const("web.latency_s", 2.5, secs=50), FakeCtx(), NOW) == NOT_CHECKED
    assert fire(tgt("SlowResponses", settings={"above_s": 3.0}),
                const("web.latency_s", 2.5), FakeCtx(), NOW) == NOT_MET
    assert fire(tgt("SlowResponses", settings={"for_s": 120}),
                const("web.latency_s", 2.5, secs=100), FakeCtx(), NOW) == NOT_CHECKED
    one_fast = seed(FakeView(), 300, {"web.latency_s": lambda t: 0.1 if t == NOW - 30 else 2.5})
    assert fire(sr, one_fast, FakeCtx(), NOW) == NOT_MET


def test_r2_slow_clears_at_three_quarters_of_the_limit_held_60_seconds():
    sr = tgt("SlowResponses")
    assert clear(sr, const("web.latency_s", 1.5), FakeCtx(), NOW) == MET
    assert clear(sr, const("web.latency_s", 1.6), FakeCtx(), NOW) == NOT_MET
    assert clear(tgt("SlowResponses", settings={"above_s": 4.0}),
                 const("web.latency_s", 3.0), FakeCtx(), NOW) == MET
    # a timed-out tick inside the window cannot clear
    timed_out = seed(FakeView(), 300, {"web.latency_s": lambda t: None if t == NOW - 30 else 0.5})
    assert clear(sr, timed_out, FakeCtx(), NOW) == NOT_CHECKED


# ---- R3 CustomerCheckFailing ----------------------------------------------------------------

@pytest.mark.parametrize("op", ["==", "!=", "<", "<=", ">", ">="])
@pytest.mark.parametrize("delta", [-0.1, 0.0, 0.1])
def test_r3_a_line_fires_exactly_when_its_opposite_holds(op, delta):
    value = 0.5
    sample = value + delta
    line = Line("api.ok", op, value)
    v = const("api.ok", sample)
    passes = _OPS[op](sample, value)
    target = tgt("CustomerCheckFailing", target="app", service=None, lines=(line,))
    assert fire(target, v, FakeCtx(), NOW) == (NOT_MET if passes else MET)
    assert clear(target, v, FakeCtx(), NOW) == (MET if passes else NOT_MET)


def test_r3_any_failing_line_fires_and_every_line_must_hold_to_clear():
    lines = (Line("api.ok", ">=", 1), Line("api.p95", "<", 0.8))
    target = tgt("CustomerCheckFailing", target="app", service=None, lines=lines)
    v = seed(FakeView(), 300, {"api.ok": 1, "api.p95": 1.2})
    assert fire(target, v, FakeCtx(), NOW) == MET
    assert clear(target, v, FakeCtx(), NOW) == NOT_MET
    fine = seed(FakeView(), 300, {"api.ok": 1, "api.p95": 0.3})
    assert fire(target, fine, FakeCtx(), NOW) == NOT_MET
    assert clear(target, fine, FakeCtx(), NOW) == MET


def test_r3_an_unknown_line_neither_fires_nor_clears():
    lines = (Line("api.ok", ">=", 1), Line("api.p95", "<", 0.8))
    target = tgt("CustomerCheckFailing", target="app", service=None, lines=lines)
    v = seed(FakeView(), 300, {"api.ok": 1, "api.p95": None})
    assert fire(target, v, FakeCtx(), NOW) == NOT_CHECKED
    assert clear(target, v, FakeCtx(), NOW) == NOT_CHECKED


def test_r3_for_s_and_an_operator_outside_the_six_is_refused_by_name():
    target = tgt("CustomerCheckFailing", target="app", service=None,
                 lines=(Line("api.ok", ">=", 1),), settings={"for_s": 120})
    assert fire(target, const("api.ok", 0, secs=100), FakeCtx(), NOW) == NOT_CHECKED
    assert fire(target, const("api.ok", 0, secs=130), FakeCtx(), NOW) == MET
    bad = tgt("CustomerCheckFailing", target="app", service=None, lines=(Line("api.ok", "~", 1),))
    with pytest.raises(ValueError, match="'~'.*==, !=, <, >=, <=, >"):
        fire(bad, const("api.ok", 0), FakeCtx(), NOW)


# ---- R4 CrashLooping ------------------------------------------------------------------------

def test_r4_the_larger_of_driver_and_tracker_counts():
    cl = tgt("CrashLooping")
    two = const("web.starts_10m", 2)
    assert fire(cl, two, FakeCtx(tracker=2), NOW) == NOT_MET
    assert fire(cl, two, FakeCtx(tracker=3), NOW) == MET           # the tracker wins
    assert fire(cl, const("web.starts_10m", 3), FakeCtx(tracker=0), NOW) == MET  # the driver wins
    assert fire(tgt("CrashLooping", settings={"starts": 5}),
                const("web.starts_10m", 4), FakeCtx(tracker=4), NOW) == NOT_MET


def test_r4_known_bad_driver_not_checked_with_tracker_3_still_fires():
    cl = tgt("CrashLooping")
    unknown = const("web.starts_10m", None)
    assert fire(cl, unknown, FakeCtx(tracker=3), NOW) == MET
    assert fire(cl, unknown, FakeCtx(tracker=2), NOW) == NOT_CHECKED  # a lower bound cannot say "below"
    assert fire(cl, FakeView(), FakeCtx(tracker=3), NOW) == MET        # no sample at all
    stale = const("web.starts_10m", 0, secs=100, now=NOW - 60)         # older than two polls
    assert fire(cl, stale, FakeCtx(tracker=2), NOW) == NOT_CHECKED


def test_r4_is_never_held_off():
    cl = tgt("CrashLooping")
    assert fire(cl, const("web.starts_10m", 3), FakeCtx(window_start=NOW + 999), NOW) == MET


def test_r4_clear_needs_both_counts_known_and_below_for_60_seconds():
    cl = tgt("CrashLooping")
    low = const("web.starts_10m", 1)
    assert clear(cl, low, FakeCtx(tracker=1), NOW) == MET
    assert clear(cl, low, FakeCtx(tracker=lambda t: 3 if t == NOW - 30 else 1), NOW) == NOT_MET
    assert clear(cl, const("web.starts_10m", None), FakeCtx(tracker=0), NOW) == NOT_CHECKED
    spike = seed(FakeView(), 300, {"web.starts_10m": lambda t: 3 if t == NOW - 50 else 1})
    assert clear(cl, spike, FakeCtx(tracker=0), NOW) == NOT_MET
    assert clear(cl, const("web.starts_10m", 1, secs=50), FakeCtx(tracker=0), NOW) == NOT_CHECKED
    assert clear(cl, const("web.starts_10m", 2), FakeCtx(tracker=0), NOW) == MET
    assert clear(tgt("CrashLooping", settings={"starts": 2}),
                 const("web.starts_10m", 2), FakeCtx(tracker=0), NOW) == NOT_MET


# ---- R5 MemoryHigh --------------------------------------------------------------------------

def ramp(start, end, secs=600, total=900, name="web.memory_ratio"):
    """Flat at `start` until `secs` ago, then a straight line to `end` now."""
    def f(t):
        if t <= NOW - secs:
            return start
        return start + (end - start) * (t - (NOW - secs)) / secs
    return seed(FakeView(), total, {name: f})


def test_r5_known_bad_a_flat_0_93_is_not_met_but_a_plain_threshold_would_fire():
    mh = tgt("MemoryHigh")
    flat = const("web.memory_ratio", 0.93)
    assert fire(mh, flat, FakeCtx(), NOW) == NOT_MET
    assert flat.held("web.memory_ratio", ">=", 0.90, 120, NOW) == MET  # the plain threshold


def test_r5_rising_to_93_is_met_and_the_rise_has_a_floor_of_0_02():
    mh = tgt("MemoryHigh")
    assert fire(mh, ramp(0.90, 0.93), FakeCtx(), NOW) == MET
    assert fire(mh, ramp(0.91, 0.93), FakeCtx(), NOW) == MET        # rise exactly 0.02
    assert fire(mh, ramp(0.912, 0.93), FakeCtx(), NOW) == NOT_MET   # rise 0.018


def test_r5_the_ceiling_0_97_fires_a_flat_series():
    mh = tgt("MemoryHigh")
    assert fire(mh, const("web.memory_ratio", 0.97), FakeCtx(), NOW) == MET
    assert fire(mh, const("web.memory_ratio", 0.969), FakeCtx(), NOW) == NOT_MET
    assert fire(mh, const("web.memory_ratio", 0.97, secs=100), FakeCtx(), NOW) == NOT_CHECKED
    # 0.97 must hold for the whole for_s
    dip = seed(FakeView(), 900, {"web.memory_ratio": lambda t: 0.5 if t == NOW - 60 else 0.98})
    assert fire(mh, dip, FakeCtx(), NOW) == NOT_MET


def test_r5_settings_move_the_numbers():
    assert fire(tgt("MemoryHigh", settings={"above": 0.95}), ramp(0.90, 0.93),
                FakeCtx(), NOW) == NOT_MET
    assert fire(tgt("MemoryHigh", settings={"above": 0.80}), ramp(0.70, 0.75),
                FakeCtx(), NOW) == NOT_MET   # below `above`
    assert fire(tgt("MemoryHigh", settings={"above": 0.80}), ramp(0.78, 0.82),
                FakeCtx(), NOW) == MET       # 0.80 held over the last 120 s and rising 0.04
    assert fire(tgt("MemoryHigh", settings={"for_s": 0}), ramp(0.90, 0.93), FakeCtx(), NOW) == MET


def test_r5_known_bad_a_missing_rise_sample_cannot_fire():
    mh = tgt("MemoryHigh")
    short = const("web.memory_ratio", 0.93, secs=300)  # nothing 600 s ago
    assert fire(mh, short, FakeCtx(), NOW) == NOT_CHECKED


def test_r5_clears_below_above_minus_0_10_held_120_seconds():
    mh = tgt("MemoryHigh")
    assert clear(mh, const("web.memory_ratio", 0.79), FakeCtx(), NOW) == MET
    assert clear(mh, const("web.memory_ratio", 0.80), FakeCtx(), NOW) == NOT_MET
    assert clear(mh, const("web.memory_ratio", 0.79, secs=100), FakeCtx(), NOW) == NOT_CHECKED
    assert clear(tgt("MemoryHigh", settings={"above": 0.95}),
                 const("web.memory_ratio", 0.84), FakeCtx(), NOW) == MET


def test_r5_a_service_that_settles_high_and_flat_clears_after_600_seconds():
    mh = tgt("MemoryHigh")
    flat = const("web.memory_ratio", 0.93)
    assert clear(mh, flat, FakeCtx(not_met_since=NOW - 600), NOW) == MET
    assert clear(mh, flat, FakeCtx(not_met_since=NOW - 590), NOW) == NOT_MET
    assert clear(mh, flat, FakeCtx(not_met_since=None), NOW) == NOT_MET


def test_r5_known_bad_the_flat_clear_needs_the_fire_test_to_read_not_met_now():
    mh = tgt("MemoryHigh")
    rising = ramp(0.90, 0.93)  # the fire test reads MET now
    assert fire(mh, rising, FakeCtx(), NOW) == MET
    assert clear(mh, rising, FakeCtx(not_met_since=NOW - 900), NOW) == NOT_MET
    # not_checked now (no sample 600 s ago) cannot clear either
    short = const("web.memory_ratio", 0.93, secs=300)
    assert clear(mh, short, FakeCtx(not_met_since=NOW - 900), NOW) == NOT_CHECKED


# ---- R6 DiskFilling -------------------------------------------------------------------------

DISK = "disk./var/log/notes.used_ratio"


def test_r6_fires_at_the_limit_held_for_s_and_not_below():
    df = tgt("DiskFilling", target="disk:/var/log/notes", service=None)
    assert fire(df, const(DISK, 0.90), FakeCtx(), NOW) == MET
    assert fire(df, const(DISK, 0.899), FakeCtx(), NOW) == NOT_MET
    assert fire(df, const(DISK, 0.95, secs=50), FakeCtx(), NOW) == NOT_CHECKED
    assert fire(tgt("DiskFilling", target="disk:/var/log/notes", service=None,
                    settings={"above": 0.8}), const(DISK, 0.85), FakeCtx(), NOW) == MET
    assert fire(tgt("DiskFilling", target="disk:/var/log/notes", service=None,
                    settings={"for_s": 120}), const(DISK, 0.95, secs=100), FakeCtx(), NOW) == NOT_CHECKED


def test_r6_clears_5_points_below_held_300_seconds():
    df = tgt("DiskFilling", target="disk:/var/log/notes", service=None)
    assert clear(df, const(DISK, 0.849), FakeCtx(), NOW) == MET
    assert clear(df, const(DISK, 0.85), FakeCtx(), NOW) == NOT_MET
    assert clear(df, const(DISK, 0.5, secs=240), FakeCtx(), NOW) == NOT_CHECKED
    saw = seed(FakeView(), 600, {DISK: lambda t: 0.9 if t == NOW - 100 else 0.5})
    assert clear(df, saw, FakeCtx(), NOW) == NOT_MET


def test_r6_a_target_that_is_not_a_disk_is_refused_by_name():
    with pytest.raises(ValueError, match="DiskFilling needs a `disk:<path>` target, got 'web'"):
        fire(tgt("DiskFilling", target="web"), FakeView(), FakeCtx(), NOW)


def test_r7_is_refused_and_names_the_forecast_module():
    with pytest.raises(ValueError, match="clockbot.watch.forecast"):
        fire(tgt("DiskFillingSoon", target="disk:/"), FakeView(), FakeCtx(), NOW)
    with pytest.raises(ValueError, match="clockbot.watch.forecast"):
        clear(tgt("DiskFillingSoon", target="disk:/"), FakeView(), FakeCtx(), NOW)


def test_an_unknown_rule_is_refused_and_lists_the_rules():
    with pytest.raises(ValueError, match="'Nope'.*ServiceDown"):
        fire(tgt("Nope"), FakeView(), FakeCtx(), NOW)


# ---- R8 OutOfMemory -------------------------------------------------------------------------

def test_r8_fires_on_oom_1_at_the_newest_tick_only():
    oom = tgt("OutOfMemory")
    assert fire(oom, const("web.oom", 1, secs=10), FakeCtx(), NOW) == MET
    assert fire(oom, const("web.oom", 0), FakeCtx(), NOW) == NOT_MET
    assert fire(oom, const("web.oom", None), FakeCtx(), NOW) == NOT_CHECKED
    assert fire(oom, FakeView(), FakeCtx(), NOW) == NOT_CHECKED
    assert fire(oom, const("web.oom", 1, secs=30, now=NOW - 60), FakeCtx(), NOW) == NOT_CHECKED
    assert fire(oom, const("web.oom", 1), FakeCtx(window_start=NOW + 999), NOW) == MET  # no hold-off


def test_r8_clears_after_600_seconds_of_zero():
    oom = tgt("OutOfMemory")
    assert clear(oom, const("web.oom", 0), FakeCtx(), NOW) == MET
    assert clear(oom, const("web.oom", 0, secs=590), FakeCtx(), NOW) == NOT_CHECKED
    latched = seed(FakeView(), 900, {"web.oom": lambda t: 1 if t == NOW - 300 else 0})
    assert clear(oom, latched, FakeCtx(), NOW) == NOT_MET
    assert clear(oom, const("web.oom", None), FakeCtx(), NOW) == NOT_CHECKED


# ---- S9 WatcherBlind ------------------------------------------------------------------------

def blind_run(ticks_blind, history=900):
    return seed(FakeView(), history, {"clockbot.blind": lambda t: 1 if t > NOW - 10 * ticks_blind else 0})


def test_s9_fires_after_three_blind_ticks_not_two():
    wb = tgt("WatcherBlind", target="app", service=None)
    assert fire(wb, blind_run(3), FakeCtx(), NOW) == MET
    assert fire(wb, blind_run(2), FakeCtx(), NOW) == NOT_MET
    assert fire(wb, const("clockbot.blind", 1, secs=10), FakeCtx(), NOW) == NOT_CHECKED
    assert fire(wb, const("clockbot.blind", None), FakeCtx(), NOW) == NOT_CHECKED


def test_s9_clears_after_60_seconds_not_blind():
    wb = tgt("WatcherBlind", target="app", service=None)
    assert clear(wb, const("clockbot.blind", 0), FakeCtx(), NOW) == MET
    five = seed(FakeView(), 600, {"clockbot.blind": lambda t: 0 if t > NOW - 55 else 1})
    assert clear(wb, five, FakeCtx(), NOW) == NOT_MET
    assert clear(wb, const("clockbot.blind", 0, secs=50), FakeCtx(), NOW) == NOT_CHECKED


# ---- known-bad: a not_checked window fires or clears nothing --------------------------------

SERVICE_READINGS = ["web.up", "web.running", "web.latency_s", "web.starts_10m", "web.memory_ratio",
                    "web.oom", "api.ok", "disk./var/log/notes.used_ratio", "clockbot.blind"]


def all_unknown():
    return seed(FakeView(), 900, {n: None for n in SERVICE_READINGS})


@pytest.mark.parametrize("rule,extra", [
    ("ServiceDown", {}), ("ServiceDown", {"health": False}), ("SlowResponses", {}),
    ("CustomerCheckFailing", {"target": "app", "service": None,
                              "lines": (Line("api.ok", ">=", 1),)}),
    ("CrashLooping", {}), ("MemoryHigh", {}),
    ("DiskFilling", {"target": "disk:/var/log/notes", "service": None}),
    ("OutOfMemory", {}), ("WatcherBlind", {"target": "app", "service": None}),
])
def test_a_window_of_not_checked_samples_fires_and_clears_nothing(rule, extra):
    target = tgt(rule, **extra)
    ctx = FakeCtx(tracker=0, not_met_since=None)
    assert fire(target, all_unknown(), ctx, NOW) == NOT_CHECKED
    assert clear(target, all_unknown(), ctx, NOW) == NOT_CHECKED


@pytest.mark.parametrize("rule,extra", [
    ("ServiceDown", {}), ("SlowResponses", {}), ("CrashLooping", {}), ("MemoryHigh", {}),
    ("OutOfMemory", {}), ("WatcherBlind", {"target": "app", "service": None}),
    ("DiskFilling", {"target": "disk:/var/log/notes", "service": None}),
])
def test_a_window_with_no_samples_fires_and_clears_nothing(rule, extra):
    target = tgt(rule, **extra)
    ctx = FakeCtx(tracker=0)
    assert fire(target, FakeView(), ctx, NOW) in (NOT_CHECKED, NOT_MET)
    assert fire(target, FakeView(), ctx, NOW) != MET
    assert clear(target, FakeView(), ctx, NOW) != MET


# ---- round 2 --------------------------------------------------------------------------------

def test_a_full_trigger_b_window_holds_b_ticks_ticks_at_the_default_poll():
    v = seed(FakeView(), 300, {"web.up": 1})
    assert len(v.tick_times(NOW - triggers.FIXED["ServiceDown"]["b_window_s"], NOW)) == B_TICKS


def test_med1_the_flat_clear_asks_the_ctx_by_rule_and_target():
    ctx = FakeCtx(not_met_since=NOW - 600)
    mh = tgt("MemoryHigh", target="web")
    assert clear(mh, const("web.memory_ratio", 0.93), ctx, NOW) == MET
    assert ctx.since_asked == [("MemoryHigh", "web")]


def test_low1_a_customer_check_with_no_impact_lines_is_refused_by_name():
    target = tgt("CustomerCheckFailing", target="app", service=None, lines=())
    for call in (fire, clear):
        with pytest.raises(ValueError, match="CustomerCheckFailing target 'app' has no impact lines"):
            call(target, const("api.ok", 1), FakeCtx(), NOW)


@pytest.mark.parametrize("bad", [None, True, float("nan"), "60"])
def test_low2_a_setting_that_is_not_a_number_is_refused_by_name(bad):
    target = tgt("MemoryHigh", settings={"for_s": bad})
    with pytest.raises(ValueError, match="MemoryHigh setting 'for_s' must be a number"):
        fire(target, const("web.memory_ratio", 0.93), FakeCtx(), NOW)


@pytest.mark.parametrize("rule", ["ServiceDown", "SlowResponses", "CrashLooping", "MemoryHigh",
                                  "OutOfMemory"])
def test_low2_a_service_rule_with_no_service_is_refused_by_name(rule):
    target = tgt(rule, target="app", service=None)
    for call in (fire, clear):
        with pytest.raises(ValueError, match=f"{rule} needs a service"):
            call(target, const("web.up", 1), FakeCtx(), NOW)


def test_low3_the_crash_clear_asks_the_tracker_at_now_minus_60_but_not_at_now_minus_70():
    cl = tgt("CrashLooping")
    low = const("web.starts_10m", 1)
    assert clear(cl, low, FakeCtx(tracker=lambda t: 3 if t == NOW - 60 else 1), NOW) == NOT_MET
    assert clear(cl, low, FakeCtx(tracker=lambda t: 3 if t == NOW - 70 else 1), NOW) == MET


def test_low4_the_tolerances_are_named_constants():
    assert 0 < triggers.RISE_TOLERANCE < 1e-6
    assert 0 < triggers.WINDOW_EDGE_S < 1.0
    assert triggers.ROUND_PLACES >= 6


def test_low6_a_proven_driver_count_reads_not_met_even_when_no_tick_fell_in_the_last_60_s():
    cl = tgt("CrashLooping")
    v = FakeView()
    for t in range(int(NOW) - 300, int(NOW) + 1, 10):  # samples between ticks only
        v.read_through(float(t), "web.starts_10m", 3)
    assert v.tick_times(NOW - 61, NOW) == []
    assert clear(cl, v, FakeCtx(tracker=0), NOW) == NOT_MET
    calm = FakeView()
    for t in range(int(NOW) - 300, int(NOW) + 1, 10):
        calm.read_through(float(t), "web.starts_10m", 0)
    assert clear(cl, calm, FakeCtx(tracker=0), NOW) == NOT_CHECKED  # nothing proves it either way


def test_low7_an_impact_lines_own_for_s_is_used_when_the_owner_wrote_one():
    own = tgt("CustomerCheckFailing", target="app", service=None,
              lines=(Line("api.ok", ">=", 1, for_s=300),))
    assert fire(own, const("api.ok", 0, secs=200), FakeCtx(), NOW) == NOT_CHECKED  # 300 s not held
    assert fire(own, const("api.ok", 0, secs=310), FakeCtx(), NOW) == MET
    shorter = tgt("CustomerCheckFailing", target="app", service=None,
                  lines=(Line("api.ok", ">=", 1, for_s=30),))
    assert fire(shorter, const("api.ok", 0, secs=40), FakeCtx(), NOW) == MET  # not the rule's 60


def test_low7_a_line_with_no_for_s_of_its_own_uses_the_rules_for_s():
    plain = tgt("CustomerCheckFailing", target="app", service=None,
                lines=(Line("api.ok", ">=", 1),))
    assert fire(plain, const("api.ok", 0, secs=50), FakeCtx(), NOW) == NOT_CHECKED  # rule's 60
    assert fire(plain, const("api.ok", 0, secs=70), FakeCtx(), NOW) == MET
    mixed = tgt("CustomerCheckFailing", target="app", service=None,
                lines=(Line("api.ok", ">=", 1), Line("api.p95", "<", 0.8, for_s=300)))
    v = seed(FakeView(), 100, {"api.ok": 0, "api.p95": 0.1})
    assert fire(mixed, v, FakeCtx(), NOW) == MET  # line 1 fires on the rule's 60 s; line 2 is fine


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


def test_every_default_and_fixed_number_in_triggers_is_the_tables():
    rules = defaults_table()["rules"]
    assert set(triggers.DEFAULTS) == set(rules)
    for rule, spec in rules.items():
        assert triggers.DEFAULTS[rule] == {k: v["default"] for k, v in spec["settings"].items()}, rule
        for key, value in triggers.FIXED.get(rule, {}).items():
            assert spec["fixed"][key] == value, f"{rule}.{key}"
    # the fixed numbers the triggers use are all there (none left to a stray literal)
    assert triggers.FIXED["ServiceDown"]["b_window_s"] == 120
    assert triggers.FIXED["MemoryHigh"]["ceiling"] == 0.97
