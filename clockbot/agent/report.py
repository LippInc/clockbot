"""The reporter: the incident report and the page, written only from the audit log.

Nothing here reads the world or a model's prose about times. Every time comes from audit timestamps.
The "ruled out" lines come from the ops API's own precondition checks, so they always name a value and
a source; a check that could not look goes under "Not checked", never under "ruled out". The page has
one fixed shape: what broke and its state now, what Clockbot needs from you, then the findings.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from .rules import cause_for, op_key

RESOLVED, HOLDING, NO_ACTION, HANDOVER, KILLED = "RESOLVED", "HOLDING", "NO_ACTION", "HANDOVER", "KILLED"
WAITING = "WAITING"  # a held op waits for a human's approval; still open, the page asks for the decision
CONFIRMED, ONE_SOURCE, UNVERIFIED, INFERRED = "CONFIRMED", "ONE SOURCE", "UNVERIFIED", "INFERRED"
SIGNATURE = "Written by Clockbot, an AI agent. Every time above comes from its audit log."
PAGE_LINES = 80           # the page client sends at most this many lines (opsclient.py)
PAGE_MODEL_FINDINGS = 10  # model findings on the page; the report keeps them all
# When a page would still pass PAGE_LINES, sections are cut in this order; "Model" and the signature never are.
PAGE_CUT_ORDER = ("Findings:", "Ruled out:", "Other reading:", "Held back by a limit:", "Not checked:")

# LIVE: a fix the model proposed without a live finding about its own condition (incident.py, _basis_gate). It is
# sent back once; kept when the answer had no fix; carried on, with this line in the report, the second time.
BASIS_SENT_BACK, BASIS_KEPT, BASIS_CARRIED_ON = "sent back", "kept", "carried on"
BASIS_LINE = "the model did not record the finding this fix rests on"

NEED_NOTHING = "What I need from you: nothing, this is for your information."
NEED_TURN = "What I need from you: your turn."
NEED_DECISION = "What I need from you: a decision."

# The standard evidence bundle, by source. A source missing here was never read; the report says so.
STANDARD_SOURCES = ("alert", "flags", "containers", "ledger", "disk", "oplog", "metrics", "logs", "runbook")

# Trusted source kinds, for the strength label: two slices of one kind count once.
SOURCE_KIND = {"prometheus": "metrics", "platform ledger": "ledger", "platform": "platform", "probe": "probes",
               "prometheus+probe": "metrics+probes", "disk": "disk", "ops job log": "job log",
               "alertmanager+runbooks": "runbooks", "alertmanager": "alerts"}

# Clock times in the model's own prose are removed (times come from the audit log); durations and quoted
# evidence are left alone. The citation check has already run on the raw text by the time this applies.
CLOCK_TIME = re.compile(
    r"(?:\b(?:at|since|by|around|until|from|about)\s+)?"
    r"(?:\b\d{4}-\d{2}-\d{2}[T ]\d{1,2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2}|\s?UTC)?"
    r"|\b\d{1,2}:\d{2}(?::\d{2})?(?:\s?(?:UTC|GMT|Z|am|pm|a\.m\.|p\.m\.))?(?![\d:]))", re.I)

# What the page says when the model could not serve an incident (the rules table took over).
MODEL_PROBLEM = {
    "auth": "Model key problem: the API refused Clockbot's key. The rules table ran this incident; check ANTHROPIC_API_KEY.",
    "quota": "Model quota problem: the API account is out of credit or at its spend limit. The rules table ran this incident.",
    "refusal": "The model declined this incident (a refusal). The rules table ran it.",
    "down": "The model API did not answer after one retry and the other model. The rules table ran this incident.",
    "bad_request": "The model API rejected Clockbot's request. The rules table ran this incident.",
    "bad_response": "The model API sent a response Clockbot could not read. The rules table ran this incident.",
}
PAGE_ON_MODEL_PROBLEM = ("auth", "quota", "refusal")

# LIVE, the model unavailable and the rules table closing with nothing to fix: a fault no rule matches looks the
# same to the table as a false alarm, so a person is asked to look (one fyi page; incident.py limits how often).
MODEL_NOT_REACHED = {
    "auth": "The model could not be reached (key refused)",
    "quota": "The model could not be reached (the API account is out of credit or at its spend limit)",
    "refusal": "The model declined this incident (a refusal)",
    "down": "The model could not be reached (no answer after one retry and the other model: timeouts or server errors)",
    "bad_request": "The model could not be reached (the API rejected Clockbot's request)",
    "bad_response": "The model could not be reached (the API sent a response Clockbot could not read)",
}
NEED_LOOK = ("What I need from you: please look at the alert. {model}, so the rules table ran this incident; it found "
             "no fix it can make and customers are inside the SLO, but a fault it has no rule for looks the same to it.")

# After a verified restart: what a restart does and does not do, in the report's top block. "Growing" is the ops
# API's own line for a restart's precondition, and the repeat is what the rules table does on one (rules.PRIORITY,
# NEEDS_EARLIER_RESTART; the ops API's leak_recurred check). Both numbers mirror clockbot/opsapi/config.py.
MEMORY_GROWING_BYTES_PER_S = 50_000
RESTARTS_PER_HOUR = 2
RESTART_NOTE_FLAT = "A restart frees memory; if memory climbs again, the cause is still there."
RESTART_NOTE_LEAK = (
    "A restart frees memory; it does not fix a leak. Memory was growing at about {rate} before it, so it is likely "
    "to climb again. If memory is high again within the hour, Clockbot switches the recommendations feature off and "
    "may restart once more (at most {n} restarts per container per hour), then sends a page for your information; "
    "it hands over to you only if memory does not recover. The leak needs an owner.")
GROWTH_QUERY = "memory_growth_bytes_per_s"


def strip_clock_times(text: str) -> str:
    return " ".join(CLOCK_TIME.sub("", text or "").split())


OP_WORDS = {
    "switch_back": "switch traffic back to the previous version",
    "restart_service": "restart {service}",
    "compress_logs": "compress the rotated logs of {service}",
    "set_flag": "set {name} to {value}",
}


def op_words(op: str, params: dict) -> str:
    try:
        return OP_WORDS.get(op, op).format(**params)
    except (KeyError, IndexError):
        return op


def clock_time(ts: float | None) -> str:
    if ts is None:
        return "unknown"
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def strength(checks: list[dict]) -> str:
    kinds = set()
    for c in checks:
        if c.get("name") in ("runbook_allows", "budget", "day_cap", "approved"):
            continue  # gates, not evidence about the fault
        for part in SOURCE_KIND.get(c.get("source", ""), c.get("source", "")).split("+"):
            if part:
                kinds.add(part)
    if len(kinds) >= 2:
        return CONFIRMED
    if len(kinds) == 1:
        return ONE_SOURCE
    return UNVERIFIED


@dataclass
class Report:
    incident_id: str
    outcome: str
    title: str
    state_now: str
    need: str
    page_kind: str | None            # None = no page (a clean fix wakes nobody)
    alerts: list[str] = field(default_factory=list)
    timeline: list[str] = field(default_factory=list)
    findings: list[str] = field(default_factory=list)
    ruled_out: list[str] = field(default_factory=list)
    not_checked: list[str] = field(default_factory=list)
    actions: list[dict] = field(default_factory=list)
    times: dict = field(default_factory=dict)
    seen_before: list[str] = field(default_factory=list)
    cause: dict = field(default_factory=dict)
    held_back: list[str] = field(default_factory=list)
    other_readings: list[str] = field(default_factory=list)   # LIVE: the dissenting reading, when there is one
    model: dict = field(default_factory=dict)                 # LIVE: calls, cost, who answered, problems
    model_lines: list[str] = field(default_factory=list)
    model_findings: int = 0          # how many of the findings, at the end of the list, the model wrote
    already_paged: dict = field(default_factory=dict)         # a hand-over not paged again: the incident the human has
    restart_note: str = ""           # after a verified restart: what it does and does not do (top block)
    model_down_no_fix: bool = False  # LIVE: NO_ACTION by the rules table while the model was unavailable

    def page_lines(self) -> list[str]:
        """The page, always inside the page client's PAGE_LINES: at most PAGE_MODEL_FINDINGS model findings, and
        if it is still too long, sections are cut (with "N more in the report") so that "Not checked", "Model"
        and the signature are always on it."""
        code = len(self.findings) - self.model_findings
        sections = [["Findings:", self.findings, min(len(self.findings), code + PAGE_MODEL_FINDINGS)],
                    ["Ruled out:", self.ruled_out, len(self.ruled_out)],
                    ["Held back by a limit:", self.held_back, len(self.held_back)],
                    ["Other reading:", self.other_readings, len(self.other_readings)],
                    ["Not checked:", self.not_checked, len(self.not_checked)]]
        fixed = 3 + bool(self.restart_note) + (1 + len(self.model_lines) if self.model_lines else 0)

        def size(sec: list) -> int:
            return 1 + sec[2] + (sec[2] < len(sec[1])) if sec[1] else 0
        for head in PAGE_CUT_ORDER:
            over = fixed + sum(size(x) for x in sections) - PAGE_LINES
            if over <= 0:
                break
            sec = next(x for x in sections if x[0] == head)
            if sec[1]:
                sec[2] = max(1, min(sec[2], size(sec) - 2 - over))  # heading and the "more" line stay
        lines = [f"{self.title}: {self.state_now}", self.need] + ([self.restart_note] if self.restart_note else [])
        for head, items, shown in sections:
            if items:
                lines += [head] + [f"- {x}" for x in items[:shown]]
                if shown < len(items):
                    lines.append(f"- {len(items) - shown} more in the report")
        if self.model_lines:
            lines += ["Model:"] + [f"- {m}" for m in self.model_lines]
        lines.append(SIGNATURE)
        return lines

    def markdown(self) -> str:
        out = [f"# Incident {self.incident_id}: {self.outcome}", "", f"**{self.title}: {self.state_now}**", "",
               self.need, ""]
        if self.restart_note:
            out += [self.restart_note, ""]
        if self.already_paged:
            a = self.already_paged
            out += [f"Not paged again: you already have incident [{a['incident_id']}]({a['report']}) for "
                    f"{', '.join(a.get('services') or []) or 'this service'}.", ""]
        out += [f"Cause: {self.cause.get('fault_class', 'unknown')} on {self.cause.get('target', 'unknown')}", ""]
        if self.times:
            out += ["## Times", ""] + [f"- {k}: {v}" for k, v in self.times.items()] + [""]
        for head, rows in (("Findings", self.findings), ("Ruled out", self.ruled_out), ("Held back by a limit", self.held_back),
                           ("Other reading", self.other_readings),
                           ("Not checked", self.not_checked or ["nothing: every standard source answered"]),
                           ("Model", self.model_lines), ("Seen before", self.seen_before), ("Timeline", self.timeline)):
            if rows:
                out += [f"## {head}", ""] + [f"- {r}" for r in rows] + [""]
        out.append(f"_{SIGNATURE}_")
        return "\n".join(out) + "\n"

    def as_dict(self) -> dict:
        return {"incident_id": self.incident_id, "outcome": self.outcome, "title": self.title,
                "state_now": self.state_now, "need": self.need, "page_kind": self.page_kind, "alerts": self.alerts,
                "times": self.times, "findings": self.findings, "ruled_out": self.ruled_out,
                "not_checked": self.not_checked, "actions": self.actions, "timeline": self.timeline,
                "seen_before": self.seen_before, "cause": self.cause, "held_back": self.held_back,
                "other_readings": self.other_readings, "model": self.model, "already_paged": self.already_paged,
                "restart_note": self.restart_note, "model_down_no_fix": self.model_down_no_fix,
                "page_lines": self.page_lines()}


def _failing(checks: list[dict]) -> list[dict]:
    return [c for c in checks if c.get("state") != "met" and c.get("name") not in ("budget", "day_cap")]


def _color_reading(text: str, color: str) -> float | None:
    """One color's value in a metric item's text ("q: blue=1.407e+06, green=3824; notes"), or None."""
    head = str(text or "").split(";", 1)[0]
    m = re.search(rf"\b{re.escape(color)}=(-?\d+(?:\.\d+)?(?:e[+-]?\d+)?)(?![\w.])", head)
    return float(m.group(1)) if m else None


def _growth_before_restart(events: list[dict], service: str) -> float | None:
    """The last trusted memory growth reading of the restarted container taken before its restart (the collector's
    bundle, or a read tool's item), or None when there is none."""
    color = service.removeprefix("shop-")
    value = None
    for ev in events:
        d = ev["data"]
        if (ev["type"] == "op_result" and d.get("op") == "restart_service" and d.get("status") == "done"
                and (d.get("params") or {}).get("service") == service):
            return value
        if ev["type"] != "evidence":
            continue
        for i in d.get("items", []):
            if (i.get("source") == "metrics" and str(i.get("title", "")).split(" ")[0] == GROWTH_QUERY
                    and i.get("status") == "ok" and i.get("trust") == "TRUSTED"):
                v = _color_reading(i.get("text", ""), color)
                value = v if v is not None else value
    return value


def _rate(bytes_per_s: float) -> str:
    return f"{bytes_per_s / 1e6:.1f} MB/s" if bytes_per_s >= 100_000 else f"{bytes_per_s / 1e3:.0f} KB/s"


def restart_note(events: list[dict], done: list[dict], verified: bool) -> str:
    """The code's line after a verified restart: a leak's words only when memory was growing before it."""
    restarts = [a for a in done if a["op"] == "restart_service" and a["params"].get("service")]
    if not restarts or not verified:
        return ""
    feature_off = any(a["op"] == "set_flag" and (a["params"].get("name"), a["params"].get("value"))
                      == ("recommendations", "off") for a in done)
    growth = _growth_before_restart(events, restarts[0]["params"]["service"])
    if feature_off or growth is None or growth <= MEMORY_GROWING_BYTES_PER_S:
        return RESTART_NOTE_FLAT  # the leak's feature is already off, or no growth was read: no claim about a leak
    return RESTART_NOTE_LEAK.format(rate=_rate(growth), n=RESTARTS_PER_HOUR)


def build(incident_id: str, events: list[dict]) -> Report:
    by_type: dict[str, list[dict]] = {}
    for ev in events:
        by_type.setdefault(ev["type"], []).append(ev)
    first = lambda t: (by_type.get(t) or [None])[0]  # noqa: E731
    opened = first("incident_opened")
    alerts = []
    for ev in by_type.get("incident_opened", []) + by_type.get("alert_attached", []):
        for a in ev["data"].get("alerts", []):
            if a.get("alertname") and a["alertname"] not in alerts:
                alerts.append(a["alertname"])
    closed = (by_type.get("outcome") or [None])[-1]
    outcome = closed["data"]["outcome"] if closed else HANDOVER
    reason = closed["data"].get("reason", "") if closed else "the incident stopped without an outcome"

    # ---- actions and their results ---------------------------------------------------------------------
    actions = []
    for ev in by_type.get("op_result", []):
        d = ev["data"]
        actions.append({"op": d.get("op"), "params": d.get("params", {}), "status": d.get("status"),
                        "at": clock_time(ev["ts"]), "words": op_words(d.get("op", ""), d.get("params", {}))})
    done = [a for a in actions if a["status"] == "done"]

    # ---- findings: the preconditions that justified each fix ------------------------------------------
    findings, ruled_out, not_checked, held_back = [], [], [], []
    done_words = {a["words"] for a in done}
    seen_rule_out: set[str] = set(done_words)  # a fix that ran later is never also "ruled out"
    for ev in by_type.get("decision", []):
        d = ev["data"]
        for o in d.get("outcomes", []):
            words = op_words(o["op"], o.get("params", {}))
            if o["state"] == "met":
                facts = [c["detail"] for c in o.get("checks", []) if c.get("name") not in ("budget", "day_cap")]
                findings.append(f"[{strength(o.get('checks', []))}] {words}: " + "; ".join(facts))
            elif o["state"] == "gated":
                gates = [c for c in o.get("checks", []) if c.get("state") != "met"]
                why = "; ".join(c["detail"] for c in gates) or ("the ops API is locked down" if o.get("lockdown") else "a limit")
                if words not in seen_rule_out:
                    seen_rule_out.add(words)
                    held_back.append(f"{words}: not run; the evidence supports it, but {why}")
            elif o["state"] == "not_met":
                bad = _failing(o.get("checks", []))
                line = f"{words}: ruled out, " + "; ".join(f"{c['detail']} ({c.get('source') or 'ops API'})" for c in bad)
                if words not in seen_rule_out:
                    seen_rule_out.add(words)
                    ruled_out.append(line)
            else:
                why = o.get("error") or "; ".join(c["detail"] for c in o.get("checks", []) if c.get("state") == "not_checked")
                not_checked.append(f"{words}: could not check ({why})")
        imp = d.get("impact")
        if imp:
            if imp["state"] == "none":
                findings.append(f"[ONE SOURCE] customers are fine: success ratio {imp['success_ratio']:.3f}, "
                                f"checkout p95 {imp['checkout_p95_s']:.2f} s (client metrics)")
            elif imp["state"] == "impact":
                findings.append(f"[ONE SOURCE] customers are affected: success ratio {imp['success_ratio']:.3f}, "
                                f"checkout p95 {imp['checkout_p95_s']:.2f} s (client metrics)")
            else:
                not_checked.append("customer impact: " + ("; ".join(imp.get("errors") or []) or "monitoring gave no data"))

    # ---- not checked: walk the standard bundle -----------------------------------------------------------
    ev_items = []
    for ev in by_type.get("evidence", []):
        ev_items += ev["data"].get("items", [])
    if not by_type.get("evidence"):
        not_checked.append("the evidence bundle was never collected")
    else:
        sources = {i.get("source") for i in ev_items}
        for s in STANDARD_SOURCES:
            if s not in sources:
                not_checked.append(f"{s}: never read")
        for i in ev_items:
            if i.get("status") == "failed":
                not_checked.append(f"{i['source']} {i['title']}: failed ({i.get('error') or 'no answer'})")
            elif i.get("status") == "empty" and i.get("source") == "metrics":
                not_checked.append(f"metric {i['title']}: no data")
    for ev in by_type.get("cap_hit", []):
        not_checked.append(f"stopped early: {ev['data'].get('cap')} cap hit ({ev['data'].get('detail', '')})")
    verify_ev = (by_type.get("verify_result") or [None])[-1]
    if verify_ev and verify_ev["data"].get("status") == "UNKNOWN":
        not_checked.append(f"recovery: {verify_ev['data'].get('reason')}")

    # ---- recovery finding ------------------------------------------------------------------------------
    if verify_ev:
        v = verify_ev["data"]
        reads = (v.get("last") or {}).get("reads", [])
        shown = ", ".join(f"{r['query']} {r['value'] if r['value'] is not None else 'no data'}" for r in reads)
        # Recovered always rests on two kinds (customer metrics and the shop's own probe); no data is unverified.
        kinds = {"probes" if r["query"] == "active_liveness" else "metrics" for r in reads if r.get("value") is not None}
        label = CONFIRMED if v["status"] == "RECOVERED" and len(kinds) >= 2 else ONE_SOURCE if kinds else UNVERIFIED
        findings.append(f"[{label}] recovery check: {v['status'].lower().replace('_', ' ')}, {v.get('reason')} ({shown})")

    # ---- LIVE: the model's labelled findings, the other reading, the model's cost --------------------------
    other_readings: list[str] = []
    model_lines: list[str] = []
    model: dict = {}
    latest: dict[str, dict] = {}
    for ev in by_type.get("hypothesis", []):
        latest[str(ev["data"].get("id"))] = ev["data"]
    before = len(findings)
    for h in latest.values():
        text = strip_clock_times(str(h.get("text", "")))
        found = [c for c in h.get("citations", []) if c.get("found")]
        if h.get("label") == "DROPPED":
            continue  # a cited id that does not exist, or no citation at all: not reported as a finding
        if h.get("ruled_out"):
            ok = next((c for c in found if c.get("trust") == "TRUSTED"), None)
            if h.get("label") == "RULED OUT" and ok:
                ruled_out.append(f"{text}: ruled out, \"{ok.get('quote')}\" ({ok.get('eid')})")
            else:
                not_checked.append(f"{text}: not checked (a rule-out needs an evidence id and the quoted text "
                                   f"from a trusted source)")
            continue
        eids = ", ".join(dict.fromkeys(str(c.get("eid")) for c in found))
        label = str(h.get("label"))
        if h.get("untrusted") and label != UNVERIFIED:
            label += f", part untrusted: {', '.join(h['untrusted'])}"
        line = f"[{label}] {text}" + (f" ({eids})" if eids else "")
        if h.get("uncited"):
            line += " (uncited: no quote matched its evidence)"
        findings.append(line)
    model_findings = len(findings) - before
    for ev in by_type.get("decision", []):
        other_readings += [str(r) for r in ev["data"].get("other_readings") or []]
    for ev in by_type.get("approval_requested", []):
        other_readings += [f"{r.get('by')}: {r.get('reading')}" for r in ev["data"].get("readings") or []
                           if isinstance(r, dict)]
    calls = by_type.get("model_call", [])
    if calls:
        total = sum(float(e["data"].get("cost_usd") or 0) for e in calls)
        answered = sorted({str(e["data"]["model_returned"]) for e in calls if e["data"].get("model_returned")})
        mismatched = [e["data"] for e in calls if e["data"].get("model_matches") is False]
        model = {"calls": len(calls), "cost_usd": round(total, 6), "answered_by": answered,
                 "escalated": bool(by_type.get("escalation")), "mismatched": len(mismatched)}
        model_lines.append(f"model cost ${total:.4f} for {len(calls)} calls, answered by {', '.join(answered) or 'none'}"
                           + (" (escalated once)" if model["escalated"] else ""))
        for d in mismatched[:3]:
            model_lines.append(f"asked {d.get('model_requested')}, answered by {d.get('model_returned')}")
    for ev in by_type.get("basis_check", []):
        d = ev["data"]
        if d.get("result") == BASIS_CARRIED_ON:
            line = f"{d.get('words') or d.get('op')}: {BASIS_LINE} ({d.get('missing')})"
            if line not in model_lines:
                model_lines.append(line)
    problems = by_type.get("model_unavailable", [])
    if problems:
        kind = str(problems[-1]["data"].get("kind"))
        model["unavailable"] = kind
        model_lines.append(MODEL_PROBLEM.get(kind, f"The model was unavailable ({kind}). The rules table ran this incident."))

    # ---- the state now and what is needed --------------------------------------------------------------
    title = " + ".join(alerts) or "Unknown alert"
    flags_on = [a for a in done if a["op"] == "set_flag" and (a["params"].get("name"), a["params"].get("value"))
                in (("degraded_mode", "on"), ("recommendations", "off"))]
    off_again = [a for a in done if a["op"] == "set_flag" and a["params"].get("name") == "degraded_mode"
                 and a["params"].get("value") == "off"]
    fixes = ", ".join(a["words"] for a in done)
    if outcome == RESOLVED:
        if flags_on and not off_again:
            state_now = f"fixed but running with a safety switch on ({fixes})"
            need, page_kind = NEED_NOTHING, "fyi"
        elif off_again:
            state_now = f"fixed; the dependency is back and degraded mode is off again ({fixes})"
            need, page_kind = NEED_NOTHING, "fyi"
        else:
            state_now = f"fixed ({fixes}); customers back inside the SLO"
            need, page_kind = NEED_NOTHING, None
    elif outcome == HOLDING:
        state_now = f"holding in degraded mode ({fixes}); orders are queued and charged when payments is back"
        need, page_kind = NEED_NOTHING, "fyi"
    elif outcome == NO_ACTION and problems:
        kind = str(model.get("unavailable"))
        state_now = f"no fix found and customers inside the SLO, but the model was not available to look further: {reason}"
        model_text = MODEL_NOT_REACHED.get(kind, f"The model could not be reached ({kind})")
        need, page_kind = NEED_LOOK.format(model=model_text), "fyi"
    elif outcome == NO_ACTION:
        state_now = f"nothing to fix: {reason}"
        need, page_kind = NEED_NOTHING, None
    elif outcome == WAITING:
        state_now = "still down, a fix is waiting for your approval" + (f" (done so far: {fixes})" if fixes else "")
        need, page_kind = (f"{NEED_DECISION} {reason}. Yes runs it; no or no answer by the deadline leaves it "
                           f"undone and hands the incident to you."), "decision"
    elif outcome == KILLED:
        state_now = f"stopped by the kill switch: {reason}"
        need, page_kind = f"{NEED_TURN} Clockbot stopped at a kill; the ops API is locked until a human unlocks it.", "your_turn"
    else:
        state_now = f"still down, handed over: {reason}" + (f" (tried: {fixes})" if fixes else "")
        need, page_kind = f"{NEED_TURN} {reason}", "your_turn"

    # ---- times, from the audit log only ----------------------------------------------------------------
    times = {}
    if opened:
        times["opened"] = clock_time(opened["ts"])
        onset = opened["data"].get("onset_ts")
        if onset:
            times["alert began"] = clock_time(onset)
    if done:
        first_fix = next(ev for ev in by_type["op_result"] if ev["data"].get("status") == "done")
        times["first fix done"] = clock_time(first_fix["ts"])
    if verify_ev and verify_ev["data"].get("status") == "RECOVERED":
        times["recovered (hold passed)"] = clock_time(verify_ev["ts"])
        if opened and opened["data"].get("onset_ts"):
            times["alert to recovered"] = f"{verify_ev['ts'] - opened['data']['onset_ts']:.0f} s"
    if closed:
        times["closed"] = clock_time(closed["ts"])

    # The repeat-page backstop (incident.py): the same hand-over outcome, no second "your turn" page, and a link
    # to the incident the human already has for this service.
    already_paged: dict = {}
    held = (by_type.get("page_held_back") or [None])[-1]
    if held and outcome == HANDOVER and page_kind == "your_turn":
        hd = held["data"]
        other = str(hd.get("already_paged"))
        already_paged = {"incident_id": other, "report": f"../{other}/report.md", "services": hd.get("services") or [],
                         "also": hd.get("also") or []}
        need, page_kind = f"{hd.get('need') or NEED_TURN} {reason}", None
    model_down_no_fix = outcome == NO_ACTION and bool(problems)
    if held and model_down_no_fix and held["data"].get("kind") == "fyi":
        # incident.py's limit: a page saying the model could not be reached went out a few minutes ago
        hd = held["data"]
        other = str(hd.get("already_paged"))
        already_paged = {"incident_id": other, "report": f"../{other}/report.md", "services": hd.get("services") or [],
                         "also": []}
        need, page_kind = str(hd.get("need") or NEED_NOTHING), None
    if problems and page_kind is None and not already_paged and model.get("unavailable") in PAGE_ON_MODEL_PROBLEM:
        # Not for a hand-over held back: the first incident's page already carried the model problem (and the
        # report still says it).
        page_kind = "fyi"  # the fix may be clean, but a human must hear that the model could not serve
    timeline = [f"{clock_time(ev['ts'])} {ev['type']}" + _summary(ev) for ev in events
                if ev["type"] in ("incident_opened", "alert_attached", "decision", "op_result", "verify_result", "page",
                                  "holding", "resolved_alert", "killed", "cap_hit", "outcome", "approval_requested",
                                  "approval_decided", "proposal", "escalation", "checker", "model_unavailable",
                                  "handover_settle_end", "page_held_back", "basis_check", "alert_passed_on")]
    seen_before = [ev["data"]["line"] for ev in by_type.get("seen_before", [])]
    impacts = [ev["data"].get("impact") for ev in by_type.get("decision", []) if ev["data"].get("impact")]
    cause = cause_for(alerts, [op_key(a["op"] or "", a["params"] or {}) for a in done], outcome,
                      impacts[-1]["state"] if impacts else None)
    note = restart_note(events, done, bool(verify_ev and verify_ev["data"].get("status") == "RECOVERED"))
    return Report(incident_id, outcome, title, state_now, need, page_kind, alerts, timeline, findings, ruled_out,
                  not_checked, actions, times, seen_before, cause, held_back, other_readings, model, model_lines,
                  model_findings, already_paged, note, model_down_no_fix)


def _summary(ev: dict) -> str:
    d = ev["data"]
    t = ev["type"]
    if t == "decision":
        return f": {d.get('kind')} - {d.get('reason')}"
    if t == "op_result":
        return f": {op_words(d.get('op', ''), d.get('params', {}))} -> {d.get('status')}"
    if t == "verify_result":
        return f": {d.get('status')} - {d.get('reason')}"
    if t == "outcome":
        return f": {d.get('outcome')}"
    if t == "alert_attached" and d.get("phase") == "verifying":
        names = ", ".join(a.get("alertname", "?") for a in d.get("alerts", []))
        return f": {names} joined while the fix was being checked"
    if t == "alert_passed_on":
        return f": {d.get('alertname', '?')} passed on to incident {d.get('incident')}: still firing after this one closed"
    if t in ("incident_opened", "alert_attached"):
        return ": " + ", ".join(a.get("alertname", "?") for a in d.get("alerts", []))
    if t == "page":
        return f": {d.get('kind')}"
    if t == "killed":
        return f": by {d.get('by')} at step {d.get('step')}"
    if t == "approval_requested":
        return f": {op_words(d.get('op', ''), d.get('params', {}))} ({d.get('approval_id')})"
    if t == "approval_decided":
        return f": {d.get('status')} by {d.get('by')}"
    if t == "proposal":
        what = op_words(d.get("op") or "", d.get("params") or {}) if d.get("op") else d.get("kind")
        return f": {what} ({'agrees with' if d.get('agrees_with_rules') else 'differs from'} the rules table)"
    if t == "escalation":
        return f": to {d.get('to')} on {'; '.join(d.get('signals') or [])}"
    if t == "checker":
        return f": {d.get('model')} says {d.get('verdict')} (round {d.get('round')})"
    if t == "model_unavailable":
        return f": {d.get('kind')} ({d.get('detail')})"
    if t == "handover_settle_end":
        joined = ", ".join(str(a.get("alertname")) for a in d.get("joined") or [])
        return f": waited {d.get('waited_s')} s, {d.get('why')}" + (f" ({joined})" if joined else "")
    if t == "basis_check":
        return f": {d.get('op')} {d.get('result')} - {d.get('missing') or d.get('why')}"
    if t == "page_held_back":
        return f": no second {d.get('kind')} page, you already have {d.get('already_paged')}"
    return ""


def write(report: Report, folder: Path) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "report.md").write_text(report.markdown(), encoding="utf-8", newline="\n")
    (folder / "report.json").write_text(json.dumps(report.as_dict(), indent=2), encoding="utf-8", newline="\n")
