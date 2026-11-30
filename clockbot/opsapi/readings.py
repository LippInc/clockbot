"""Readings as the verb templates see them (contract section 5).

`read(name) -> Value{value, state, source, at, trust}`. A dead source is `not_checked`, never a number. The
source an app injects may be sync or async; this module calls it, awaits the result when it is awaitable, and
turns any failure into `not_checked`: a template never meets an exception from a reading and never reads a
number that was not there.

The reader also keeps a short history of what it read, by name, so a `when` line with `for_s` can be proven
(the value held for that long) from samples the ops API itself took, when the source cannot say so itself. The
history lives as long as the process; a reload of the setup file keeps it.

Profile mode (W1) reads through the readings package's `ReadingsSource` (map v2 section 4.7). Besides `read`, the
reader passes on what that source offers, and only that: `refresh(names, now)` (the read-through: the readings a
template names are read fresh at decision time, all at once, before any of them is judged), and the view calls
`held`, `count`, `value_at` and `tick_times`. A source without one of them simply lacks that answer (a `for_s` line
then falls back to the reader's own samples; a history check reads "no history"). Nothing here guesses a number.

`own` answers the readings the ops API keeps itself (`<svc>.clockbot_restarts_1h`, L1: its own job log, TRUSTED);
the source is never asked for them.
"""
from __future__ import annotations

import enum
import inspect
import logging
import math
import time
from collections import deque
from dataclasses import dataclass
from typing import Callable

OK, NOT_CHECKED = "ok", "not_checked"
HISTORY_PER_READING = 400
MAX_READING_AGE_S = 60  # a value stamped older than this is not a reading: the source stopped refreshing it
MAX_SAMPLE_GAP_S = 30  # a `for_s` line is proven only when no two samples (or a sample and now) are further apart


class Trust(str, enum.Enum):
    """Compares equal to the strings `TRUSTED` and `UNTRUSTED`."""
    TRUSTED = "TRUSTED"
    UNTRUSTED = "UNTRUSTED"


@dataclass
class Value:
    value: object
    state: str
    source: str
    at: float
    trust: str = Trust.TRUSTED

    def as_dict(self) -> dict:
        return {"value": self.value, "state": self.state, "source": self.source, "at": self.at,
                "trust": getattr(self.trust, "value", self.trust)}


class NoReadings:
    """A readings source that reads nothing: every reading is not_checked, so every check that needs one reads
    NOT_MET (tests use it; the ops API itself refuses to start without a real source, W1)."""

    def __init__(self, clock: Callable[[], float]):
        self.clock = clock

    def read(self, name: str) -> Value:
        return Value(None, NOT_CHECKED, "no readings source", self.clock())


async def settle(result):
    """The value of a call that may have returned a plain value or an awaitable."""
    if inspect.isawaitable(result):
        return await result
    return result


@dataclass(frozen=True)
class Reading:
    """What a template works with: a number it may compare, or the reason it may not."""
    name: str
    usable: bool          # state ok, trust TRUSTED, and a number
    value: object
    why: str              # "" when usable
    at: float
    source: str = ""      # the Value's own `source` (probe, runtime, host, promql, job_log ...), "" when none came


log = logging.getLogger(__name__)
VIEW_CALLS = ("held", "count", "value_at", "tick_times")


def _own_method(source, name: str):
    """`source.<name>` when the source's own class defines it (a real method, not an attribute an object makes up on
    the fly), else None."""
    if getattr(type(source), name, None) is None and name not in getattr(source, "__dict__", {}):
        return None
    fn = getattr(source, name, None)
    return fn if callable(fn) else None


class Reader:
    def __init__(self, source, clock: Callable[[], float], own: Callable[[str], object] | None = None):
        self.source = source
        self.clock = clock
        self.own = own  # name -> Value for the readings the ops API answers itself, None for every other name
        self.history: dict[str, deque] = {}  # name -> (time, number or None); None = was not usable then

    def has_view(self, call: str) -> bool:
        """Whether the source offers one of the 4.7 view calls (`held`, `count`, `value_at`, `tick_times`)."""
        return call in VIEW_CALLS and _own_method(self.source, call) is not None

    async def refresh(self, names) -> None:
        """The read-through (W1): the source reads `names` fresh now, all at once (`refresh(names, now)`, async), and
        stores them, so the reads that follow judge this moment. A source without it answers from what it has. A
        refresh that fails is logged by its exception's name and the reads go on: a dead source reads not_checked
        there, never a number. The ops API's own readings are never sent to the source."""
        fn = getattr(self.source, "refresh", None)
        wanted = [n for n in dict.fromkeys(names) if not (self.own is not None and self.own(n) is not None)]
        if not callable(fn) or not wanted:
            return
        try:
            await settle(fn(wanted, self.clock()))
        except Exception as exc:  # noqa: BLE001  (a failed read-through is a stale read, judged as such)
            log.warning("readings read-through failed: %s", type(exc).__name__)

    def view_call(self, call: str, *args):
        """One view call on the source; the source's own answer, or `NotImplemented` when it has no such call."""
        fn = _own_method(self.source, call) if call in VIEW_CALLS else None
        if fn is None:
            return NotImplemented
        return fn(*args)

    async def get(self, name: str) -> Reading:
        now = self.clock()
        try:
            own = self.own(name) if self.own is not None else None
            v = own if own is not None else await settle(self.source.read(name))
            state = getattr(v, "state", None)
            trust = getattr(getattr(v, "trust", None), "value", getattr(v, "trust", None))
            val = getattr(v, "value", None)
            at = float(getattr(v, "at", now))
            if not math.isfinite(at):
                raise ValueError("the reading's time is not a number")
        except Exception as exc:  # a dead source is not_checked, whatever way it dies
            r = Reading(name, False, None, f"not checked ({type(exc).__name__})", now)
        else:
            if state != OK:
                # The source's own reason rides along (a probe's "http 500", a timeout) in the same shape as the
                # exception branch above, so the checks that read this can tell an answered status from a question
                # never asked; plain "not checked" stays when the source said none.
                said = getattr(v, "why", None)
                r = Reading(name, False, None, f"not checked ({said[:120]})" if isinstance(said, str) and said
                            else "not checked", now)
            elif trust != Trust.TRUSTED.value:
                r = Reading(name, False, None, "not checked: the reading is not trusted", now)
            elif isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(val):
                r = Reading(name, False, None, "not checked: the reading is not a number (inf and nan are not readings)", now)
            elif now - at > MAX_READING_AGE_S:
                r = Reading(name, False, None,
                            f"not checked: the reading is {now - at:.0f} s old (older than {MAX_READING_AGE_S} s)",
                            now)
            else:
                r = Reading(name, True, val, "", at, str(getattr(v, "source", "") or ""))
        # A sample carries the time the value itself carries (`Value.at`, or the driver's own stamp), so a source
        # that stopped refreshing does not fill the history with fresh-looking samples; a value with no usable
        # time, a dead one, or one stamped in the future is stamped with the read time.
        ring = self.history.setdefault(name, deque(maxlen=HISTORY_PER_READING))
        t = min(r.at, now) if r.usable else now
        if ring:
            t = max(t, ring[-1][0])            # the ring is kept in time order
            if t == ring[-1][0] and ring[-1][1] == (r.value if r.usable else None):
                return r                       # the same stamped value read again is one sample, not two
        ring.append((t, r.value if r.usable else None))
        return r

    def held(self, name: str, holds: Callable[[float], bool], for_s: float) -> tuple[bool, str]:
        """`judge_held` as (proven, why)."""
        state, why = self.judge_held(name, holds, for_s)
        return state == "met", why

    def judge_held(self, name: str, holds: Callable[[float], bool], for_s: float) -> tuple[str, str]:
        """Whether every sample of `name` over the last `for_s` seconds satisfied `holds`: ("met" | "not_met" |
        "not_checked", why). Only the ops API's own samples count, and a span is proven only when they cover it:
        a sample at or before the start of the span, and no gap larger than MAX_SAMPLE_GAP_S between the start,
        the samples and now. A value that broke inside the span reads not_met; a span the samples do not cover
        reads not_checked and names the gap."""
        now = self.clock()
        samples = list(self.history.get(name, ()))
        if not samples:
            return "not_checked", "no samples"
        start = now - for_s
        before = [s for s in samples if s[0] <= start]
        if not before:
            reach = int(max(now - samples[0][0], 0))
            if len(samples) >= HISTORY_PER_READING:
                return "not_checked", (f"the newest {HISTORY_PER_READING} samples reach back only {reach} s "
                                       f"(older ones were dropped), {for_s:g} s needed")
            return "not_checked", f"only {reach} s of samples, {for_s:g} s needed"
        first = before[-1]
        span = [first] + [s for s in samples if s[0] > first[0]]
        if any(v is None or not holds(v) for _, v in span):
            return "not_met", f"it did not hold for the whole {for_s:g} s"
        marks = [max(t, start) for t, _ in span] + [now]
        for a, b in zip(marks, marks[1:]):
            if b - a > MAX_SAMPLE_GAP_S:
                at = time.strftime("%H:%M:%S", time.gmtime(a))
                return "not_checked", f"no sample for {math.ceil(b - a)} s at {at} UTC"
        return "met", f"held for {for_s:g} s"
