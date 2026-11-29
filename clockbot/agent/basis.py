"""What a LIVE fix rests on: a live finding that cites a reading the fix's own checks read.

The readings a fix's condition rests on are the readings its own `when` lines read in the setup file, `{service}`
filled with the key's target (or the action's one target), the same lines THE FIXES block shows. An `already` line
says the fix is done, not that it is needed, so its reading never counts. There is no per-app table. A citation
counts for a reading only when its quote is in exactly one line of an evidence item, on whole tokens (a quote that
cuts a reading's name or a number in half is no quote of it), that line names the reading
(`data.lines[].reading`, written by the collector, by `read_reading` and, for the ops API's precondition answer,
from each check's `reading` field), the item is TRUSTED and answered, and the line is not the ops API's own
header or gate line. Quote matching is the brain's: whitespace and case normalised, never fuzzy.

incident.py sends a fix without a basis back to the model once and never stops it on this alone: whether a fix
runs is still the ops API's own preconditions.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from . import prompt

from .collector import OK, TRUSTED, Bundle, Evidence

OPS_API = "ops API"  # the kind of a check item's header and gate lines: the ops API's own answer, not evidence


def norm(s: str) -> str:
    return " ".join(str(s).split()).lower()


def condition_readings(view: Any, key: str) -> list[str]:
    """The reading ids the fix a key names reads in its own `when` lines, in file order, `{service}` filled as
    `prompt.check_lines` fills it."""
    aid, params = view.parse_key(key)
    svc = prompt.key_service(view, aid, params)
    got = [str(c["reading"]).replace("{service}", svc) if svc else str(c["reading"])
           for c in view.actions[aid].get("when") or []]
    return list(dict.fromkeys(got))


def _token_pattern(q: str) -> re.Pattern:
    """The quote as whole tokens: no word character, and no `<digit>.` or `.<digit>`, right before or after it."""
    return re.compile(r"(?<!\w)(?<!\d\.)" + re.escape(q) + r"(?!\w)(?!\.\d)")


def quoted_line(ev: Evidence, quote: str) -> dict | None:
    """The one line of an item's `data.lines` that holds the quote, or None (no line, or more than one)."""
    q = norm(quote)
    lines = (ev.data or {}).get("lines") if isinstance(ev.data, dict) else None
    if not q or not isinstance(lines, list):
        return None
    pat = _token_pattern(q)
    hits = [ln for ln in lines if isinstance(ln, dict) and pat.search(norm(ln.get("text", "")))]
    return hits[0] if len(hits) == 1 else None


def cites_reading(bundle: Bundle, citation: dict, readings: set[str]) -> bool:
    """Does one assessed citation quote, in a TRUSTED item that answered, the line of one of these readings?"""
    if not citation.get("found") or citation.get("status") != OK or citation.get("trust") != TRUSTED:
        return False
    ev = bundle.by_id(str(citation.get("eid")))
    if ev is None or ev.trust != TRUSTED or ev.status != OK:
        return False
    line = quoted_line(ev, str(citation.get("quote", "")))
    return (line is not None and line.get("reading") in readings
            and OPS_API not in (line.get("kinds") or []))


def _ids(ids: list[str]) -> str:
    return ids[0] if len(ids) == 1 else ", ".join(ids[:-1]) + " and " + ids[-1]


def _is(ids: list[str]) -> str:
    return "is" if len(ids) == 1 else "are"


def _quotes(ids: list[str]) -> str:
    return "quotes" if len(ids) == 1 else "quote"


@dataclass
class BasisGap:
    """Why a proposed fix does not rest on a live finding about its own condition: (a) a finding it rests on cites
    the condition's reading and is ruled out, or (b) none of the live findings it rests on cites that reading."""
    key: str
    name: str                 # the fix's action id
    condition: str            # its own checks, in code's words
    needs: str                # the readings, in words
    based_on: list[str]
    no_evidence: bool         # (b)
    ruled_cited: list[str]    # (a): in based_on, about the condition, ruled out
    ruled_other: list[str]    # rule-outs about the condition it does not cite: named, never a trigger
    elsewhere: list[str]      # live findings about the condition that based_on leaves out

    def missing(self) -> str:
        """For the report."""
        parts = []
        if self.no_evidence:
            parts.append(f"none of the findings it cites quotes {self.needs}" if self.based_on else "it cites no finding")
            if self.elsewhere:
                parts.append(f"{_ids(self.elsewhere)} {_quotes(self.elsewhere)} it but {_is(self.elsewhere)} not cited")
        ruled = self.ruled_cited + self.ruled_other
        if ruled:
            parts.append(f"{_ids(ruled)}, about {self.needs}, {_is(ruled)} ruled out")
        return "; ".join(parts)

    def message(self) -> str:
        """For the model, as the tool error on its propose call."""
        parts = []
        if self.no_evidence:
            parts.append(f"none of the findings you cite quotes {self.needs} from a trusted item"
                         if self.based_on else "you cite no finding for it")
        ruled = self.ruled_cited + self.ruled_other
        if ruled:
            parts.append(f"{_ids(ruled)}, which {_is(ruled)} about {self.needs}, {_is(ruled)} ruled out")
        out = f"{self.name} rests on its own checks ({self.condition}); " + ", and ".join(parts) + "."
        if self.no_evidence and self.elsewhere:
            out += f" {_ids(self.elsewhere)} {_quotes(self.elsewhere)} it but {_is(self.elsewhere)} not in based_on."
        ask = ("Record the finding this fix rests on, citing that reading" if self.no_evidence
               else f"Take {_ids(self.ruled_cited)} out of based_on")
        if ruled:
            ask += f", or revise {_ids(ruled)}"
        return f"{out} {ask}, then propose again."


def _about(bundle: Bundle, f: Any, readings: set[str]) -> bool:
    return any(cites_reading(bundle, c, readings) for c in f.citations)


def _holds(bundle: Bundle, findings: dict, f: Any, readings: set[str], seen: set[str]) -> bool:
    """A live finding holds the evidence when it cites it, or rests on a live finding that does."""
    if f.id in seen or f.ruled_out or f.label == "DROPPED":
        return False
    seen.add(f.id)
    return _about(bundle, f, readings) or any(
        _holds(bundle, findings, b, readings, seen) for b in (findings.get(r) for r in f.rests_on) if b is not None)


def basis_gap(view: Any, bundle: Bundle, findings: dict, key: str, based_on: list[str],
              condition: str) -> BasisGap | None:
    """None when the fix a key names rests on a live finding about its own condition, or reads no reading in its
    own checks (nothing to rest on); else what is missing."""
    readings = condition_readings(view, key)
    if not readings:
        return None
    want = set(readings)
    ids = list(dict.fromkeys(based_on))
    cited = [f for f in (findings.get(h) for h in ids) if f is not None]
    ruled_cited = [f.id for f in cited if f.ruled_out and _about(bundle, f, want)]
    no_evidence = not any(_holds(bundle, findings, f, want, set()) for f in cited)
    if not ruled_cited and not no_evidence:
        return None
    others = [f for f in findings.values() if f.id not in ids]
    ruled_other = [f.id for f in others if f.ruled_out and _about(bundle, f, want)]
    elsewhere = [f.id for f in others if _holds(bundle, findings, f, want, set())]
    needs = f"the reading {readings[0]}" if len(readings) == 1 else "one of the readings " + ", ".join(readings)
    return BasisGap(key, view.parse_key(key)[0], condition, needs, ids, no_evidence, ruled_cited, ruled_other, elsewhere)
