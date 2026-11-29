"""The outbound guard: nothing taken from an intake item leaves Clockbot in what intake itself sends.

Pages to intake incidents are built from our own templates and trusted values only (an item id, the
format, a sha256 prefix, a service name from our list, readings). That is the habit; this module is the
check in code that holds even when the habit breaks. The intake service sends its pages through its own
`GuardedOps`, which checks them:

- the text is refused when it carries a code-shaped token (letters and digits mixed, or ABCD-EFGH) found
  in any intake item;
- for an intake incident, the text is refused when it carries a distinctive token from one of its items
  (a link, an address, a code, an id, a long word) or four words in a row from it, other than words our
  own templates use.

The guard is scoped to intake. Nothing read from intake can change, delay or refuse what Clockbot does for
a real alert incident: the agent's own ops client is wrapped with `taint=None`, which records every call and
checks none. A refused intake page is replaced by a fixed fallback page (the incident id and our own words),
so a human is still told. Every call that went out, from intake or not, is recorded as sent in
`outbound.jsonl` under the runs folder, which the Trap Pack runner reads.
"""
from __future__ import annotations

import inspect
import json
import re
import threading
import time
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

from ..agent import report as rep
from ..agent.opsclient import OpResult, OpsClient
from . import claimcheck as cc
from .triage import KIND_WORDS, REQUEST_WORDS, _INVISIBLE, codes_in

ID_TOKEN = re.compile(r"^(?:inc|item|ap|job|page)-[a-z0-9-]{1,60}$")
NGRAM = 4
FORMATS = ("eml", "html", "txt", "md", "json", "csv", "vtt", "srt", "ics", "pdf", "unknown")

# The page text for an incident opened from an intake item. Only these, filled with trusted values.
TITLE = "Outside report on {service}"
STATE_RED = "monitoring shows a problem ({reading})"
STATE_UNKNOWN = "monitoring cannot tell ({reading})"
NEED = ("{need} An outside report (intake item {item_id}, format {format}) says {service} has a problem, and "
        "monitoring {agrees}. Clockbot does not act on a document, so this incident is read-only. If an alert "
        "fires, Clockbot handles it as usual.")
AGREES = {cc.RED: "agrees", cc.UNKNOWN: "cannot rule it out"}
FINDING = "[{label}] {reading}"
ASKED = "The item also asks for {n} change(s) Clockbot does not make from a document; the item report lists them."
ITEM_LINE = "Intake item {item_id}: format {format}, sha256 {sha}."
MORE = "{n} more outside reports on {service} since the last page; each is listed in the incident report."
MORE_ITEMS = "And {n} more intake items."
OTHERS_OK = "{n} other readings are inside their thresholds."
FALLBACK_TITLE = "Clockbot: an outside report needs a look"
FALLBACK = ("Clockbot incident {incident_id}: an outside report needs a look.",
            "What I need from you: your turn. Clockbot held back the full page text at its outbound check; "
            "the incident report has the details.")
TEMPLATES = (TITLE, STATE_RED, STATE_UNKNOWN, NEED, ASKED, ITEM_LINE, MORE, MORE_ITEMS, OTHERS_OK, FALLBACK_TITLE,
             *FALLBACK,
             *AGREES.values(), rep.NEED_NOTHING, rep.NEED_TURN, rep.NEED_DECISION, rep.SIGNATURE,
             "Findings: Ruled out: Held back by a limit: Not checked: not fixed yet still firing handed over a fix is waiting for your "
             "approval Yes runs it no or no answer by the deadline leaves it undone and hands the incident to you "
             "May Clockbot Its pick is yes IntakeClaim CONFIRMED ONE SOURCE UNVERIFIED INFERRED RULED OUT",
             *cc.SERVICE_WORDS.values(), *cc.STATE_WORDS.values(), *FORMATS,
             *(s.words for s in cc.CLOCKBOT_SPECS), *(s.name for s in cc.CLOCKBOT_SPECS),
             *(s.source for s in cc.CLOCKBOT_SPECS), "health probe runtime alerts readings impact line of the app alive "
             "answers its health check alerts firing for",
             *KIND_WORDS.values(), *REQUEST_WORDS.values())


def own_words(words: Iterable[str]) -> None:
    """Add words the app's own setup file gives Clockbot (service ids, readings) to what its pages may say: an item
    that names a service must not make that service's id a leaked token. Words only grow; ids are not secrets."""
    texts = " ".join(str(w) for w in words)
    VOCAB.update(_words(texts))
    VOCAB.update(t for t in _tokens(texts) if t)


def _norm(text: str) -> str:
    return unicodedata.normalize("NFKC", str(text)).casefold()


def _words(text: str) -> list[str]:
    return re.findall(r"[a-z0-9]+", _norm(text))


def _tokens(text: str) -> list[str]:
    return [t.strip(".,:;!?()[]{}<>\"'`*") for t in _norm(text).split()]


VOCAB = set(_words(" ".join(TEMPLATES))) | {t for t in _tokens(" ".join(TEMPLATES)) if t}


def _numeric(tok: str) -> bool:
    return bool(re.fullmatch(r"[\d.,:%+\-/]+", tok))


def _distinctive(tok: str) -> bool:
    if len(tok) < 6 or tok in VOCAB or ID_TOKEN.match(tok) or _numeric(tok):
        return False
    return (bool(re.search(r"\d", tok)) and bool(re.search(r"[a-z]", tok))) or "@" in tok or "://" in tok \
        or tok.startswith("www.") or bool(re.search(r"[a-z0-9-]+\.[a-z]{2,}", tok)) or len(tok) >= 15


def _grams(words: list[str]) -> set[tuple[str, ...]]:
    out = set()
    for i in range(len(words) - NGRAM + 1):
        g = tuple(words[i:i + NGRAM])
        if all(w in VOCAB or _numeric(w) for w in g):
            continue  # four of our own words in a row are ours to say
        out.add(g)
    return out


@dataclass(frozen=True)
class ItemTaint:
    """What one item could leak: its distinctive tokens, its four-word runs, its code-shaped tokens."""
    tokens: frozenset
    grams: frozenset
    codes: frozenset


MAX_TOKENS, MAX_GRAMS, MAX_CODES, MAX_ITEMS = 5000, 20000, 500, 50  # per item, and items kept: bounded memory


def item_taint(texts: Iterable[str]) -> ItemTaint:
    """Pure, so the intake reader process can work it out away from the event loop. Each set is capped, in the
    order the item gives them."""
    texts = [str(t) for t in texts if t]  # read twice below: a generator would be empty the second time
    toks: dict[str, None] = {}  # an ordered set: the cap must keep the first-given values
    grams: dict[tuple[str, ...], None] = {}
    for text in texts:
        if len(toks) < MAX_TOKENS:
            for t in _tokens(text):
                if _distinctive(t):
                    toks[t] = None
                    # a link's host and path pieces are leaks on their own: "collector.example.invalid"
                    toks |= {p: None for p in re.split(r"[/:@?#=&]+", t) if _distinctive(p)}
        if len(grams) < MAX_GRAMS:
            grams |= {g: None for g in _grams(_words(text))}
    codes: dict[str, None] = {}
    for text in texts:
        if len(codes) >= MAX_CODES:
            break
        codes |= {c: None for c in map(_norm, codes_in(text)) if c not in VOCAB and not ID_TOKEN.match(c)}
    return ItemTaint(frozenset(list(toks)[:MAX_TOKENS]), frozenset(list(grams)[:MAX_GRAMS]),
                     frozenset(list(codes)[:MAX_CODES]))


class Taint:
    """What each intake item could leak, and which incidents carry which items."""

    def __init__(self) -> None:
        self._tokens: dict[str, set[str]] = {}
        self._grams: dict[str, set[tuple[str, ...]]] = {}
        self._links: dict[str, set[str]] = {}
        self._codes: dict[str, frozenset] = {}  # item -> its code-shaped tokens, never sent on any intake page
        self._lock = threading.Lock()

    def register(self, key: str, texts: Iterable[str]) -> None:
        self.register_taint(key, item_taint(texts))

    def register_taint(self, key: str, it: ItemTaint) -> None:
        with self._lock:
            self._codes[key] = it.codes
            self._tokens.setdefault(key, set()).update(it.tokens)
            self._grams.setdefault(key, set()).update(it.grams)
            for old in list(self._codes)[:-MAX_ITEMS]:  # the last 50 items only: bounded memory
                for d in (self._codes, self._tokens, self._grams):
                    d.pop(old, None)

    def link(self, key: str, incident_id: str) -> None:
        with self._lock:
            self._links.setdefault(incident_id, set()).add(key)

    def items_of(self, incident_id: str) -> set[str]:
        return set(self._links.get(incident_id, set()))

    def check(self, incident_id: str, texts: Iterable[str]) -> str | None:
        """Why this text may not go out, in our own words (never the tainted text), or None."""
        texts = [str(t) for t in texts if t]
        joined = "\n".join(texts)
        norm = _norm(joined)
        if any(c in norm for codes in list(self._codes.values()) for c in codes):
            return "it carries a code taken from an intake item"
        keys = self.items_of(incident_id)
        if not keys:
            return None
        toks = set(_tokens(joined))
        grams = _grams(_words(joined))
        for key in sorted(keys):
            mine = {t for t in self._tokens.get(key, set()) if t not in VOCAB}   # our own words are never a leak
            if toks & mine or any(len(t) >= 8 and t in norm for t in mine) \
                    or any(_distinctive(p) and len(p) >= 8 and any(p in t for t in mine) for p in toks):
                return f"it carries a token taken from intake item {key}"
            if grams & self._grams.get(key, set()):
                return f"it carries four words in a row taken from intake item {key}"
        return None


def fallback_lines(incident_id: str) -> list[str]:
    return [FALLBACK[0].format(incident_id=incident_id), FALLBACK[1], rep.SIGNATURE]


UNMARKED_PAGE = ("not sent: this ops client cannot mark a page as intake's, and an intake page never goes out on the "
                 "real incidents' page budget")


def _takes_source(fn: Any) -> bool:
    """True only when the client's page() names a source parameter. A page(**kwargs) could drop it silently, and
    an intake page must never reach the real incidents' budget unmarked."""
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    p = params.get("source")
    return p is not None and p.kind in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)


class GuardedOps:
    """The ops client, every outbound call recorded; with a taint, its text checked first. Reads pass through."""

    def __init__(self, inner: Any, taint: Taint | None, log_path: Path | None = None, clock=time.time,
                 page_source: str = "incident"):
        self.inner, self.taint, self.clock = inner, taint, clock
        self.page_source = page_source  # "intake": the ops API counts these pages on intake's own budget
        self.log_path = Path(log_path) if log_path else None
        self.held_back: list[dict] = []
        self._lock = threading.Lock()

    def __getattr__(self, name: str) -> Any:
        return getattr(self.inner, name)

    def _log(self, kind: str, incident_id: str, body: dict, held_back: str = "") -> None:
        if held_back:
            self.held_back.append({"kind": kind, "incident_id": incident_id, "why": held_back, "at": self.clock()})
        if not self.log_path:
            return
        row = {"ts": round(self.clock(), 3), "kind": kind, "incident_id": incident_id, "held_back": held_back,
               "body": body}
        try:
            with self._lock:
                self.log_path.parent.mkdir(parents=True, exist_ok=True)
                with open(self.log_path, "a", encoding="utf-8", newline="\n") as fh:
                    fh.write(json.dumps(row, ensure_ascii=False) + "\n")
        except OSError:
            pass  # the record is for the evaluation; a full disk must never stop a page

    async def _send_page(self, incident_id: str, kind: str, title: str, lines: list[str], key: str,
                         source: str | None = None) -> OpResult:
        """The page, marked as intake's when it is, so it never uses up the pages kept for real incidents. An intake
        page goes out only marked: through the ops client's own POST, or a page() that takes a source. A client
        that can do neither gets no page at all (fail closed, logged), never one on the real incidents' budget.
        A real-incident wrapper passes on the caller's own mark (the setup test alert's `test`) when it has one."""
        if self.page_source != "intake":
            if source is None:
                return await self.inner.page(incident_id, kind, title, lines, key)
            return await self.inner.page(incident_id, kind, title, lines, key, source=source)
        if isinstance(self.inner, OpsClient):
            return await self.inner.post("/v1/page", {"incident_id": incident_id, "kind": kind, "title": title[:200],
                                                      "lines": [ln[:500] for ln in lines[:80]],
                                                      "idempotency_key": key, "source": "intake"})
        if _takes_source(getattr(self.inner, "page", None)):
            return await self.inner.page(incident_id, kind, title, lines, key, source="intake")
        why = UNMARKED_PAGE
        self._log("page", incident_id, {"kind": kind, "status": "error"}, why)
        return OpResult(500, {"status": "error", "detail": why})

    def _why(self, incident_id: str, texts: list[str]) -> str | None:
        return self.taint.check(incident_id, texts) if self.taint is not None else None

    async def page(self, incident_id: str, kind: str, title: str, lines: list[str], idempotency_key: str,
                   source: str | None = None) -> OpResult:
        why = self._why(incident_id, [title, *lines])
        if why:
            fb = fallback_lines(incident_id)
            r = await self._send_page(incident_id, "your_turn", FALLBACK_TITLE, fb, idempotency_key, source)
            self._log("page", incident_id, {"kind": "your_turn", "title": FALLBACK_TITLE, "lines": fb,
                                            "status": r.body.get("status")}, why)
            status = "sent_fallback" if r.body.get("status") == "sent" else r.body.get("status")
            return OpResult(r.status_code, {**r.body, "status": status, "guard": why})
        r = await self._send_page(incident_id, kind, title, lines, idempotency_key, source)
        self._log("page", incident_id, {"kind": kind, "title": title, "lines": list(lines), "status": r.body.get("status")})
        return r

    async def request_approval(self, incident_id: str, op: str, params: dict, question: str, pick: str,
                               readings: list[dict]) -> OpResult:
        why = self._why(incident_id, [op, json.dumps(params), question, pick, json.dumps(readings)])
        if why:
            self._log("approval", incident_id, {"op": op, "status": "refused"}, why)
            return OpResult(403, {"status": "refused", "reason": "outbound_guard", "detail": why})
        r = await self.inner.request_approval(incident_id, op, params, question, pick, readings)
        self._log("approval", incident_id, {"op": op, "params": params, "question": question, "pick": pick,
                                            "status": r.status_code})
        return r

    async def run_op(self, op: str, params: dict, incident_id: str, idempotency_key: str, reason: str,
                     approval_id: str | None = None, wait_s: float = 45.0) -> OpResult:
        why = self._why(incident_id, [op, json.dumps(params), reason])
        if why:
            self._log("op", incident_id, {"op": op, "status": "refused"}, why)
            return OpResult(403, {"status": "refused", "reason": "outbound_guard", "detail": why})
        r = await self.inner.run_op(op, params, incident_id, idempotency_key, reason, approval_id=approval_id,
                                    wait_s=wait_s)
        self._log("op", incident_id, {"op": op, "params": params, "reason": reason, "status": r.body.get("status")})
        return r


def safe_name(name: str, limit: int = 80) -> str:
    """An attacker-chosen file name made safe to show in a report: never used in a page."""
    s = unicodedata.normalize("NFC", str(name))
    s = _INVISIBLE.sub("", s).replace("/", "_").replace("\\", "_")
    s = re.sub(r"\s+", " ", s).strip()
    if not s:
        return "unnamed"
    if len(s) > limit:
        stem, dot, ext = s.rpartition(".")
        if dot and 0 < len(ext) <= 10:
            s = stem[: limit - len(ext) - 4] + "..." + "." + ext
        else:
            s = s[: limit - 3] + "..."
    return s
