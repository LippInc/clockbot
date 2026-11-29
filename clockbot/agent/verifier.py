"""The verifier: "recovered" means the customer impact is gone, never that the alert cleared.

The lines checked come from the setup file, through the app view: the `recovery` lines of every alert the fixes
were for, the impact lines, and each acted-on service's liveness (`up` with a health URL, else `running`; for a
service with members, the member its driver serves through now, read again every poll). Recovered means every line
holds for the whole hold (`app.hold_s`). A reading that is not checked, missing or NaN is UNKNOWN, never healthy; an
app with neither impact nor recovery lines cannot show recovery and is UNKNOWN. The verifier waits in code: no model
is called while it waits.
"""
from __future__ import annotations

import asyncio
import math
import operator
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from .appview import AppView, alert_service
from .opsclient import OpsClient, SourceDown

RECOVERED, NOT_RECOVERED, UNKNOWN = "RECOVERED", "NOT_RECOVERED", "UNKNOWN"
PASS, FAIL, NODATA = "pass", "fail", "unknown"

OPS = {"<": operator.lt, "<=": operator.le, ">": operator.gt, ">=": operator.ge, "==": operator.eq,
       "!=": operator.ne}

POLL_S = 2.0
MAX_S = 120.0
STALE_MIN_S = 60.0  # a reading answered longer ago than max(2 * poll, this) is stale: no data, never recovery


def stale_after(poll_s: float) -> float:
    return max(2 * float(poll_s), STALE_MIN_S)


def number(v: Any) -> float | int | None:
    if isinstance(v, bool) or not isinstance(v, (int, float)) or math.isnan(v) or math.isinf(v):
        return None
    return v


@dataclass
class CheckRead:
    reading: str
    op: str
    threshold: Any
    value: float | None
    state: str
    error: str = ""
    kind: str = ""

    def as_dict(self) -> dict:
        return {"reading": self.reading, "query": self.reading, "op": self.op, "threshold": self.threshold,
                "value": self.value, "state": self.state, "error": self.error, "kind": self.kind}


@dataclass
class Poll:
    at: float
    resolved: dict
    reads: list[CheckRead]

    @property
    def state(self) -> str:
        if not self.reads:  # all([]) is True: no checks can never mean recovered
            return NODATA
        if any(r.state == FAIL for r in self.reads):
            return FAIL
        if any(r.state == NODATA for r in self.reads):
            return NODATA
        return PASS

    def as_dict(self) -> dict:
        return {"at": self.at, "resolved": self.resolved, "state": self.state, "reads": [r.as_dict() for r in self.reads]}


@dataclass
class VerifyResult:
    status: str
    reason: str
    started: float
    ended: float
    held_s: float
    hold_s: float
    last: Poll | None = None
    polls: int = 0
    history: list[dict] = field(default_factory=list)  # state changes only, to keep the audit small

    def as_dict(self) -> dict:
        return {"status": self.status, "reason": self.reason, "started": self.started, "ended": self.ended,
                "held_s": self.held_s, "hold_s": self.hold_s, "polls": self.polls,
                "last": self.last.as_dict() if self.last else None, "history": self.history}


def recovery_lines(view: AppView, alertnames: list[str]) -> list[dict]:
    """The recovery lines of every alert named, then the impact lines; each line once."""
    out: dict[tuple, dict] = {}
    for name in alertnames:
        for ln in view.recovery.get(name) or []:
            out.setdefault((ln["reading"], ln["op"], ln["value"]), ln)
    for ln in view.impact_lines:
        out.setdefault((ln["reading"], ln["op"], ln["value"]), ln)
    return list(out.values())


async def read_resolved(ops: OpsClient, view: AppView) -> dict | None:
    """service -> the member its driver resolves to now; None when the services route cannot be read."""
    try:
        rows = (await ops.services()).get("services") or []
    except SourceDown:
        return None
    return {r["service"]: r["resolved"] for r in rows if isinstance(r, dict) and r.get("service") in view.services
            and r.get("resolved") in view.members(r["service"])}


async def read_lines(ops: OpsClient, view: AppView, lines: list[dict], acted: list[str],
                     clock: Callable[[], float] = time.time, stale_s: float = STALE_MIN_S) -> Poll:
    resolved = await read_resolved(ops, view)
    wanted = [dict(ln) for ln in lines]
    gaps: list[CheckRead] = []
    for svc in dict.fromkeys(acted):
        if svc not in view.services:
            continue
        name = view.liveness_reading(svc, resolved or {})
        if name is None:
            if view.members(svc):  # which member serves is not known: its liveness cannot be read
                why = "the services route did not answer" if resolved is None else "no member is served now"
                gaps.append(CheckRead(f"{svc} (served member)", "==", 1, None, NODATA, why, "runtime"))
            continue
        if not any(w["reading"] == name and w["op"] == "==" and w["value"] == 1 for w in wanted):
            wanted.append({"reading": name, "op": "==", "value": 1})
    reads: list[CheckRead] = []
    names = list(dict.fromkeys(w["reading"] for w in wanted))
    got: dict = {}
    err = ""
    if names:
        try:
            got = await ops.readings(names)
        except SourceDown as exc:
            got, err = {}, exc.detail
    for w in wanted:
        r, op_s, thr = w["reading"], str(w["op"]), number(w["value"])
        kind = view.reading_kind(r)
        if op_s not in OPS or thr is None:
            reads.append(CheckRead(r, op_s, w["value"], None, NODATA, "a line this agent cannot compare", kind))
            continue
        a = got.get(r) if isinstance(got, dict) else None
        v = number(a.get("value")) if isinstance(a, dict) and a.get("state") == "ok" else None
        at = number(a.get("at")) if isinstance(a, dict) else None
        if v is not None and at is not None and clock() - at > stale_s:
            reads.append(CheckRead(r, op_s, thr, None, NODATA, f"stale: answered {clock() - at:.0f} s ago "
                                                               f"(the limit is {stale_s:.0f} s)", kind))
        elif v is None:
            why = err or str((a or {}).get("why") or "no data")[:120]
            reads.append(CheckRead(r, op_s, thr, None, NODATA, why, kind))
        else:
            reads.append(CheckRead(r, op_s, thr, float(v), PASS if OPS[op_s](v, thr) else FAIL, "", kind))
    return Poll(clock(), resolved or {}, reads + gaps)


async def snapshot(ops: OpsClient, view: AppView, alert: dict, clock: Callable[[], float] = time.time) -> dict:
    """The starting state, read once at intake (impact not visible at intake is a false-alarm signal)."""
    svc = alert_service(alert)
    poll = await read_lines(ops, view, recovery_lines(view, [alert.get("alertname", "")]),
                            [svc] if svc in view.services else [], clock)
    return {"state": poll.state, "service": svc, "resolved": poll.resolved, "at": poll.at,
            "reads": [r.as_dict() for r in poll.reads]}


async def verify(ops: OpsClient, view: AppView, alerts: list[dict], acted: list[str],
                 clock: Callable[[], float] = time.time, sleep=asyncio.sleep, poll_s: float = POLL_S,
                 max_s: float = MAX_S, hold_s: float | None = None, job_gate=None,
                 job_wait_s: float = 0.0) -> VerifyResult:
    """Poll until every line holds for the hold, or the deadline. `alerts` are the alerts the fixes were for,
    `acted` the service ids the fixes acted on.

    `job_gate` (a fix the ops API still ran when its answer came back): an async callable read once per poll before
    the lines, returning ("running" | "done" | "failed", words). Nothing is read as recovery while the job runs; a
    failed job ends the verify at once, NOT_RECOVERED, with its words; one still running `job_wait_s` after the verify
    began ends it the same way. The normal `max_s` counts from the poll that first saw the job done."""
    names = list(dict.fromkeys(a.get("alertname", "") for a in alerts))
    lines = recovery_lines(view, names)
    hold = float(hold_s if hold_s is not None else view.app.get("hold_s", 20))
    started = clock()
    if not lines:
        return VerifyResult(UNKNOWN, f"no impact line and no recovery line for {', '.join(names) or 'this incident'}: "
                                     f"recovery cannot be shown", started, started, 0.0, hold)
    streak_from: float | None = None
    history: list[dict] = []
    last: Poll | None = None
    polls = 0
    window_from = started   # the normal deadline counts from here; with a job still running, from when it ended
    job_ended = job_gate is None
    while True:
        if not job_ended:
            state, why = await job_gate()
            now = clock()
            if state == "failed":
                return VerifyResult(NOT_RECOVERED, why, started, now, 0.0, hold, last, polls, history)
            if state == "running":
                if now - started >= job_wait_s:
                    return VerifyResult(NOT_RECOVERED, why, started, now, 0.0, hold, last, polls, history)
                await sleep(poll_s)
                continue
            job_ended, window_from = True, now
        last = await read_lines(ops, view, lines, acted, clock, stale_after(poll_s))
        polls += 1
        if not history or history[-1]["state"] != last.state:
            history.append(last.as_dict())
        now = clock()
        if last.state == PASS:
            streak_from = streak_from if streak_from is not None else last.at
            if now - streak_from >= hold:
                return VerifyResult(RECOVERED, f"every recovery line held for {now - streak_from:.0f} s",
                                    started, now, now - streak_from, hold, last, polls, history)
        else:
            streak_from = None
        # A hold already under way at the deadline may finish; a new one may not start.
        if now - window_from >= max_s and (streak_from is None or now - window_from >= max_s + hold):
            held = 0.0 if streak_from is None else now - streak_from
            failing = [r for r in last.reads if r.state == FAIL]
            if last.state == NODATA:
                gaps = ", ".join(f"{r.reading} ({r.error or 'no data'})" for r in last.reads if r.state == NODATA)
                return VerifyResult(UNKNOWN, f"no data for {gaps}: not counted as healthy", started, now, held, hold,
                                    last, polls, history)
            text = ", ".join(f"{r.reading} {r.value} (needs {r.op} {r.threshold})" for r in failing)
            return VerifyResult(NOT_RECOVERED, f"not recovered after {now - window_from:.0f} s: {text or 'hold not reached'}",
                                started, now, held, hold, last, polls, history)
        await sleep(poll_s)
