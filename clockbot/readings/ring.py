"""Per-reading rings (contract section 5): the last 15 minutes of `(at, Value)` samples per reading.

`latest` answers `read()`: the newest sample inside a max age, otherwise not_checked ("stale" /
"no samples"), never an old number — and never a sample stamped ahead of the wall clock
("clock moved": the clock stepped back and the series has not caught up).

`held` answers a `when` check with `for_s`: the window counts as held only when the samples
cover it end to end — a sample at or before its start, no gap over two poll periods anywhere up
to `now` (polls that stopped answering are not proof). The sample that covers the start counts
as the reading's value at the window's start, so a proven violation in it, or in any sample
after it up to `now`, reads NOT_MET immediately, whatever else the window holds; missing coverage
or a not_checked (or non-numeric) sample with no violation answers "not_checked": neither can
allow an action nor fire a trigger, because there is no evidence either way.

Every sample enters `held` and `latest`. The tick's own samples are also marked (`tick=True`):
`count` and `value_at` read only those, so a read-through sample taken between ticks never
changes a tick count (map 1.2, 4.7). `TickLog` is the list of scheduled tick times, the ones
that ran and the ones an overrun skipped.
"""
from __future__ import annotations

import math
import operator
from collections import deque

from .value import NOT_CHECKED, Value, not_checked

MET = "MET"
NOT_MET = "NOT_MET"
HELD_NOT_CHECKED = "not_checked"

POLL_S = 10.0  # map 1.7 "Tick 10 s": the tick period `run()` uses; `held` measures gaps against two of them
RING_KEEP_S = 900.0  # 15 minutes of samples

_OPS = {
    "==": operator.eq,
    "!=": operator.ne,
    "<": operator.lt,
    "<=": operator.le,
    ">": operator.gt,
    ">=": operator.ge,
}


def _number(v) -> bool:
    """A real number a comparison can decide on (a text reading can never meet a numeric `when`)."""
    return isinstance(v, (int, float)) and math.isfinite(v)


class Ring:
    """One reading's samples, oldest first, kept `keep_s` seconds.

    A sample stamped before the newest by at most `reorder_s` is a late arrival (a tick's samples
    are stamped with the tick's start and stored when its poll ends, after read-through samples
    taken meanwhile): it goes in its place in time order. Older than that the clock stepped back,
    and the old series is a lie: it is cleared and the series restarts."""

    def __init__(self, name: str, keep_s: float = RING_KEEP_S, reorder_s: float = 0.0):
        self.name = name
        self.keep_s = keep_s
        self.reorder_s = reorder_s
        self._samples: deque[tuple[float, Value]] = deque()
        self._ticks: deque[tuple[float, Value]] = deque()  # the tick's own samples

    @staticmethod
    def _insert(dq: deque, at: float, value: Value) -> None:
        i = len(dq)
        while i > 0 and dq[i - 1][0] > at:
            i -= 1
        dq.insert(i, (at, value))

    def append(self, value: Value, tick: bool = False) -> None:
        at = value.at
        if self._samples and at < self._samples[-1][0] - self.reorder_s:
            self._samples.clear()  # the clock stepped back: the old series is a lie, restart it
            self._ticks.clear()
        self._insert(self._samples, at, value)
        if tick:
            self._insert(self._ticks, at, value)
        newest = self._samples[-1][0]
        for dq in (self._samples, self._ticks):
            while dq and dq[0][0] < newest - self.keep_s:
                dq.popleft()

    def newest(self) -> tuple[float, Value] | None:
        return self._samples[-1] if self._samples else None

    def since(self, start: float) -> list[tuple[float, Value]]:
        return [(at, v) for at, v in self._samples if at >= start]

    def tick_samples(self) -> list[tuple[float, Value]]:
        return list(self._ticks)

    def __len__(self) -> int:
        return len(self._samples)


class TickLog:
    """The scheduled tick times (map 1.2): every tick that ran, and every grid time an overrun
    skipped. `count` answers `ticks` from it, so a skipped tick stays in the denominator."""

    def __init__(self, keep_s: float = RING_KEEP_S, reorder_s: float = 0.0):
        self.keep_s = keep_s
        self.reorder_s = reorder_s
        self._times: list[float] = []

    def add(self, at: float) -> None:
        times = self._times
        if times and at < times[-1] - self.reorder_s:
            times.clear()  # the clock stepped back (the rings' own rule): the old schedule is a lie
        if at not in times:
            i = len(times)
            while i > 0 and times[i - 1] > at:
                i -= 1
            times.insert(i, at)
        cut = times[-1] - self.keep_s
        while times and times[0] < cut:
            times.pop(0)

    def times(self, start: float, end: float) -> list[float]:
        """The scheduled ticks in `(start, end]`, oldest first."""
        return [t for t in self._times if start < t <= end]


class Rings:
    """Every reading's ring, keyed by reading name."""

    def __init__(self, keep_s: float = RING_KEEP_S, reorder_s: float = 0.0):
        self.keep_s = keep_s
        self.reorder_s = reorder_s
        self._rings: dict[str, Ring] = {}

    def ring(self, name: str) -> Ring:
        r = self._rings.get(name)
        if r is None:
            r = self._rings[name] = Ring(name, self.keep_s, self.reorder_s)
        return r

    def append(self, value: Value, tick: bool = False) -> None:
        self.ring(value.name).append(value, tick)

    def value_at(self, name: str, t: float, poll_s: float = POLL_S) -> Value | None:
        """The last tick sample stamped at or before `t`, at most `2 * poll_s` older; else None."""
        ring = self._rings.get(name)
        best = None
        for at, value in (ring.tick_samples() if ring else ()):
            if at <= t:
                best = (at, value)
            else:
                break
        if best is None or t - best[0] > 2 * poll_s:
            return None
        return best[1]

    def count(self, name: str, op: str, value, start: float, end: float) -> int:
        """How many of the reading's tick samples stamped in `(start, end]` are checked numbers
        that satisfy `op value`. A not_checked or text sample is never a hit."""
        ring = self._rings.get(name)
        hits = 0
        for at, sample in (ring.tick_samples() if ring else ()):
            if (start < at <= end and sample.state != NOT_CHECKED and _number(sample.value)
                    and _OPS[op](sample.value, value)):
                hits += 1
        return hits

    def latest(self, name: str, now: float, max_age_s: float, poll_s: float = POLL_S) -> Value:
        """The newest sample inside `max_age_s`; older (or never sampled) answers not_checked.
        A sample stamped more than one poll period ahead of `now` answers not_checked
        "clock moved": the wall clock stepped back and the series has not caught up."""
        ring = self._rings.get(name)
        top = ring.newest() if ring else None
        if top is None:
            return not_checked(name, "ring", "no samples", now)
        at, value = top
        if at > now + poll_s:
            return not_checked(name, value.source, "clock moved", now)
        if now - at > max_age_s:
            return not_checked(name, value.source, "stale", now)
        return value

    def held(self, name: str, op: str, value, for_s: float, now: float,
             poll_s: float = POLL_S) -> str:
        """Did the reading satisfy `op value` over the whole last `for_s` seconds? One of
        MET | NOT_MET | not_checked. `value` is the threshold from the `when` line."""
        ring = self._rings.get(name)
        start = now - for_s
        samples = list(ring._samples) if ring else []
        before = [s for s in samples if s[0] <= start]
        if not before:
            return HELD_NOT_CHECKED  # the window's start is not covered by a sample
        span = [before[-1]] + [s for s in samples if s[0] > start]
        times = [at for at, _ in span] + [now]
        for a_at, b_at in zip(times, times[1:]):
            if b_at - a_at > 2 * poll_s:
                return HELD_NOT_CHECKED  # a hole, or the polls stopped before now: unproven
        unknown = False
        for _at, sample in span:
            if sample.state == NOT_CHECKED or not _number(sample.value):
                unknown = True
            elif not _OPS[op](sample.value, value):
                return NOT_MET  # a proven violation, wherever it sits in the window
        return HELD_NOT_CHECKED if unknown else MET
