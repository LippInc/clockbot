"""The rules engine: a code decision table from the firing alerts to one fix or a hand-over. No model.

For every alert attached to the incident, the candidate fixes are the entries of its runbook in the setup file (the
alert's own runbook in listed order, else the service's generated one in verb order), one per target, the member
the service serves through now first. Each candidate is put to the ops API's own precondition check, asked by
action id; the first one the ops API says would run is the answer. The checks that said no are kept: the report
turns them into "ruled out" lines, and a check that could not look ("not_checked") is never reported as ruled out.

When no fix is met, the answer depends on customer impact, read fresh: every impact line of the setup file holding
means nothing to fix; a line failing, a reading missing, or an app with no impact lines at all means a hand-over,
because "I could not tell" must reach a human.
"""
from __future__ import annotations

import contextvars
import json
from dataclasses import dataclass, field
from typing import Any

from .appview import AppView, ViewError, alert_service
from .opsclient import OpsClient, SourceDown
from .verifier import OPS, number

ACT, NO_ACTION, HANDOVER = "ACT", "NO_ACTION", "HANDOVER"
MET, NOT_MET, NOT_CHECKED, GATED = "met", "not_met", "not_checked", "gated"
GATE_CHECKS = ("runbook_allows", "budget", "day_cap", "approved")  # limits on acting, not evidence about the fault
ALLOW_CMD = "python tools/setup.py allow {action} ask"            # how an owner lets a watch action run after a yes

# Lane B's brain imports these two until A3 moves it to the impact lines; nothing in lane A reads them.
SLO_SUCCESS_MIN = 0.99
SLO_CHECKOUT_P95_MAX_S = 1.0

FAULT_CLASSES = ("bad_deploy", "disk_fill", "memory_leak", "dependency_down", "dependency_slow", "service_down",
                 "overload", "false_alarm", "unknown")
CAUSE_BY_VERB = {"rollback": "bad_deploy", "compress_logs": "disk_fill", "scale": "overload"}

# report.py (lane C) calls cause_for with alert names and fix keys only, until lane C's cause.py replaces it. The
# incident that builds the report puts its view, its alerts and the readings of its bundle here first.
REPORT_CONTEXT: contextvars.ContextVar[dict | None] = contextvars.ContextVar("report_context", default=None)


def condition_of(key: str) -> None:
    """Kept for lane B's brain until A3: the per-fix evidence table is gone; a fix's condition is what its own
    checks read (`AppView.check_readings`)."""
    return None


def op_key(op: str, params: dict) -> str:
    """`<action id>`, or `<action id>:<target>` when the params name the target (an action with two or more)."""
    return f"{op}:{params['service']}" if "service" in (params or {}) else op


def op_family(key: str) -> str:
    """'restart_x:web-2' -> 'restart_x'."""
    return key.split(":", 1)[0]


def _target_of_alerts(alerts: list[dict], names: list[str]) -> str:
    for a in alerts:
        if a.get("alertname") in names and alert_service(a):
            return alert_service(a)
    return next((alert_service(a) for a in alerts if alert_service(a)), "unknown")


def cause_for(alertnames: list[str], fix_keys: list[str], outcome: str, impact_state: str | None = None,
              view: AppView | None = None, alerts: list[dict] | None = None, values: dict | None = None) -> dict:
    """The report's structured cause, from the first fix that names one (contract G7). The owner's `cause` wins;
    else by verb: rollback a bad deploy, compress_logs a disk fill, scale an overload, a restart a memory leak when
    one of its own lines reads memory, else a service down; a switch or a run that reads a dependency's readings is
    that dependency down (its `up` read 0) or slow. The target is the alert's service, or that dependency. No fix,
    nothing to fix and every impact line holding is a false alarm. Anything else is unknown (never a guess)."""
    ctx = REPORT_CONTEXT.get() or {}
    view = view or ctx.get("view")
    alerts = alerts if alerts is not None else ctx.get("alerts") or [{"alertname": n} for n in alertnames]
    values = values if values is not None else ctx.get("values") or {}
    target = _target_of_alerts(alerts, alertnames)
    for key in fix_keys:
        aid = op_family(key)
        a = (view.actions.get(aid) if view is not None else None) or {}
        if not a:
            continue
        try:
            reads = view.check_readings(key)
        except ViewError:  # a key the view does not offer (any more): its verb still speaks, its readings do not
            reads = []
        deps = [view.reading_service(r) for r in reads
                if any(view.reading_service(r) in view.depends_on(s) for s in view.services)]
        if a.get("cause") in FAULT_CLASSES:
            dep = deps[0] if deps and a["cause"].startswith("dependency_") else None
            return {"fault_class": a["cause"], "target": dep or target}
        verb = a.get("verb")
        if verb in CAUSE_BY_VERB:
            return {"fault_class": CAUSE_BY_VERB[verb], "target": target}
        if verb == "restart":
            memory = any("memory" in r.rsplit(".", 1)[-1] for r in reads)
            return {"fault_class": "memory_leak" if memory else "service_down", "target": target}
        if verb in ("set_switch", "run_action") and deps:
            up = values.get(f"{deps[0]}.up")
            return {"fault_class": "dependency_down" if up == 0 else "dependency_slow", "target": deps[0]}
    if not fix_keys and outcome == "NO_ACTION" and impact_state == "none":
        return {"fault_class": "false_alarm", "target": target}
    return {"fault_class": "unknown", "target": "unknown"}


@dataclass
class Candidate:
    op: str             # the action id
    params: dict        # {} or {"service": target}
    alert: str          # the alert whose runbook lists it
    when: str           # the action's own `when` lines in words
    key: str = ""

    def __post_init__(self):
        self.key = self.key or op_key(self.op, self.params)

    def as_dict(self) -> dict:
        return {"op": self.op, "params": self.params, "alert": self.alert, "when": self.when, "key": self.key}


@dataclass
class CheckOutcome:
    candidate: Candidate
    would_run: bool
    checks: list[dict] = field(default_factory=list)
    lockdown: bool = False
    error: str = ""     # the check call itself failed: the candidate counts as not checked
    mode: str | None = None            # the action's mode, as the ops API answered it
    needs_approval: bool = False       # an `ask` action: it runs only after a human's yes

    @property
    def state(self) -> str:
        if self.would_run:
            return MET
        if self.error or any(c.get("state") == NOT_CHECKED for c in self.checks):
            return NOT_CHECKED
        evidence = [c for c in self.checks if c.get("name") not in GATE_CHECKS]
        if self.lockdown or (evidence and all(c.get("state") == MET for c in evidence)):
            return GATED  # the evidence supports it; a limit, the mode or the lockdown held it back
        return NOT_MET

    def as_dict(self) -> dict:
        out = {**self.candidate.as_dict(), "would_run": self.would_run, "state": self.state,
               "checks": self.checks, "lockdown": self.lockdown, "error": self.error}
        if self.mode:
            out["mode"] = self.mode
        if self.needs_approval:
            out["needs_approval"] = True
        if self.mode == "watch" and self.state == GATED:
            out["allow_cmd"] = ALLOW_CMD.format(action=self.candidate.op)
        return out


@dataclass
class ImpactLine:
    reading: str
    op: str
    value: Any
    actual: float | None
    why: str = ""

    @property
    def ok(self) -> bool | None:
        if self.actual is None or self.op not in OPS or number(self.value) is None:
            return None
        return bool(OPS[self.op](self.actual, self.value))

    def as_dict(self) -> dict:
        out = {"reading": self.reading, "op": self.op, "value": self.value, "actual": self.actual, "ok": self.ok}
        if self.why:
            out["why"] = self.why
        return out


@dataclass
class Impact:
    lines: list[ImpactLine] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    @property
    def state(self) -> str:
        """'none' (every impact line holds), 'impact' (a line fails), or 'unknown' (no lines at all, or a reading
        missing: never read as fine)."""
        if not self.lines or any(ln.ok is None for ln in self.lines):
            return "unknown"
        return "none" if all(ln.ok for ln in self.lines) else "impact"

    def words(self) -> str:
        if not self.lines:
            return "this app declares no impact lines, so customers being fine cannot be shown"
        return "; ".join(f"{ln.reading} {ln.actual if ln.actual is not None else 'not checked'} (needs {ln.op} {ln.value})"
                         for ln in self.lines)

    def as_dict(self) -> dict:
        return {"state": self.state, "lines": [ln.as_dict() for ln in self.lines], "errors": self.errors}


@dataclass
class Decision:
    kind: str                       # ACT | NO_ACTION | HANDOVER
    reason: str
    candidate: Candidate | None = None
    outcomes: list[CheckOutcome] = field(default_factory=list)
    impact: Impact | None = None

    def as_dict(self) -> dict:
        return {"kind": self.kind, "reason": self.reason,
                "candidate": self.candidate.as_dict() if self.candidate else None,
                "outcomes": [o.as_dict() for o in self.outcomes],
                "impact": self.impact.as_dict() if self.impact else None}


def restarted_services(view: AppView, done: set[str]) -> set[str]:
    """The services this incident restarted itself: each restart target and the services it is a member of."""
    out: set[str] = set()
    for key in done:
        aid, _, target = key.partition(":")
        a = view.actions.get(aid)
        if not a or a.get("verb") != "restart":
            continue
        t = target or view.target_of(aid, {})
        if t:
            out |= {t, *view.parents(t)}
    return out


def _reads_restarts(view: AppView, aid: str, services: set[str]) -> bool:
    return any(c["reading"].endswith(".clockbot_restarts_1h") and c["reading"].rsplit(".", 1)[0] in services
               for c in view.actions[aid].get("when") or [])


def candidates(alerts: list[dict], view: AppView, resolved: dict | None, done: set[str]) -> list[Candidate]:
    """Every runbook entry of every firing alert, one per target, in try order.

    `done` holds the keys this incident already ran or tried: one attempt per key, never a loop. A candidate whose
    `when` reads `<service>.clockbot_restarts_1h` is skipped once this incident restarted that service itself (a
    restart of its own is no recurrence)."""
    out: list[Candidate] = []
    seen: set[str] = set()
    resolved = resolved or {}
    restarted = restarted_services(view, done)
    for alert in alerts:
        if alert.get("status", "firing") != "firing":
            continue
        name, service = alert.get("alertname", ""), alert_service(alert)
        for aid, _phase in view.runbook_entries(name, service, "firing"):
            if not view.offered(aid) or _reads_restarts(view, aid, restarted):
                continue
            targets = list(dict.fromkeys(view.actions[aid]["targets"]))
            if len(targets) >= 2:
                served = resolved.get(service or "")
                targets.sort(key=lambda t: t != served)
                pairs = [({"service": t}, t) for t in targets]
            else:
                pairs = [({}, targets[0] if targets else None)]
            for params, target in pairs:
                c = Candidate(aid, params, name, view.when_words(aid, target), view.key_of(aid, params))
                if c.key in done or c.key in seen:
                    continue
                seen.add(c.key)
                out.append(c)
    return out


async def check_candidate(ops: OpsClient, c: Candidate) -> CheckOutcome:
    r = await ops.check(c.op, c.params)
    if r.status_code != 200:
        return CheckOutcome(c, False, error=f"check refused: status {r.status_code} {json.dumps(r.body)[:200]}")
    return CheckOutcome(c, bool(r.body.get("would_run")), list(r.body.get("checks") or []),
                        bool(r.body.get("lockdown")), mode=r.body.get("mode"),
                        needs_approval=bool(r.body.get("needs_approval")))


async def read_impact(ops: OpsClient, view: AppView) -> Impact:
    """Every impact line of the view, read now. No lines, or a line that could not be read, is unknown."""
    lines = view.impact_lines
    if not lines:
        return Impact([], ["this app declares no impact lines"])
    try:
        got = await ops.readings([ln["reading"] for ln in lines])
    except SourceDown as exc:
        return Impact([ImpactLine(ln["reading"], ln["op"], ln["value"], None, "not read") for ln in lines],
                      [f"readings: {exc.detail}"])
    out, errors = [], []
    for ln in lines:
        a = got.get(ln["reading"]) if isinstance(got, dict) else None
        v = number(a.get("value")) if isinstance(a, dict) and a.get("state") == "ok" else None
        why = "" if v is not None else str((a or {}).get("why") or "no data")[:120]
        if why:
            errors.append(f"{ln['reading']}: {why}")
        out.append(ImpactLine(ln["reading"], ln["op"], ln["value"], float(v) if v is not None else None, why))
    return Impact(out, errors)


def unbound(alerts: list[dict], view: AppView) -> list[str]:
    """`<alert> on <service>` for each alert no runbook entry is bound to."""
    out = []
    for a in alerts:
        name, svc = a.get("alertname", "?"), alert_service(a)
        if not view.runbook_entries(name, svc):
            out.append(f"{name} on {svc}" if svc else f"{name} (it names no service)")
    return out


def _held_why(o: CheckOutcome) -> str:
    """Why a fix whose evidence is met did not run: its watch mode (with the owner's command), or the limit."""
    if o.mode == "watch":
        return (f"it is in watch mode, so Clockbot only reports it; to let it run after a yes: "
                f"{ALLOW_CMD.format(action=o.candidate.op)}")
    return "; ".join(f"{c.get('name')}: {c.get('detail')}" if c.get("detail") else str(c.get("name"))
                     for c in o.checks if c.get("state") != MET) or "a limit holds it back"


async def decide(ops: OpsClient, alerts: list[dict], view: AppView, resolved: dict | None, done: set[str],
                 acted: bool = False) -> Decision:
    """One round of the table. `acted` = this incident already ran a fix: then 'no more fixes' is not a
    verdict on impact, the verifier decides next."""
    # Every alert of the incident counts for "do we know this fault", including one that resolved since; only
    # firing ones give candidates (the ops API refuses a fix for an alert that cleared, and so do we).
    if not alerts:
        return Decision(HANDOVER, "the incident has no alert")
    missing = unbound(alerts, view)
    if len(missing) == len(alerts) and not acted:
        return Decision(HANDOVER, f"no action is bound to {', '.join(missing)}: an unknown fault goes to a human")
    outcomes: list[CheckOutcome] = []
    for c in candidates(alerts, view, resolved, done):
        o = await check_candidate(ops, c)
        outcomes.append(o)
        if o.lockdown:
            return Decision(HANDOVER, "the ops API is locked down: a human must unlock it", outcomes=outcomes)
        if o.would_run:
            return Decision(ACT, f"{c.key}: every precondition met ({c.when})", c, outcomes)
    if acted:
        return Decision(NO_ACTION, "no further fix is met; the verifier decides", outcomes=outcomes)
    held = [o for o in outcomes if o.state == GATED]
    impact = await read_impact(ops, view)
    if impact.state == "none":
        if held:  # said plainly: which fix's evidence was met, that no impact line failed, and that nothing was done
            o = held[0]
            return Decision(NO_ACTION, f"{o.candidate.key} ({view.words(o.candidate.op, o.candidate.params)}): its "
                                       f"evidence checks are met, but {_held_why(o)}; no impact line failed "
                                       f"({impact.words()}), so nothing was done", outcomes=outcomes, impact=impact)
        return Decision(NO_ACTION, f"no fix is met and every impact line holds: nothing to fix ({impact.words()})",
                        outcomes=outcomes, impact=impact)
    if held:
        o = held[0]
        return Decision(HANDOVER, f"{o.candidate.key} would fix it: its evidence checks are met, but {_held_why(o)}",
                        outcomes=outcomes, impact=impact)
    if impact.state == "unknown":
        return Decision(HANDOVER, f"no fix is met and customer impact is unknown ({impact.words()})",
                        outcomes=outcomes, impact=impact)
    return Decision(HANDOVER, f"no fix is met while customers are affected ({impact.words()}): a human must look",
                    outcomes=outcomes, impact=impact)


def parse(view: AppView, key: str) -> tuple[str, dict] | None:
    try:
        return view.parse_key(key)
    except ViewError:
        return None
