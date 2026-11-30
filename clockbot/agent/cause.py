"""The report's structured cause: `{fault_class, target}`, found from what the audit log holds and what the setup
file says, never from a table of one app's ids.

A label for the report and nothing else: no action, page or rule reads it. The owner's own `cause` on an action
(setup file, closed list) wins. Without one the label comes from the fix that ran: its verb, the readings its own
checks met, and, for a switch, whether the service it protects depends on one whose liveness read 0 when the
decision was made. When no fix ran, it comes the same way from a fix whose evidence checks were met but that a mode
or a limit held back, if the newest decision about that fix still said so (the report marks it "held back, not
fixed"). Anything the evidence does not settle is `unknown`, never a guess.
"""
from __future__ import annotations

import re

UNKNOWN = {"fault_class": "unknown", "target": "unknown"}
# A reading whose own name says it is about memory: the trigger that makes a restart a memory fix.
MEMORY_READING = re.compile(r"(?:^|[._-])(?:memory|mem|oom|rss)(?:[._-]|$)", re.I)
VERB_CAUSE = {"rollback": "bad_deploy", "compress_logs": "disk_fill", "scale": "overload"}


def _tail(reading: str) -> str:
    return str(reading).rsplit(".", 1)[-1]


def _service_of(reading: str, view) -> str | None:
    declared = (getattr(view, "readings", None) or {}).get(reading) or {}
    if declared.get("service"):
        return declared["service"]
    head, sep, _ = str(reading).partition(".")
    return head if sep else None


def _met_readings(decisions: list[dict], op: str, params: dict) -> list[str]:
    """The readings the checks of this fix read, from the last decision that judged it met or gated."""
    for d in reversed(decisions):
        for o in d.get("outcomes", []):
            if o.get("op") == op and (o.get("params") or {}) == (params or {}) and o.get("state") in ("met", "gated"):
                return [str(c["reading"]) for c in o.get("checks", []) if c.get("reading") and c.get("state") == "met"]
    return []


def _target(service: str | None, action: dict) -> str:
    if service:
        return service
    targets = action.get("targets") or []
    return targets[0] if len(targets) == 1 else "unknown"


def _dependency(view, action: dict, service: str | None, reads: list[str]) -> str | None:
    """The service whose readings this switch's checks read, when it is one the protected service depends on."""
    owners = [s for s in (action.get("targets") or []) if s in (getattr(view, "services", None) or {})]
    if service and service in view.services and service not in owners:
        owners.append(service)
    wanted = {d for o in owners for d in (view.services[o].get("depends_on") or [])}
    for r in reads:
        svc = _service_of(r, view)
        if svc in wanted:
            return svc
    return None


def _from_candidates(view, service: str | None, items: list[dict], decisions: list[dict],
                     levels: dict[str, float]) -> dict | None:
    actions = getattr(view, "actions", None) or {}
    for a in items:
        label = (actions.get(a["op"]) or {}).get("cause")
        if label:
            act = actions.get(a["op"]) or {}
            target = _target(service, act)
            if str(label).startswith("dependency_"):  # G7: the target of a dependency cause is the dependency
                target = _dependency(view, act, service, _met_readings(decisions, a["op"], a.get("params") or {})) or target
            return {"fault_class": label, "target": target}
    for a in items:
        act = actions.get(a["op"])
        if act is None:
            continue
        verb = act.get("verb")
        reads = _met_readings(decisions, a["op"], a.get("params") or {})
        if verb == "restart":
            memory = any(MEMORY_READING.search(_tail(r)) for r in reads)
            return {"fault_class": "memory_leak" if memory else "service_down", "target": _target(service, act)}
        if verb in VERB_CAUSE:
            return {"fault_class": VERB_CAUSE[verb], "target": _target(service, act)}
        if verb == "start":   # a crash-only start answers a service that is down
            return {"fault_class": "service_down", "target": _target(service, act)}
        if verb == "set_switch":
            dep = _dependency(view, act, service, reads)
            if dep is None:
                continue
            seen = [levels[n] for n in (f"{dep}.up", f"{dep}.running") if n in levels]
            if seen:
                return {"fault_class": "dependency_down" if seen[0] == 0 else "dependency_slow", "target": dep}
    return None


def cause_with_held(view, alerts: list[dict], done: list[dict], outcome: str, impact_state: str | None,
                    decisions: list[dict], levels: dict[str, float]) -> tuple[dict, bool]:
    """`(cause_dict, from_held)`: `from_held` is True when no fix ran and the cause came from a gated candidate."""
    service = next((a["service"] for a in alerts if a.get("service")), None)
    if done:
        found = _from_candidates(view, service, done, decisions, levels)
        return (found if found is not None else dict(UNKNOWN)), False
    newest: dict[tuple[str, str], tuple[dict, object]] = {}  # (op, params) -> (fix, its newest state); first-seen order
    for d in decisions:
        for o in d.get("outcomes", []):
            if o.get("op"):
                fix = {"op": o["op"], "params": o.get("params") or {}}
                newest[(fix["op"], repr(sorted(fix["params"].items())))] = (fix, o.get("state"))
    held = [fix for fix, state in newest.values() if state == "gated"]  # a later decision that ruled it out wins
    if held:
        found = _from_candidates(view, service, held, decisions, levels)
        if found is not None:
            return found, True
    if outcome == "NO_ACTION" and impact_state == "none":
        return {"fault_class": "false_alarm", "target": service or "unknown"}, False
    return dict(UNKNOWN), False


def cause_for(view, alerts: list[dict], done: list[dict], outcome: str, impact_state: str | None,
              decisions: list[dict], levels: dict[str, float]) -> dict:
    """`alerts`: [{alertname, service}] in the order they came; `done`: the fixes that ran ({op, params});
    `decisions`: the audit's decision payloads; `levels`: reading id -> the last number read before the first fix
    (evidence lines)."""
    return cause_with_held(view, alerts, done, outcome, impact_state, decisions, levels)[0]
