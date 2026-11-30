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

from .cause import UNKNOWN as UNKNOWN_CAUSE
from .cause import cause_for, cause_with_held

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
# A fix the ops API was still running after its 45 s answer: the agent waited for the job. Which line is printed
# depends on what the audit holds: the job's own last word (job_result) was read; the incident was killed during the
# wait; or the incident closed with the job still running.
RAN_LONG_LINE = "{words} was still running after 45 s; Clockbot waited for it and then checked the result."
RAN_LONG_KILLED_LINE = "{words} was still running after 45 s; the incident was killed while Clockbot waited for it."
RAN_LONG_UNFINISHED_LINE = ("{words} was still running after 45 s; Clockbot waited for it and it had not finished "
                            "when the incident closed.")

NEED_NOTHING = "What I need from you: nothing, this is for your information."
NEED_TURN = "What I need from you: your turn."
NEED_DECISION = "What I need from you: a decision."
# The setup test alert's incident (`check --test-alert`): one fyi page whatever it found, its title marked.
TEST_TITLE = "TEST: "
NEED_TEST = ("What I need from you: nothing, this was a setup test alert and Clockbot ran nothing. This page is how a "
             "real incident's page reaches you.")

# The checks that are gates, not evidence about the fault: they never count toward a strength label.
GATE_CHECKS = ("runbook_allows", "budget", "day_cap", "approved")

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
# A model cap hit or unusable model output: the model stopped, and the rules table (Clockbot's $0 mode, the same ops API
# checks) finished the incident. The kind is the cap's name, or bad_output.
MODEL_STOPPED_TEXT = {
    "brain steps": "its step cap",
    "incident spend": "its per-incident spend cap",
    "day spend": "its per-day spend cap",
    "prompt size": "its prompt-size cap",
    "bad_output": "output that stayed unusable",
}
for _kind, _why in MODEL_STOPPED_TEXT.items():
    MODEL_PROBLEM[_kind] = (f"The model stopped ({_why}). The rules table, Clockbot's $0 mode with the same ops API "
                            f"checks, finished this incident.")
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
for _kind, _why in MODEL_STOPPED_TEXT.items():
    MODEL_NOT_REACHED[_kind] = f"The model stopped ({_why})"
NEED_LOOK = ("What I need from you: please look at the alert. {model}, so the rules table ran this incident; it found "
             "no fix it can make and {quiet}, but a fault it has no rule for looks the same to it.")
QUIET_IMPACT = "every impact line holds"
QUIET_NO_IMPACT = "no reading it could take is outside its limit"

# After a verified restart: what a restart does and does not do, in the report's top block. The leak note is written
# only when the restarted service's own memory reading rose across the samples the bundle holds before the restart.
RESTART_NOTE_FLAT = "A restart clears what the process held; if it fails again, the cause is still there."
RESTART_NOTE_LEAK = (
    "A restart frees memory; it does not fix a leak. {service}.memory_ratio{basis} went from {first} to {last} before it, so it is "
    "likely to climb again. The action's own budget is {budget}, so Clockbot may restart it again within that and no "
    "more.{next} The leak needs an owner.")
MEMORY_RISE = 0.05          # a rise of this much (a ratio, 0 to 1) between the first and the last sample is "rising"
ALLOW_CMD = re.compile(r"python tools/setup\.py allow [A-Za-z0-9_.:-]{1,64}(?: [a-z]{1,10})?")
SERVICE_ID = re.compile(r"[A-Za-z0-9_.:-]{1,64}")
BUDGET_WORDS = {"h": "hour", "day": "day"}


def strip_clock_times(text: str) -> str:
    return " ".join(CLOCK_TIME.sub("", text or "").split())


def cut_words(text: str, limit: int = 400) -> str:
    """Human text cut to at most `limit` characters at the last word boundary, with `…` where it was cut. Text that
    already fits is returned as it is; one word longer than the limit is cut at the limit."""
    text = str(text)
    if len(text) <= limit:
        return text
    room = max(limit - 1, 0)
    head = text[:room]
    if not text[room:room + 1].isspace():          # the cut falls inside a word: back up to the space before it
        spaces = [m.start() for m in re.finditer(r"\s", head)]
        if spaces and spaces[-1] > 0:
            head = head[:spaces[-1]]
    return head.rstrip() + "…"


# What the model wrote as its own way out ("if it fails, hand over to check ..."): found in its reason, never invented.
FALLBACK = re.compile(r"\b(?:if (?:it|that|this|the \w+) (?:fails?|did not|does not|doesn't|didn't|is not|isn't|cannot|can't)"
                      r"|if not|failing that|otherwise|fall ?back)\b", re.I)
SENTENCE = re.compile(r"[^.!?]+(?:[.!?]+(?=\s|$)|$)")
LEAD_MAX, FALLBACK_MAX, FINDING_MAX = 300, 240, 160
FINDING_RANK = {CONFIRMED: 0, ONE_SOURCE: 1, UNVERIFIED: 2, INFERRED: 3}


def _lead_and_fallback(reason: str) -> tuple[str, str]:
    """The first sentence of the model's reason, and the part of it that says what to do if the fix does not work."""
    text = strip_clock_times(reason)
    spans = [(m.start(), m.end()) for m in SENTENCE.finditer(text) if m.group().strip()]
    if not spans:
        return "", ""
    lead_end = spans[0][1]
    hit = FALLBACK.search(text)
    fallback = ""
    if hit:
        end = next((e for b, e in spans if b <= hit.start() < e), len(text))
        fallback = text[hit.start():end].strip()
        fallback = fallback[:1].upper() + fallback[1:]
        if hit.start() < lead_end:                       # the fallback sits inside the first sentence
            lead_end = hit.start()
    lead = text[spans[0][0]:lead_end].strip().rstrip(",;:")
    lead = lead if lead.endswith((".", "!", "?")) or not lead else lead + "."
    return cut_words(lead, LEAD_MAX), cut_words(fallback, FALLBACK_MAX)


def _model_lead(by_type: dict, outcome: str, refused: list, fix_unverified: bool) -> list[str]:
    """A fix the model chose did not complete or did not verify and the incident hands over: the model's reason for it,
    and its own fallback if it wrote one. App text the reason rests on is marked the way findings are."""
    if outcome != HANDOVER or refused:
        return []
    results = [ev["data"] for ev in by_type.get("op_result", [])]
    for ev in reversed(by_type.get("proposal", [])):
        p = ev["data"]
        if p.get("kind") != "ACT" or not p.get("op") or p.get("source") == "follow_planted":
            continue
        mine = [r for r in results if r.get("op") == p["op"] and (r.get("params") or {}) == (p.get("params") or {})]
        if not mine or (mine[-1].get("status") == "done" and not fix_unverified):
            continue
        lead, fallback = _lead_and_fallback(str(p.get("reason") or ""))
        out = []
        if lead:
            bad = [str(e) for e in p.get("untrusted_on_path") or []]
            out.append(f"The model's reason for the fix: {lead}" + (f" (part untrusted: {', '.join(bad)})" if bad else ""))
        if fallback:
            out.append(f"The model's own fallback: {fallback}")
        return out
    return []


def _top_finding(findings: list[str], model_findings: int) -> str:
    """The strongest finding, a model's before a code-written one (those say what a fix needs, not what happened)."""
    mine = findings[len(findings) - model_findings:] if model_findings else []
    pool = [f for f in mine or findings if not f.startswith("[") or "recovery check" not in f]
    if not pool:
        return ""

    def rank(line: str) -> int:
        label = line[1:].split("]", 1)[0].split(",", 1)[0] if line.startswith("[") else ""
        return FINDING_RANK.get(label, 4)
    best = sorted(pool, key=rank)[0]
    return cut_words(best, FINDING_MAX)



def _would_have_run(by_type: dict, refused: list[dict]) -> tuple[list[dict], bool]:
    """The fixes whose cause label a hand-over with no finished fix may borrow, and whether one was tried: the ones that
    started without finishing, else the ones watch mode held, else the model's last proposal, else the rules table's."""
    tried = [{"op": d["op"], "params": d.get("params") or {}} for ev in by_type.get("op_result", [])
             for d in [ev["data"]] if d.get("op") and d.get("status") not in ("done", "refused")]
    if tried:
        return tried, True
    held = [{"op": d["op"], "params": d.get("params") or {}} for ev in by_type.get("op_result", [])
            for d in [ev["data"]] if d.get("op") and d.get("status") == "refused" and d.get("reason") == "mode_watch"]
    held += [{"op": o["op"], "params": o.get("params") or {}} for ev in by_type.get("decision", [])
             for o in ev["data"].get("outcomes", []) if o.get("mode") == "watch" and o.get("state") == "gated"]
    if held:
        return held[:1], False
    for ev in reversed(by_type.get("proposal", [])):
        if ev["data"].get("kind") == "ACT" and ev["data"].get("op"):
            return [{"op": ev["data"]["op"], "params": ev["data"].get("params") or {}}], False
    for ev in reversed(by_type.get("decision", [])):
        c = ev["data"].get("candidate")
        if isinstance(c, dict) and c.get("op"):
            return [{"op": c["op"], "params": c.get("params") or {}}], False
    return [], False


def _action(view, op: str) -> dict:
    return (getattr(view, "actions", None) or {}).get(op) or {}


def op_words(op: str, params: dict, view=None) -> str:
    """An action in words: the view's own (from its verb), else the id and its target. Never a table of ids."""
    params = params or {}
    if view is not None:
        try:
            if op in (getattr(view, "actions", None) or {}):  # an id the view lost (a reload) keeps its target
                return view.words(op, params)
        except Exception:
            pass
    return f"{op} {params['service']}" if params.get("service") else str(op)


def _sid(value) -> str | None:
    """An alert's service as it may be written on a page: an id-shaped word, else nothing."""
    return value if isinstance(value, str) and SERVICE_ID.fullmatch(value) else None


def clock_time(ts: float | None) -> str:
    if ts is None:
        return "unknown"
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def strength(checks: list[dict]) -> str:
    """From the kinds of the readings the checks read (`source_kind`): two slices of one kind count once. A check
    with no kind says only that it read something, which is one source at most."""
    kinds, evidence = set(), False
    for c in checks:
        if c.get("name") in GATE_CHECKS:
            continue  # gates, not evidence about the fault
        evidence = True
        if c.get("source_kind"):
            kinds.add(str(c["source_kind"]))
    if len(kinds) >= 2:
        return CONFIRMED
    if kinds or evidence:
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
    fix_unverified: bool = False     # a fix ran, the check did not see it recover, and the incident was handed over
    lead_lines: list[str] = field(default_factory=list)   # a failed fix's hand-over: what the model knew (its reason, its fallback)
    cause_unproven: str = ""         # the cause label is the fix's, which did not run or did not finish: why it is not proven
    top_finding: str = ""            # no cause label at all: the strongest finding, shown on the Cause line
    related: dict = field(default_factory=dict)   # an earlier hand-over on the same service or a neighbour of it
    cause_held: bool = False         # no fix ran and the cause came from a gated candidate

    def cause_line(self) -> str:
        fault, target = self.cause.get("fault_class", "unknown"), self.cause.get("target", "unknown")
        if fault == "unknown" and target == "unknown" and self.top_finding:
            return f"not proven; the top finding: {self.top_finding}"
        text = "not settled" if (fault, target) == ("unknown", "unknown") else f"{fault} on {target}"
        if self.cause_unproven:
            return f"{text} (not proven: {self.cause_unproven})"
        return (text + (" (the fix did not verify)" if self.fix_unverified else "")
                + (" (held back, not fixed)" if self.cause_held else ""))

    def related_line(self, link: bool = False) -> str:
        r = self.related
        if not r:
            return ""
        who = f"[{r['incident_id']}]({r['report']})" if link else r["incident_id"]
        return (f"Related: incident {who} handed over {r['ago_min']} min ago for "
                f"{', '.join(r.get('services') or []) or 'this app'}: {r.get('reason') or 'no reason recorded'}")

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
        top = self.lead_lines + ([self.related_line()] if self.related else [])
        fixed = 3 + len(top) + bool(self.restart_note) + (1 + len(self.model_lines) if self.model_lines else 0)

        def size(sec: list) -> int:
            return 1 + sec[2] + (sec[2] < len(sec[1])) if sec[1] else 0
        for head in PAGE_CUT_ORDER:
            over = fixed + sum(size(x) for x in sections) - PAGE_LINES
            if over <= 0:
                break
            sec = next(x for x in sections if x[0] == head)
            if sec[1]:
                sec[2] = max(1, min(sec[2], size(sec) - 2 - over))  # heading and the "more" line stay
        lines = [f"{self.title}: {self.state_now}", self.need, *top] + ([self.restart_note] if self.restart_note else [])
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
        if self.lead_lines:
            out += [*self.lead_lines, ""]
        if self.related:
            out += [self.related_line(link=True), ""]
        if self.restart_note:
            out += [self.restart_note, ""]
        if self.already_paged:
            a = self.already_paged
            out += [f"Not paged again: you already have incident [{a['incident_id']}]({a['report']}) for "
                    f"{', '.join(a.get('services') or []) or 'this service'}.", ""]
        out += [f"Cause: {self.cause_line()}", ""]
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
                "seen_before": self.seen_before, "cause": self.cause, "cause_line": self.cause_line(),
                "lead_lines": self.lead_lines, "related": self.related, "held_back": self.held_back,
                "other_readings": self.other_readings, "model": self.model, "already_paged": self.already_paged,
                "restart_note": self.restart_note, "model_down_no_fix": self.model_down_no_fix,
                "page_lines": self.page_lines()}


def _failing(checks: list[dict]) -> list[dict]:
    return [c for c in checks if c.get("state") != "met" and c.get("name") not in ("budget", "day_cap")]


def _line_value(text: str) -> tuple[str, float] | None:
    """('<reading id>', value) from an evidence line "<reading id> <value>", or None."""
    parts = str(text or "").split()
    if len(parts) < 2:
        return None
    try:
        return parts[0], float(parts[1])
    except ValueError:
        return None


def _samples(events: list[dict], until: int | None = None) -> list[tuple[int, str, float]]:
    """(event index, reading id, value) for every numeric line of a per-service evidence item, in order. `until`
    keeps the events before that index."""
    out = []
    for n, ev in enumerate(events):
        if until is not None and n >= until:
            break
        if ev["type"] != "evidence":
            continue
        for item in ev["data"].get("items", []):
            if item.get("status") not in (None, "ok") or item.get("trust") not in (None, "TRUSTED"):
                continue
            for ln in (item.get("data") or {}).get("lines", []) or []:
                got = _line_value(ln.get("text") if isinstance(ln, dict) else "")
                if got:
                    out.append((n, got[0], got[1]))
    return out


def _budget_words(budget: str | None) -> str:
    m = re.fullmatch(r"(\d{1,3})/(h|day)", budget or "")
    return f"{m.group(1)} per {BUDGET_WORDS[m.group(2)]} ({budget})" if m else "its limit"


# G8: a start Clockbot ran on its own is always told to a person, because Docker and systemd cannot say who stopped a
# service: if the stop was deliberate, this is how the owner finds out the start undid it.
# The words follow what the start checked: a service with a health URL was checked to answer it (Docker's `wait_healthy`
# step; systemd's `wait_running` reads the same URL), one without was only checked to be running with a new start time.
START_FYI = ("{service} had crashed ({record}); Clockbot started it and it answers its health check again. "
             "If you stopped it on purpose, stop it again.")
START_FYI_NO_HEALTH = ("{service} had crashed ({record}); Clockbot started it and it is running again (it has no health "
                       "check, so Clockbot did not check that it answers). If you stopped it on purpose, stop it again.")


def start_fyi(events: list[dict], view=None) -> list[str]:
    """One sentence for each `start` that ran to the end on its own (mode auto) in this incident: what crashed, in the
    platform's own words (the `crashed` check the ops API judged it on), once per service. [] when none ran. A start the ops
    API was still running when its wait ended counts once its job's own last word (`job_result`) is done, with that job's
    steps."""
    out: list[str] = []
    ended = {str(ev["data"].get("job_id")): ev["data"] for ev in events if ev["type"] == "job_result"}
    for ev in events:
        d = ev["data"] if ev["type"] == "op_result" else None
        if not d:
            continue
        job = ended.get(str(d.get("job_id"))) if d.get("status") == "running" and d.get("job_id") else None
        if job is not None and job.get("status") == "done":
            d = {**d, "status": "done", "steps": list(d.get("steps") or []) + list(job.get("steps") or [])}
        if d.get("status") != "done":
            continue
        act = _action(view, d.get("op", ""))
        if act.get("verb") != "start" or act.get("mode") != "auto":
            continue
        service = (d.get("params") or {}).get("service") or (act.get("targets") or [None])[0] or "the service"
        crash = next((c for c in d.get("checks") or [] if isinstance(c, dict) and c.get("name") == "crashed"), {})
        detail = str(crash.get("detail") or "")
        m = re.fullmatch(r".{1,80} crashed \((.{1,80})\)", detail)
        has_health = bool(getattr(view, "has_health", None) and view.has_health(service)) or any(
            isinstance(st, dict) and st.get("step") == "wait_healthy" for st in d.get("steps") or [])
        text = (START_FYI if has_health else START_FYI_NO_HEALTH).format(service=service, record=m.group(1) if m else "the platform's exit record")
        if text not in out:
            out.append(text)
    return out


def restart_note(events: list[dict], done: list[dict], verified: bool, view=None, alerts=()) -> str:
    """The code's line after a verified restart: a leak's words only when the restarted service's memory reading
    rose across the samples the bundle holds from before the restart."""
    restarts = []
    for a in done:
        act = _action(view, a["op"])
        if act.get("verb") != "restart":
            continue
        service = (a.get("params") or {}).get("service") or (act.get("targets") or [None])[0]
        if service:
            restarts.append((a, service, act))
    if not restarts or not verified:
        return ""
    a, service, act = restarts[0]
    cut = next((n for n, ev in enumerate(events) if ev["type"] == "op_result" and ev["data"].get("op") == a["op"]
                and ev["data"].get("status") == "done"), None)
    seen = [v for _, name, v in _samples(events, cut) if name == f"{service}.memory_ratio"]
    if len(seen) < 2 or seen[-1] - seen[0] < MEMORY_RISE:
        return RESTART_NOTE_FLAT
    later = ""
    for alert in alerts:
        ids = [x for x, _ in view.runbook_entries(alert["alertname"], alert.get("service") or service)] if view else []
        if a["op"] in ids and ids.index(a["op"]) + 1 < len(ids):
            later = f" The next step in the runbook for {alert['alertname']} is {ids[ids.index(a['op']) + 1]}."
            break
    return RESTART_NOTE_LEAK.format(service=service, basis=_basis_of(events, cut, f"{service}.memory_ratio"), first=f"{seen[0]:.0%}", last=f"{seen[-1]:.0%}",
                                    budget=_budget_words(act.get("budget")), next=later)


def _shown(lines: list[dict], limit: int = 6) -> str:
    parts = [f"{x.get('reading')} {x.get('actual'):g}" if isinstance(x.get("actual"), (int, float))
             else f"{x.get('reading')} no data" for x in lines]
    more = f", and {len(parts) - limit} more" if len(parts) > limit else ""
    return ", ".join(parts[:limit]) + more


def _impact_finding(imp: dict) -> tuple[str | None, str | None]:
    """(finding, not-checked line) for one decision's impact reading."""
    lines = imp.get("lines") or []
    if imp.get("state") == "none":
        return f"[{ONE_SOURCE}] every impact line holds: {_shown(lines)}", None
    if imp.get("state") == "impact":
        bad = [x for x in lines if x.get("ok") is False]
        words = "; ".join(f"{x.get('reading')} is {x.get('actual'):g}, needs {x.get('op')} {x.get('value'):g}"
                          if isinstance(x.get("actual"), (int, float)) and isinstance(x.get("value"), (int, float))
                          else f"{x.get('reading')} is outside its limit" for x in bad[:6]) or "a line is outside its limit"
        return f"[{ONE_SOURCE}] an impact line is outside its limit: {words}", None
    return None, "impact: " + ("; ".join(imp.get("errors") or []) or "its readings gave no data")


ALREADY_NAMES = ("already_in_place",)  # the loader's check that says "the switch is already in the state asked for"


def _only_already(checks) -> bool:
    unmet = [c for c in checks or [] if isinstance(c, dict) and c.get("state") != "met"]
    return bool(unmet) and all(c.get("name") in ALREADY_NAMES for c in unmet)


def _undone_by_others(events: list[dict]) -> set[str]:
    """Undo ops somebody else already did: after the first fix ran, a decision outcome that fails only on its
    already-in-place check, or an op_result that is a 409 failing only on it. Nobody's switch is "still on" then."""
    out: set[str] = set()
    ran = False
    for ev in events:
        d = ev.get("data") or {}
        if ev["type"] == "op_result":
            if d.get("status") == "done":
                ran = True
            elif ran and d.get("http") == 409 and d.get("op") and _only_already(d.get("checks")):
                out.add(d["op"])
        elif ev["type"] == "decision" and ran:
            for o in d.get("outcomes") or []:
                bad = [c for c in o.get("checks") or [] if c.get("state") != "met"]
                if o.get("state") == "not_met" and bad and o.get("op") and _only_already(bad):
                    out.add(o["op"])
    return out


def _recovered_words(view, alerts: list[dict], impact_ok: bool) -> str:
    if impact_ok:
        return "every impact line holds again"
    names = []
    for a in alerts:
        svc = a.get("service")
        live = view.liveness_reading(svc, {}) if view is not None and svc else None
        if live and live.endswith(".up"):
            names.append(f"{svc} answers its health check again")
        elif live:
            names.append(f"{svc} is running again")
    return " and ".join(dict.fromkeys(names)) or "every recovery line held"


def build(incident_id: str, events: list[dict], view=None) -> Report:
    by_type: dict[str, list[dict]] = {}
    for ev in events:
        by_type.setdefault(ev["type"], []).append(ev)
    first = lambda t: (by_type.get(t) or [None])[0]  # noqa: E731
    opened = first("incident_opened")
    alerts: list[str] = []           # the alert names, once each
    alert_rows: list[dict] = []      # (name, service) once each: the title and the cause read these
    for ev in by_type.get("incident_opened", []) + by_type.get("alert_attached", []):
        for a in ev["data"].get("alerts", []):
            name = a.get("alertname")
            if not name:
                continue
            if name not in alerts:
                alerts.append(name)
            row = {"alertname": name, "service": _sid(a.get("service"))}
            if row not in alert_rows:
                alert_rows.append(row)
    closed = (by_type.get("outcome") or [None])[-1]
    outcome = closed["data"]["outcome"] if closed else HANDOVER
    reason = closed["data"].get("reason", "") if closed else "the incident stopped without an outcome"

    # ---- actions and their results ---------------------------------------------------------------------
    actions = []
    refused = []   # watch mode: the ops API's own refusal, with the command that would allow the fix
    ended = {str(ev["data"].get("job_id")): ev["data"].get("status") for ev in by_type.get("job_result", [])}
    waited_for: list[tuple[str, str]] = []   # fixes still running after the ops API's wait: (words, job_id)
    for ev in by_type.get("op_result", []):
        d = ev["data"]
        words = d.get("words") if isinstance(d.get("words"), str) and d.get("words") else None
        status = d.get("status")
        if status == "running" and d.get("job_id"):
            waited_for.append((words or op_words(d.get("op", ""), d.get("params", {}), view), str(d["job_id"])))
            status = ended.get(str(d["job_id"]), status)   # the job's own last word, read in the verify
        actions.append({"op": d.get("op"), "params": d.get("params", {}), "status": status,
                        "at": clock_time(ev["ts"]), "words": words or op_words(d.get("op", ""), d.get("params", {}), view)})
        if d.get("status") == "refused" and d.get("reason") == "mode_watch" and isinstance(d.get("allow_cmd"), str) \
                and ALLOW_CMD.fullmatch(d["allow_cmd"]):
            refused.append({"op": d.get("op"), "cmd": d["allow_cmd"], "words": actions[-1]["words"]})
    done = [a for a in actions if a["status"] == "done"]

    def words_of(o: dict) -> str:
        return op_words(o["op"], o.get("params", {}), view)

    # ---- findings: the preconditions that justified each fix ------------------------------------------
    findings, ruled_out, not_checked, held_back = [], [], [], []
    done_words = {a["words"] for a in done}
    seen_rule_out: set[str] = set(done_words)  # a fix that ran later is never also "ruled out"
    for ev in by_type.get("decision", []):
        d = ev["data"]
        for o in d.get("outcomes", []):
            words = words_of(o)
            if o["state"] == "met":
                facts = [c["detail"] for c in o.get("checks", []) if c.get("name") not in ("budget", "day_cap")]
                findings.append(f"[{strength(o.get('checks', []))}] {words}: " + "; ".join(facts))
            elif o["state"] == "gated":
                gates = [c for c in o.get("checks", []) if c.get("state") != "met"]
                why = "; ".join(c["detail"] for c in gates) or ("the ops API is locked down" if o.get("lockdown") else "a limit")
                if o.get("mode") == "watch":
                    # A1 gates a watch action in the rules and never calls the ops API: the decision carries the command.
                    cmd = o.get("allow_cmd") if isinstance(o.get("allow_cmd"), str) and ALLOW_CMD.fullmatch(o["allow_cmd"]) else None
                    why = "it is in watch mode, so Clockbot did nothing" + (f"; to let it run: {cmd}" if cmd else "")
                    if cmd and not any(r["op"] == o.get("op") for r in refused):
                        refused.append({"op": o.get("op"), "cmd": cmd, "words": words})
                if words not in seen_rule_out:
                    seen_rule_out.add(words)
                    held_back.append(f"{words}: not run; the evidence supports it, but {why}")
            elif o["state"] == "not_met":
                bad = _failing(o.get("checks", []))
                line = f"{words}: ruled out, " + "; ".join(
                    f"{c['detail']} ({c.get('source_kind') or c.get('source') or 'ops API'})" for c in bad)
                if words not in seen_rule_out:
                    seen_rule_out.add(words)
                    ruled_out.append(line)
            else:
                why = o.get("error") or "; ".join(c["detail"] for c in o.get("checks", []) if c.get("state") == "not_checked")
                not_checked.append(f"{words}: could not check ({why})")
        imp = d.get("impact")
        if imp:
            found, missing = _impact_finding(imp)
            if found:
                findings.append(found)
            if missing:
                not_checked.append(missing)

    # ---- not checked: what the bundle read and could not get -----------------------------------------------
    ev_items = []
    for ev in by_type.get("evidence", []):
        ev_items += ev["data"].get("items", [])
    if not by_type.get("evidence"):
        not_checked.append("the evidence bundle was never collected")
    else:
        for i in ev_items:
            if i.get("status") == "failed":
                not_checked.append(f"{i['source']} {i['title']}: failed ({i.get('error') or 'no answer'})")
            elif i.get("status") == "empty" and i.get("source") in ("readings", "metrics"):
                not_checked.append(f"{i['source']} {i['title']}: no data")
    for ev in by_type.get("cap_hit", []):
        not_checked.append(f"stopped early: {ev['data'].get('cap')} cap hit ({ev['data'].get('detail', '')})")
    verify_ev = (by_type.get("verify_result") or [None])[-1]
    if verify_ev and verify_ev["data"].get("status") == "UNKNOWN":
        not_checked.append(f"recovery: {verify_ev['data'].get('reason')}")

    # ---- recovery finding ------------------------------------------------------------------------------
    for w, job_id in waited_for:
        line = RAN_LONG_LINE if job_id in ended else RAN_LONG_KILLED_LINE if outcome == KILLED else RAN_LONG_UNFINISHED_LINE
        findings.append(line.format(words=w))
    if verify_ev:
        v = verify_ev["data"]
        reads = (v.get("last") or {}).get("reads", [])
        shown = ", ".join(f"{r.get('reading') or r.get('query')} {r['value'] if r.get('value') is not None else 'no data'}"
                          for r in reads)
        kinds = {str(r["kind"]) for r in reads if r.get("value") is not None and r.get("kind")}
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
    names = [f"{r['alertname']} on {r['service']}" if r["service"] else r["alertname"] for r in alert_rows]
    title = " + ".join(dict.fromkeys(names)) or "Unknown alert"
    impacts = [ev["data"].get("impact") for ev in by_type.get("decision", []) if ev["data"].get("impact")]
    impact_ok = bool(view is not None and getattr(view, "impact_lines", None) and impacts)
    undo_of = {x: u for x, u in (view.holding_pairs() if view is not None else [])}
    degrading = [a for a in done if _action(view, a["op"]).get("degrades")]
    undone = {a["op"] for a in done} | _undone_by_others(events)
    still_on = [a for a in degrading if _action(view, a["op"]).get("undo") not in undone]
    off_again = [a for a in degrading if _action(view, a["op"]).get("undo") in undone]
    held = [a for a in done if a["op"] in undo_of]
    fixes = ", ".join(a["words"] for a in done)

    def with_undo(on: list[dict]) -> str:
        back = [u for u in (_action(view, a["op"]).get("undo") or undo_of.get(a["op"]) for a in on) if u]
        return f"; {', '.join(dict.fromkeys(back))} switches it back" if back else ""

    holding = (by_type.get("holding") or [None])[-1]
    until = strip_clock_times(str((holding or {}).get("data", {}).get("until") or "")) if holding else ""
    started = start_fyi(events, view) if outcome == RESOLVED else []
    if outcome == RESOLVED:
        if still_on:
            ids = ", ".join(dict.fromkeys(a["op"] for a in still_on))
            state_now = f"fixed but running with {ids} on ({fixes}){with_undo(still_on)}"
            need, page_kind = NEED_NOTHING, "fyi"
        elif off_again:
            ids = ", ".join(dict.fromkeys(a["op"] for a in off_again))
            state_now = f"fixed; {ids} is off again ({fixes})"
            need, page_kind = NEED_NOTHING, "fyi"
        else:
            state_now = f"fixed ({fixes}); {_recovered_words(view, alert_rows, impact_ok)}"
            need, page_kind = NEED_NOTHING, None
        if started:
            need, page_kind = f"{NEED_NOTHING} {' '.join(started)}", "fyi"
    elif outcome == HOLDING:
        ids = ", ".join(dict.fromkeys(a["op"] for a in held))
        state_now = (f"holding with {ids} on ({fixes}){with_undo(held)}" if held else f"holding ({fixes})") \
            + (f" once {until}" if until else "")
        need, page_kind = NEED_NOTHING, "fyi"
    elif outcome == NO_ACTION and problems:
        kind = str(model.get("unavailable"))
        quiet = QUIET_IMPACT if impact_ok and impacts[-1].get("state") == "none" else QUIET_NO_IMPACT
        state_now = f"no fix found and {quiet}, but the model was not available to look further: {reason}"
        model_text = MODEL_NOT_REACHED.get(kind, f"The model could not be reached ({kind})")
        need, page_kind = NEED_LOOK.format(model=model_text, quiet=quiet), "fyi"
    elif outcome == NO_ACTION:
        state_now = f"nothing to fix: {reason}"
        need, page_kind = NEED_NOTHING, None
    elif outcome == WAITING:
        asked = (by_type.get("approval_requested") or [None])[-1]
        which = f" Approving runs {asked['data'].get('op')}." if asked and asked["data"].get("op") else ""
        state_now = "not fixed yet, a fix is waiting for your approval" + (f" (done so far: {fixes})" if fixes else "")
        need, page_kind = (f"{NEED_DECISION} {reason}.{which} Yes runs it; no or no answer by the deadline leaves it "
                           f"undone and hands the incident to you."), "decision"
    elif outcome == KILLED:
        state_now = f"stopped by the kill switch: {reason}"
        need, page_kind = f"{NEED_TURN} Clockbot stopped at a kill; the ops API is locked until a human unlocks it.", "your_turn"
    elif refused:
        r = refused[-1]
        state_now = f"still firing, handed over: {reason} (it would have run: {r['words']})"
        need, page_kind = (f"{NEED_DECISION} {r['words']} is in watch mode, so Clockbot did nothing. To let it act, run: "
                           f"{r['cmd']}"), "decision"
    else:
        state_now = f"still firing, handed over: {reason}" + (f" (tried: {fixes})" if fixes else "")
        need, page_kind = f"{NEED_TURN} {reason}", "your_turn"

    # ---- times, from the audit log only ----------------------------------------------------------------
    times = {}
    if opened:
        times["opened"] = clock_time(opened["ts"])
        onset = opened["data"].get("onset_ts")
        if onset:
            times["alert began"] = clock_time(onset)
    if done:
        # a fix that was still running when the ops API answered is done when its job says so
        ends = ([ev for ev in by_type["op_result"] if ev["data"].get("status") == "done"]
                + [ev for ev in by_type.get("job_result", []) if ev["data"].get("status") == "done"])
        times["first fix done"] = clock_time(min(ev["ts"] for ev in ends))
    if verify_ev and verify_ev["data"].get("status") == "RECOVERED":
        times["recovered (hold passed)"] = clock_time(verify_ev["ts"])
        if opened and opened["data"].get("onset_ts"):
            times["alert to recovered"] = f"{verify_ev['ts'] - opened['data']['onset_ts']:.0f} s"
    if closed:
        times["closed"] = clock_time(closed["ts"])

    # The repeat-page backstop (incident.py): the same hand-over outcome, no second "your turn" page, and a link
    # to the incident the human already has for this service.
    already_paged: dict = {}
    held_page = (by_type.get("page_held_back") or [None])[-1]
    if held_page and outcome == HANDOVER and page_kind in ("your_turn", "decision"):
        hd = held_page["data"]
        other = str(hd.get("already_paged"))
        already_paged = {"incident_id": other, "report": f"../{other}/report.md", "services": hd.get("services") or [],
                         "also": hd.get("also") or []}
        need, page_kind = f"{hd.get('need') or NEED_TURN} {reason}", None
    model_down_no_fix = outcome == NO_ACTION and bool(problems)
    if held_page and model_down_no_fix and held_page["data"].get("kind") == "fyi":
        # incident.py's limit: a page saying the model could not be reached went out a few minutes ago
        hd = held_page["data"]
        other = str(hd.get("already_paged"))
        already_paged = {"incident_id": other, "report": f"../{other}/report.md", "services": hd.get("services") or [],
                         "also": []}
        need, page_kind = str(hd.get("need") or NEED_NOTHING), None
    if problems and page_kind is None and not already_paged and model.get("unavailable") in PAGE_ON_MODEL_PROBLEM:
        # Not for a hand-over held back: the first incident's page already carried the model problem (and the
        # report still says it).
        page_kind = "fyi"  # the fix may be clean, but a human must hear that the model could not serve
    if opened and opened["data"].get("test"):
        title, page_kind, need, already_paged = TEST_TITLE + title, "fyi", NEED_TEST, {}
    timeline = [f"{clock_time(ev['ts'])} {ev['type']}" + _summary(ev, view) for ev in events
                if ev["type"] in ("incident_opened", "alert_attached", "decision", "op_result", "verify_result", "page",
                                  "holding", "resolved_alert", "killed", "cap_hit", "outcome", "approval_requested",
                                  "approval_decided", "proposal", "escalation", "checker", "model_unavailable", "job_result",
                                  "handover_settle_end", "page_held_back", "basis_check", "alert_passed_on")]
    seen_before = [ev["data"]["line"] for ev in by_type.get("seen_before", [])]
    before_fix = next((n for n, ev in enumerate(events) if ev["type"] == "op_result"), None)
    levels = {name: v for _, name, v in _samples(events, before_fix)}
    cause, cause_held = cause_with_held(
        view, alert_rows, [{"op": a["op"], "params": a["params"] or {}} for a in done], outcome,
        impacts[-1]["state"] if impacts else None, [ev["data"] for ev in by_type.get("decision", [])], levels)
    note = restart_note(events, done, bool(verify_ev and verify_ev["data"].get("status") == "RECOVERED"), view, alert_rows)
    fix_unverified = bool(done and outcome == HANDOVER and verify_ev and verify_ev["data"].get("status") != "RECOVERED")
    unproven, top = "", ""
    if cause == UNKNOWN_CAUSE and not done and outcome in (HANDOVER, WAITING):
        # No fix finished, so the cause has no label from one. Give it the label the fix would have had if it had run
        # (the one tried, the one watch mode held, the model's proposal, the rules table's pick), marked not proven.
        would, tried = _would_have_run(by_type, refused)
        if would:
            label = cause_for(view, alert_rows, would, outcome, None, [ev["data"] for ev in by_type.get("decision", [])],
                              levels)
            if label != UNKNOWN_CAUSE:
                cause, unproven = label, "the fix did not complete" if tried else "no fix ran"
        if cause == UNKNOWN_CAUSE and findings:
            where = next((r["service"] for r in alert_rows if r["service"]), "")
            top = _top_finding(findings, model_findings)
            top = f"{top} ({where})" if top and where else top
    lead = _model_lead(by_type, outcome, refused, fix_unverified)
    related = {}
    rel = (by_type.get("related_handover") or [None])[-1]
    if rel and not (opened and opened["data"].get("test")):
        d = rel["data"]
        related = {"incident_id": str(d.get("incident_id")), "report": f"../{d.get('incident_id')}/report.md",
                   "ago_min": d.get("ago_min"), "services": d.get("services") or [], "reason": d.get("reason") or ""}
    return Report(incident_id, outcome, title, state_now, need, page_kind, alerts, timeline, findings, ruled_out,
                  not_checked, actions, times, seen_before, cause, held_back, other_readings, model, model_lines,
                  model_findings, already_paged, note, model_down_no_fix, fix_unverified=fix_unverified,
                  lead_lines=lead, cause_unproven=unproven, top_finding=top, related=related, cause_held=cause_held)


def _summary(ev: dict, view=None) -> str:
    d = ev["data"]
    t = ev["type"]
    if t == "decision":
        return f": {d.get('kind')} - {d.get('reason')}"
    if t == "op_result":
        return f": {d.get('words') or op_words(d.get('op', ''), d.get('params', {}), view)} -> {d.get('status')}"
    if t == "verify_result":
        return f": {d.get('status')} - {d.get('reason')}"
    if t == "job_result":
        return f": {d.get('words')} -> {d.get('status')}"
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
        return f": {d.get('words') or op_words(d.get('op', ''), d.get('params', {}), view)} ({d.get('approval_id')})"
    if t == "approval_decided":
        return f": {d.get('status')} by {d.get('by')}"
    if t == "proposal":
        what = op_words(d.get("op") or "", d.get("params") or {}, view) if d.get("op") else d.get("kind")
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


NUMBER_WITH_BASIS = re.compile(r"\S+ \S+ \((.{1,120})\)")


def _basis_of(events: list[dict], until: int | None, name: str) -> str:
    """` (<basis>)` when the newest sample of `name` before `until` came with one ("web.memory_ratio 0.9 (of the
    host's memory: ...)"), else an empty string."""
    found = ""
    for n, ev in enumerate(events):
        if until is not None and n >= until:
            break
        if ev["type"] != "evidence":
            continue
        for item in ev["data"].get("items", []):
            for ln in (item.get("data") or {}).get("lines", []) or []:
                text = str(ln.get("text") if isinstance(ln, dict) else "")
                m = NUMBER_WITH_BASIS.fullmatch(text)
                if m and text.startswith(name + " "):
                    found = f" ({m.group(1)})"
                elif text.startswith(name + " "):
                    found = ""
    return found
