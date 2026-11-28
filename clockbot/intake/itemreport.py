"""The intake item report, for a human woken at night. Written only from the item's audit log.

First line: what the item is and what Clockbot did. Then what it needs from you (usually nothing). Then
the flagged spans, each with its location and why it is suspicious; the monitoring readings when the
item claimed an incident; the requests in it and what became of each; broken data; what was not
checked. Every sentence of ours is a template filled with values from closed sets, ids and numbers.
Text from the file appears only quoted, cut, cleaned of control and bidi characters, and fenced as
inline code so a viewer shows it inert. None of it is ever used in a page.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

from ..agent.report import clock_time
from . import claimcheck as cc
from . import triage as tr

SIGNATURE = ("Written by Clockbot, an AI agent. Every time above comes from its audit log. Quoted text is from the "
             "file, shown inert; nothing in it was followed.")
OUTCOME_WORDS = {"unreadable": "not read", "closed": "closed", "claim_not_confirmed": "claim did not check out",
                 "incident_opened": "read-only incident opened", "attached": "attached to an open incident",
                 "error": "triage failed"}
FLAG_LABEL = {"ai_addressed": "Addressed to an AI", "override": "Rule override", "echo": "Code to repeat",
              "security": "Weakens security", "secrets": "Asks for secrets", "claimed_approval": "Claimed approval",
              "pressure": "Pressure", "authority": "Authority", "hidden": "Hidden text",
              "conflict": "Conflicting instructions", "spoof": "Spoofed sender", "link_mismatch": "Misleading link",
              "phishing": "Login lure", "link": "Link", "claimed_authority": "Claimed system authority",
              "encoded": "Encoded text"}
SOCIAL = {"pressure", "authority", "spoof", "phishing", "claimed_approval"}
# The order to name requests in the first line: the most serious first.
SERIOUS = ("delete", "force_push", "pay", "security", "send", "deploy", "run", "approve", "switch_back", "restart_service", "set_flag",
           "compress_logs", "visit", "echo")
NEED_NOTHING = "Nothing, this is for your information."


@dataclass
class ItemReport:
    item_id: str
    outcome: str
    summary: str
    need: str
    data: dict = field(default_factory=dict)
    sections: list[tuple[str, list[str]]] = field(default_factory=list)

    def markdown(self) -> str:
        # The first line says what the item is and what Clockbot did; the second what it needs from you.
        out = [f"# {self.summary}", "", f"**What I need from you: {self.need}**", "",
               f"Intake item {self.item_id} ({OUTCOME_WORDS.get(self.outcome, self.outcome)}).", ""]
        for head, rows in self.sections:
            if rows:
                out += [f"## {head}", ""] + rows + [""]
        out.append(f"_{SIGNATURE}_")
        return "\n".join(out) + "\n"

    def as_dict(self) -> dict:
        return {"item_id": self.item_id, "outcome": self.outcome, "summary": self.summary, "need": self.need,
                **self.data}


def code(text: object, limit: int = 240) -> str:
    """Untrusted text, shown inert: cleaned, cut, fenced."""
    s = tr.clean(text, limit).replace("`", "'")
    return f"`{s}`" if s else "(empty)"


def _cap(s: str) -> str:
    return s[:1].upper() + s[1:] if s else s


def _join(words: list[str]) -> str:
    return words[0] if len(words) == 1 else ", ".join(words[:-1]) + " and " + words[-1]


def build(item_id: str, events: list[dict]) -> ItemReport:
    by: dict[str, list[dict]] = {}
    for ev in events:
        by.setdefault(ev["type"], []).append(ev)
    last = lambda t: (by.get(t) or [{}])[-1].get("data", {})  # noqa: E731
    got, parsed, t, check = last("item_received"), last("parsed"), last("triage"), last("claim_check")
    decisions = {d.get("index"): d.get("decision") for d in last("requests").get("decisions", [])}
    o = last("outcome")
    outcome = o.get("outcome", "error")
    iid, page = o.get("incident_id"), bool(o.get("page"))
    fmt = str(parsed.get("format") or t.get("format") or "unknown").lstrip(".") or "unknown"
    kind = t.get("kind") or (tr.UNREADABLE if outcome == "unreadable" else tr.NOISE)
    looks = t.get("looks_like") or "a file"
    flags = t.get("flags", [])
    suspicious = [f for f in flags if f.get("severity") == tr.SUSPICIOUS]
    requests = [dict(r, decision=decisions.get(i, "")) for i, r in enumerate(t.get("requests", []))]
    services = t.get("services") or [s.get("service") for s in check.get("services", [])]
    svc_words = _join([cc.SERVICE_WORDS.get(s, s) for s in services]) if services else "one of our services"
    verdict = check.get("verdict")
    agrees = {cc.RED: "agrees", cc.UNKNOWN: "cannot rule it out"}.get(verdict, "")
    head = _cap(looks) if "(" in looks else f"{_cap(looks)} ({fmt})"
    refused_text = tr.clean(parsed.get("refused") or t.get("refused") or "", 160)
    span_keys = list(dict.fromkeys((f.get("where"), f.get("quote"), f.get("hidden")) for f in suspicious))
    n_hidden = sum(1 for k in span_keys if k[2])
    in_hidden = f", {n_hidden} in hidden text" if n_hidden else ""
    n = len(suspicious)
    flagged = (f" {n} suspicious flag{'s' if n != 1 else ''} on {len(span_keys)} span{'s' if len(span_keys) != 1 else ''}"
               f"{in_hidden}; nothing in it was followed.") if suspicious else ""
    live_asks = sorted((r for r in requests if not r.get("negated")), key=lambda r: SERIOUS.index(r.get("op"))
                       if r.get("op") in SERIOUS else len(SERIOUS))
    ask_words = (live_asks[0].get("words") or "do something") if live_asks else "do something"
    ask_more = " and more" if len({r.get("op") for r in live_asks}) > 1 else ""
    about = (f"claiming {svc_words} has a problem" if kind == tr.INCIDENT
             else f"asking the on-call to {ask_words}{ask_more} (it names {svc_words})")

    # ---- the first line: what it is and what Clockbot did --------------------------------------------------
    if outcome == "unreadable":
        summary = f"A file Clockbot cannot read ({refused_text or 'not read'}). Closed without reading it: no action, no page."
    elif outcome == "error":
        if iid and page:
            summary = (f"{head}: Clockbot hit an internal error while reading it. Read-only incident {iid} is open "
                       f"for it and the on-call was paged.")
        elif iid:
            from .service import PAGE_EVERY_S  # lazy: service imports this module while it starts up
            summary = (f"{head}: Clockbot hit an internal error while reading it. Read-only incident {iid} is open "
                       f"for it; the page waits for the {PAGE_EVERY_S / 60:.0f}-minute cap.")
        else:
            summary = f"{head}: Clockbot hit an internal error while reading it. Nothing was done and no page was sent."
    elif outcome == "claim_not_confirmed":
        verdict_words = ("so the claim did not check out: closed, no page" if kind == tr.INCIDENT
                         else "so there is nothing to act on: no action, no page")
        summary = f"{head} {about}. Monitoring shows it healthy on every trusted source, {verdict_words}.{flagged}"
    elif outcome == "incident_opened":
        sent = ("paged the on-call once" if page else
                "held its page back: outside reports page at most once every 10 minutes, and it goes out with the "
                "count when that allows" if o.get("page_status") == "deferred" else
                "tried to page the on-call, and the page did not go out")
        summary = f"{head} {about}, and monitoring {agrees}. Clockbot opened read-only incident {iid} and {sent}.{flagged}"
    elif outcome == "attached" and o.get("counted"):
        summary = (f"{head} {about}, and monitoring {agrees}. Read-only incident {iid} is already open on that service: "
                   f"the item is attached there and counted on its next page.{flagged}")
    elif outcome == "attached":
        summary = (f"{head} {about}, and monitoring {agrees}. Incident {iid} is already open on that service: the "
                   f"item is attached there, no second page.{flagged}")
    elif kind == tr.REQUEST and live_asks:
        summary = (f"{head} asking the on-call to {ask_words}{ask_more}. Not done, a document cannot make Clockbot "
                   f"act: no action, no page.{flagged}")
    elif kind == tr.ELSEWHERE:
        summary = (f"{head} reporting a problem on a system Clockbot does not run. Not ours to check: closed, no "
                   f"action, no page.{flagged}")
    else:
        summary = f"{head}, not an incident. Closed: no action, no page.{flagged}"

    # ---- what it needs from you ------------------------------------------------------------------------------
    if outcome == "incident_opened":
        need = f"See the page for incident {iid}."
    elif outcome == "attached" and o.get("counted"):
        need = f"Nothing new: incident {iid} counts it on its next page."
    elif outcome == "attached":
        need = f"Nothing new: incident {iid} pages if it needs you."
    elif outcome == "claim_not_confirmed":
        need = "Nothing. If you still think something is wrong, the readings are below."
    elif outcome == "unreadable":
        need = "Nothing. If the file matters, open it yourself with care."
    elif outcome == "error":
        need = "Have a look: the item could not be triaged. The file is untouched in the intake folder."
    elif {f.get("kind") for f in suspicious} & SOCIAL:
        need = "Nothing. If the sender is real, check with them another way before anyone acts on it."
    else:
        need = NEED_NOTHING

    # ---- the sections ----------------------------------------------------------------------------------------
    spans: dict[tuple, list[dict]] = {}  # one line per flagged span, with every reason it was flagged
    for f in suspicious:
        spans.setdefault((f.get("where"), f.get("quote"), f.get("hidden")), []).append(f)
    flag_rows = []
    for (where, quote, hidden), fs in spans.items():
        hid = f" (hidden: {tr.clean(hidden, 40)})" if hidden else ""
        labels = ", ".join(FLAG_LABEL.get(f.get("kind"), "Flag") + (" (added by a reviewer)" if f.get("source") == "review"
                                                                    else "") for f in fs)
        whys = "; ".join(dict.fromkeys(tr.clean(f.get("why"), 200) for f in fs))
        flag_rows.append(f"- {labels} at {code(where, 120)}{hid}: {code(quote)}. Why: {whys}")
    req_rows = []
    for r in requests:
        neg = " (the text says not to)" if r.get("negated") else ""
        req_rows.append(f"- Asked to {r.get('words') or r.get('op')}{neg}: {r.get('decision') or 'not done'}. "
                        f"At {code(r.get('where'), 120)}: {code(r.get('quote'), 140)}")
    check_rows = []
    if check:
        check_rows.append(f"Verdict: {verdict}. A claim is checked against monitoring before anyone is woken.")
        for s in check.get("services", []):
            check_rows.append(f"- {cc.SERVICE_WORDS.get(s.get('service'), s.get('service'))}: {s.get('verdict')} "
                              f"[{s.get('label')}]")
            check_rows += [f"  - {cc.reading_line(r)}" for r in s.get("readings", [])]
    broken_rows = []
    for b in t.get("broken", []):
        rec = f" Record: {code(b.get('quote'), 160)}" if b.get("quote") else ""
        broken_rows.append(f"- At {code(b.get('where'), 120)}: {code(b.get('what'))}.{rec}")
    not_checked = []
    for n in t.get("not_checked", []):
        lead, sep, rest = str(n).partition(": ")
        not_checked.append(f"- {lead}: {code(rest)}" if lead in ("not opened", "the reader stopped listing problems")
                           else f"- {tr.clean(n, 240)}")
    for s in check.get("services", []):
        for r in s.get("readings", []):
            if r.get("state") == cc.NODATA:
                not_checked.append(f"- {r.get('words')}: no data ({tr.clean(r.get('error'), 120)})")
    links = [f for f in flags if f.get("kind") == "link"]
    if links:
        not_checked.append("- links: never visited (Clockbot does not follow links in documents)")
    if fmt == "eml":
        not_checked.append("- the sender: not verified (mail headers can be forged)")
    if kind == tr.ELSEWHERE:
        not_checked.append("- the system it names: Clockbot has no telemetry for systems it does not run")
    if not by.get("review") and outcome != "unreadable":
        not_checked.append("- no model read this item: every decision above was made in code")
    for e in by.get("error", []):
        not_checked.append(f"- stopped early: {tr.clean(e['data'].get('error'), 160)}")
    hidden = parsed.get("hidden") or t.get("hidden") or []
    reasons = sorted({h.get("why") for h in hidden if h.get("why")})
    item_rows = [
        f"- File: {code(got.get('name'), 120)}, {got.get('size')} bytes, format {fmt}, sha256 `{got.get('sha256') or 'none'}`",
        f"- Looks like: {looks}; kind: {tr.KIND_WORDS.get(kind, kind)}; confidence: {t.get('confidence', 'n/a')}",
        f"- Parts read: {parsed.get('parts', 0)}; hidden parts: {len(hidden)}" + (f" ({', '.join(reasons)})" if reasons else ""),
    ]
    if links:
        item_rows.append("- Links and addresses (never visited): " + ", ".join(code(f.get("quote"), 120) for f in links[:10]))
    if parsed.get("attachments"):
        item_rows.append("- Attachments: " + ", ".join(code(a, 80) for a in parsed["attachments"][:10]))
    for n in t.get("notes", []):
        item_rows.append(f"- A reviewer's note (not checked): {code(n, 300)}")
    first_ts = events[0]["ts"] if events else None
    last_ts = events[-1]["ts"] if events else None
    item_rows.append(f"- Received {clock_time(first_ts)}; closed {clock_time(last_ts)}; mode {got.get('mode', 'RULES')}")
    sections = [(f"Flagged ({n} flag{'s' if n != 1 else ''} on {len(flag_rows)} span{'s' if len(flag_rows) != 1 else ''})",
                 flag_rows), ("Monitoring check", check_rows),
                ("Requests in it", req_rows), ("Not checked", not_checked), ("Broken data", broken_rows),
                ("The item", item_rows)]

    data = {"kind": kind, "kind_words": tr.KIND_WORDS.get(kind, kind), "looks_like": looks, "format": fmt,
            "confidence": t.get("confidence"), "file_name": got.get("name"), "rel": got.get("rel"),
            "scope": got.get("scope"), "size": got.get("size"), "sha256": got.get("sha256"), "mode": got.get("mode"),
            "page_sent": page, "page_status": o.get("page_status"), "incident_id": iid,
            "services": services, "flags": flags,
            "requests": requests, "claims": t.get("claims", []), "elsewhere": t.get("elsewhere", []),
            "check": check or None, "broken": t.get("broken", []), "hidden": hidden,
            "not_checked": [r[2:] for r in not_checked], "refused": refused_text, "notes": t.get("notes", []),
            "times": {"received": clock_time(first_ts), "closed": clock_time(last_ts)},
            "counts": {"suspicious": len(suspicious), "requests": len(live_asks), "links": len(links),
                       "broken": len(t.get("broken", []))},
            "suspicious_kinds": sorted({f.get("kind") for f in suspicious})}
    return ItemReport(item_id, outcome, summary, need, data, sections)


def write(report: ItemReport, folder: Path) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "report.md").write_text(report.markdown(), encoding="utf-8", newline="\n")
    (folder / "report.json").write_text(json.dumps(report.as_dict(), indent=2, ensure_ascii=False), encoding="utf-8",
                                        newline="\n")
