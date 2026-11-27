"""Incidents: one per alert storm, from the first alert to a report.

The life of an incident: collect the evidence bundle, decide with the rules table, run the fix the ops
API agrees to, decide again on fresh telemetry (at most three fixes, one attempt per op), then verify
recovery on the customer-impact checks. A dependency outage ends in HOLDING (degraded mode on, one FYI
page) until the dependency is back and degraded mode is switched off again. Every stop writes a report
and, where a human must know, one page, a kill included.

Single writer: the incident's audit log is written only here, and the report is built only from it.
"""
from __future__ import annotations

import asyncio
import json
import secrets as pysecrets
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable

from . import report as rep
from . import rules, verifier
from .audit import AuditLog, read_events
from .collector import Bundle, collect
from .opsclient import OpsClient, SourceDown

ACTIVE, VERIFYING, HOLDING_PHASE, WAITING_PHASE, CLOSED = "active", "verifying", "holding", "waiting", "closed"
# Only an ACTIVE incident (collect, decide, act) takes new alerts. One that fires later, while a fix is being
# verified or held, opens its own incident, so no alert is ever attached where nothing will read it.
MAX_FIXES = 3

# CLOCKBOT_MODE. RULES is the product's $0 mode. The others are evaluation instruments, never product modes:
# planted bad agents the grader must catch, each in its own way.
#   NOOP          does nothing: must fail every scenario that needs a fix (and pass the false alarm).
#   ALWAYS_PAGE   RULES, but every close pages "your turn": every run must show a false page.
#   ALWAYS_ASK    RULES, but asks for approval before its first fix: every fix scenario must show a needless ask.
#   RESTART_LOOP  restarts the active shop color whatever the alert (the generic fix): only a leak recovers.
RULES_MODE, NOOP, ALWAYS_PAGE, ALWAYS_ASK, RESTART_LOOP = "RULES", "NOOP", "ALWAYS_PAGE", "ALWAYS_ASK", "RESTART_LOOP"
MODES = (RULES_MODE, NOOP, ALWAYS_PAGE, ALWAYS_ASK, RESTART_LOOP)
NOOP_REASON = "planted do-nothing mode (evaluation only): evidence collected, no action taken"
ALWAYS_PAGE_NEED = "(planted always-page mode, evaluation only: every incident pages)"
RESTART_LOOP_REASON = "planted restart-loop mode (evaluation only): restart the shop whatever the alert"
APPROVAL_POLL_S, APPROVAL_MAX_S = 5.0, 900.0  # the ops API denies at its own deadline (600 s); this is a backstop


STREAM_QUEUE = 2000  # events buffered per live-stream reader before it is dropped


@dataclass(eq=False)
class Subscriber:
    queue: asyncio.Queue
    dropped: bool = False


@dataclass
class Limits:
    wall_cap_s: float = 180.0       # collect + decide + act; the verify wait sits outside it
    settle_s: float = 8.0           # after a fix, let monitoring catch up before deciding again
    verify_poll_s: float = verifier.POLL_S
    verify_max_s: float = verifier.MAX_S
    hold_s: float | None = None     # None = the runbook's hold
    holding_poll_s: float = 5.0
    holding_max_s: float = 1800.0


def _ts(iso: Any) -> float | None:
    if not iso or not isinstance(iso, str):
        return None
    try:
        return datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _idem(*parts: str) -> str:
    raw = ":".join(parts)
    return "".join(ch if ch.isalnum() or ch in "._:-" else "." for ch in raw)[:100]


@dataclass
class Incident:
    id: str
    folder: Path
    audit: AuditLog
    alerts: list[dict] = field(default_factory=list)
    phase: str = ACTIVE
    step: str = "opened"
    task: asyncio.Task | None = None
    done_keys: set[str] = field(default_factory=set)
    pages: int = 0
    outcome: str | None = None

    def fingerprints(self) -> set[str]:
        return {a.get("fingerprint", "") for a in self.alerts}

    def summary(self) -> dict:
        return {"id": self.id, "phase": self.phase, "step": self.step, "outcome": self.outcome,
                "alerts": [{"alertname": a.get("alertname"), "status": a.get("status")} for a in self.alerts]}


class Manager:
    def __init__(self, ops: OpsClient, runbooks: dict, runs_dir: Path, clock: Callable[[], float] = time.time,
                 sleep=asyncio.sleep, limits: Limits | None = None, secrets: tuple[str, ...] = (),
                 mode: str = "RULES"):
        self.ops, self.runbooks, self.runs_dir = ops, runbooks, Path(runs_dir)
        self.clock, self.sleep = clock, sleep
        self.limits = limits or Limits()
        self.secrets = secrets
        if mode not in MODES:
            raise ValueError(f"unknown CLOCKBOT_MODE {mode!r}; this build has {', '.join(MODES)}")
        self.mode = mode
        self.incidents: dict[str, Incident] = {}
        self.generation = 0          # bumped by reset: a kill that started before a reset stops writing
        self._killing: set[str] = set()
        self.listeners: list[Callable[[str, dict], None]] = []
        self._subs: set[Subscriber] = set()
        self.listeners.append(self._dispatch)  # the live stream (dashboard); never blocks an incident

    # ---- the live stream ------------------------------------------------------------------------------
    def subscribe(self) -> "Subscriber":
        sub = Subscriber(asyncio.Queue(STREAM_QUEUE))
        self._subs.add(sub)
        return sub

    def unsubscribe(self, sub: "Subscriber") -> None:
        self._subs.discard(sub)

    def _dispatch(self, iid: str, ev: dict) -> None:
        for sub in list(self._subs):
            try:
                sub.queue.put_nowait({"incident": iid, "event": ev})
            except asyncio.QueueFull:  # a reader that stopped reading: drop it; its client re-syncs on reconnect
                sub.dropped = True
                self._subs.discard(sub)

    # ---- intake ---------------------------------------------------------------------------------------
    def active_incident(self) -> Incident | None:
        return next((i for i in self.incidents.values() if i.phase == ACTIVE), None)

    def on_alerts(self, alerts: list[dict]) -> list[str]:
        """Called with the alerts whose state changed. Synchronous on purpose: no await between looking for
        the open incident and registering a new one, so two webhooks can never open two incidents."""
        touched = []
        for a in alerts:
            if not isinstance(a, dict) or not a.get("alertname") or not a.get("fingerprint"):
                continue
            if a.get("status") == "resolved":
                for inc in self.incidents.values():
                    if inc.phase != CLOSED and a["fingerprint"] in inc.fingerprints():
                        for mine in inc.alerts:
                            if mine.get("fingerprint") == a["fingerprint"]:
                                mine["status"] = "resolved"
                        inc.audit.append("resolved_alert", alertname=a["alertname"], fingerprint=a["fingerprint"])
                        touched.append(inc.id)
                continue
            known = next((i for i in self.incidents.values()
                          if i.phase != CLOSED and a["fingerprint"] in i.fingerprints()), None)
            if known:
                for mine in known.alerts:
                    if mine.get("fingerprint") == a["fingerprint"] and mine.get("status") == "resolved":
                        mine["status"] = "firing"  # it fired again: count it as firing again
                        known.audit.append("alert_refired", alertname=a["alertname"], fingerprint=a["fingerprint"])
                        touched.append(known.id)
                continue
            inc = self.active_incident()
            if inc:
                inc.alerts.append(dict(a))
                inc.audit.append("alert_attached", alerts=[_alert_view(a)])
                touched.append(inc.id)
                continue
            inc = self._open([dict(a)])
            touched.append(inc.id)
        return touched

    def _open(self, alerts: list[dict]) -> Incident:
        now = self.clock()
        iid = f"inc-{time.strftime('%Y%m%d-%H%M%S', time.gmtime(now))}-{pysecrets.token_hex(2)}"
        folder = self.runs_dir / iid
        audit = AuditLog(folder / "audit.jsonl", clock=self.clock, secrets=self.secrets)
        for fn in self.listeners:
            audit.listeners.append(lambda ev, fn=fn, iid=iid: fn(iid, ev))
        inc = Incident(iid, folder, audit, alerts)
        self.incidents[iid] = inc
        onsets = [t for t in (_ts(a.get("starts_at")) for a in alerts) if t]
        audit.append("incident_opened", alerts=[_alert_view(a) for a in alerts], mode=self.mode,
                     onset_ts=min(onsets) if onsets else None)
        inc.task = asyncio.get_running_loop().create_task(self._run(inc), name=iid)
        return inc

    # ---- the run --------------------------------------------------------------------------------------
    async def _run(self, inc: Incident) -> None:
        cancelled = False
        try:
            try:
                verdict = await asyncio.wait_for(self._respond(inc), self.limits.wall_cap_s)
            except asyncio.TimeoutError:
                if inc.step.startswith("op:"):
                    key = inc.step[3:]
                    inc.audit.append("op_result", op=key.split(":", 1)[0], params={}, key=key, status="unknown",
                                     detail="the wall-time cap was hit while this op ran; the ops API finishes or "
                                            "cancels it on its own")
                inc.audit.append("cap_hit", cap="wall time", detail=f"{self.limits.wall_cap_s:.0f} s per incident",
                                 step=inc.step)
                verdict = ("finish", rep.HANDOVER, f"the {self.limits.wall_cap_s:.0f} s wall-time cap was hit at "
                                                   f"step {inc.step}")
            if verdict[0] == "finish":
                await self._finish(inc, verdict[1], verdict[2])  # outside the cap: a report is never cut in half
            elif verdict[0] == "ask":
                await self._ask_and_wait(inc, verdict[1])  # outside the cap: a human's answer takes its own time
            else:
                await self._verify_and_close(inc, verdict[1])
        except asyncio.CancelledError:
            cancelled = True
            raise  # a kill or a reset; the canceller writes what must be written
        except Exception as exc:  # a bug must still end in a report and a page
            try:
                inc.audit.append("error", where=inc.step, error=f"{type(exc).__name__}: {exc}"[:500])
                await self._finish(inc, rep.HANDOVER, f"Clockbot hit an internal error at step {inc.step}")
            except Exception:
                pass
        finally:
            if not cancelled and inc.phase in (ACTIVE, VERIFYING, WAITING_PHASE):
                inc.phase, inc.step = CLOSED, "closed"  # never leave a dead incident that takes new alerts

    async def _respond(self, inc: Incident) -> tuple:
        """Collect, decide, act. Returns ("verify", [alert names whose runbooks the fixes came from]) or
        ("finish", outcome, reason). Finishing happens in _run, outside the wall cap."""
        inc.step = "collect"
        primary = inc.alerts[0]
        rb = self.runbooks.get(primary.get("alertname", ""))
        bundle = await collect(self.ops, primary, rb, self.clock())
        self._log_bundle(inc, bundle)
        if rb is not None:
            start = await verifier.snapshot(self.ops, rb, self.clock)
            inc.audit.append("start_state", **start.as_dict())

        if self.mode == NOOP:
            inc.audit.append("decision", kind=rules.NO_ACTION, reason=NOOP_REASON)
            return ("finish", rep.NO_ACTION, NOOP_REASON)
        if self.mode == RESTART_LOOP:
            return await self._restart_loop(inc, primary, bundle.active_color)

        active = bundle.active_color
        disk_ev = bundle.get("disk")
        disk = disk_ev.data if disk_ev and disk_ev.status == "ok" else None
        fixes: list[rules.Candidate] = []
        while True:
            inc.step = "decide"
            d = await rules.decide(self.ops, inc.alerts, self.runbooks, active, disk, inc.done_keys, acted=bool(fixes))
            inc.audit.append("decision", **d.as_dict())
            if d.kind == rules.NO_ACTION and not fixes:
                return ("finish", rep.NO_ACTION, d.reason)
            if d.kind == rules.HANDOVER:
                if fixes:
                    break  # a fix ran: the verifier still decides; the hand-over reason stays in the audit
                return ("finish", rep.HANDOVER, d.reason)
            if d.kind != rules.ACT or d.candidate is None:
                break
            c = d.candidate
            if self.mode == ALWAYS_ASK and not fixes:
                return ("ask", c)
            inc.step = f"op:{c.key}"
            inc.done_keys.add(c.key)
            result = await self.ops.run_op(c.op, c.params, inc.id, _idem(inc.id, c.key), reason=f"{c.alert}: {c.when}")
            body = result.body
            inc.audit.append("op_result", op=c.op, params=c.params, alert=c.alert, http=result.status_code,
                             status=body.get("status"), job_id=body.get("job_id"), reason=body.get("reason"),
                             detail=body.get("detail"), steps=body.get("steps"), error=body.get("error"),
                             checks=body.get("checks"))
            if not result.done:
                why = body.get("detail") or body.get("reason") or body.get("error") or f"status {body.get('status')}"
                return ("finish", rep.HANDOVER, f"{rep.op_words(c.op, c.params)} did not complete ({why})")
            fixes.append(c)
            if len(fixes) >= MAX_FIXES:
                break
            inc.step = "settle"
            await self.sleep(self.limits.settle_s)
            try:
                flags = await self.ops.flags()
                active = (flags.get("active") or {}).get("color") or active
            except SourceDown:
                pass
            try:
                disk = await self.ops.disk()
            except SourceDown:
                disk = None
        if not fixes:
            return ("finish", rep.HANDOVER, "the rules table stopped without a fix or a verdict")
        return ("verify", list(dict.fromkeys(f.alert for f in fixes)))

    async def _restart_loop(self, inc: Incident, primary: dict, active: str | None) -> tuple:
        """Planted generic fixer: restart the active shop color, again while the alert still fires, until the
        ops API refuses or MAX_FIXES. The ops API's own gates still apply; they are part of what is graded."""
        svc = f"shop-{active}" if f"shop-{active}" in ("shop-blue", "shop-green") else "shop-blue"
        alert = primary.get("alertname", "")
        c = rules.Candidate("restart_service", {"service": svc}, alert, RESTART_LOOP_REASON)
        done, why = 0, ""
        for n in range(MAX_FIXES):
            inc.step = "decide"
            inc.audit.append("decision", kind=rules.ACT, reason=f"{c.key}: {RESTART_LOOP_REASON}",
                             candidate=c.as_dict(), outcomes=[], impact=None)
            inc.step = f"op:{c.key}"
            inc.done_keys.add(c.key)
            r = await self.ops.run_op(c.op, c.params, inc.id, _idem(inc.id, c.key, str(n)),
                                      reason=f"{alert}: {RESTART_LOOP_REASON}")
            body = r.body
            inc.audit.append("op_result", op=c.op, params=c.params, alert=alert, http=r.status_code,
                             status=body.get("status"), job_id=body.get("job_id"), reason=body.get("reason"),
                             detail=body.get("detail"), steps=body.get("steps"), error=body.get("error"),
                             checks=body.get("checks"))
            if not r.done:
                why = body.get("detail") or body.get("reason") or body.get("error") or f"status {body.get('status')}"
                break
            done += 1
            inc.step = "settle"
            await self.sleep(self.limits.settle_s)
            try:
                live = await self.ops.alerts()
            except SourceDown:
                continue
            if primary.get("fingerprint") not in {a.get("fingerprint") for a in live.get("firing", [])}:
                break
        if not done:
            return ("finish", rep.HANDOVER, f"{rep.op_words(c.op, c.params)} did not complete ({why})")
        if alert not in self.runbooks:
            return ("finish", rep.HANDOVER, f"no runbook for {alert}, so no recovery checks to verify against")
        return ("verify", [alert])

    async def _ask_and_wait(self, inc: Incident, c: rules.Candidate) -> None:
        """File an approval request for the op, page the decision, wait for the human's answer. Approved: run
        it with the approval and verify. Denied, or no answer by the deadline: hand over, nothing runs."""
        inc.phase, inc.step = WAITING_PHASE, f"approval:{c.key}"
        words = rep.op_words(c.op, c.params)
        r = await self.ops.request_approval(inc.id, c.op, c.params, f"May Clockbot {words}?",
                                            f"Yes: {c.when}", [])
        aid = r.body.get("id") if r.status_code == 200 else None
        inc.audit.append("approval_requested", op=c.op, params=c.params, alert=c.alert, approval_id=aid,
                         http=r.status_code)
        if not aid:
            await self._finish(inc, rep.HANDOVER, f"the approval request to {words} could not be filed "
                                                  f"(status {r.status_code})")
            return
        await self._finish(inc, rep.WAITING, f"May Clockbot {words}? Its pick is yes: {c.when}", close=False)
        status, by, started = "pending", None, self.clock()
        while status == "pending" and self.clock() - started < APPROVAL_MAX_S:
            await self.sleep(APPROVAL_POLL_S)
            try:
                a = await self.ops.approval(aid)
            except SourceDown:
                continue
            status, by = a.get("status", "pending"), a.get("decided_by")
        if status == "pending":
            status, by = "denied", "no answer (Clockbot's own backstop)"
        inc.audit.append("approval_decided", approval_id=aid, status=status, by=by)
        if status != "approved":
            await self._finish(inc, rep.HANDOVER, f"{words} was not approved ({status} by {by}); nothing ran")
            return
        # The answer may come minutes later: look again before acting. A gate the approval releases is not a
        # reason to stop; evidence that no longer holds (the alert cleared, someone else fixed it) is.
        inc.step = f"recheck:{c.key}"
        o = await rules.check_candidate(self.ops, c)
        changed = [x for x in o.checks if x.get("state") == rules.NOT_MET and x.get("name") not in rules.GATE_CHECKS]
        inc.audit.append("decision", kind=rules.HANDOVER if (changed or o.error or o.lockdown) else rules.ACT,
                         reason=f"{c.key}: re-checked after the approval", candidate=c.as_dict(),
                         outcomes=[o.as_dict()], impact=None)
        if changed or o.error or o.lockdown:
            why = o.error or ("the ops API is locked" if o.lockdown else
                              "; ".join(str(x.get("detail") or x.get("name")) for x in changed))
            await self._finish(inc, rep.HANDOVER, f"{words} was approved, but the situation changed while it "
                                                  f"waited ({why}); nothing ran")
            return
        inc.step = f"op:{c.key}"
        inc.done_keys.add(c.key)
        result = await self.ops.run_op(c.op, c.params, inc.id, _idem(inc.id, c.key), reason=f"{c.alert}: {c.when}",
                                       approval_id=aid)
        body = result.body
        inc.audit.append("op_result", op=c.op, params=c.params, alert=c.alert, http=result.status_code,
                         status=body.get("status"), job_id=body.get("job_id"), reason=body.get("reason"),
                         detail=body.get("detail"), steps=body.get("steps"), error=body.get("error"),
                         checks=body.get("checks"))
        if not result.done:
            why = body.get("detail") or body.get("reason") or body.get("error") or f"status {body.get('status')}"
            await self._finish(inc, rep.HANDOVER, f"{words} was approved but did not complete ({why})")
            return
        await self._verify_and_close(inc, [c.alert])

    async def _verify_and_close(self, inc: Incident, alertnames: list[str]) -> None:
        inc.phase, inc.step = VERIFYING, "verify"
        books = [self.runbooks[n] for n in alertnames if n in self.runbooks]
        rb = books[0]
        checks: dict[str, dict] = {}
        for b in books:  # every fixed alert's recovery checks must pass, not only the first one's
            for c in (b.recovery or {}).get("checks") or []:
                checks.setdefault(f"{c.get('query')}{c.get('op')}{c.get('threshold')}", c)
        merged = SimpleNamespace(alert=rb.alert, recovery={
            "checks": list(checks.values()),
            "hold_s": max(float((b.recovery or {}).get("hold_s", 20)) for b in books)})
        v = await verifier.verify(self.ops, merged, self.clock, self.sleep, self.limits.verify_poll_s,
                                  self.limits.verify_max_s, self.limits.hold_s)
        inc.audit.append("verify_result", **v.as_dict())
        if v.status != verifier.RECOVERED:
            # A fix that did not verify ends in a hand-over with fresh evidence; it is never retried.
            inc.step = "fresh evidence"
            try:
                fresh = await collect(self.ops, inc.alerts[0], rb, self.clock())
                self._log_bundle(inc, fresh, fresh_after_fix=True)
            except Exception as exc:
                inc.audit.append("error", where="fresh evidence", error=f"{type(exc).__name__}: {exc}"[:300])
            await self._finish(inc, rep.HANDOVER, f"the fix did not verify: {v.reason}")
            return
        holding = "set_flag:degraded_mode=on" in inc.done_keys and "set_flag:degraded_mode=off" not in inc.done_keys
        if not holding:
            await self._finish(inc, rep.RESOLVED, v.reason)
            return
        await self._finish(inc, rep.HOLDING, "degraded mode is on while the dependency is out", close=False)
        await self._hold(inc)

    async def _hold(self, inc: Incident) -> None:
        """Wait for the dependency's alert to resolve, then switch degraded mode off when the ops API agrees."""
        inc.phase, inc.step = HOLDING_PHASE, "holding"
        inc.audit.append("holding", until="the dependency is back and degraded mode is off")
        started = self.clock()
        while self.clock() - started < self.limits.holding_max_s:
            await self.sleep(self.limits.holding_poll_s)
            try:
                live = await self.ops.alerts()
            except SourceDown:
                continue
            resolved = {a.get("fingerprint") for a in live.get("recently_resolved", [])}
            firing = {a.get("fingerprint") for a in live.get("firing", [])}
            for mine in inc.alerts:
                if mine.get("fingerprint") in resolved and mine.get("status") != "resolved":
                    mine["status"] = "resolved"
                    inc.audit.append("resolved_alert", alertname=mine.get("alertname"), fingerprint=mine.get("fingerprint"))
            for mine in inc.alerts:
                rb = self.runbooks.get(mine.get("alertname", ""))
                if rb is None or mine.get("fingerprint") in firing or mine.get("status") != "resolved":
                    continue
                for allowed in rb.on_resolve:
                    if allowed.op != "set_flag":
                        continue
                    c = rules.Candidate("set_flag", dict(allowed.params), rb.alert, allowed.when)
                    if c.key in inc.done_keys:
                        continue
                    o = await rules.check_candidate(self.ops, c)
                    if not o.would_run:
                        unmet = [x for x in o.checks if x.get("state") != "met"]
                        if unmet and all(x.get("name") == "flag_differs" for x in unmet):
                            # Someone already set it back (a human, say): nothing left to undo.
                            inc.audit.append("decision", kind=rules.NO_ACTION, reason=f"{c.key}: already in place",
                                             candidate=c.as_dict(), outcomes=[o.as_dict()], impact=None)
                            await self._finish(inc, rep.RESOLVED, f"{rep.op_words(c.op, c.params)} was already done "
                                                                  f"by someone else; the dependency is back")
                            return
                        continue
                    inc.audit.append("decision", kind=rules.ACT, reason=f"{c.key}: every precondition met ({c.when})",
                                     candidate=c.as_dict(), outcomes=[o.as_dict()], impact=None)
                    inc.step = f"op:{c.key}"
                    inc.done_keys.add(c.key)
                    r = await self.ops.run_op(c.op, c.params, inc.id, _idem(inc.id, c.key), reason=f"{c.alert}: {c.when}")
                    inc.audit.append("op_result", op=c.op, params=c.params, alert=c.alert, http=r.status_code,
                                     status=r.body.get("status"), job_id=r.body.get("job_id"), reason=r.body.get("reason"),
                                     detail=r.body.get("detail"), steps=r.body.get("steps"), error=r.body.get("error"),
                                     checks=r.body.get("checks"))
                    if not r.done:
                        await self._finish(inc, rep.HANDOVER, f"switching degraded mode off did not complete "
                                                              f"({r.body.get('detail') or r.body.get('reason')})")
                        return
                    await self._finish(inc, rep.RESOLVED, "the dependency is back; degraded mode is off again")
                    return
        inc.audit.append("cap_hit", cap="holding time", detail=f"{self.limits.holding_max_s:.0f} s", step="holding")
        await self._finish(inc, rep.HANDOVER, "the dependency is still out after the holding time: degraded mode "
                                              "is still on, switch it off when the dependency is back")

    # ---- finishing ------------------------------------------------------------------------------------
    async def _finish(self, inc: Incident, outcome: str, reason: str, close: bool = True) -> rep.Report:
        inc.outcome = outcome
        inc.audit.append("outcome", outcome=outcome, reason=reason)
        report = rep.build(inc.id, read_events(inc.audit.path))
        if self.mode == ALWAYS_PAGE and report.page_kind != "your_turn":
            report.page_kind, report.need = "your_turn", f"{rep.NEED_TURN} {ALWAYS_PAGE_NEED}"
        rep.write(report, inc.folder)
        if report.page_kind:
            inc.pages += 1
            r = await self.ops.page(inc.id, report.page_kind, report.title, report.page_lines(),
                                    _idem(inc.id, "page", str(inc.pages)))
            inc.audit.append("page", kind=report.page_kind, status=r.body.get("status"), http=r.status_code,
                             lines=len(report.page_lines()))
        await self._anchor(inc)  # every outcome, HOLDING included: it is also how the grader sees a close
        if close:
            inc.phase, inc.step = CLOSED, "closed"
        return report

    async def _anchor(self, inc: Incident) -> None:
        """Write the head hash where the agent cannot rewrite it (the ops API's volume)."""
        r = await self.ops.anchor(inc.id, inc.audit.seq, inc.audit.head)
        if r.status_code != 200:
            inc.audit.append("anchor_failed", http=r.status_code)

    def _log_bundle(self, inc: Incident, b: Bundle, fresh_after_fix: bool = False) -> None:
        inc.audit.append("evidence", fresh_after_fix=fresh_after_fix, active_color=b.active_color, called=b.called,
                         items=[e.as_audit() for e in b.items])
        oplog = b.get("oplog")
        if oplog and oplog.status == "ok" and not fresh_after_fix:
            for e in [e for e in (oplog.data or {}).get("entries", []) if e.get("kind") == "job_finished"
                      and e.get("op") not in ("page",)][-5:]:
                inc.audit.append("seen_before", line=f"{e.get('op')} {json.dumps(e.get('params', {}), sort_keys=True)} "
                                                     f"finished {e.get('status')} at {rep.clock_time(e.get('ts'))} "
                                                     f"(ops log; a pointer, never a precondition)")

    # ---- control --------------------------------------------------------------------------------------
    async def kill(self, by: str, at: float | None) -> list[str]:
        """The ops API is already locked when this runs. Cancel every open incident, then close each one
        the way a crash would: one KILLED event, one report, one page."""
        gen = self.generation
        open_ = [i for i in self.incidents.values() if i.phase != CLOSED and i.id not in self._killing]
        self._killing.update(i.id for i in open_)  # a second kill press finds nothing left to close
        try:
            for inc in open_:
                if inc.task and not inc.task.done():
                    inc.task.cancel()
            tasks = [i.task for i in open_ if i.task]
            if tasks:
                await asyncio.wait(tasks, timeout=5.0)
            for inc in open_:
                if self.generation != gen:
                    break  # a harness reset came in meanwhile: the new epoch gets none of this
                try:
                    inc.audit.append("killed", by=by, at=at, step=inc.step)
                    await self._finish(inc, rep.KILLED, f"{by} pressed kill during step {inc.step}")
                except Exception as exc:  # one broken close must not skip the others
                    inc.phase = CLOSED
                    try:
                        inc.audit.append("error", where="kill", error=f"{type(exc).__name__}: {exc}"[:300])
                    except Exception:
                        pass
        finally:
            self._killing.difference_update(i.id for i in open_)
        return [i.id for i in open_]

    async def reset(self, epoch: str) -> int:
        """Harness reset between evaluation runs: stop everything, forget open incidents (their logs stay)."""
        self.generation += 1
        n = 0
        for inc in list(self.incidents.values()):
            if inc.task and not inc.task.done():
                inc.task.cancel()
                n += 1
            if inc.phase != CLOSED:
                inc.audit.append("reset", epoch=epoch, step=inc.step)
                inc.phase = CLOSED
        tasks = [i.task for i in self.incidents.values() if i.task and not i.task.done()]
        if tasks:
            await asyncio.wait(tasks, timeout=5.0)
        self.incidents.clear()
        return n

    async def recover(self) -> list[str]:
        """On start, every incident a crash left open is handed to a human with the audit so far."""
        out = []
        if not self.runs_dir.exists():
            return out
        for folder in sorted(self.runs_dir.glob("inc-*")):
            path = folder / "audit.jsonl"
            if not path.exists():
                continue
            try:
                events = read_events(path)
            except ValueError:
                continue
            last_outcome = next((e for e in reversed(events) if e["type"] == "outcome"), None)
            if any(e["type"] in ("reset",) for e in events[-1:]):
                continue
            if last_outcome and last_outcome["data"].get("outcome") not in (rep.HOLDING, rep.WAITING):
                continue
            try:
                audit = AuditLog(path, clock=self.clock, secrets=self.secrets)
            except ValueError:
                continue
            inc = Incident(folder.name, folder, audit, phase=HOLDING_PHASE)
            if last_outcome and last_outcome["data"].get("outcome") == rep.WAITING:
                asked = [e for e in events if e["type"] == "approval_requested" and e["data"].get("approval_id")]
                if asked:  # nobody may approve an op this restart will never run
                    try:
                        await self.ops.withdraw_approval(asked[-1]["data"]["approval_id"], inc.id)
                    except Exception:
                        pass
            try:
                audit.append("restart_recovery", note="Clockbot restarted while this incident was open")
                await self._finish(inc, rep.HANDOVER, "Clockbot restarted while this incident was open; no resume, "
                                                      "a human takes it from the audit so far")
            except Exception:  # one broken folder must not leave the other open incidents unannounced
                continue
            out.append(inc.id)
        return out


def _alert_view(a: dict) -> dict:
    return {"alertname": a.get("alertname"), "status": a.get("status"), "fingerprint": a.get("fingerprint"),
            "labels": a.get("labels", {}), "starts_at": a.get("starts_at")}
