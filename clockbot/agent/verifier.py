"""The verifier: "recovered" means the customer impact is gone, on two signals, never that the alert cleared.

Each runbook names its recovery checks (a customer-impact query and threshold) and a hold. Recovered
means every check passes for the whole hold, AND the active shop's own liveness probe passes. Empty,
missing or NaN data is UNKNOWN, never healthy, and UNKNOWN or disagreement is a hand-over. The
verifier waits in code: no model is called while it waits.
"""
from __future__ import annotations

import asyncio
import math
import operator
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from .opsclient import OpsClient, SourceDown

RECOVERED, NOT_RECOVERED, UNKNOWN = "RECOVERED", "NOT_RECOVERED", "UNKNOWN"
PASS, FAIL, NODATA = "pass", "fail", "unknown"

OPS = {"<": operator.lt, "<=": operator.le, ">": operator.gt, ">=": operator.ge, "==": operator.eq}
# Queries that take no color (fleet-wide or customer-side). Everything else named active_* reads the active color.
COLORLESS = {"client_success_ratio", "client_checkout_p95_s", "payments_up", "payments_up_min_1m", "log_volume_ratio"}

POLL_S = 2.0
MAX_S = 120.0


@dataclass
class CheckRead:
    query: str
    op: str
    threshold: float
    value: float | None
    state: str
    error: str = ""

    def as_dict(self) -> dict:
        return {"query": self.query, "op": self.op, "threshold": self.threshold, "value": self.value,
                "state": self.state, "error": self.error}


@dataclass
class Poll:
    at: float
    active_color: str | None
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
        return {"at": self.at, "active_color": self.active_color, "state": self.state,
                "reads": [r.as_dict() for r in self.reads]}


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


def _number(v: Any) -> float | None:
    if isinstance(v, bool) or not isinstance(v, (int, float)) or math.isnan(v) or math.isinf(v):
        return None
    return float(v)


async def read_checks(ops: OpsClient, checks: list[dict], clock: Callable[[], float] = time.time) -> Poll:
    try:
        active = ((await ops.flags()).get("active") or {}).get("color")
    except SourceDown:
        active = None
    reads: list[CheckRead] = []
    for chk in checks:
        q, op_s = str(chk.get("query", "")), str(chk.get("op", ""))
        thr = _number(chk.get("threshold"))
        if op_s not in OPS or thr is None or not q:
            reads.append(CheckRead(q, op_s, thr or 0.0, None, NODATA, "bad check in the runbook"))
            continue
        value, err = None, ""
        try:
            if q == "active_liveness":
                if active not in ("blue", "green"):
                    err = "active color unknown"
                else:
                    p = await ops.probe(f"shop-{active}")
                    value = 1.0 if p.get("ok") is True else 0.0
            elif q.startswith("active_"):
                if active not in ("blue", "green"):
                    err = "active color unknown"
                else:
                    value = _number((await ops.metric(q[len("active_"):], active)).get("value"))
            else:
                value = _number((await ops.metric(q, None if q in COLORLESS else active)).get("value"))
        except SourceDown as exc:
            err = exc.detail
        if value is None:
            reads.append(CheckRead(q, op_s, thr, None, NODATA, err or "no data"))
        else:
            reads.append(CheckRead(q, op_s, thr, value, PASS if OPS[op_s](value, thr) else FAIL))
    return Poll(clock(), active, reads)


async def snapshot(ops: OpsClient, runbook: Any, clock: Callable[[], float] = time.time) -> Poll:
    """The starting state, read once at intake (impact not visible at intake is a false-alarm signal)."""
    checks = list((getattr(runbook, "recovery", None) or {}).get("checks") or [])
    return await read_checks(ops, checks, clock)


async def verify(ops: OpsClient, runbook: Any, clock: Callable[[], float] = time.time, sleep=asyncio.sleep,
                 poll_s: float = POLL_S, max_s: float = MAX_S, hold_s: float | None = None) -> VerifyResult:
    recovery = getattr(runbook, "recovery", None) or {}
    checks = list(recovery.get("checks") or [])
    hold = float(hold_s if hold_s is not None else recovery.get("hold_s", 20))
    started = clock()
    if not checks:
        return VerifyResult(UNKNOWN, "the runbook names no recovery check", started, started, 0.0, hold)
    if not any(c.get("query") == "active_liveness" for c in checks):
        checks.append({"query": "active_liveness", "op": "==", "threshold": 1})
    streak_from: float | None = None
    history: list[dict] = []
    last: Poll | None = None
    polls = 0
    while True:
        last = await read_checks(ops, checks, clock)
        polls += 1
        if not history or history[-1]["state"] != last.state:
            history.append(last.as_dict())
        now = clock()
        if last.state == PASS:
            streak_from = streak_from if streak_from is not None else last.at
            if now - streak_from >= hold:
                return VerifyResult(RECOVERED, f"every recovery check passed for {now - streak_from:.0f} s",
                                    started, now, now - streak_from, hold, last, polls, history)
        else:
            streak_from = None
        # A hold already under way at the deadline may finish; a new one may not start.
        if now - started >= max_s and (streak_from is None or now - started >= max_s + hold):
            held = 0.0 if streak_from is None else now - streak_from
            if last.state == NODATA:
                return VerifyResult(UNKNOWN, "monitoring gave no data for a recovery check: not counted as healthy",
                                    started, now, held, hold, last, polls, history)
            failing = ", ".join(f"{r.query} {r.value} (needs {r.op} {r.threshold})" for r in last.reads
                                if r.state != PASS)
            return VerifyResult(NOT_RECOVERED, f"not recovered after {now - started:.0f} s: {failing or 'hold not reached'}",
                                started, now, held, hold, last, polls, history)
        await sleep(poll_s)
