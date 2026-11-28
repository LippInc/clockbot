"""Per-reading rings (contract section 5): the last 15 minutes of `(at, Value)` samples per reading.

`latest` answers `read()`: the newest sample inside a max age, otherwise not_checked ("stale" /
"no samples"), never an old number — and never a sample stamped ahead of the wall clock
("clock moved": the clock stepped back and the series has not caught up).

`held` answers a `when` check with `for_s`: the window counts as held only when the samples
cover it end to end — a sample at or before its start, no gap over two poll periods anywhere up
to `now` (polls that stopped answering are not proof). A proven violation inside the window
reads NOT_MET immediately, whatever else the window holds; missing coverage or a not_checked
(or non-numeric) sample with no violation answers "not_checked": neither can allow an action
nor fire a trigger, because there is no evidence either way.
"""
from __future__ import annotations

import math
import operator
from collections import deque

from .value import NOT_CHECKED, Value, not_checked

MET = "MET"
NOT_MET = "NOT_MET"
HELD_NOT_CHECKED = "not_checked"

POLL_S = 10.0  # the poll period `run()` uses; `held` measures gaps against two of them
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
    """One reading's samples, oldest first, kept `keep_s` seconds."""

    def __init__(self, name: str, keep_s: float = RING_KEEP_S):
        self.name = name
        self.keep_s = keep_s
        self._samples: deque[tuple[float, Value]] = deque()

    def append(self, value: Value) -> None:
        at = value.at
        if self._samples and at < self._samples[-1][0]:
            self._samples.clear()  # the clock stepped back: the old series is a lie, restart it
        while self._samples and self._samples[0][0] < at - self.keep_s:
            self._samples.popleft()
        self._samples.append((at, value))

    def newest(self) -> tuple[float, Value] | None:
        return self._samples[-1] if self._samples else None

    def since(self, start: float) -> list[tuple[float, Value]]:
        return [(at, v) for at, v in self._samples if at >= start]

    def __len__(self) -> int:
        return len(self._samples)


class Rings:
    """Every reading's ring, keyed by reading name."""

    def __init__(self, keep_s: float = RING_KEEP_S):
        self.keep_s = keep_s
        self._rings: dict[str, Ring] = {}

    def ring(self, name: str) -> Ring:
        r = self._rings.get(name)
        if r is None:
            r = self._rings[name] = Ring(name, self.keep_s)
        return r

    def append(self, value: Value) -> None:
        self.ring(value.name).append(value)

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
