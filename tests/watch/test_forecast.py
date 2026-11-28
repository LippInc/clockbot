"""Tests for clockbot/watch/forecast.py: DiskFillingSoon from Clockbot's own minute history.

A tiny fake view answers `value_at(name, t)` for the disk reading from a function of the minute,
with ticks every 10 s (the real poll). `drive` runs `observe`, `fire` and `clear` at every tick
and returns one row per tick. The oracle test recomputes every verdict from the rule's wording
with `statistics.linear_regression`, apart from the product's own arithmetic.

Each known-bad named in the lane's brief is a test that goes red when the guard it names is
removed (shown in the lane return note).
"""
from __future__ import annotations

import hashlib
import json
import math
import random
import statistics
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from clockbot.readings import MET, NOT_MET, ok, not_checked
from clockbot.readings.host import disk_reading_name
from clockbot.watch import forecast, triggers
from clockbot.watch.forecast import Forecast

NOT_CHECKED = "not_checked"
POLL = 10.0
T0 = 100000.0          # the first tick; minute m is T0 + 60 m
DAY = 24 * 60          # minutes


@dataclass
class Target:
    rule: str = "DiskFillingSoon"
    target: str = "disk:/data"
    settings: dict = field(default_factory=dict)


class Feed:
    """The view: `f(minute)` is the disk's used ratio, None for a tick that reads not_checked."""

    def __init__(self, f, path="/data"):
        self.f = f
        self.name = disk_reading_name(path)
        self.asked: list[str] = []

    def value_at(self, name, t):
        self.asked.append(name)
        if name != self.name:
            return None
        u = self.f((t - T0) / 60)
        return not_checked(name, "host", "no answer", t) if u is None else ok(name, u, "host", t)


def ticks(minutes: float):
    t = T0
    while t <= T0 + minutes * 60 + 1e-6:
        yield t
        t += POLL


def drive(f, minutes, settings=None, fc=None, target=None):
    """Observe, fire and clear at every tick for `minutes`; rows are (minute, fire, clear)."""
    fc = fc or Forecast()
    target = target or Target(settings=dict(settings or {}))
    view = Feed(f)
    rows = []
    for t in ticks(minutes):
        fc.observe(target, view, t)
        rows.append(((t - T0) / 60, fc.fire(target, view, None, t), fc.clear(target, view, None, t)))
    return rows, fc, target


def first(rows, which, state=MET):
    i = 1 if which == "fire" else 2
    for row in rows:
        if row[i] == state:
            return row[0]
    return None


def ramp(base, per_hour):
    return lambda m: base + per_hour * m / 60


def burst(base, start_min, minutes=25, per_15_min=0.0375):
    """Flat at `base`, then `minutes` of a rise of `per_15_min` per 15 min, then flat again."""
    def f(m):
        if m < start_min:
            return base
        return base + per_15_min * (min(m - start_min, minutes)) / 15
    return f


# ---- the numbers ----------------------------------------------------------------------------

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


def test_the_table_is_the_committed_one():
    t = defaults_table()
    body = json.dumps({"rules": t["rules"], "service_keys": t["service_keys"]},
                      sort_keys=True, separators=(",", ":")).encode("utf-8")
    assert hashlib.sha256(body).hexdigest() == t["sha256"] == \
        "39b65e1131950385b255e199529f870dce1c7efd2a6faa852432de5b2ba8ca65"


def test_every_number_in_forecast_is_the_tables():
    spec = defaults_table()["rules"]["DiskFillingSoon"]
    assert forecast.FIXED == spec["fixed"]
    assert triggers.DEFAULTS["DiskFillingSoon"] == {k: v["default"] for k, v in spec["settings"].items()}
    assert triggers.DEFAULTS["DiskFillingSoon"] == {"hours": 4, "above": 0.8, "for_s": 3600}


# ---- one sample per minute, at most 6 h -----------------------------------------------------

def test_one_sample_per_minute():
    _, fc, target = drive(ramp(0.5, 0.01), 10)
    samples = fc.samples(target)
    assert [round(t - T0) for t, _ in samples] == [60 * k for k in range(11)]
    assert samples[3][1] == pytest.approx(0.5 + 0.01 * 3 / 60)


def test_a_second_observe_in_the_same_tick_adds_nothing():
    fc, target, view = Forecast(), Target(), Feed(lambda m: 0.5)
    for _ in range(3):
        fc.observe(target, view, T0)
    assert len(fc.samples(target)) == 1


def test_the_history_keeps_at_most_six_hours():
    _, fc, target = drive(ramp(0.1, 0.01), 8 * 60)
    samples = fc.samples(target)
    newest = samples[-1][0]
    assert len(samples) == 361  # 6 h of minutes, both ends
    assert samples[0][0] == pytest.approx(newest - 6 * 3600)


def test_the_view_is_asked_for_the_disk_reading_of_the_target_path():
    view = Feed(lambda m: 0.5, path="/var/lib/data")
    Forecast().observe(Target(target="disk:/var/lib/data"), view, T0)
    assert view.asked == ["disk./var/lib/data.used_ratio"]


# ---- the warm-up comes before the hold ------------------------------------------------------

def test_a_steady_6_percent_an_hour_from_0_81_first_fires_at_warm_up_plus_for_s():
    rows, fc, target = drive(ramp(0.81, 0.06), 300)
    # 60 min of history before a verdict, then 60 min of verdicts held: 120 min
    assert first(rows, "fire") == 120.0
    assert all(r[1] == NOT_CHECKED for r in rows if r[0] < 120)
    assert all(r[1] == MET for r in rows if r[0] >= 120)  # it keeps asserting while it holds
    # at the first fire the disk reads 0.93 and the forecast is about 1.2 h from full
    assert dict((round((t - T0) / 60), u) for t, u in fc.samples(target))[120] == pytest.approx(0.93)


def test_the_first_fire_is_warm_up_plus_for_s_for_other_for_s_too():
    rows, _, _ = drive(ramp(0.81, 0.06), 300, {"for_s": 600})
    assert first(rows, "fire") == 70.0
    rows, _, _ = drive(ramp(0.81, 0.06), 300, {"for_s": 7200})
    assert first(rows, "fire") == 180.0


def test_the_first_verdict_is_not_given_before_60_minutes_of_history():
    # a hold shorter than the warm-up must not let a sample without its own history count
    rows, _, _ = drive(ramp(0.81, 0.06), 59.5, {"for_s": 600})
    assert all(r[1] == NOT_CHECKED for r in rows)


# ---- bursts do not page (M1) ----------------------------------------------------------------

PLAN_NUMBERS = {"hours": 2, "above": 0.70, "for_s": 600}  # the plan's 2 h, 0.70, 10 min hold


@pytest.mark.parametrize("start", [30, 70, 180])
def test_a_25_minute_burst_of_3_75_percent_per_15_minutes_on_a_70_percent_disk_does_not_page(start):
    # the plan's version (a 15 minute slope, full within 2 h, used >= 0.70, held 10 min) pages
    # here; the 6 h history with a 60 minute warm-up does not, even at those same numbers
    rows, _, _ = drive(burst(0.70, start), 500, PLAN_NUMBERS)
    assert first(rows, "fire") is None
    assert all(r[1] != MET for r in rows)


@pytest.mark.parametrize("settings", [{}, {"for_s": 600}])
def test_a_burst_on_a_disk_already_past_above_does_not_page(settings):
    rows, _, _ = drive(burst(0.85, 180), 600, settings)
    assert all(r[1] != MET for r in rows)


def test_the_same_numbers_do_page_a_sustained_rise():
    # not a settings accident: a steady 15 % an hour from 0.70 pages at the plan's numbers
    rows, _, _ = drive(ramp(0.70, 0.15), 300, PLAN_NUMBERS)
    assert first(rows, "fire") == 70.0


# ---- the numbers of the rule ----------------------------------------------------------------

def test_full_in_exactly_hours_fires_and_a_little_more_does_not_yet():
    # 0.5 + 0.1 per hour: hours to full is 5 - m/60 at minute m, exactly 4.0 at minute 60
    f = ramp(0.5, 0.1)
    rows, _, _ = drive(f, 120, {"hours": 4, "above": 0.1, "for_s": 600})
    assert first(rows, "fire") == 70.0   # the sample at minute 60 reads 4.0 and counts
    rows, _, _ = drive(f, 120, {"hours": 3.99, "above": 0.1, "for_s": 600})
    assert first(rows, "fire") == 71.0   # minute 60 reads 4.0 > 3.99; minute 61 reads 3.983


def test_a_steep_fill_below_above_does_not_fire_until_it_is_past_above_for_for_s():
    # 20 % an hour from 0.40: full within 4 h from the start, but the disk is under 0.80 until
    # minute 120, and the hold then needs all of its samples at 0.80 or more
    rows, _, _ = drive(ramp(0.40, 0.20), 300, {"for_s": 600})
    assert all(r[1] != MET for r in rows if r[0] < 130)
    assert first(rows, "fire") == 130.0
    rows, _, _ = drive(ramp(0.40, 0.20), 300, {"for_s": 600, "above": 0.5})
    assert first(rows, "fire") == 70.0


def test_a_flat_or_falling_disk_never_fires_and_clears_after_warm_up_plus_for_s():
    for f in (lambda m: 0.95, ramp(0.95, -0.01)):
        rows, _, _ = drive(f, 300)
        assert first(rows, "fire") is None
        # no verdict before minute 60; from then on a verdict that says "never" is a proof
        assert all(r[1] == NOT_CHECKED for r in rows if r[0] < 60)
        assert all(r[1] == NOT_MET for r in rows if r[0] >= 60)
        assert all(r[2] != MET for r in rows if r[0] < 120)
        assert first(rows, "clear") == 120.0


def test_clear_needs_more_than_twice_hours():
    # 0.5 + 0.1 per hour with hours 1: clear while hours to full (5 - m/60) is above 2,
    # which is every minute before 180; at minute 180 it is exactly 2 and that is not above
    rows, _, _ = drive(ramp(0.5, 0.1), 200, {"hours": 1, "for_s": 600})
    by_minute = {r[0]: r[2] for r in rows}
    assert first(rows, "clear") == 70.0
    assert by_minute[179.5] == MET
    assert by_minute[180.0] == NOT_MET


def test_a_filling_disk_that_stops_filling_clears_past_twice_hours():
    # 6 % an hour to 0.93 at minute 120, then flat: the clear needs 1 h of samples whose
    # 6 h line is flatter than full in 8 h
    f = lambda m: 0.81 + 0.06 * min(m, 120) / 60
    rows, _, _ = drive(f, 12 * 60)
    assert first(rows, "fire") == 120.0
    cleared = first(rows, "clear")
    assert cleared is not None and cleared > 120
    assert all(r[2] != MET for r in rows if r[0] < cleared)
    # once the fill is off the fire test stops holding too
    assert first(rows, "fire", NOT_MET) > 120


# ---- an oracle written from the wording -----------------------------------------------------

def oracle(f, minutes, hours, above, for_s):
    """Fire and clear at every tick, from the rule's wording and `statistics`, over the minute
    samples T0 + 60 k (the series has no holes)."""
    times = [T0 + 60 * k for k in range(int(minutes) + 1)]
    used = [f(k) for k in range(int(minutes) + 1)]

    def h2f(i):
        lo = max(0, i - 360)
        if times[i] - times[lo] < 3600 - 1e-6:
            return None
        slope = statistics.linear_regression([t / 3600 for t in times[lo:i + 1]], used[lo:i + 1]).slope
        return math.inf if slope <= 0 else max(0.0, (1 - used[i]) / slope)

    hs = [h2f(i) for i in range(len(times))]
    out = []
    for t in ticks(minutes):
        idx = [i for i, ti in enumerate(times) if ti <= t + 1e-6]
        start = t - for_s
        cover = [i for i in idx if times[i] <= start + 1e-6]
        if not cover or t - times[idx[-1]] > 300:
            out.append((NOT_CHECKED, NOT_CHECKED))
            continue
        window = [cover[-1]] + [i for i in idx if times[i] > start + 1e-6]

        def held(ok_):
            if any(hs[i] is not None and not ok_(i) for i in window):
                return NOT_MET
            return NOT_CHECKED if any(hs[i] is None for i in window) else MET

        out.append((held(lambda i: used[i] >= above and round(hs[i], 9) <= hours),
                    held(lambda i: round(hs[i], 9) > 2 * hours)))
    return out


def wobbling(seed):
    rng = random.Random(seed)
    noise = [rng.uniform(-0.004, 0.004) for _ in range(DAY)]
    # up, a plateau, a clean-up, then up faster: fires and clears more than once
    def f(m):
        if m < 240:
            base = 0.60 + 0.07 * m / 60
        elif m < 420:
            base = 0.60 + 0.07 * 4
        elif m < 480:
            base = 0.88 - 0.20 * (m - 420) / 60
        else:
            base = 0.68 + 0.14 * (m - 480) / 60
        return base + noise[int(m)]
    return f


@pytest.mark.parametrize("seed", [1, 2, 3])
@pytest.mark.parametrize("settings", [{"for_s": 600}, {"hours": 2, "above": 0.7, "for_s": 900}])
def test_every_verdict_matches_the_oracle(seed, settings):
    f = wobbling(seed)
    rows, _, _ = drive(f, 14 * 60, settings)
    want = oracle(f, 14 * 60, settings.get("hours", 4), settings.get("above", 0.8), settings["for_s"])
    assert [(r[1], r[2]) for r in rows] == want
    # the series is not vacuous: both tests give MET and NOT_MET somewhere
    assert {r[1] for r in rows} >= {MET, NOT_MET, NOT_CHECKED}
    assert {r[2] for r in rows} >= {MET, NOT_MET}


# ---- latest ---------------------------------------------------------------------------------

def test_latest_is_none_until_the_warm_up_is_done():
    fc, target = Forecast(), Target()
    assert fc.latest(target) is None  # no sample at all
    rows, fc, target = drive(ramp(0.81, 0.06), 59.5)
    assert len(fc.samples(target)) == 60 and fc.latest(target) is None
    rows, fc, target = drive(ramp(0.81, 0.06), 60)
    assert fc.latest(target) is not None


def test_latest_at_minute_120_of_the_6_percent_an_hour_case():
    _, fc, target = drive(ramp(0.81, 0.06), 120)
    hours, used, t = fc.latest(target)
    assert t == T0 + 120 * 60
    assert used == pytest.approx(0.93)
    assert hours == pytest.approx(0.07 / 0.06, abs=1e-6)  # about 1.17 h from full
    # it is the newest sample, not the oldest or the first with a verdict
    _, fc2, target2 = drive(ramp(0.81, 0.06), 90)
    assert fc2.latest(target2)[2] == T0 + 90 * 60 and fc2.latest(target2)[0] > hours


def test_latest_is_infinite_hours_on_a_flat_or_falling_disk():
    for f in (lambda m: 0.95, ramp(0.95, -0.01)):
        _, fc, target = drive(f, 90)
        assert fc.latest(target)[0] == math.inf


def test_latest_is_none_after_forget_and_reset_and_refuses_another_rule():
    _, fc, target = drive(ramp(0.81, 0.06), 90)
    assert fc.latest(target) is not None
    fc.forget(target)
    assert fc.latest(target) is None
    _, fc, target = drive(ramp(0.81, 0.06), 90)
    fc.reset()
    assert fc.latest(target) is None
    with pytest.raises(ValueError, match="only rule the forecast judges"):
        fc.latest(Target(rule="DiskFilling"))


# ---- gaps and missing readings --------------------------------------------------------------

def dark(f, start_min, end_min):
    """The reading is not_checked for ticks with start_min < minute < end_min."""
    return lambda m: None if start_min < m < end_min else f(m)


def test_a_gap_of_exactly_5_minutes_between_samples_is_not_a_gap():
    rows, _, _ = drive(dark(ramp(0.81, 0.06), 60, 64.9), 300)
    assert first(rows, "fire") == 120.0


def test_a_gap_over_5_minutes_restarts_the_warm_up():
    rows, _, _ = drive(dark(ramp(0.81, 0.06), 60, 65.1), 400)
    # the next sample is 310 s after the last: the history before it no longer counts, so the
    # warm-up (60 min) and the hold (60 min) run again from there
    resumed = 65 + 10 / 60
    assert all(r[1] != MET for r in rows if r[0] < resumed + 120 - 1e-6)
    assert first(rows, "fire") == pytest.approx(resumed + 120)


def test_a_newest_sample_older_than_5_minutes_proves_nothing():
    f = lambda m: None if m > 130 else ramp(0.81, 0.06)(m)
    rows, _, _ = drive(f, 140)
    by_minute = {round(r[0], 4): r[1] for r in rows}
    assert by_minute[130.0] == MET
    assert by_minute[135.0] == MET        # the newest sample is exactly 300 s old
    assert by_minute[round(135 + 10 / 60, 4)] == NOT_CHECKED


def test_readings_that_are_not_numbers_add_no_sample():
    class Odd:
        def __init__(self, v):
            self.v = v

        def value_at(self, name, t):
            return self.v(name, t) if callable(self.v) else self.v

    fc, target = Forecast(), Target()
    name = disk_reading_name("/data")
    for v in (None, not_checked(name, "host", "x", T0), ok(name, "0.5", "host", T0),
              ok(name, True, "host", T0), ok(name, float("nan"), "host", T0),
              ok(name, float("inf"), "host", T0)):
        fc.observe(target, Odd(v), T0)
    assert fc.samples(target) == []
    assert fc.fire(target, None, None, T0) == NOT_CHECKED
    assert fc.clear(target, None, None, T0) == NOT_CHECKED


def test_a_clock_that_steps_back_starts_the_history_again():
    fc, target = Forecast(), Target()
    for t in ticks(100):
        fc.observe(target, Feed(lambda m: 0.5), t)
    assert len(fc.samples(target)) == 101
    early = T0 - 3600  # an hour before the first tick
    fc.observe(target, Feed(lambda m: 0.6), early)
    assert fc.samples(target) == [(early, 0.6)]
    assert fc.fire(target, None, None, T0 + 6000) == NOT_CHECKED


def test_a_clock_stepped_back_while_the_disk_cannot_be_read_proves_nothing():
    fc, target = Forecast(), Target()
    rows, fc, target = drive(ramp(0.81, 0.06), 150)
    assert rows[-1][1] == MET
    back = T0 + 120 * 60  # 30 min before the newest sample
    fc.observe(target, Feed(lambda m: None), back)  # unreadable: the history is not wiped
    assert fc.samples(target)[-1][0] == T0 + 150 * 60
    assert fc.fire(target, None, None, back) == NOT_CHECKED
    assert fc.clear(target, None, None, back) == NOT_CHECKED


# ---- settings, targets, housekeeping --------------------------------------------------------

def test_a_reload_judges_the_same_history_by_the_new_numbers():
    rows, fc, target = drive(ramp(0.81, 0.06), 150, {"hours": 1})
    t = T0 + 150 * 60
    view = Feed(ramp(0.81, 0.06))
    assert fc.fire(target, view, None, t) == NOT_MET          # full in about 1.7 h: 1 h is not met
    target.settings = {"hours": 24}
    assert fc.fire(target, view, None, t) == MET
    target.settings = {"hours": 24, "above": 0.99}
    assert fc.fire(target, view, None, t) == NOT_MET
    target.settings = {"hours": 24, "for_s": 600}
    assert fc.fire(target, view, None, t) == MET


def test_two_disks_keep_their_own_history_and_forget_and_reset_drop_it():
    fc = Forecast()
    a, b = Target(target="disk:/a"), Target(target="disk:/b")
    va, vb = Feed(lambda m: 0.5, path="/a"), Feed(lambda m: 0.7, path="/b")
    for t in ticks(5):
        fc.observe(a, va, t)
        fc.observe(b, vb, t)
    assert {u for _, u in fc.samples(a)} == {0.5} and {u for _, u in fc.samples(b)} == {0.7}
    fc.forget(a)
    assert fc.samples(a) == [] and len(fc.samples(b)) == 6
    fc.reset()
    assert fc.samples(b) == []


def test_another_rule_or_a_target_that_is_not_a_disk_is_refused_by_name():
    fc, view = Forecast(), Feed(lambda m: 0.5)
    for call in (lambda t: fc.observe(t, view, T0), lambda t: fc.fire(t, view, None, T0),
                 lambda t: fc.clear(t, view, None, T0), lambda t: fc.samples(t),
                 lambda t: fc.forget(t)):
        with pytest.raises(ValueError, match="DiskFillingSoon is the only rule the forecast judges, got 'DiskFilling'"):
            call(Target(rule="DiskFilling"))
        with pytest.raises(ValueError, match="needs a `disk:<path>` target, got 'app'"):
            call(Target(target="app"))


@pytest.mark.parametrize("bad", [None, True, float("nan"), "4"])
def test_a_setting_that_is_not_a_number_is_refused_by_name(bad):
    fc = Forecast()
    for key in ("hours", "above", "for_s"):
        with pytest.raises(ValueError, match=f"DiskFillingSoon setting '{key}' must be a number"):
            fc.fire(Target(settings={key: bad}), None, None, T0)
    for key in ("hours", "for_s"):  # the clear test reads no `above`
        with pytest.raises(ValueError, match=f"DiskFillingSoon setting '{key}' must be a number"):
            fc.clear(Target(settings={key: bad}), None, None, T0)
