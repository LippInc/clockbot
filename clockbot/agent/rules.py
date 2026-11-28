"""The rules engine: a code decision table from the firing alerts to one fix or a hand-over. No model.

For every alert attached to the incident, the candidate fixes are the ops its runbook lists, with
their parameters filled in from trusted evidence (which shop color, which log folder). Each
candidate is put to the ops API's own precondition check; the first one the ops API says would run
is the answer. The checks that said no are kept: the report turns them into "ruled out" lines, and a
check that could not look ("not_checked") is never reported as ruled out.

When no fix is met, the answer depends on customer impact, read fresh from monitoring: none
(success ratio and checkout latency inside the SLO) means nothing to fix; impact or no data means
a hand-over, because "I could not tell" must reach a human.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from .opsclient import OpsClient, SourceDown

ACT, NO_ACTION, HANDOVER = "ACT", "NO_ACTION", "HANDOVER"
MET, NOT_MET, NOT_CHECKED, GATED = "met", "not_met", "not_checked", "gated"
GATE_CHECKS = ("runbook_allows", "budget", "day_cap", "approved")  # limits on acting, not evidence about the fault

# The customer-impact SLO used for the "nothing to fix" answer (the same lines as the runbooks' recovery checks).
SLO_SUCCESS_MIN = 0.99
SLO_CHECKOUT_P95_MAX_S = 1.0

# Within one alert, the order to try its runbook ops when it is not the runbook's own order. Stop the cause
# before cleaning up after it: log level back to info before compressing; the leak's feature off before
# another restart.
PRIORITY: dict[str, tuple[str, ...]] = {
    "ShopLogVolumeFull": ("set_flag:log_level=info", "compress_logs"),
    "ShopMemoryHigh": ("set_flag:recommendations=off", "restart_service"),
}

# Ops whose precondition reads the job log for an earlier restart. A restart this incident made itself is
# not a recurrence, so these are skipped once this incident has restarted that service.
NEEDS_EARLIER_RESTART = {"set_flag:recommendations=off"}


# The report's structured cause: a closed label set (fault class, target service), from what was fixed and why.
FAULT_CLASSES = ("bad_deploy", "disk_fill", "memory_leak", "dependency_down", "dependency_slow", "false_alarm", "unknown")
CAUSE_BY_FIX = {
    "switch_back": ("bad_deploy", "shop"),
    "compress_logs": ("disk_fill", "shop"),
    "set_flag:log_level=info": ("disk_fill", "shop"),
    "restart_service": ("memory_leak", "shop"),
    "set_flag:recommendations=off": ("memory_leak", "shop"),
}

# What each fix's own condition rests on, as the evidence that can show it: (an evidence item's source, its
# query or service, or None for any). LIVE only: a model's fix must rest on a finding that cites one of these
# (brain.py, LiveRun.basis_gap); whether it runs is still the ops API's own checks. Keyed by op key or family:
# (the condition in words, the evidence in words, the sources).
_LOG_VOLUME = ("the log volume filling up", "disk or log volume",
               frozenset({("disk", None), ("metrics", "log_volume_ratio")}))
CONDITION_EVIDENCE: dict[str, tuple[str, str, frozenset]] = {
    "switch_back": ("a bad deploy: a deploy shortly before the alert and errors on the new version",
                    "deploy ledger or per-color error",
                    frozenset({("ledger", None), ("metrics", "error_ratio_5xx"), ("metrics", "error_ratio_all"),
                               ("log_summary", "shop-blue"), ("log_summary", "shop-green")})),
    "set_flag:degraded_mode=on": ("payments being slow or failing", "payments",
                                  frozenset({("metrics", "payments_p95_s"), ("metrics", "payments_error_rate"),
                                             ("metrics", "payments_up"), ("metrics", "payments_up_min_1m"),
                                             ("probe", "payments")})),
    "restart_service": ("memory high or growing in that container", "memory",
                        frozenset({("metrics", "memory_ratio"), ("metrics", "memory_rss_bytes"),
                                   ("metrics", "memory_growth_bytes_per_s")})),
    "compress_logs": _LOG_VOLUME,
    "set_flag:log_level=info": _LOG_VOLUME,
}


def condition_of(key: str) -> tuple[str, str, frozenset] | None:
    """The CONDITION_EVIDENCE entry of an op key; None for an op the table does not list."""
    return CONDITION_EVIDENCE.get(key) or CONDITION_EVIDENCE.get(_family(key))


def op_family(key: str) -> str:
    return _family(key)


def cause_for(alertnames: list[str], fix_keys: list[str], outcome: str, impact_state: str | None = None) -> dict:
    """Cause from the first fix that names one; degraded mode is a dependency fault, slow or down by its alert.
    No fix and customers inside the SLO is a false alarm; anything else is unknown (never a guess)."""
    for key in fix_keys:
        if key == "set_flag:degraded_mode=on":
            if "PaymentsUnreachable" in alertnames:
                return {"fault_class": "dependency_down", "target": "payments"}
            if "ShopLatencyHigh" in alertnames:
                return {"fault_class": "dependency_slow", "target": "payments"}
            return {"fault_class": "dependency_down", "target": "payments"}
        hit = CAUSE_BY_FIX.get(key) or CAUSE_BY_FIX.get(_family(key))
        if hit:
            return {"fault_class": hit[0], "target": hit[1]}
    if not fix_keys and outcome == "NO_ACTION" and impact_state == "none":
        return {"fault_class": "false_alarm", "target": "shop"}
    return {"fault_class": "unknown", "target": "unknown"}


def op_key(op: str, params: dict) -> str:
    if op == "set_flag":
        return f"set_flag:{params.get('name')}={params.get('value')}"
    if "service" in params:
        return f"{op}:{params['service']}"
    return op


def _family(key: str) -> str:
    """'restart_service:shop-blue' -> 'restart_service'; flag keys stay whole."""
    return key if key.startswith("set_flag:") else key.split(":", 1)[0]


@dataclass
class Candidate:
    op: str
    params: dict
    alert: str          # the alert whose runbook lists it
    when: str           # the runbook's own words for when it applies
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

    @property
    def state(self) -> str:
        if self.would_run:
            return MET
        if self.error or any(c.get("state") == NOT_CHECKED for c in self.checks):
            return NOT_CHECKED
        evidence = [c for c in self.checks if c.get("name") not in GATE_CHECKS]
        if self.lockdown or (evidence and all(c.get("state") == MET for c in evidence)):
            return GATED  # the evidence supports it; a limit or the lockdown held it back
        return NOT_MET

    def as_dict(self) -> dict:
        return {**self.candidate.as_dict(), "would_run": self.would_run, "state": self.state,
                "checks": self.checks, "lockdown": self.lockdown, "error": self.error}


@dataclass
class Impact:
    success_ratio: float | None
    checkout_p95_s: float | None
    errors: list[str] = field(default_factory=list)

    @property
    def state(self) -> str:
        """'none' (inside the SLO on both), 'impact', or 'unknown' (a value missing: never read as fine)."""
        if self.success_ratio is None or self.checkout_p95_s is None:
            return "unknown"
        if self.success_ratio >= SLO_SUCCESS_MIN and self.checkout_p95_s < SLO_CHECKOUT_P95_MAX_S:
            return "none"
        return "impact"

    def as_dict(self) -> dict:
        return {"success_ratio": self.success_ratio, "checkout_p95_s": self.checkout_p95_s, "state": self.state,
                "errors": self.errors}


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


def _shop(color: Any) -> str | None:
    return f"shop-{color}" if color in ("blue", "green") else None


def _rotated_colors(disk: dict | None) -> list[str]:
    """Shop colors whose log folder holds rotated files. The ops API keys folders by service name."""
    folders = (disk or {}).get("folders") or {}
    out = []
    for svc, files in folders.items():
        color = str(svc).removeprefix("shop-")
        if color in ("blue", "green") and any(isinstance(f, dict) and f.get("name") != "app.log" for f in files or []):
            out.append(color)
    return out


def candidates(alerts: list[dict], runbooks: dict, active_color: str | None, disk: dict | None,
               done: set[str]) -> list[Candidate]:
    """Every runbook op of every firing alert, parameters filled from trusted evidence, in try order.

    `done` holds the op keys this incident already ran or tried: one attempt per op key, never a loop.
    """
    out: list[Candidate] = []
    seen: set[str] = set()
    restarted = {k.split(":", 1)[1] for k in done if k.startswith("restart_service:")}
    for alert in alerts:
        name = alert.get("alertname", "")
        rb = runbooks.get(name)
        if rb is None or alert.get("status", "firing") != "firing":
            continue
        labels = alert.get("labels") or {}
        expanded: list[Candidate] = []
        for allowed in rb.ops:
            if allowed.op == "switch_back":
                expanded.append(Candidate("switch_back", {}, name, allowed.when))
            elif allowed.op == "restart_service":
                targets = [_shop(labels.get("color")), _shop(active_color)]
                for svc in dict.fromkeys(t for t in targets if t):
                    expanded.append(Candidate("restart_service", {"service": svc}, name, allowed.when))
            elif allowed.op == "compress_logs":
                colors = _rotated_colors(disk)
                colors.sort(key=lambda c: c != active_color)  # the active shop's folder first
                for c in colors:
                    expanded.append(Candidate("compress_logs", {"service": f"shop-{c}"}, name, allowed.when))
            elif allowed.op == "set_flag" and allowed.params.get("name") and allowed.params.get("value"):
                expanded.append(Candidate("set_flag", {"name": allowed.params["name"], "value": allowed.params["value"]},
                                          name, allowed.when))
        order = PRIORITY.get(name)
        if order:
            rank = {k: i for i, k in enumerate(order)}
            expanded.sort(key=lambda c: rank.get(c.key, rank.get(_family(c.key), len(order))))
        for c in expanded:
            if c.key in done or c.key in seen:
                continue
            if c.key in NEEDS_EARLIER_RESTART and restarted:
                continue
            seen.add(c.key)
            out.append(c)
    return out


async def check_candidate(ops: OpsClient, c: Candidate) -> CheckOutcome:
    r = await ops.check(c.op, c.params)
    if r.status_code != 200:
        return CheckOutcome(c, False, error=f"check refused: status {r.status_code} {json.dumps(r.body)[:200]}")
    return CheckOutcome(c, bool(r.body.get("would_run")), list(r.body.get("checks") or []),
                        bool(r.body.get("lockdown")))


async def read_impact(ops: OpsClient) -> Impact:
    vals: dict[str, float | None] = {}
    errors = []
    for q in ("client_success_ratio", "client_checkout_p95_s"):
        try:
            v = (await ops.metric(q)).get("value")
            vals[q] = float(v) if isinstance(v, (int, float)) and v == v else None  # NaN is no data
        except SourceDown as exc:
            vals[q] = None
            errors.append(f"{q}: {exc.detail}")
    return Impact(vals["client_success_ratio"], vals["client_checkout_p95_s"], errors)


async def decide(ops: OpsClient, alerts: list[dict], runbooks: dict, active_color: str | None, disk: dict | None,
                 done: set[str], acted: bool = False) -> Decision:
    """One round of the table. `acted` = this incident already ran a fix: then 'no more fixes' is not a
    verdict on impact, the verifier decides next."""
    # Every alert of the incident counts for "do we know this fault", including one that resolved since; only
    # firing ones give candidates (the ops API refuses a fix for an alert that cleared, and so do we).
    names = [a.get("alertname", "?") for a in alerts]
    unknown = [n for n in names if n not in runbooks]
    if names and len(unknown) == len(names) and not acted:
        return Decision(HANDOVER, f"no runbook for {', '.join(unknown)}: an unknown fault goes to a human")
    if not names:
        return Decision(HANDOVER, "the incident has no alert")
    outcomes: list[CheckOutcome] = []
    for c in candidates(alerts, runbooks, active_color, disk, done):
        o = await check_candidate(ops, c)
        outcomes.append(o)
        if o.lockdown:
            return Decision(HANDOVER, "the ops API is locked down: a human must unlock it", outcomes=outcomes)
        if o.would_run:
            return Decision(ACT, f"{c.key}: every precondition met ({c.when})", c, outcomes)
    if acted:
        return Decision(NO_ACTION, "no further fix is met; the verifier decides", outcomes=outcomes)
    impact = await read_impact(ops)
    if impact.state == "none":
        return Decision(NO_ACTION, "no fix is met and customers are inside the SLO: nothing to fix", outcomes=outcomes,
                        impact=impact)
    if impact.state == "unknown":
        return Decision(HANDOVER, "no fix is met and customer impact is unknown (monitoring gave no data)",
                        outcomes=outcomes, impact=impact)
    return Decision(HANDOVER, "no fix is met while customers are affected: a human must look", outcomes=outcomes,
                    impact=impact)
