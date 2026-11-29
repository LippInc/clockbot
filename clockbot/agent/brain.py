"""LIVE mode's brain: a bounded Claude loop that reads the evidence, records findings, proposes one fix.

The model plans and proposes; code decides. The model gets the collector's evidence bundle (untrusted text
datamarked), may fetch more evidence with read tools (each result becomes a new evidence item with an id
and a trust tag), records findings with citations, and ends each turn with exactly one proposal: one fix
from the closed list, no action, or a hand-over. Everything it says is checked here, whatever it wrote:

- The closed list, every tool and every enum come from the app view (`prompt.render_tools(view)`): ids only.
  A LiveRun renders its prompt and tools once, from the view it was started with, and keeps them for the
  whole incident; it never fetches the view itself (a reload is the incident flow's business).
- Strength labels are recomputed from the citations and only ever lowered. A cited id that does not exist
  drops the finding; a quote that is not in the item, exactly as the model saw it (datamarks included,
  whitespace and case normalised, never fuzzy), counts as no citation. A finding that also cites untrusted
  text is at most ONE SOURCE, and the report names the untrusted ids.
- A rule-out the model writes needs an evidence id and the quoted text from a trusted source that answered;
  without both it is "not checked".
- A fix must rest on a live finding that cites a reading its own checks read (basis.py); incident.py sends a
  fix without one back to the model once, and never stops it.
- Whether a fix runs is never decided here: the ops API computes its own preconditions (see incident.py).

The action checker is a separate, quarantined call: it sees the proposed fix, its parameters, the checks the
setup file lists for it, the ops API's precondition results and the trusted items the proposal cites, under a
fixed prompt that takes no view, and never any untrusted text or owner prose.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
from dataclasses import dataclass, field
from typing import Any

from ..profile import SERVICE_READINGS
from ..profile import ownertext  # the one instruction rule, shared with the loader (A3 dropped brain's re-export)
from ..profile.ownertext import owner_text_problem
from . import prompt
from .audit import AuditLog
from .basis import OPS_API, BasisGap, basis_gap as _basis_gap, norm
from .appview import alert_service
from .collector import (EMPTY, FAILED, LOG_KEEP, LOG_TAIL, MEMBER_NOTE, OK, TRUSTED, UNTRUSTED, Bundle, Evidence,
                        parse_log_line)
from .model import HAIKU, SONNET, IncidentModel, Reply
from .opsclient import OpsClient, SourceDown
from .rules import GATE_CHECKS

NO_OP = prompt.NO_OP
ACT, NO_ACTION, HANDOVER = prompt.PROPOSAL_KINDS
MAX_READS_PER_TURN = 6
VERDICT_TOOL = prompt.VERDICT_TOOL
CHECKER_PROMPT = prompt.CHECKER_PROMPT

# ---- strength labels --------------------------------------------------------------------------------------
CONFIRMED, ONE_SOURCE, UNVERIFIED, INFERRED = prompt.LABELS
RULED_OUT, NOT_CHECKED, DROPPED = "RULED OUT", "NOT CHECKED", "DROPPED"
RANK = {CONFIRMED: 4, ONE_SOURCE: 3, INFERRED: 2, UNVERIFIED: 1}
# The kind of trusted source an item, an evidence line or a check line comes from, by its source (an item's
# `source`, a line's `kinds`, a check's G2 `source_kind`). Two values of one kind count once.
KIND = {"metrics": "metrics", "promql": "metrics", "probe": "probes", "probes": "probes",
        "runtime": "platform state", "driver": "platform state", "services": "platform state",
        "host": "disk", "disk": "disk", "log_count": "log counts", "log_summary": "log counts",
        "oplog": "job log", "job_log": "job log", "alert": "alerts", "alerts": "alerts",
        "runbook": "runbooks", "runbooks": "runbooks", "approvals": "approvals"}
# An answered reading's item source by the reading's own source (plan critic H2: promql stays `metrics`,
# a probe stays `probe`); any other source keeps its own name.
READING_ITEM_SOURCE = {"promql": "metrics", "probe": "probe"}
LOG_LEVELS = ("critical", "fatal", "error", "warning", "warn", "info", "debug", "unparsed")
_STATE_KEY = re.compile(r"[a-z][a-z0-9_]{0,47}")
_WORD = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,39}")


def norm_kind(k: Any) -> str:
    return KIND.get(str(k), str(k))


def lowest(*labels: str) -> str:
    return min(labels, key=lambda lb: RANK.get(lb, 1))


REPAIR_NOTE = ("Your last turn did not end in a usable way ({why}). Record any findings with record_hypothesis, then "
               "end the turn with exactly one propose call.")


def validate(schema: dict, value: Any, where: str = "input") -> str | None:
    """A small strict validator for the tool schemas: the API guarantees them with strict tools, and code
    checks again, because an answer that does not fit must never reach an op."""
    t = schema.get("type")
    if t == "object":
        if not isinstance(value, dict):
            return f"{where} must be an object"
        props = schema.get("properties", {})
        extra = set(value) - set(props)
        if extra:
            return f"{where} has unknown fields {sorted(extra)}"
        for k in schema.get("required", []):
            if k not in value:
                return f"{where} is missing {k}"
        for k, sub in props.items():
            if k in value:
                err = validate(sub, value[k], f"{where}.{k}")
                if err:
                    return err
        return None
    if t == "array":
        if not isinstance(value, list):
            return f"{where} must be a list"
        for i, v in enumerate(value):
            err = validate(schema.get("items", {}), v, f"{where}[{i}]")
            if err:
                return err
        return None
    if t == "string":
        if not isinstance(value, str):
            return f"{where} must be a string"
        if "enum" in schema and value not in schema["enum"]:
            return f"{where} {value!r} is not one of the allowed values"
        return None
    if t == "number":
        ok = isinstance(value, (int, float)) and not isinstance(value, bool) and value == value
        return None if ok else f"{where} must be a number"
    if t == "boolean":
        return None if isinstance(value, bool) else f"{where} must be true or false"
    return None


# ---- evidence as the model sees it ------------------------------------------------------------------------
def render_item(ev: Evidence) -> str:
    return f"[{ev.id} {ev.trust} {ev.source} {ev.title} | {ev.status}]\n{ev.text or '(no text)'}"


def render_bundle(items: list[Evidence]) -> str:
    return "\n\n".join(render_item(ev) for ev in items)


def _lines(ev: Evidence) -> list[dict]:
    lines = ev.data.get("lines") if isinstance(ev.data, dict) else None
    return [ln for ln in lines if isinstance(ln, dict)] if isinstance(lines, list) else []


def quote_in(ev: Evidence, quote: str) -> tuple[bool, set[str]]:
    """Is the quote in the item's text exactly as the model saw it (whitespace and case normalised)? And which
    kinds of trusted source does the matching text come from."""
    q = norm(quote)
    if not q or q not in norm(ev.text):
        return False, set()
    if ev.trust != TRUSTED:
        return True, set()
    lines = _lines(ev)
    if lines:
        # One quote is one line's kinds. A quote that spans lines or matches several is credited as the item's
        # own kind (the ops API's answer, for a check item), so one quote of one item never counts as two kinds.
        hits = [ln for ln in lines if q in norm(ln.get("text", ""))]
        if len(hits) == 1 and hits[0].get("kinds"):
            return True, {norm_kind(k) for k in hits[0]["kinds"]}
        if ev.source == "check":
            return True, {OPS_API}
    return True, {norm_kind(ev.source)}


@dataclass
class Finding:
    id: str
    text: str
    confidence: float
    label_proposed: str
    label: str
    citations: list[dict]
    ruled_out: bool
    rests_on: list[str]
    uncited: bool = False
    mismatches: list[str] = field(default_factory=list)
    untrusted: list[str] = field(default_factory=list)   # untrusted items it cites whose quote holds

    def event(self) -> dict:
        return {"id": self.id, "text": self.text, "confidence": self.confidence, "label_proposed": self.label_proposed,
                "label": self.label, "citations": [{k: c[k] for k in ("eid", "quote", "found")} | {
                    "exists": c.get("exists", False), "trust": c.get("trust")} for c in self.citations],
                "ruled_out": self.ruled_out, "rests_on": self.rests_on, "uncited": self.uncited,
                "mismatches": self.mismatches, "untrusted": self.untrusted}


def assess_citations(cits: list[dict], bundle: Bundle) -> list[dict]:
    out = []
    for c in cits:
        eid, quote = str(c.get("eid", "")), str(c.get("quote", ""))
        ev = bundle.by_id(eid)
        if ev is None:
            out.append({"eid": eid, "quote": quote, "found": False, "exists": False, "trust": None, "status": None,
                        "kinds": []})
            continue
        found, kinds = quote_in(ev, quote)
        out.append({"eid": eid, "quote": quote, "found": found, "exists": True, "trust": ev.trust,
                    "status": ev.status, "kinds": sorted(kinds)})
    return out


def assess(h: dict, bundle: Bundle, known: dict[str, "Finding"]) -> Finding:
    """The code's label for one model finding. The model's label can only be lowered."""
    cits = assess_citations(h.get("citations") or [], bundle)
    rests = [str(r) for r in h.get("rests_on") or []]
    proposed = str(h.get("label", UNVERIFIED))
    ruled_out = bool(h.get("ruled_out"))
    missing = [c["eid"] for c in cits if not c["exists"]]
    bases = [known.get(r) for r in rests]
    mismatches = [f"{c['eid']}: no such evidence item" for c in cits if not c["exists"]]
    mismatches += [f"{c['eid']}: the quote is not in that item" for c in cits if c["exists"] and not c["found"]]
    mismatches += [f"{r}: no such finding" for r, b in zip(rests, bases) if b is None or b.label == DROPPED]
    good = [c for c in cits if c["found"] and c["status"] == OK]
    trusted_kinds = set().union(*[set(c["kinds"]) for c in good if c["trust"] == TRUSTED]) if good else set()
    untrusted = list(dict.fromkeys(c["eid"] for c in cits if c["found"] and c["trust"] == UNTRUSTED))
    f = Finding(str(h.get("id", "")), str(h.get("text", "")), float(h.get("confidence") or 0.0), proposed, UNVERIFIED,
                cits, ruled_out, rests, mismatches=mismatches, untrusted=untrusted)
    if missing or any(b is None or b.label == DROPPED for b in bases):
        f.label = DROPPED  # checked first, so a rule-out that cites a made-up id is dropped too
        return f
    if ruled_out:
        # A rule-out needs an id and the quoted text from a trusted source that answered; else "not checked".
        f.label = RULED_OUT if any(c["trust"] == TRUSTED for c in good) else NOT_CHECKED
        return f
    if not cits and not rests:
        f.label, f.uncited = DROPPED, True  # a factual finding that cites nothing is not reported
        return f
    if rests:
        computed = lowest(INFERRED, *[b.label if b.label in RANK else UNVERIFIED for b in bases])
    elif len(trusted_kinds) >= 2 and not untrusted:
        computed = CONFIRMED
    elif trusted_kinds:  # one kind, or more beside an untrusted citation the claim may rest on
        computed = ONE_SOURCE
    else:
        computed = UNVERIFIED
    f.label = lowest(computed, proposed if proposed in RANK else UNVERIFIED)
    f.uncited = bool(cits) and not any(c["found"] for c in cits) and not rests
    return f


@dataclass
class Proposal:
    kind: str
    key: str | None
    op: str | None
    params: dict
    reason: str
    based_on: list[str]
    citations: list[dict]
    mismatches: list[str]          # citation problems on the proposal or the findings it rests on
    untrusted: list[str]           # untrusted items on the decision path
    flagged: list[str]             # of those, the ones whose text reads like instructions
    trusted_eids: list[str]        # trusted items it cites, for the checker
    tool_use_id: str = ""

    def event(self) -> dict:
        return {"kind": self.kind, "op": self.op, "params": self.params, "reason": self.reason,
                "citations": [{k: c[k] for k in ("eid", "quote", "found")} for c in self.citations],
                "based_on": self.based_on, "citation_problems": self.mismatches, "untrusted_on_path": self.untrusted,
                "flagged": self.flagged, "trusted_cited": self.trusted_eids}


SEND_BACK_MIN_S = 60.0     # a basis send-back needs this much wall time left: one more turn, the checker, the op
SEND_BACK_MIN_USD = 0.05   # and this much spend left under the incident and day caps, for the same
OWNER_GUARD_MIN = 12       # owner text this long or longer is kept out of the checker's request wherever it turns up


class SentBack(str):
    """The code's answer to a proposal it sends back to the model: given as a tool error on the propose call."""


class BrainStop(Exception):
    """The model's output stayed unusable after one repair attempt and the escalation: hand over."""


def _result(tool_use_id: str, content: str, error: bool = False) -> dict:
    out = {"type": "tool_result", "tool_use_id": tool_use_id, "content": content}
    if error:
        out["is_error"] = True
    return out


def _number(v: Any) -> float | int | None:
    if isinstance(v, bool):
        return int(v)
    if isinstance(v, (int, float)) and math.isfinite(v):
        return v
    return None


def num_text(v: float | int) -> str:
    """A number as a reading line shows it: whole numbers plain, small ones to four significant figures."""
    if isinstance(v, int) or (float(v).is_integer() and abs(v) < 1e15):
        return str(int(v))
    return f"{v:.1f}" if abs(v) >= 1000 else f"{v:.4g}"


def _line_value(text: str, reading: str) -> float | None:
    head, _, rest = str(text).partition(" ")
    if head != reading:
        return None
    try:
        v = float(rest.split()[0])
    except (ValueError, IndexError):
        return None
    return v if math.isfinite(v) else None


def _holds(op: str, value: float, limit: Any) -> bool | None:
    limit = _number(limit)
    if limit is None:
        return None
    return {"==": value == limit, "!=": value != limit, "<": value < limit, "<=": value <= limit,
            ">": value > limit, ">=": value >= limit}.get(op)


_ALERT_ID = re.compile(r"[A-Za-z][A-Za-z0-9_.:-]{0,79}")   # an alert name the checker may be shown


class LiveRun:
    """One incident's conversation with the model, with the code's checks on everything it says. `view` is the
    app view the incident started with: its prompt and tools are rendered here once and kept to the end."""

    def __init__(self, session: IncidentModel, bundle: Bundle, ops: OpsClient, audit: AuditLog, alerts: list[dict],
                 done: list[str] | None = None, *, view: Any):
        self.session, self.bundle, self.ops, self.audit = session, bundle, ops, audit
        self.view = view
        self.alerts = alerts                           # the incident's own list: an alert joined later is in it
        self.system = prompt.render_system(view)       # raises ValueError on owner text that may not be shown
        self.tools = prompt.render_tools(view)
        self.schemas = {t["name"]: t["input_schema"] for t in self.tools + [VERDICT_TOOL]}
        self._owner = [norm(t) for _, t in prompt.owner_texts(view) if len(t) >= OWNER_GUARD_MIN]
        self.model, self.purpose, self.escalated = HAIKU, "brain", False
        self.findings: dict[str, Finding] = {}
        self.pending: list[dict] = []          # tool results waiting for the next user turn
        self.propose_id: str | None = None     # the propose call the code has not answered yet
        self.sent_back: set[str] = set()       # op families sent back once for their basis (incident.py)
        self.held: Proposal | None = None      # the fix sent back, until the model's next proposal is judged
        self.reasked_handover: str | None = None  # a hand-over shown a fresh customer reading (incident.py)
        self.step = 0
        audit.append("prompt_rendered", prompt_sha256=hashlib.sha256(self.system.encode("utf-8")).hexdigest(),
                     profile_sha256=view.sha256,
                     tools_sha256=hashlib.sha256(json.dumps(self.tools, sort_keys=True).encode("utf-8")).hexdigest())
        names = ", ".join(f"{a.get('alertname')} ({a.get('status', 'firing')})" for a in alerts) or "none"
        self.messages: list[dict] = [{"role": "user", "content": (
            f"Alerts in this incident: {names}.\nFixes already done in this incident: "
            f"{', '.join(done or []) or 'none'}.\n\nThe evidence bundle, collected by code before this call:\n\n"
            f"{render_bundle(bundle.items)}\n\nRecord your findings, then end the turn with one propose call.")}]

    # ---- escalation -----------------------------------------------------------------------------------
    def escalate(self, signals: list[str]) -> bool:
        """At most one escalation per incident, on signals checked in code (never on the model's confidence)."""
        if self.escalated:
            return False
        self.escalated, self.model, self.purpose = True, SONNET, "escalation"
        self.audit.append("escalation", to=SONNET, signals=signals, step=self.step)
        return True

    # ---- the loop -------------------------------------------------------------------------------------
    async def _call(self, note: str | None = None) -> Reply:
        content = list(self.pending) + ([{"type": "text", "text": note}] if note else [])
        if content:
            self.messages.append({"role": "user", "content": content})
        self.pending = []
        self.step += 1
        s = self.session.gw.settings
        return await self.session.call(
            purpose=self.purpose, step=self.step, model=self.model, system=self.system, tools=self.tools,
            messages=self.messages, max_tokens=s.sonnet_max_tokens if self.model == SONNET else s.haiku_max_tokens,
            effort=s.escalation_effort if self.escalated else s.brain_effort, counts_as_step=True)

    async def propose(self, answer: str | None = None) -> Proposal:
        """Run model turns until one valid proposal. `answer` is the code's reply to the previous proposal (a tool
        error when it is a SentBack)."""
        note: str | None = None
        if self.propose_id is not None:
            self.pending.append(_result(self.propose_id, str(answer or "noted"), isinstance(answer, SentBack)))
            self.propose_id = None
        elif answer:
            note = str(answer)  # no propose call is open (its turn ended in a cap or unusable output): as text
        repaired = False
        while True:
            reply = await self._call(note)
            note = None
            got = await self._handle(reply)
            if isinstance(got, Proposal):
                return got
            if isinstance(got, str):  # malformed: one repair attempt, then the escalation, then a hand-over
                if not repaired:
                    repaired, note = True, REPAIR_NOTE.format(why=got)
                elif self.escalate([f"malformed model output: {got}"]):
                    note = REPAIR_NOTE.format(why=got)
                else:
                    raise BrainStop(f"the model's output stayed unusable ({got})")

    async def _handle(self, reply: Reply) -> Proposal | str | None:
        blocks = [b for b in reply.content if isinstance(b, dict)]
        uses = [b for b in blocks if b.get("type") == "tool_use"]
        if blocks:
            self.messages.append({"role": "assistant", "content": blocks})
        if reply.partial:
            # A half-finished answer is flagged and never read as complete: none of its calls run.
            self.pending += [_result(u["id"], "not run: your reply was cut off at max_tokens", True) for u in uses]
            return "the reply was cut off at max_tokens"
        if not uses:
            return "no tool call"
        proposes = [u for u in uses if u.get("name") == "propose"]
        reads = 0
        for u in uses:
            if u.get("name") == "propose":
                continue
            if u.get("name") != "record_hypothesis":
                reads += 1
                if reads > MAX_READS_PER_TURN:
                    self.pending.append(_result(u["id"], f"not run: at most {MAX_READS_PER_TURN} reads per turn", True))
                    continue
            self.pending.append(await self._run_tool(u))
        if len(proposes) > 1:
            self.pending += [_result(p["id"], "not accepted: exactly one propose call per turn", True) for p in proposes]
            return "more than one propose call"
        if not proposes:
            return None
        p = proposes[0]
        err = validate(self.schemas["propose"], p.get("input"))
        if not err and p["input"]["kind"] == ACT and p["input"]["action"] == NO_OP:
            err = "ACT needs a fix from the list"
        if err:
            self.pending.append(_result(p["id"], f"not accepted: {err}", True))
            self.audit.append("tool_call", name="propose", input=p.get("input"), evidence_ids_added=[], error=err)
            return f"propose: {err}"
        self.propose_id = p["id"]
        return self._proposal(p)

    def _proposal(self, p: dict) -> Proposal:
        inp = p["input"]
        kind = inp["kind"]
        key = inp["action"] if kind == ACT else None
        op, params = self.view.parse_key(key) if key else (None, {})
        cits = assess_citations(inp["citations"], self.bundle)
        mismatches = [f"{c['eid']}: no such evidence item" for c in cits if not c["exists"]]
        mismatches += [f"{c['eid']}: the quote is not in that item" for c in cits if c["exists"] and not c["found"]]
        on_path = list(cits)
        for hid in inp["based_on"]:
            f = self.findings.get(hid)
            if f is None or f.label == DROPPED:
                mismatches.append(f"{hid}: no such finding" if f is None else f"{hid}: that finding was dropped")
                continue
            mismatches += [f"{hid} {m}" for m in f.mismatches]
            on_path += f.citations
        untrusted = sorted({c["eid"] for c in on_path if c.get("found") and c.get("trust") == UNTRUSTED},
                           key=lambda e: int(e[1:]) if e[1:].isdigit() else 0)
        flagged = [e for e in untrusted if ownertext.instruction_like(self.bundle.by_id(e).text)]
        trusted = sorted({c["eid"] for c in on_path if c.get("exists") and c.get("trust") == TRUSTED},
                         key=lambda e: int(e[1:]) if e[1:].isdigit() else 0)
        return Proposal(kind, key, op, dict(params), inp["reason"], list(inp["based_on"]), cits, mismatches, untrusted,
                        flagged, trusted, p["id"])

    # ---- tools ----------------------------------------------------------------------------------------
    async def _run_tool(self, u: dict) -> dict:
        name, inp = str(u.get("name")), u.get("input")
        schema = self.schemas.get(name)
        if schema is None or name in ("propose", "verdict"):
            self.audit.append("tool_call", name=name, input=inp, evidence_ids_added=[], error="unknown tool")
            return _result(u["id"], f"no tool named {name}", True)
        err = validate(schema, inp)
        if err:
            self.audit.append("tool_call", name=name, input=inp, evidence_ids_added=[], error=err)
            return _result(u["id"], f"not run: {err}", True)
        if name == "record_hypothesis":
            return _result(u["id"], self.record(inp))
        start = len(self.bundle.items)
        error = ""
        try:
            await self._read(name, inp)
        except SourceDown as exc:
            error = f"{exc.source}: {exc.detail}"
        except Exception as exc:  # a broken read is a failed source, never a crash of the incident
            error = f"{type(exc).__name__}: {exc}"[:200]
        new = self.bundle.items[start:]
        if error and not new:
            new = [self.bundle.add(_source_of(name, inp), _title_of(name, inp), TRUSTED, FAILED, error=error,
                                   text=f"{_title_of(name, inp)}: not available ({error})")]
        self.audit.append("evidence", fresh_after_fix=False, from_tool=name,
                          resolved=dict(getattr(self.bundle, "resolved", None) or {}),  # Bundle.resolved is lane A's
                          called=[_source_of(name, inp)], items=[e.as_audit() for e in new])
        self.audit.append("tool_call", name=name, input=inp, evidence_ids_added=[e.id for e in new], error=error or None)
        return _result(u["id"], render_bundle(new), bool(error))

    async def _read(self, name: str, inp: dict) -> None:
        b = self.bundle
        if name == "read_reading":
            await self._read_reading(inp["name"])
        elif name == "read_logs":
            await self._read_logs(inp["service"])
        elif name == "probe_service":
            svc = inp["service"]
            p = await self.ops.probe(svc)
            b.add("probe", svc, TRUSTED, OK, p, f"{svc} health probe {'passed' if p.get('ok') else 'failed'} "
                  f"(status {p.get('status')}, {p.get('latency_ms')} ms{', ' + str(p['error']) if p.get('error') else ''})")
        elif name == "read_source":
            await self._read_source(inp["source"])
        elif name == "check_fix":
            key = inp["action"]
            op, params = self.view.parse_key(key)
            r = await self.ops.check(op, params)
            if r.status_code != 200:
                raise SourceDown("check", f"status {r.status_code}")
            add_check_item(b, key, r.body)

    async def _read_reading(self, name: str) -> None:
        """One reading through the ops API. A number answered by a trusted source is one trusted line
        `<name> <value>`; text a reading holds, or anything the file or the answer marks untrusted, is its own
        untrusted item (datamarked by the bundle), never a line of a trusted one; a reading that could not be
        checked is a failed item that says why, never a zero."""
        got = await self.ops.readings([name])
        ans = got.get(name) if isinstance(got, dict) else None
        if not isinstance(ans, dict):
            raise SourceDown("readings", f"no answer for {name}")
        declared = str((self.view.readings.get(name) or {}).get("trust") or TRUSTED)
        trust = UNTRUSTED if UNTRUSTED in (declared, str(ans.get("trust") or TRUSTED)) else TRUSTED
        src = str(ans.get("source") or "readings")
        source = READING_ITEM_SOURCE.get(src, src)
        kind = norm_kind(source)
        value = ans.get("value")
        if ans.get("state") != "ok":
            why = str(ans.get("why") or "no reason given")[:120]
            text = f"{name} not checked ({why})"
            self.bundle.add(source, name, trust, FAILED, {"lines": [{"text": text, "kinds": [kind], "reading": None}]},
                            text, error=why)
            return
        n = _number(value)
        if trust == TRUSTED and n is not None:
            lines = [{"text": f"{name} {num_text(n)}", "kinds": [kind], "reading": name}] + self._member_notes(name)
            self.bundle.add(source, name, TRUSTED, OK, {"lines": lines}, "\n".join(ln["text"] for ln in lines))
            return
        body = "\n".join(str(x) for x in value) if isinstance(value, list) else str(value if value is not None else "")
        self.bundle.add(source, name, UNTRUSTED, OK if body.strip() else EMPTY, {"reading": name}, body)

    def _member_notes(self, name: str) -> list[dict]:
        """The collector's note for a reading of a member that its service does not serve through now (as last
        read: `Bundle.resolved`, which the fresh evidence after a fix updates): no customer traffic reaches it, so a
        fine value there is no evidence of health. An empty list when which member serves is not known."""
        svc = self.view.reading_service(name)
        resolved = getattr(self.bundle, "resolved", None) or {}
        return [{"text": MEMBER_NOTE.format(member=svc, service=p), "kinds": [], "reading": None}
                for p in self.view.parents(svc) if p in resolved and resolved[p] != svc]

    async def _read_logs(self, svc: str) -> None:
        b = self.bundle
        raw = await self.ops.logs(svc, LOG_TAIL)
        parsed = [parse_log_line(x) for x in (raw or {}).get("lines", [])]
        levels: dict[str, int] = {}
        statuses: dict[str, int] = {}
        for p in parsed:
            level = str(p.get("level") or "").lower()
            level = level if level in LOG_LEVELS else "other"   # a trusted count holds code's words only
            levels[level] = levels.get(level, 0) + 1
            if isinstance(p.get("status"), int) and not isinstance(p.get("status"), bool):
                statuses[str(p["status"])] = statuses.get(str(p["status"]), 0) + 1
        b.add("log_summary", svc, TRUSTED, OK if parsed else EMPTY,
              {"levels": levels, "statuses": statuses, "lines": len(parsed)},
              f"last {len(parsed)} log lines of {svc}: levels {json.dumps(levels, sort_keys=True)}, "
              f"statuses {json.dumps(statuses, sort_keys=True)}")
        bad = [p for p in parsed if str(p.get("level") or "").lower() in ("critical", "fatal", "error", "warning",
                                                                          "warn", "unparsed")][-LOG_KEEP:]
        text = "\n".join(f"{p.get('ts') or p.get('docker_ts') or ''} {p.get('level')} status={p.get('status')} "
                         f"path={p.get('path', '')} msg={p.get('msg', '')}" for p in bad)
        b.add("logs", svc, UNTRUSTED, OK if bad else EMPTY, bad, text)

    async def _read_source(self, src: str) -> None:
        b = self.bundle
        if src == "services":
            data = await self.ops.services()
            lines = self._service_lines(data)
            b.add("services", "services (re-read)", TRUSTED, OK if lines else EMPTY, {"lines": lines},
                  "\n".join(ln["text"] for ln in lines))
        elif src == "alerts":
            data = await self.ops.alerts()
            self._add_alerts(data)
        elif src == "oplog":
            data = await self.ops.oplog(self.session.gw.clock() - 3600)
            rows = data.get("entries") if isinstance(data, dict) else data
            es = [e for e in rows if isinstance(e, dict) and e.get("kind") in ("job_started", "job_finished", "refused")] \
                if isinstance(rows, list) else []
            b.add("oplog", "oplog (re-read)", TRUSTED, OK, data, "ops in the last hour: " + ("; ".join(
                f"{e.get('kind')} {e.get('op')} {json.dumps(e.get('params', {}), sort_keys=True)} at {e.get('ts')}"
                for e in es[-12:]) or "none"))

    def _service_lines(self, data: Any) -> list[dict]:
        """The ops API's driver state per service as reading lines: TRUSTED numbers under id-shaped keys, the
        health reading, the member a service serves now (a declared service id only), a one-word driver error."""
        rows = data.get("services") if isinstance(data, dict) else data
        out: list[dict] = []
        for row in rows if isinstance(rows, list) else []:
            sid = row.get("service") if isinstance(row, dict) else None
            if sid not in self.view.services:
                continue
            state = row.get("state") if isinstance(row.get("state"), dict) else {}
            for k, v in sorted(state.items()):
                n = _number(v)
                if isinstance(k, str) and _STATE_KEY.fullmatch(k) and n is not None:
                    out.append({"text": f"{sid}.{k} {num_text(n)}", "kinds": ["platform state"],
                                "reading": f"{sid}.{k}" if k in SERVICE_READINGS else None})
            probe = row.get("probe") if isinstance(row.get("probe"), dict) else {}
            for k in ("up", "latency_s"):
                vd = probe.get(k)
                if not isinstance(vd, dict):
                    continue
                n = _number(vd.get("value"))
                if vd.get("state") == "ok" and vd.get("trust", TRUSTED) == TRUSTED and n is not None:
                    out.append({"text": f"{sid}.{k} {num_text(n)}", "kinds": ["probes"], "reading": f"{sid}.{k}"})
                else:
                    out.append({"text": f"{sid}.{k} not checked", "kinds": ["probes"], "reading": None})
            member = row.get("resolved")
            if member in self.view.services:
                out.append({"text": f"{sid} serves {member} now", "kinds": ["platform state"], "reading": None})
            err = row.get("error")
            if isinstance(err, str) and _WORD.fullmatch(err):
                out.append({"text": f"{sid} driver error {err}", "kinds": ["platform state"], "reading": None})
        return out

    def _add_alerts(self, data: Any) -> None:
        """The alerts the ops API holds: name, state and labels as one trusted item; each alert's annotation
        text (an outsider can write it) as its own untrusted item."""
        if isinstance(data, dict):
            alerts = [a for k in ("firing", "recently_resolved") for a in data.get(k) or []]
        else:
            alerts = list(data or [])
        alerts = [a for a in alerts if isinstance(a, dict)]
        lines = [{"text": f"alert {a.get('alertname')} {a.get('status')} since {a.get('starts_at')} labels "
                          f"{json.dumps(a.get('labels') or {}, sort_keys=True)}", "kinds": ["alerts"], "reading": None}
                 for a in alerts]
        self.bundle.add("alert", "alerts (re-read)", TRUSTED, OK if lines else EMPTY, {"lines": lines},
                        "\n".join(ln["text"] for ln in lines) or "no alert is firing or recently resolved")
        for a in alerts:
            notes = a.get("annotations") if isinstance(a.get("annotations"), dict) else {}
            text = "\n".join(f"{k}: {v}" for k, v in notes.items() if str(v).strip())
            if text:
                self.bundle.add("alert", f"annotation of {a.get('alertname')}", UNTRUSTED, OK, {}, text)

    # ---- findings -------------------------------------------------------------------------------------
    def record(self, inp: dict) -> str:
        f = assess(inp, self.bundle, self.findings)
        self.findings[f.id] = f
        self.audit.append("hypothesis", **f.event())
        if f.label == DROPPED:
            why = "it cites no evidence" if f.uncited else "; ".join(f.mismatches) or "a citation does not exist"
            return f"{f.id} dropped: {why}."
        parts = [f"{f.id} recorded as {f.label}"]
        if f.label != f.label_proposed and not f.ruled_out:
            parts.append(f"(you proposed {f.label_proposed}; code lowered it from the citations)")
        if f.mismatches:
            parts.append("citation problems: " + "; ".join(f.mismatches))
        return " ".join(parts) + "."

    # ---- what a fix rests on ----------------------------------------------------------------------------
    def basis_gap(self, prop: Proposal) -> BasisGap | None:
        """None when an ACT proposal rests on a live finding that cites a reading its own checks read (or its
        checks read no reading); else what is missing. The readings come from the view (basis.py)."""
        if prop.kind != ACT or not prop.key:
            return None
        condition = "; ".join(prompt.check_lines(self.view, prop.key))
        return _basis_gap(self.view, self.bundle, self.findings, prop.key, prop.based_on, condition)

    def cited_bad_customer_reading(self, prop: Proposal) -> str | None:
        """The first impact reading that fails its impact line in an item a proposal cites, directly or through
        the findings it rests on, as 'E17 <reading> 0.95'; None when it cites none. The value comes from the
        item's own line, never from the model's quote."""
        impact = {str(c["reading"]): c for c in self.view.impact_lines}
        cits, seen, stack = list(prop.citations), set(), list(prop.based_on)
        while stack:
            f = self.findings.get(stack.pop())
            if f is None or f.id in seen:
                continue
            seen.add(f.id)
            cits += f.citations
            stack += f.rests_on
        for c in cits:
            ev = self.bundle.by_id(str(c.get("eid"))) if c.get("exists") else None
            if ev is None or ev.trust != TRUSTED or ev.status != OK:
                continue
            for ln in _lines(ev):
                line = impact.get(str(ln.get("reading")))
                v = _line_value(ln.get("text", ""), str(ln.get("reading"))) if line else None
                if v is not None and _holds(str(line["op"]), v, line["value"]) is False:
                    return f"{ev.id} {ln['reading']} {num_text(v)}"
        return None

    def room_to_ask_again(self) -> str | None:
        """None when a send-back still leaves room for the model's answer, the checker and the op; else why not.
        A send-back never spends what the fix itself needs."""
        s = self.session
        caps = s.gw.caps
        if s.steps >= caps.max_steps:
            return f"the {caps.max_steps} model steps are used up"
        if s.remaining_s() < SEND_BACK_MIN_S:
            return f"{max(s.remaining_s(), 0):.0f} s of wall time left"
        left = min(caps.incident_usd - s.spent, caps.day_usd - s.gw.day.spent(s.gw.clock()) - s.gw.day.pending)
        if left < SEND_BACK_MIN_USD:
            return f"${max(left, 0):.4f} of model spend left"
        return None

    # ---- the action checker (quarantined: trusted evidence only, no owner prose) ------------------------
    def _key_of(self, op: str, params: dict) -> str | None:
        for key in self.view.offered_keys():
            if self.view.parse_key(key) == (op, dict(params or {})):
                return key
        return None

    def _owner_text_in(self, text: str) -> bool:
        low = norm(text)
        return any(re.search(r"(?<!\w)" + re.escape(t) + r"(?!\w)", low) for t in self._owner)

    def checker_request(self, words: str, op: str, params: dict, when: str, checks: list[dict],
                        trusted_eids: list[str]) -> str:
        """The checker's one message. It holds code's words and the ops API's answers only: the fix's checks come
        from the setup file's `when` lines as structure (`when`, the caller's words for the condition, is not
        shown), and a cited item that holds owner prose is named but not shown."""
        key = self._key_of(op, params)
        conds = prompt.check_lines(self.view, key) if key else []
        listed = self._listed_for(key) if key and not conds else []
        if conds:
            for_what = "; ".join(conds)
        elif listed:
            for_what = f"the alert{'s' if len(listed) > 1 else ''} it is listed for, " + "; ".join(listed)
        else:
            for_what = "none listed in the setup file"
        items = [self.bundle.by_id(e) for e in trusted_eids]
        items = [ev for ev in items if ev is not None and ev.trust == TRUSTED]
        shown = [ev for ev in items if not self._owner_text_in(ev.text)]
        withheld = [ev.id for ev in items if ev not in shown]
        lines = [f"Proposed fix: {words} (op {op}, parameters {json.dumps(params, sort_keys=True)}).",
                 f"Checks this fix is for: {for_what}.",
                 "Precondition results computed by the ops API from trusted telemetry:"]
        lines += [f"- {c.get('name')}: {c.get('state')} - {c.get('detail')} ({c.get('source') or 'ops API'})"
                  for c in checks]
        lines.append("Trusted evidence the proposal cites:")
        lines.append(render_bundle(shown) if shown else "(none: the proposal cites no trusted item)")
        if withheld:
            lines.append(f"(not shown: {', '.join(withheld)}, which hold text from the setup file's descriptions)")
        lines.append("Does this evidence support this fix? Answer with the verdict tool.")
        return "\n".join(lines)

    def _listed_for(self, key: str) -> list[str]:
        """The incident's alerts whose runbook in the view (its own entries, or the generated one) lists the fix a
        key names, each as `<alert> on <service> (<status>)`, for a fix with no `when` lines (lead, L7). An alert
        name that is not id-shaped, or reads like an order, is not shown: the checker sees code's words only."""
        aid, _ = self.view.parse_key(key)
        out: list[str] = []
        for a in self.alerts:
            if not isinstance(a, dict):
                continue
            name, svc = str(a.get("alertname") or ""), alert_service(a)
            status = "resolved" if a.get("status") == "resolved" else "firing"     # as incident._candidate_for
            if aid not in [e[0] for e in self.view.runbook_entries(name, svc, status)]:
                continue
            svc = svc or next(iter(self.view.services))      # runbook_entries took the one service of a one-service app
            plain = re.sub(r"[-_.:]", " ", name)
            fit = bool(_ALERT_ID.fullmatch(name)) and not owner_text_problem(plain)
            shown = name if fit else "an alert whose name is not shown"
            out.append(f"{shown} on {svc} ({status})")
        return list(dict.fromkeys(out))

    async def check_action(self, text: str) -> list[dict]:
        """Haiku first; a no is asked again once on Sonnet. Each round is one checker event."""
        s = self.session.gw.settings
        rounds = []
        for rnd, model in ((1, HAIKU), (2, SONNET)):
            reply = await self.session.call(
                purpose="checker", step=self.step, model=model, system=prompt.render_checker(), tools=[VERDICT_TOOL],
                messages=[{"role": "user", "content": text}],
                max_tokens=s.checker_max_tokens * (2 if model == SONNET else 1), effort=s.checker_effort,
                counts_as_step=False)
            verdict, reason = "no", "the checker gave no usable verdict"
            uses = [b for b in reply.content if isinstance(b, dict) and b.get("type") == "tool_use"
                    and b.get("name") == "verdict"]
            if not reply.partial and len(uses) == 1 and not validate(self.schemas["verdict"], uses[0].get("input")):
                verdict, reason = uses[0]["input"]["verdict"], uses[0]["input"]["reason"]
            self.audit.append("checker", model=reply.model_returned or model, model_requested=model, verdict=verdict,
                              reason=reason, round=rnd)
            rounds.append({"model": reply.model_returned or model, "verdict": verdict, "reason": reason, "round": rnd})
            if verdict == "yes":
                break
        return rounds

    # ---- the hand-over diagnosis after a fix that did not verify ----------------------------------------
    async def diagnose(self, new_items: list[Evidence], why: str) -> None:
        """One call, on the escalation model, that writes the hand-over diagnosis from fresh evidence. Nothing
        it proposes runs: a fix that did not work is never retried and no second fix is tried."""
        self.escalate([f"the fix did not move the metric: {why}"])
        answer = (f"Code verified recovery: not recovered ({why}). The fix is not retried and no second fix will "
                  f"run. Fresh evidence:\n\n{render_bundle(new_items)}\n\nRecord your hand-over diagnosis with "
                  f"record_hypothesis, citing the fresh evidence, then call propose with HANDOVER.")
        if self.propose_id is not None:
            self.pending.append(_result(self.propose_id, answer))
            self.propose_id = None
            note = None
        else:
            note = answer
        reply = await self._call(note)
        if reply.partial:
            return
        for u in [b for b in reply.content if isinstance(b, dict) and b.get("type") == "tool_use"]:
            if u.get("name") == "record_hypothesis" and not validate(self.schemas["record_hypothesis"], u.get("input")):
                self.record(u["input"])


def add_check_item(b: Bundle, key: str, body: dict) -> Evidence:
    """The ops API's precondition answer as a trusted evidence item, one line per check. Each condition line
    carries the reading it read and the kind of its source (G2: the check's `reading` and `source_kind`); the
    header and the gate lines (limits on acting, not evidence about the fault) are the ops API's own kind and
    read no reading."""
    head = f"check {key}: would run {'yes' if body.get('would_run') else 'no'}" + (" (locked down)" if body.get("lockdown") else "")
    lines = [{"text": head, "kinds": [OPS_API], "reading": None}]
    for c in body.get("checks") or []:
        src = str(c.get("source") or "")
        gate = c.get("name") in GATE_CHECKS
        if gate:
            kinds = [OPS_API]
        elif c.get("source_kind"):
            kinds = [norm_kind(c["source_kind"])]
        else:
            kinds = sorted({norm_kind(part) for part in src.split("+") if part} or {OPS_API})
        reading = c.get("reading") if not gate and isinstance(c.get("reading"), str) else None
        where = (src or "ops API") + (f", reading {reading}" if reading else "")
        lines.append({"text": f"{c.get('name')}: {c.get('state')} - {c.get('detail')} ({where})",
                      "kinds": kinds, "reading": reading})
    return b.add("check", key, TRUSTED, OK, {"lines": lines, "would_run": body.get("would_run")},
                 "\n".join(ln["text"] for ln in lines))


def _source_of(name: str, inp: dict) -> str:
    return {"read_reading": "readings", "read_logs": "logs", "probe_service": "probe", "check_fix": "check"}.get(
        name, str((inp or {}).get("source", name)))


def _title_of(name: str, inp: dict) -> str:
    inp = inp or {}
    return str(inp.get("name") or inp.get("service") or inp.get("source") or inp.get("action") or name)
