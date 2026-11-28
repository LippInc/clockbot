"""SlowResponses trigger B: a page that is both slow and failing (map v2 section 1.3, R2 B).

Trigger A (`triggers.fire` for SlowResponses) catches a page that is slow at every tick for
`for_s`. It cannot see a page that is slow at some ticks and times out at the others, because a
timed-out tick reads `up 0` with no latency, so the slow reading is never held. Trigger B reads
that mixed picture. It is MET only when all of these hold over the `for_s` window, which starts
after the rule's latest hold-off ended (H1, departure 10: `ctx.window_start("SlowResponses")`):

- slow ticks plus down ticks are at least half the window's ticks, rounded up;
- at least one tick is slow (a latency above `above_s`, strictly);
- at least one tick is down (`up == 0`);
- fewer than 6 of the last 12 ticks are down (ServiceDown's own count is left to ServiceDown);
- neither ServiceDown trigger is MET (`triggers.down_a`, `triggers.down_b`).

The slow tick and the down tick are both required (D2). Without them, half the window slow
would fire on a page that A owns at 60 s, and half the window down would fire on a fast page
that is only flapping.

Also required: the newest tick's `up` reading is a proven number. A blind or missing newest
tick can never let B read MET (it reads not_checked, or NOT_MET when another condition is
already proven false: a proven NOT_MET still wins). The rule does not fire on a window it
cannot prove up to now.

"Half the window's ticks" is half of the full `for_s` window on the 10 s tick grid (6 ticks at
60 s: 3), also when a hold-off cut the window shorter (H1) and when Clockbot has only just
started and holds fewer ticks than that. A window that holds more ticks than the grid count
(a clock step back of 9-10 s, a faster poll) needs half of the ticks it really holds. Right after a hold-off B needs as many bad ticks as in
normal running; a cut window too short to hold them reads NOT_MET. Each tick is counted once:
`up 0` is a down tick whatever latency it carries.

Edge cases that follow from the numbers:

- `for_s` 0 leaves a window with no tick, which cannot hold both a slow and a down tick; B is
  NOT_MET and A fires at once. A window cut short by a hold-off that ended at the newest tick
  is the same.
- A tick whose `up` and `latency_s` samples are both not_checked or missing (a blind tick) is
  unknown, never slow and never down. B reads MET or NOT_MET only when it is proven either way,
  else not_checked.

The caller (the watcher) supplies ServiceDown's `for_s` for this service as `down_for_s`
(the file's value, else the table's 20); this module sees only the SlowResponses target.

Duck-typed like `triggers`: `target`, `view` and `ctx` are as `triggers.py` documents them.
Only `view.count`, `view.tick_times`, `view.value_at`, `view.held` and `ctx.window_start` are
read.
"""
from __future__ import annotations

import math

from clockbot.readings.ring import HELD_NOT_CHECKED, MET, NOT_MET, POLL_S
from clockbot.watch import triggers

NOT_CHECKED = HELD_NOT_CHECKED

# Every number below is in evals/p5-defaults.json (the test compares them to it).
B_MIN_FRACTION = 0.5  # SlowResponses fixed.b_min_fraction
RULE = "SlowResponses"

# Tolerances, not tunables: float slack only, never a documented number.
ROUND_PLACES = triggers.ROUND_PLACES
WINDOW_EDGE_S = triggers.WINDOW_EDGE_S


def _at_least(hits: int, unknown: int, need: int) -> str:
    """`hits` are proven; `unknown` ticks could still be hits. MET when the proven hits reach
    `need`, NOT_MET when even every unknown tick as a hit would not, else not_checked."""
    if hits >= need:
        return MET
    return NOT_CHECKED if hits + unknown >= need else NOT_MET


def _below(hits: int, unknown: int, limit: int) -> str:
    """`hits` are proven; `unknown` ticks could be hits too. MET when even every unknown tick
    as a hit stays below `limit`, NOT_MET when the proven hits already reach it."""
    if hits >= limit:
        return NOT_MET
    return MET if hits + unknown < limit else NOT_CHECKED


def _tick_number(view, name: str, t: float) -> float | None:
    """The tick sample stamped exactly `t` as a number, or None (missing, not_checked, NaN)."""
    v = view.value_at(name, t)
    if v is None or v.state != "ok" or abs(v.at - t) >= WINDOW_EDGE_S:
        return None
    x = v.value
    if isinstance(x, bool) or not isinstance(x, (int, float)) or not math.isfinite(x):
        return None
    return x


def _number(value, key: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f"{key} must be a number, got {value!r}")
    return value


def slow_b(target, view, ctx, now: float, down_for_s: float | None = None) -> str:
    """SlowResponses trigger B at tick `now`: MET, NOT_MET or not_checked.

    `target` is the SlowResponses target of one service. `down_for_s` is that service's
    ServiceDown `for_s`; None reads the table's default. Hold-offs are the tracker's call
    (`fire` never applies them); only the window start reads one, as H1 requires.
    """
    if target.rule != RULE:
        raise ValueError(f"slow_b judges {RULE} targets, got {target.rule!r}")
    service = triggers._service(target)
    above_s = triggers._setting(target, "above_s")
    for_s = triggers._setting(target, "for_s")
    if down_for_s is None:
        down_for_s = triggers.DEFAULTS["ServiceDown"]["for_s"]
    _number(down_for_s, "down_for_s")

    up, latency = f"{service}.up", f"{service}.latency_s"
    down_fixed = triggers.FIXED["ServiceDown"]

    # The newest tick must be proven: no window is judged from older evidence alone.
    newest = view.value_at(up, now)
    newest_known = (newest is not None and newest.state == "ok"
                    and abs(newest.at - now) < WINDOW_EDGE_S)

    # `need` is half of the full `for_s` window, never of one a hold-off cut short (as
    # `triggers.down_b` keeps its 6): right after a hold-off B needs as many bad ticks as in
    # normal running, and a window too short to hold them reads NOT_MET.
    start = now - for_s
    window_start = ctx.window_start(RULE)
    if window_start is not None and window_start > start:
        start = window_start
    # The full window is counted on the 10 s tick grid, not from the ticks that ran: right
    # after Clockbot starts, or after a clock step clears the ring, a short history reads
    # NOT_MET (or not_checked while unknown ticks could still reach it), never a smaller need.
    # A window that holds more ticks than the grid count (a clock step back of 9-10 s keeps
    # the old ticks, a source polling faster than 10 s) never needs less than half of them.
    window = view.tick_times(start, now)
    full_ticks = math.ceil(round(for_s / POLL_S, ROUND_PLACES))
    need = math.ceil(round(max(full_ticks, len(window)) * B_MIN_FRACTION, ROUND_PLACES))
    # One class per tick, so a tick is never counted twice: a tick that reads `up 0` is down
    # whatever latency it carries; `up 1` with a latency is slow (strictly above) or fast;
    # anything else (a blind or missing sample, a non-number) is unknown.
    slow = down = unknown = 0
    for t in window:
        is_up = _tick_number(view, up, t)
        if is_up == 0:
            down += 1
            continue
        seen = _tick_number(view, latency, t) if is_up == 1 else None
        if seen is None:
            unknown += 1
        elif seen > above_s:
            slow += 1

    enough = _at_least(slow + down, unknown, need)
    has_slow = MET if slow else (NOT_CHECKED if unknown else NOT_MET)
    has_down = MET if down else (NOT_CHECKED if unknown else NOT_MET)

    # ServiceDown's own count over its 120 s: fewer than 6 down ticks of the 12.
    raw_down, raw_ticks = view.count(up, "==", 0, now - down_fixed["b_window_s"], now)
    raw_up, _ = view.count(up, "==", 1, now - down_fixed["b_window_s"], now)
    few_down = _below(raw_down, raw_ticks - raw_down - raw_up, down_fixed["b_min_down"])

    service_down = triggers._any(triggers.down_a(view, up, down_for_s, now),
                                 triggers.down_b(view, up, ctx, now))
    service_down_quiet = (NOT_MET if service_down == MET
                          else MET if service_down == NOT_MET else NOT_CHECKED)

    return triggers._all(enough, has_slow, has_down, few_down, service_down_quiet,
                MET if newest_known else NOT_CHECKED)
