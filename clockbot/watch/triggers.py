"""The fire and clear tests of the built-in rules (map v2 section 1.3), pure over a view.

`fire(target, view, ctx, now)` and `clear(target, view, ctx, now)` answer MET, NOT_MET or
not_checked, never anything else. Only MET fires or clears; a missing, stale or not_checked
sample is never evidence either way, so it can only ever make a result not_checked. Hold-offs
(a rule that is blocked from firing) are the tracker's call, not this module's: a fire test
reads MET whatever is blocked. The one exception is trigger B's window, which starts after the
latest hold-off ended (H1), and that is read from `ctx.window_start`.

What this module reads (duck-typed, nothing is imported from the part that builds it):

- `view`: `held(name, op, value, for_s, now)`, `count(name, op, value, start, end)`,
  `value_at(name, t)`, `tick_times(start, end)` (map section 4.7).
- `target`: `rule` (a rule name), `target` (a service id, `app` or `disk:<path>`), `service`
  (or None), `settings` (a mapping; a missing key reads the rule's default), `health` (True when
  the service has a health url; ServiceDown reads `<svc>.up` then, else `<svc>.running`) and
  `lines` (CustomerCheckFailing only: the group's impact lines, each with `reading`, `op`,
  `value` and `for_s`; a line's own `for_s` above 0 is used, else the rule's `for_s`).
  A service rule's `service` is never None, and every setting is a validated number; either
  breach is refused by name.
- `ctx`: `window_start(rule) -> float | None` (the end of that rule's latest hold-off for the
  service and Clockbot's start; None = no limit), `starts_10m(t) -> int` (the tracker's own
  count of starts in the 600 s before `t`) and `not_met_since(rule, target) -> float | None`
  (the tick time from which that target's fire test has read NOT_MET at every tick up to the
  tick before the current one; None when it has not).

DiskFillingSoon is judged by `clockbot.watch.forecast`, and SlowResponses trigger B by
`clockbot.watch.slow_mixed`; `fire` for SlowResponses is trigger A only and a call for
DiskFillingSoon is refused.
"""
from __future__ import annotations

import math

from clockbot.readings.host import disk_reading_name
from clockbot.readings.ring import HELD_NOT_CHECKED, MET, NOT_MET

NOT_CHECKED = HELD_NOT_CHECKED

# Every number below is in evals/p5-defaults.json (the test compares them to it).
DEFAULTS: dict[str, dict[str, float]] = {
    "ServiceDown": {"for_s": 20},
    "SlowResponses": {"above_s": 2.0, "for_s": 60},
    "CustomerCheckFailing": {"for_s": 60},
    "CrashLooping": {"starts": 3},
    "MemoryHigh": {"above": 0.9, "for_s": 120},
    "DiskFilling": {"above": 0.9, "for_s": 60},
    "DiskFillingSoon": {"hours": 4, "above": 0.8, "for_s": 3600},
    "OutOfMemory": {},
    "WatcherBlind": {},
}
FIXED: dict[str, dict[str, float]] = {
    "ServiceDown": {"b_window_s": 120, "b_ticks": 12, "b_min_down": 6, "clear_hold_s": 60},
    "SlowResponses": {"clear_ratio": 0.75, "clear_hold_s": 60},
    "CustomerCheckFailing": {"clear_hold_s": 60},
    "CrashLooping": {"clear_hold_s": 60},
    "MemoryHigh": {"ceiling": 0.97, "rise_min": 0.02, "rise_window_s": 600, "clear_margin": 0.1,
                   "clear_hold_s": 120, "flat_clear_s": 600},
    "DiskFilling": {"clear_margin": 0.05, "clear_hold_s": 300},
    "OutOfMemory": {"clear_hold_s": 600},
    "WatcherBlind": {"fire_hold_s": 20, "clear_hold_s": 60},
}

BLIND_READING = "clockbot.blind"

# Tolerances, not tunables: they only absorb float error and never move a documented number.
RISE_TOLERANCE = 1e-9   # 0.93 - 0.91 must read as the rise of 0.02 it is
WINDOW_EDGE_S = 1e-6    # `tick_times` is (start, end]; this keeps the tick at the window's start
ROUND_PLACES = 9        # `above - margin` and `ratio * above_s` are rounded to this many places

_OPPOSITE = {"==": "!=", "!=": "==", "<": ">=", ">=": "<", "<=": ">", ">": "<="}


def _setting(target, key: str):
    rule = target.rule
    if rule not in DEFAULTS:
        raise ValueError(f"unknown rule {rule!r}; the rules are {', '.join(DEFAULTS)}")
    value = target.settings.get(key, DEFAULTS[rule][key])
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f"{rule} setting {key!r} must be a number, got {value!r}")
    return value


def _service(target) -> str:
    """The service a service rule reads; a target with none is refused by name."""
    if not target.service:
        raise ValueError(f"{target.rule} needs a service; target {target.target!r} has none")
    return target.service


def _all(*results: str) -> str:
    """Three-valued AND: a proven NOT_MET wins, then any not_checked, else MET."""
    if NOT_MET in results:
        return NOT_MET
    return NOT_CHECKED if NOT_CHECKED in results else MET


def _any(*results: str) -> str:
    """Three-valued OR: a MET wins, then any not_checked, else NOT_MET."""
    if MET in results:
        return MET
    return NOT_CHECKED if NOT_CHECKED in results else NOT_MET


def _number_at(view, name: str, t: float) -> float | None:
    """The tick sample at or before `t` as a number, or None when it is missing, stale,
    not_checked or not a number."""
    v = view.value_at(name, t)
    if v is None or v.state != "ok":
        return None
    x = v.value
    if isinstance(x, bool) or not isinstance(x, (int, float)) or not math.isfinite(x):
        return None
    return x


# ---- ServiceDown -----------------------------------------------------------------------------

def _down_reading(target) -> str:
    service = _service(target)
    return f"{service}.up" if target.health else f"{service}.running"


def down_a(view, reading: str, for_s: float, now: float) -> str:
    """ServiceDown trigger A: the service reads down (`== 0`) over the whole last `for_s`."""
    return view.held(reading, "==", 0, for_s, now)


def down_b(view, reading: str, ctx, now: float) -> str:
    """ServiceDown trigger B: at least 6 of the last 12 ticks read down. The window starts after
    the rule's latest hold-off ended (H1), so it holds fewer ticks then, and the count of 6
    stays 6. A tick that was not checked is not a down tick; the result is NOT_MET only when
    even all of those could not bring the count to 6."""
    fixed = FIXED["ServiceDown"]
    start = now - fixed["b_window_s"]
    held_off = ctx.window_start("ServiceDown")
    if held_off is not None and held_off > start:
        start = held_off
    down, ticks = view.count(reading, "==", 0, start, now)
    if down >= fixed["b_min_down"]:
        return MET
    up, _ = view.count(reading, "==", 1, start, now)
    unknown = ticks - down - up
    return NOT_CHECKED if down + unknown >= fixed["b_min_down"] else NOT_MET


def _service_down_fire(target, view, ctx, now):
    reading = _down_reading(target)
    return _any(down_a(view, reading, _setting(target, "for_s"), now),
                down_b(view, reading, ctx, now))


def _service_down_clear(target, view, ctx, now):
    return view.held(_down_reading(target), "==", 1, FIXED["ServiceDown"]["clear_hold_s"], now)


# ---- SlowResponses (trigger A) --------------------------------------------------------------

def _slow_fire(target, view, ctx, now):
    return view.held(f"{_service(target)}.latency_s", ">", _setting(target, "above_s"),
                     _setting(target, "for_s"), now)


def _slow_clear(target, view, ctx, now):
    fixed = FIXED["SlowResponses"]
    return view.held(f"{_service(target)}.latency_s", "<=",
                     round(fixed["clear_ratio"] * _setting(target, "above_s"), ROUND_PLACES),
                     fixed["clear_hold_s"], now)


# ---- CustomerCheckFailing --------------------------------------------------------------------

def _opposite(op: str) -> str:
    try:
        return _OPPOSITE[op]
    except KeyError:
        raise ValueError(
            f"impact line operator {op!r} is not one of {', '.join(_OPPOSITE)}") from None


def _lines(target):
    if not target.lines:
        raise ValueError(f"{target.rule} target {target.target!r} has no impact lines")
    return target.lines


def _customer_fire(target, view, ctx, now):
    rule_for_s = _setting(target, "for_s")
    return _any(*(view.held(ln.reading, _opposite(ln.op), ln.value,
                            ln.for_s if ln.for_s > 0 else rule_for_s, now)
                  for ln in _lines(target)))


def _customer_clear(target, view, ctx, now):
    hold = FIXED["CustomerCheckFailing"]["clear_hold_s"]
    return _all(*(view.held(ln.reading, ln.op, ln.value, hold, now) for ln in _lines(target)))


# ---- CrashLooping ----------------------------------------------------------------------------

def _crash_fire(target, view, ctx, now):
    starts = _setting(target, "starts")
    tracker = ctx.starts_10m(now)
    driver = _number_at(view, f"{_service(target)}.starts_10m", now)
    if driver is None:
        # the driver's count is unknown: the tracker's own count is a lower bound, so it can
        # fire the rule but can never say "below"
        return MET if tracker >= starts else NOT_CHECKED
    return MET if max(driver, tracker) >= starts else NOT_MET


def _crash_clear(target, view, ctx, now):
    starts = _setting(target, "starts")
    hold = FIXED["CrashLooping"]["clear_hold_s"]
    driver = view.held(f"{_service(target)}.starts_10m", "<", starts, hold, now)
    ticks = view.tick_times(now - hold - WINDOW_EDGE_S, now)  # the tick at `now - hold` included
    if not ticks:
        own = NOT_CHECKED  # nothing to ask the tracker about; the driver can still prove NOT_MET
    else:
        own = NOT_MET if any(ctx.starts_10m(t) >= starts for t in ticks) else MET
    return _all(driver, own)


# ---- MemoryHigh ------------------------------------------------------------------------------

def _memory_fire(target, view, ctx, now):
    fixed = FIXED["MemoryHigh"]
    name = f"{_service(target)}.memory_ratio"
    above, for_s = _setting(target, "above"), _setting(target, "for_s")
    newest = _number_at(view, name, now)
    older = _number_at(view, name, now - fixed["rise_window_s"])
    if newest is None or older is None:
        rising = NOT_CHECKED
    else:
        rising = MET if newest - older >= fixed["rise_min"] - RISE_TOLERANCE else NOT_MET
    high_and_rising = _all(view.held(name, ">=", above, for_s, now), rising)
    at_ceiling = view.held(name, ">=", fixed["ceiling"], for_s, now)
    return _any(high_and_rising, at_ceiling)


def _memory_clear(target, view, ctx, now):
    fixed = FIXED["MemoryHigh"]
    name = f"{_service(target)}.memory_ratio"
    below = view.held(name, "<", round(_setting(target, "above") - fixed["clear_margin"], ROUND_PLACES),
                      fixed["clear_hold_s"], now)
    # A service that settles high and flat clears once: the fire test read NOT_MET (never
    # not_checked) at every tick for 600 s, this tick included.
    fired = _memory_fire(target, view, ctx, now)
    if fired == NOT_CHECKED:
        flat = NOT_CHECKED
    else:
        since = ctx.not_met_since(target.rule, target.target)
        flat = MET if (fired == NOT_MET and since is not None
                       and now - since >= fixed["flat_clear_s"]) else NOT_MET
    return _any(below, flat)


# ---- DiskFilling -----------------------------------------------------------------------------

def _disk_path(target) -> str:
    kind, sep, path = target.target.partition(":")
    if kind != "disk" or not sep or not path:
        raise ValueError(f"{target.rule} needs a `disk:<path>` target, got {target.target!r}")
    return path


def _disk_fire(target, view, ctx, now):
    return view.held(disk_reading_name(_disk_path(target)), ">=", _setting(target, "above"),
                     _setting(target, "for_s"), now)


def _disk_clear(target, view, ctx, now):
    fixed = FIXED["DiskFilling"]
    return view.held(disk_reading_name(_disk_path(target)), "<",
                     round(_setting(target, "above") - fixed["clear_margin"], ROUND_PLACES),
                     fixed["clear_hold_s"], now)


# ---- OutOfMemory -----------------------------------------------------------------------------

def _oom_fire(target, view, ctx, now):
    x = _number_at(view, f"{_service(target)}.oom", now)
    if x is None:
        return NOT_CHECKED
    return MET if x == 1 else NOT_MET


def _oom_clear(target, view, ctx, now):
    return view.held(f"{_service(target)}.oom", "==", 0, FIXED["OutOfMemory"]["clear_hold_s"], now)


# ---- WatcherBlind ----------------------------------------------------------------------------

def _blind_fire(target, view, ctx, now):
    return view.held(BLIND_READING, "==", 1, FIXED["WatcherBlind"]["fire_hold_s"], now)


def _blind_clear(target, view, ctx, now):
    return view.held(BLIND_READING, "==", 0, FIXED["WatcherBlind"]["clear_hold_s"], now)


_FIRE = {
    "ServiceDown": _service_down_fire, "SlowResponses": _slow_fire,
    "CustomerCheckFailing": _customer_fire, "CrashLooping": _crash_fire,
    "MemoryHigh": _memory_fire, "DiskFilling": _disk_fire, "OutOfMemory": _oom_fire,
    "WatcherBlind": _blind_fire,
}
_CLEAR = {
    "ServiceDown": _service_down_clear, "SlowResponses": _slow_clear,
    "CustomerCheckFailing": _customer_clear, "CrashLooping": _crash_clear,
    "MemoryHigh": _memory_clear, "DiskFilling": _disk_clear, "OutOfMemory": _oom_clear,
    "WatcherBlind": _blind_clear,
}


def _pick(table: dict, target):
    rule = target.rule
    if rule == "DiskFillingSoon":
        raise ValueError("DiskFillingSoon is judged by clockbot.watch.forecast, not by triggers")
    if rule not in table:
        raise ValueError(f"unknown rule {rule!r}; the rules are {', '.join(DEFAULTS)}")
    return table[rule]


def fire(target, view, ctx, now: float) -> str:
    """The rule's fire test at tick `now`: MET, NOT_MET or not_checked."""
    return _pick(_FIRE, target)(target, view, ctx, now)


def clear(target, view, ctx, now: float) -> str:
    """The rule's clear test at tick `now`: MET, NOT_MET or not_checked."""
    return _pick(_CLEAR, target)(target, view, ctx, now)
