"""DiskFillingSoon: the disk forecast from Clockbot's own history (map v2 section 1.3, R7).

The rule asks "will this disk be full within `hours`?" without trusting a short burst. Every
disk reading (`disk.<path>.used_ratio`, one name for every source) is sampled once a minute into
a history of at most 6 h. Each minute sample gets its own verdict from the history that ended at
it:

- the history is the run of samples ending there with no gap over 5 min; it needs at least 60 min
  of span, else the sample's verdict is not_checked (the warm-up);
- `hours_to_full = (1 - used_ratio) / slope`, with `slope` the least-squares slope per hour over
  that run; a slope of 0 or less means never.

`fire` is MET when every minute sample over the last `for_s` has `hours_to_full <= hours` and
`used_ratio >= above`; `clear` is MET when every one has `hours_to_full > 2 x hours`. Because
the warm-up comes before the hold, the first fire is at warm-up + `for_s` (120 min with the
defaults). A window that cannot be proven (a gap over 5 min, a sample without a verdict, no
sample old enough to cover the window's start) is not_checked, and a not_checked result never
fires or clears anything. A proven violation anywhere in the window wins over a gap-free but
unproven sample, as in `Rings.held`.

After a Clockbot restart a firing alert clears only after a fresh warm-up plus `for_s`.

The verdict stores only what does not depend on the rule's numbers (`hours_to_full`), so a
reload that changes `hours`, `above` or `for_s` judges the same history by the new numbers.

Call order each tick: `observe(target, view, now)` first, then `fire` or `clear`. Both take the
same `(target, view, ctx, now)` as `triggers.fire` and `triggers.clear`; `view` and `ctx` are
accepted so the caller can dispatch every rule alike, and are not read here: the history is the
only evidence. `view` needs `value_at(name, t)` (map section 4.7), `target` the attributes
`triggers` reads (`rule`, `target`, `settings`). Nothing here reads the clock or the disk. The
history is in memory only: a Clockbot restart, `reset()` or a clock that steps back starts the
warm-up again, and a firing alert restored after a restart clears only after a fresh warm-up
and `for_s`. Even a small step back of the clock wipes the history (the rule is then blind for
about 120 min at the defaults): it errs safe and matches the readings rings.
"""
from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass

from clockbot.readings.host import disk_reading_name
from clockbot.readings.ring import HELD_NOT_CHECKED, MET, NOT_MET
from clockbot.watch.triggers import _disk_path, _setting

NOT_CHECKED = HELD_NOT_CHECKED
RULE = "DiskFillingSoon"

# Every number below is in evals/p5-defaults.json (the test compares them to it).
FIXED: dict[str, float] = {
    "sample_every_s": 60,
    "history_s": 21600,
    "min_history_s": 3600,
    "max_gap_s": 300,
    "clear_factor": 2,
}

# Tolerances, not tunables: they only absorb float error and never move a documented number.
EDGE_S = 1e-6        # tick times are floats; "60 s later" and "5 min apart" must read as such
ROUND_PLACES = 9     # hours_to_full is rounded to this many places so `<= hours` is exact
_SECONDS_PER_HOUR = 3600.0


@dataclass(frozen=True)
class _Sample:
    t: float
    used: float
    hours_to_full: float | None   # None: not enough history yet; math.inf: never


def _hours_to_full(run: list[_Sample]) -> float:
    """Hours until `used_ratio` reaches 1 on the least-squares line through `run` (oldest
    first), counted from its newest sample; `inf` when the line is flat or falling."""
    n = len(run)
    tm = sum(s.t for s in run) / n
    um = sum(s.used for s in run) / n
    var = sum((s.t - tm) ** 2 for s in run)
    cov = sum((s.t - tm) * (s.used - um) for s in run)
    slope = cov / var * _SECONDS_PER_HOUR  # ratio per hour
    if slope <= 0:
        return math.inf
    return round(max(0.0, (1.0 - run[-1].used) / slope), ROUND_PLACES)


def _verdict_hours(history, t: float, used: float) -> float | None:
    """`hours_to_full` for a new sample (`t`, `used`) after `history`, or None while the run of
    samples it ends is shorter than the warm-up. The run stops at the first gap over 5 min."""
    run = [_Sample(t, used, None)]
    for s in reversed(history):
        if run[-1].t - s.t > FIXED["max_gap_s"] + EDGE_S or t - s.t > FIXED["history_s"] + EDGE_S:
            break
        run.append(s)
    run.reverse()
    if t - run[0].t < FIXED["min_history_s"] - EDGE_S:
        return None
    return _hours_to_full(run)


class Forecast:
    def __init__(self) -> None:
        self._history: dict[str, deque[_Sample]] = {}

    # ---- the history -----------------------------------------------------------------------

    def observe(self, target, view, now: float) -> None:
        """Take this tick's disk reading into the history if a minute has passed since the last
        sample. A reading that is missing, not_checked or not a number adds nothing."""
        path = _disk_path(_rule_target(target))
        v = view.value_at(disk_reading_name(path), now)
        if v is None or v.state != "ok":
            return
        x = v.value
        if isinstance(x, bool) or not isinstance(x, (int, float)) or not math.isfinite(x):
            return
        history = self._history.setdefault(path, deque())
        if history and v.at < history[-1].t - EDGE_S:
            history.clear()  # the clock stepped back: the old order means nothing
        if history and v.at - history[-1].t < FIXED["sample_every_s"] - EDGE_S:
            return
        history.append(_Sample(v.at, float(x), _verdict_hours(history, v.at, float(x))))
        while history[0].t < v.at - FIXED["history_s"] - EDGE_S:
            history.popleft()

    def samples(self, target) -> list[tuple[float, float]]:
        """The kept minute samples of one disk as (time, used_ratio), oldest first."""
        return [(s.t, s.used) for s in self._history.get(_disk_path(_rule_target(target)), ())]

    def latest(self, target) -> tuple[float, float, float] | None:
        """The newest sample's `(hours_to_full, used_ratio, t)`, or None while it has no verdict
        (no sample yet, or the warm-up is not done). `hours_to_full` is `math.inf` for a flat or
        falling disk. The alert sentence ("full in about N h") reads it."""
        history = self._history.get(_disk_path(_rule_target(target)))
        if not history or history[-1].hours_to_full is None:
            return None
        s = history[-1]
        return (s.hours_to_full, s.used, s.t)

    def forget(self, target) -> None:
        """Drop one disk's history (its target left the file)."""
        self._history.pop(_disk_path(_rule_target(target)), None)

    def reset(self) -> None:
        """Drop every history (a harness reset starts a new epoch)."""
        self._history.clear()

    # ---- the tests -------------------------------------------------------------------------

    def fire(self, target, view, ctx, now: float) -> str:
        hours = _setting(_rule_target(target), "hours")
        above = _setting(target, "above")
        for_s = _setting(target, "for_s")

        def verdict(s: _Sample) -> str:
            if s.hours_to_full is None:
                return NOT_CHECKED
            return MET if s.used >= above and s.hours_to_full <= hours else NOT_MET

        return self._held(target, verdict, for_s, now)

    def clear(self, target, view, ctx, now: float) -> str:
        hours = _setting(_rule_target(target), "hours")
        for_s = _setting(target, "for_s")

        def verdict(s: _Sample) -> str:
            if s.hours_to_full is None:
                return NOT_CHECKED
            return MET if s.hours_to_full > FIXED["clear_factor"] * hours else NOT_MET

        return self._held(target, verdict, for_s, now)

    def _held(self, target, verdict, for_s: float, now: float) -> str:
        """Every minute sample over the last `for_s` has `verdict` MET, the way `Rings.held`
        proves a window: the sample at or before the window's start covers it, a gap over 5 min
        (also from the newest sample to `now`) is unproven, a proven violation wins over an
        unproven sample."""
        history = list(self._history.get(_disk_path(target), ()))
        start = now - for_s
        before = [s for s in history if s.t <= start + EDGE_S]
        if not before or history[-1].t > now + EDGE_S:
            return NOT_CHECKED
        span = [before[-1]] + [s for s in history if s.t > start + EDGE_S]
        times = [s.t for s in span] + [now]
        for a, b in zip(times, times[1:]):
            if b - a > FIXED["max_gap_s"] + EDGE_S:
                return NOT_CHECKED
        results = [verdict(s) for s in span]
        if NOT_MET in results:
            return NOT_MET
        return NOT_CHECKED if NOT_CHECKED in results else MET


def _rule_target(target):
    """The target, refused by name when it is not a DiskFillingSoon target."""
    if target.rule != RULE:
        raise ValueError(f"{RULE} is the only rule the forecast judges, got {target.rule!r}")
    return target
