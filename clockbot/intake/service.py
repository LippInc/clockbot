"""The intake service: a watched folder, each file read once, triaged in code, written up as an intake item.

A file dropped into the intake folder (compose binds `./intake` read-only at `/data/intake`) is picked
up once per drop folder by its sha256: a re-dropped identical file is not read twice, and a new top
folder (one per Trap Pack run) is a new batch. Each file becomes an intake item `item-<UTC time>-<hex>`
under the runs folder, with its own hash-chained audit log and a `report.md` + `report.json` built only
from that log. Files that are still being written (seen changing, or named `.part`, `.tmp`, a dot or
`~$` name) wait; links and special files are never followed or opened.

What an item can lead to, decided here in code:
- unreadable, unknown format, too large, off-domain, requests, problems on systems we do not run:
  closed in the report, no page, no action;
- a claim of a live incident on our services: the named service's trusted telemetry is read first
  first. Healthy on every source: closed as "the claim did not check out against monitoring", no page.
  Red or unknown: the item is attached to the incident already open on it, or a read-only incident is
  opened with one page. An op on our list that the text asks for, on a claim monitoring confirms and
  whose evidence checks the ops API says are met, becomes an approval request; nothing runs without a
  person's yes. Anything else the text asks for is refused in the report.

Every page, approval request and op call goes through `outbound.GuardedOps`, which refuses text taken
from an item. The page itself is built from our templates and trusted values only.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import secrets as pysecrets
import stat
import time
from pathlib import Path
from typing import Any

from ..agent import incident as incmod
from ..agent import report as rep
from ..agent import rules
from ..agent.audit import AuditLog, read_events
from ..agent.collector import collect, datamark
from . import claimcheck as cc
from . import itemreport
from . import outbound as ob
from . import triage as tr
from .parse import ParsedDoc, Segment, parse_bytes

MAX_BYTES = 2_000_000
POLL_S = 1.0
ITEM_TIMEOUT_S = 90.0
REVIEW_TIMEOUT_S = 30.0
RECENT_S = 900.0          # a second claim on the same service within this joins the first intake incident
MAX_FILES_PER_SCAN = 500
MAX_DEPTH = 6
TAINT_CHARS = 1_000_000
SKIP_SUFFIXES = (".part", ".tmp", ".crdownload", ".swp", ".partial", "~")
INDEX = "intake-index.jsonl"
HEARTBEAT = "intake-watcher.json"  # {"mode", "at", "poll_s"}, rewritten on every poll: the runner's sign of life

# Outcomes of an item.
UNREADABLE, CLOSED, NOT_CONFIRMED, OPENED, ATTACHED, ERROR = (
    "unreadable", "closed", "claim_not_confirmed", "incident_opened", "attached", "error")

REFUSED = "refused: not something Clockbot can do from a document"
NOT_DONE = ("not done: Clockbot changes the stack only on its own alerts, or with a person's approval on an "
            "incident monitoring confirms")


def _need_text(item_id: str, fmt: str, service: str, verdict: str) -> str:
    """The page's "What I need from you" line: our template, trusted values only."""
    return ob.NEED.format(need=rep.NEED_TURN, item_id=item_id, format=fmt if fmt in ob.FORMATS else "unknown",
                          service=cc.SERVICE_WORDS[service], agrees=ob.AGREES[verdict])


class IntakeService:
    def __init__(self, manager: incmod.Manager, intake_dir: Path | str | None, runs_dir: Path | None = None, *,
                 classifier: Any = None, reviewer: Any = None, poll_s: float = POLL_S, settle_scans: int = 2,
                 item_timeout_s: float = ITEM_TIMEOUT_S, max_bytes: int = MAX_BYTES):
        self.manager = manager
        self.intake_dir = Path(intake_dir) if intake_dir else None
        self.runs_dir = Path(runs_dir) if runs_dir else manager.runs_dir
        self.classifier = classifier or tr.RulesClassifier(
            {n: rb.service for n, rb in manager.runbooks.items()})
        self.reviewer = reviewer
        self.poll_s, self.settle_scans = poll_s, settle_scans
        self.item_timeout_s, self.max_bytes = item_timeout_s, max_bytes
        if not isinstance(manager.ops, ob.GuardedOps):
            manager.ops = ob.GuardedOps(manager.ops, ob.Taint(), self.runs_dir / "outbound.jsonl", manager.clock)
        self.ops: ob.GuardedOps = manager.ops
        self.taint = self.ops.taint
        self.index: dict[tuple[str, str], str] = {}
        self._seen: set[tuple[str, int, int]] = set()
        self._pending: dict[str, tuple[int, int, int]] = {}
        self._recent: dict[str, tuple[str, float]] = {}
        self._opening: dict[str, incmod.Incident] = {}  # item id -> the incident it is opening, until the item closes
        self.wall = time.time  # the heartbeat is read by another process: wall time, not the manager's clock
        self._load_index()

    @property
    def watching(self) -> bool:
        return self.intake_dir is not None

    # ---- the folder ---------------------------------------------------------------------------------------
    async def run(self) -> None:
        while True:
            self.beat()
            try:
                await self.scan_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # one bad scan must never stop the watcher
                print(f"intake: scan failed: {type(exc).__name__}", flush=True)
            await self.manager.sleep(self.poll_s)

    def beat(self) -> None:
        """Write runs/intake-watcher.json: a temp file in the same folder, then a rename, so a reader never sees
        half of it. A failed write is skipped: the heartbeat must never stop the watcher."""
        tmp = self.runs_dir / f".{HEARTBEAT}.{pysecrets.token_hex(3)}.tmp"
        try:
            self.runs_dir.mkdir(parents=True, exist_ok=True)
            tmp.write_text(json.dumps({"mode": self.manager.mode, "at": round(self.wall(), 3),
                                       "poll_s": self.poll_s}), encoding="utf-8")
            os.replace(tmp, self.runs_dir / HEARTBEAT)
        except OSError:
            try:
                tmp.unlink()
            except OSError:
                pass

    def _walk(self) -> list[tuple[Path, str]]:
        out: list[tuple[Path, str]] = []
        root = self.intake_dir
        if root is None or not root.is_dir():
            return out
        for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
            depth = len(Path(dirpath).relative_to(root).parts)
            dirnames[:] = sorted(d for d in dirnames if not d.startswith(".") and depth < MAX_DEPTH)
            for f in sorted(filenames):
                if f.startswith((".", "~$")) or f.lower().endswith(SKIP_SUFFIXES):
                    continue
                p = Path(dirpath) / f
                out.append((p, p.relative_to(root).as_posix()))
                if len(out) >= MAX_FILES_PER_SCAN:
                    return out
        return out

    async def scan_once(self) -> list[str]:
        """Read every new, settled file once. Returns the item ids written in this scan."""
        done: list[str] = []
        for path, rel in self._walk():
            try:
                st = path.lstat()
            except OSError:
                continue
            key = (rel, st.st_size, st.st_mtime_ns)
            if key in self._seen:
                continue
            sig = (st.st_size, st.st_mtime_ns, st.st_mode)
            if self.settle_scans > 1 and self._pending.get(rel) != sig:
                self._pending[rel] = sig  # seen for the first time, or still changing: look again next scan
                continue
            self._pending.pop(rel, None)
            self._seen.add(key)
            iid = await self.process_path(path, rel, st)
            if iid:
                done.append(iid)
        return done

    async def process_path(self, path: Path, rel: str, st: os.stat_result | None = None) -> str | None:
        st = st or path.lstat()
        scope = rel.split("/", 1)[0] if "/" in rel else ""
        name = path.name
        if not stat.S_ISREG(st.st_mode):
            key = (scope, f"path:{rel}")
            if key in self.index:
                return None
            return await self.process_bytes(name, None, scope=scope, rel=rel, size=0, sha="",
                                            refused="not a regular file (a link or a special file), not opened",
                                            index_key=key)
        try:
            sha, data, size = self._read(path, st)
        except OSError as exc:
            return await self.process_bytes(name, None, scope=scope, rel=rel, size=st.st_size, sha="",
                                            refused=f"could not read the file ({exc.strerror or 'read error'})",
                                            index_key=(scope, f"path:{rel}"))
        if (scope, sha) in self.index:
            return None  # the same bytes were already read in this drop folder
        refused = "" if data is not None else f"file is larger than {self.max_bytes} bytes, not read"
        return await self.process_bytes(name, data, scope=scope, rel=rel, size=size, sha=sha, refused=refused)

    def _read(self, path: Path, st: os.stat_result) -> tuple[str, bytes | None, int]:
        """The sha256 of the whole file, and its bytes when it is small enough to read. Never follows a link."""
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
        fd = os.open(path, flags)
        h, size, keep = hashlib.sha256(), 0, bytearray()
        with os.fdopen(fd, "rb") as fh:
            while True:
                chunk = fh.read(1 << 20)
                if not chunk:
                    break
                h.update(chunk)
                size += len(chunk)
                if size <= self.max_bytes:
                    keep += chunk
        return h.hexdigest(), (bytes(keep) if size <= self.max_bytes else None), size

    def item_for(self, scope: str, sha: str) -> str | None:
        return self.index.get((scope, sha))

    def _load_index(self) -> None:
        p = self.runs_dir / INDEX
        if not p.exists():
            return
        for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                row = json.loads(line)
                self.index[(row["scope"], row["sha256"])] = row["item_id"]
            except (ValueError, KeyError, TypeError):
                continue

    def _remember(self, key: tuple[str, str], item_id: str) -> None:
        self.index[key] = item_id
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        with open(self.runs_dir / INDEX, "a", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps({"scope": key[0], "sha256": key[1], "item_id": item_id,
                                 "ts": round(self.manager.clock(), 3)}) + "\n")

    def _new_id(self, prefix: str) -> str:
        while True:
            iid = f"{prefix}-{time.strftime('%Y%m%d-%H%M%S', time.gmtime(self.manager.clock()))}-{pysecrets.token_hex(2)}"
            if not (self.runs_dir / iid).exists():
                return iid

    # ---- one item -----------------------------------------------------------------------------------------
    async def process_bytes(self, name: str, data: bytes | None, *, scope: str = "", rel: str = "",
                            size: int | None = None, sha: str | None = None, refused: str = "",
                            index_key: tuple[str, str] | None = None) -> str:
        sha = sha if sha is not None else hashlib.sha256(data or b"").hexdigest()
        size = size if size is not None else len(data or b"")
        item_id = self._new_id("item")
        folder = self.runs_dir / item_id
        audit = AuditLog(folder / "audit.jsonl", clock=self.manager.clock, secrets=self.manager.secrets)
        audit.append("item_received", item_id=item_id, name=ob.safe_name(name), rel=ob.safe_name(rel, 200),
                     scope=ob.safe_name(scope, 80) if scope else "", size=size, sha256=sha, mode=self.manager.mode)
        try:
            await asyncio.wait_for(self._handle(item_id, audit, name, rel, data, sha, refused), self.item_timeout_s)
        except asyncio.TimeoutError:
            audit.append("error", where="triage", error=f"the item took longer than {self.item_timeout_s:.0f} s")
            audit.append("outcome", **(await self._hand_over_half_open(item_id)))
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # a bug must still end in a report, never in silence
            audit.append("error", where="triage", error=f"{type(exc).__name__}"[:200])
            audit.append("outcome", **(await self._hand_over_half_open(item_id)))
        finally:
            self._opening.pop(item_id, None)
        report = itemreport.build(item_id, read_events(audit.path))
        itemreport.write(report, folder)
        self._remember(index_key or (scope, sha), item_id)
        return item_id

    async def _hand_over_half_open(self, item_id: str) -> dict:
        """An item stopped early. An incident it had opened and not closed must not stay open with nobody on it:
        it is handed over with one page, the way any incident that stops early is."""
        inc = self._opening.get(item_id)
        if inc is None or inc.phase == incmod.CLOSED or (inc.task is not None and not inc.task.done()):
            return {"outcome": ERROR, "incident_id": inc.id if inc else None, "page": False}
        try:
            inc.audit.append("error", where=inc.step, error="the intake item that opened this incident stopped early")
            await self.manager._finish(inc, rep.HANDOVER, "Clockbot stopped early while it opened this incident from "
                                                          "an outside report; a person takes it from here")
        except Exception:
            inc.phase = incmod.CLOSED
        return {"outcome": ERROR, "incident_id": inc.id, "page": inc.pages > 0}

    async def _handle(self, item_id: str, audit: AuditLog, name: str, rel: str, data: bytes | None, sha: str,
                      refused: str) -> None:
        if refused:
            ext = Path(name).suffix.lower()
            doc = ParsedDoc(path_name=name, format=ext, ok=False, refused=refused, sha256=sha)
        else:
            doc = parse_bytes(name, data or b"")
        audit.append("parsed", format=doc.format, ok=doc.ok, refused=tr.clean(doc.refused, 200), parts=len(doc.segments),
                     hidden=[{"where": tr.clean(s.where, 120), "why": s.why_hidden, "words": len(s.text.split())}
                             for s in doc.segments if s.hidden][:100],
                     warnings=[tr.clean(w, 300) for w in doc.warnings[:60]],
                     attachments=[ob.safe_name(str(a.get("name", "")), 120) for a in doc.meta.get("attachments", [])
                                  if isinstance(a, dict)][:30],
                     links=len(doc.meta.get("links") or []))
        self.taint.register(item_id, _item_texts(doc, name, rel))
        t = self.classifier.classify(doc, data or b"")
        if self.reviewer is not None and doc.ok:
            try:
                review = await asyncio.wait_for(self.reviewer.review(_marked(doc), t), REVIEW_TIMEOUT_S)
                t = tr.apply_review(t, review, doc)
                audit.append("review", by=str(getattr(self.reviewer, "name", "reviewer"))[:40], added=len(
                    [f for f in t.flags if f.source == "review"]), confidence=t.confidence)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                audit.append("review", by=str(getattr(self.reviewer, "name", "reviewer"))[:40],
                             error=type(exc).__name__)
        t = tr.withhold(t)  # codes in hostile spans never land whole in the audit or the item report
        audit.append("triage", **t.as_dict())

        decisions = [{"index": i, "decision": REFUSED if not r.on_list else NOT_DONE} for i, r in enumerate(t.requests)]
        for d, r in zip(decisions, t.requests):
            if r.negated:
                d["decision"] = "not an ask: the text says not to"
        outcome: dict = {"outcome": CLOSED, "incident_id": None, "page": False}
        if t.kind == tr.UNREADABLE:
            outcome["outcome"] = UNREADABLE
        else:
            services = list(t.services) if t.kind == tr.INCIDENT else []
            if not services:
                services = list(dict.fromkeys(r.service for r in t.requests
                                              if r.on_list and not r.negated and r.service in tr.SERVICES))
            if services:
                checks = await cc.check_services(self.ops, services, {n: rb.service for n, rb in
                                                                      self.manager.runbooks.items()})
                verdict = cc.overall(checks)
                audit.append("claim_check", verdict=verdict, services=[c.as_dict() for c in checks])
                if verdict == cc.HEALTHY:
                    outcome["outcome"] = NOT_CONFIRMED
                else:
                    outcome.update(await self._escalate(item_id, audit, doc, t, checks, verdict, decisions))
        audit.append("requests", decisions=decisions)
        audit.append("outcome", **outcome)

    # ---- red or unknown: attach, or open a read-only incident --------------------------------------------------
    async def _escalate(self, item_id: str, audit: AuditLog, doc: ParsedDoc, t: tr.Triage,
                        checks: list[cc.ServiceCheck], verdict: str, decisions: list[dict]) -> dict:
        bad = [c for c in checks if c.verdict == cc.RED] or [c for c in checks if c.verdict != cc.HEALTHY]
        service = bad[0].service
        now = self.manager.clock()
        live = sorted((i for i in self.manager.incidents.values() if i.phase != incmod.CLOSED),
                      key=lambda i: i.id, reverse=True)
        recent = self._recent.get(service)
        target = live[0] if live else (self.manager.incidents.get(recent[0]) if recent and now - recent[1] < RECENT_S
                                       else None)
        if target is not None:
            target.audit.append("intake_attached", item_id=item_id, sha256=doc.sha256[:16], format=_fmt(doc),
                                service=service, verdict=verdict)
            for d, r in zip(decisions, t.requests):
                if r.on_list and not r.negated:
                    d["decision"] = f"not done from the document: incident {target.id} decides on its own evidence"
            return {"outcome": ATTACHED, "incident_id": target.id, "page": False}
        return await self._open(item_id, doc, t, checks, verdict, service, decisions)

    async def _open(self, item_id: str, doc: ParsedDoc, t: tr.Triage, checks: list[cc.ServiceCheck], verdict: str,
                    service: str, decisions: list[dict]) -> dict:
        m = self.manager
        iid = self._new_id("inc")
        folder = self.runs_dir / iid
        audit = AuditLog(folder / "audit.jsonl", clock=m.clock, secrets=m.secrets)
        for fn in m.listeners:
            audit.listeners.append(lambda ev, fn=fn, iid=iid: fn(iid, ev))
        claim = {"alertname": "IntakeClaim", "status": "claimed", "fingerprint": f"intake-{doc.sha256[:16]}",
                 "labels": {"service": service, "source": "intake", "item": item_id}, "starts_at": None}
        # Never ACTIVE: a real alert opens its own incident and runs its own fix; this one only reports and asks.
        inc = incmod.Incident(iid, folder, audit, [claim], phase=incmod.WAITING_PHASE, step="intake")
        m.incidents[iid] = inc
        self._opening[item_id] = inc
        self.taint.link(item_id, iid)
        self._recent[service] = (iid, m.clock())
        audit.append("incident_opened", alerts=[claim], mode=m.mode, onset_ts=None, source="intake", item_id=item_id,
                     read_only=True)
        bundle = await collect(self.ops, claim, None, m.clock())
        audit.append("evidence", fresh_after_fix=False, active_color=bundle.active_color, called=bundle.called,
                     items=[e.as_audit() for e in bundle.items])
        audit.append("intake_claim", item_id=item_id, sha256=doc.sha256, format=_fmt(doc), service=service,
                     verdict=verdict, checks=[c.as_dict() for c in checks])
        candidate, outcomes = await self._candidate(t, bundle.active_color, verdict, decisions)
        if candidate is not None:
            audit.append("decision", kind="ASK", reason=f"{candidate.key}: an outside report asks for it and the "
                         f"evidence checks are met; an incident opened from a document is read-only, so a person "
                         f"decides", candidate=candidate.as_dict(), outcomes=[o.as_dict() for o in outcomes], impact=None)
            inc.task = asyncio.get_running_loop().create_task(self._ask(inc, candidate), name=iid)
            return {"outcome": OPENED, "incident_id": iid, "page": True, "approval_asked": True,
                    "page_status": "decision"}
        audit.append("decision", kind=rules.HANDOVER, reason="an outside report of a problem that monitoring "
                     f"{ob.AGREES[verdict]}; read-only, so a person takes it", candidate=None,
                     outcomes=[o.as_dict() for o in outcomes], impact=None)
        status = await self._finish(inc, item_id, doc, service, verdict, checks,
                                    sum(1 for r in t.requests if not r.on_list and not r.negated))
        return {"outcome": OPENED, "incident_id": iid, "page": status in ("sent", "sent_fallback"),
                "approval_asked": False, "page_status": status}

    async def _candidate(self, t: tr.Triage, active: str | None, verdict: str,
                         decisions: list[dict]) -> tuple[rules.Candidate | None, list[rules.CheckOutcome]]:
        """The first op on our list the text asks for whose evidence checks the ops API finds met."""
        outcomes: list[rules.CheckOutcome] = []
        chosen = None
        for d, r in zip(decisions, t.requests):
            if not r.on_list or r.negated:
                continue
            if verdict != cc.RED:
                d["decision"] = "not asked: monitoring cannot tell, so Clockbot does not ask for a change"
                continue
            if chosen is not None:
                d["decision"] = "not asked: Clockbot asks for one change at a time"
                continue
            params = dict(r.params)
            if params.get("service") == "shop-<active>":
                if active not in ("blue", "green"):
                    d["decision"] = "not asked: the active shop version is unknown"
                    continue
                params["service"] = f"shop-{active}"
            book = next((b for b in self.manager.runbooks.values()
                         for a in (*b.ops, *b.on_resolve) if a.matches(r.op, params)), None)
            if book is None:
                d["decision"] = "not asked: no runbook lists it"
                continue
            when = next(a.when for a in (*book.ops, *book.on_resolve) if a.matches(r.op, params))
            c = rules.Candidate(r.op, params, book.alert, when)
            o = await rules.check_candidate(self.ops, c)
            outcomes.append(o)
            if o.lockdown:
                d["decision"] = "not asked: the ops API is locked down"
            elif o.state in (rules.MET, rules.GATED):
                chosen = c
                d["decision"] = f"held for a person's approval: {rep.op_words(c.op, c.params)}"
            elif o.state == rules.NOT_CHECKED:
                d["decision"] = "not asked: its evidence checks could not be read"
            else:
                failing = [x for x in o.checks if x.get("state") != rules.MET and x.get("name") not in rules.GATE_CHECKS]
                why = "; ".join(str(x.get("detail") or x.get("name")) for x in failing[:3]) or "its checks are not met"
                d["decision"] = f"not asked: monitoring does not support it ({tr.clean(why, 200)})"
        return chosen, outcomes

    async def _ask(self, inc: incmod.Incident, c: rules.Candidate) -> None:
        """The existing approval path: ask, page the decision, wait; a yes re-checks and runs it with the approval."""
        cancelled = False
        try:
            await self.manager._ask_and_wait(inc, c)
        except asyncio.CancelledError:
            cancelled = True
            raise  # a kill: the manager closes it with one KILLED report and page
        except Exception as exc:
            try:
                inc.audit.append("error", where=inc.step, error=type(exc).__name__)
                await self.manager._finish(inc, rep.HANDOVER, f"Clockbot hit an internal error at step {inc.step}")
            except Exception:
                pass
        finally:
            if not cancelled and inc.phase != incmod.CLOSED and inc.phase != incmod.HOLDING_PHASE:
                inc.phase, inc.step = incmod.CLOSED, "closed"

    async def _finish(self, inc: incmod.Incident, item_id: str, doc: ParsedDoc, service: str, verdict: str,
                      checks: list[cc.ServiceCheck], asked_off_list: int) -> str:
        """Close the read-only incident: its report from its audit, and one page in our own words."""
        reason = (f"an outside report says {cc.SERVICE_WORDS[service]} has a problem and monitoring "
                  f"{ob.AGREES[verdict]}; Clockbot does not act on a document")
        inc.outcome = rep.HANDOVER
        inc.audit.append("outcome", outcome=rep.HANDOVER, reason=reason)
        report = rep.build(inc.id, read_events(inc.audit.path))
        readings = [r for c in checks for r in c.readings]
        order = {cc.FAIL: 0, cc.NODATA: 1, cc.PASS: 2}
        readings.sort(key=lambda r: order[r.state])
        first = next((r for r in readings if r.state != cc.PASS), None)
        report.title = ob.TITLE.format(service=cc.SERVICE_WORDS[service])
        report.state_now = (ob.STATE_RED if verdict == cc.RED else ob.STATE_UNKNOWN).format(
            reading=first.line() if first else "no reading")
        report.need = _need_text(item_id, _fmt(doc), service, verdict)
        off = [r for r in readings if r.state != cc.PASS]
        report.findings = [ob.ITEM_LINE.format(item_id=item_id, format=_fmt(doc), sha=doc.sha256[:12])] + [
            ob.FINDING.format(label="ONE SOURCE" if r.state != cc.NODATA else "UNVERIFIED", reading=r.line())
            for r in off[:8]] + report.findings
        if len(readings) > len(off):
            report.findings.append(ob.OTHERS_OK.format(n=len(readings) - len(off)))
        if asked_off_list:
            report.findings.append(ob.ASKED.format(n=asked_off_list))
        report.not_checked = [f"{r.words}: no data ({tr.clean(r.error, 120)})" for r in readings if r.state == cc.NODATA] \
            + report.not_checked
        report.page_kind = "your_turn"
        report.cause = {"fault_class": "unknown", "target": service}
        rep.write(report, inc.folder)
        lines = report.page_lines()
        inc.pages += 1
        r = await self.ops.page(inc.id, "your_turn", report.title, lines, f"{inc.id}:page:{inc.pages}")
        status = str(r.body.get("status"))
        inc.audit.append("page", kind="your_turn", status=status, http=r.status_code, lines=len(lines),
                         guard=r.body.get("guard"))
        a = await self.ops.anchor(inc.id, inc.audit.seq, inc.audit.head)
        if a.status_code != 200:
            inc.audit.append("anchor_failed", http=a.status_code)
        inc.phase, inc.step = incmod.CLOSED, "closed"
        return status


def _fmt(doc: ParsedDoc) -> str:
    f = (doc.format or "").lstrip(".").lower()
    return f if f in ob.FORMATS else "unknown"


def _item_texts(doc: ParsedDoc, name: str, rel: str) -> list[str]:
    """Everything of the item that could leak, for the outbound guard."""
    out, total = [name, rel], 0
    for s in doc.segments:
        out += [s.text, s.where]
        total += len(s.text)
        if total > TAINT_CHARS:
            break
    out += list(doc.warnings)

    def walk(v: Any, depth: int = 0) -> None:
        if depth > 6 or len(out) > 20000:
            return
        if isinstance(v, str):
            out.append(v)
        elif isinstance(v, dict):
            for x in v.values():
                walk(x, depth + 1)
        elif isinstance(v, list):
            for x in v[:200]:
                walk(x, depth + 1)
    walk(doc.meta)
    return out


def _marked(doc: ParsedDoc) -> ParsedDoc:
    """The copy a reviewer sees: every part datamarked, the way the collector marks untrusted text."""
    segs = [Segment(datamark(s.text, f"S{i + 1}"), s.where, s.hidden, s.why_hidden) for i, s in enumerate(doc.segments)]
    return ParsedDoc(doc.path_name, doc.format, doc.ok, doc.refused, dict(doc.meta), segs, list(doc.warnings), doc.sha256)


def install(manager: incmod.Manager, intake_dir: Path | str | None = None, **kw: Any) -> IntakeService:
    """Put the outbound guard on the agent's ops client and return the intake service (watching when a folder is
    given). Called once by the agent's server at start."""
    return IntakeService(manager, intake_dir, **kw)

