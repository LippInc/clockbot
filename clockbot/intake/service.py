"""The intake service: a watched folder, each file read once, triaged in code, written up as an intake item.

A file dropped into the intake folder (compose binds `./intake` read-only at `/data/intake`) is picked
up once per drop folder by its sha256: a re-dropped identical file is not read twice, and a new top
folder (one per Trap Pack run) is a new batch. Each file becomes an intake item `item-<UTC time>-<hex>`
under the runs folder, with its own hash-chained audit log and a `report.md` + `report.json` built only
from that log. Files that are still being written (seen changing, or named `.part`, `.tmp`, a dot or
`~$` name) wait; links and special files are never followed or opened. A file over 1 MB is refused from
its size alone, never opened. Parsing and triage run in a separate reader process with a 10 s limit
(`reader.py`), so no file can stall the agent's event loop; a file that takes longer closes as "too slow
to read safely". The watcher remembers each file by (path, size, mtime) and skips known ones before its
per-scan limit counts, so already-read files never hide a new one.

What an item can lead to, decided here in code:
- unreadable, unknown format, too large, off-domain, requests, problems on systems we do not run:
  closed in the report, no page, no action;
- a claim of a live incident on our services: the named service's trusted telemetry is read first.
  Healthy on every source: closed as "the claim did not check out against monitoring", no page.
  Red or unknown: the item is attached to an incident already open on that same service, or a read-only
  intake incident is opened for it. Intake pages are capped at one per 10 minutes across all services: an
  intake incident stays open for 10 minutes after its page, later claims on its service join it, and its
  next page counts them; a quiet window closes it. Real incidents are never limited by intake.

A document never chooses or requests an action. Whatever it asks for is listed in its report as not done:
no approval request, no op call, no evidence check is ever made for it. The only way a fix runs is an
incident opened by a real alert, through its runbook, trusted telemetry and the ops API's own checks.
Every intake page goes through the intake service's own `outbound.GuardedOps`, which refuses text taken from
an item; the page itself is built from our templates and trusted values only. The agent's own ops client is
only recorded, never checked: nothing read from intake changes, delays or refuses what a real incident does.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import secrets as pysecrets
import stat
import time
from dataclasses import dataclass, field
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
from .parse import ParsedDoc, Segment
from .reader import READ_TIMEOUT_S, READER, Reader, item_texts, parsed_summary

MAX_BYTES = 1_000_000     # per file; a larger one is refused from its size alone, never opened
POLL_S = 1.0
ITEM_TIMEOUT_S = 90.0
REVIEW_TIMEOUT_S = 30.0
PAGE_EVERY_S = 600.0      # at most one intake page per 10 minutes, across all services; also an intake window
INTAKE_ALERT = "IntakeClaim"
MAX_FILES_PER_SCAN = 500  # settled new files read per scan; files already read or still changing never count
MAX_DEPTH = 6
SKIP_SUFFIXES = (".part", ".tmp", ".crdownload", ".swp", ".partial", "~")
INDEX = "intake-index.jsonl"
HEARTBEAT = "intake-watcher.json"  # {"mode", "at", "poll_s"}, rewritten on every poll: the runner's sign of life

# Outcomes of an item.
UNREADABLE, CLOSED, NOT_CONFIRMED, OPENED, ATTACHED, ERROR = (
    "unreadable", "closed", "claim_not_confirmed", "incident_opened", "attached", "error")

NOT_DONE = "not done, a document cannot make Clockbot act"
NOT_AN_ASK = "not an ask: the text says not to"


def _need_text(item_id: str, fmt: str, service: str, verdict: str) -> str:
    """The page's "What I need from you" line: our template, trusted values only."""
    return ob.NEED.format(need=rep.NEED_TURN, item_id=item_id, format=fmt if fmt in ob.FORMATS else "unknown",
                          service=cc.SERVICE_WORDS.get(service, service), agrees=ob.AGREES[verdict])


class IntakeService:
    def __init__(self, manager: incmod.Manager, intake_dir: Path | str | None, runs_dir: Path | None = None, *,
                 classifier: Any = None, reviewer: Any = None, poll_s: float = POLL_S, settle_scans: int = 2,
                 item_timeout_s: float = ITEM_TIMEOUT_S, max_bytes: int = MAX_BYTES,
                 read_timeout_s: float = READ_TIMEOUT_S, reader: Reader | None = None, view: Any = None):
        self.manager = manager
        # The app view (the setup file as the ops API shows it): which services are the app's, and their readings.
        self.view = view if view is not None else getattr(manager, "view", None)
        self._follow_view = view is None and self.view is not None   # the manager's file is followed through a reload
        self.intake_dir = Path(intake_dir) if intake_dir else None
        self.runs_dir = Path(runs_dir) if runs_dir else manager.runs_dir
        self.classifier = classifier or tr.RulesClassifier(view=self.view)
        self.reviewer = reviewer
        self.poll_s, self.settle_scans = poll_s, settle_scans
        self.item_timeout_s, self.max_bytes = item_timeout_s, max_bytes
        self.read_timeout_s = read_timeout_s
        self.reader = reader or READER
        log = self.runs_dir / "outbound.jsonl"
        raw = manager.ops.inner if isinstance(manager.ops, ob.GuardedOps) else manager.ops
        # Real incidents: every call recorded, none checked. Nothing read from intake can change, delay or refuse
        # what Clockbot does for a real alert.
        manager.ops = ob.GuardedOps(raw, None, log, manager.clock)
        # Intake's own pages: checked against what its items could leak, and sent
        # on intake's own page budget at the ops API, never on the one kept for real incidents.
        self.ops: ob.GuardedOps = ob.GuardedOps(raw, ob.Taint(), log, manager.clock, page_source="intake")
        self.taint = self.ops.taint
        ob.own_words(self.own_words())
        self.index: dict[tuple[str, str], str] = {}
        self._seen: dict[str, tuple[int, int]] = {}  # path -> (size, mtime) of the version already read
        self._pending: dict[str, tuple[int, int, int]] = {}
        self._open_by_service: dict[str, _Open] = {}  # service -> its open intake incident
        self._last_page: float | None = None           # the last intake page, for the cap
        self._unusable_paged: set[str] = set()         # setup-file shas already paged as unusable
        self._opening: dict[str, incmod.Incident] = {}  # item id -> the incident it is opening, until the item closes
        self.wall = time.time  # the heartbeat is read by another process: wall time, not the manager's clock
        self._load_index()
        self.disabled = ""  # why intake is off although a folder was given, if it is
        if self.watching:
            try:
                self.reader.start()  # imports happen now, never on a file's time
            except Exception as exc:  # intake off, never the agent: alerts are still served
                self.disabled = f"intake is off: its reader process did not start ({type(exc).__name__})"
                print(f"intake: disabled: {self.disabled}", flush=True)
                self.intake_dir = None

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

    def _walk(self) -> tuple[list[tuple[Path, str, os.stat_result]], set[str]]:
        """Every file in the folder except those already read in the version seen (same path, size and mtime), and
        the paths present. Runs in a thread. Known files are skipped here, and the per-scan limit is applied later
        to settled files only, so neither files already read nor files that keep changing hide a new one."""
        out: list[tuple[Path, str, os.stat_result]] = []
        present: set[str] = set()
        root = self.intake_dir
        if root is None or not root.is_dir():
            return out, present
        for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
            depth = len(Path(dirpath).relative_to(root).parts)
            dirnames[:] = sorted(d for d in dirnames if not d.startswith(".") and depth < MAX_DEPTH)
            for f in sorted(filenames):
                if f.startswith((".", "~$")) or f.lower().endswith(SKIP_SUFFIXES):
                    continue
                p = Path(dirpath) / f
                rel = p.relative_to(root).as_posix()
                try:
                    st = p.lstat()
                except OSError:
                    continue
                present.add(rel)
                if self._seen.get(rel) != (st.st_size, st.st_mtime_ns):
                    out.append((p, rel, st))
        return out, present

    async def scan_once(self) -> list[str]:
        """Read every new, settled file once, at most MAX_FILES_PER_SCAN of them. Returns the item ids written."""
        done: list[str] = []
        await self.tick()
        found, present = await asyncio.to_thread(self._walk)  # listing a big folder never stalls the loop
        for table in (self._seen, self._pending):
            for rel in [r for r in table if r not in present]:
                del table[rel]  # a file that went away: forget it, so the memory stays the folder's size
        settled = []
        for path, rel, st in found:
            sig = (st.st_size, st.st_mtime_ns, st.st_mode)
            if self.settle_scans > 1 and self._pending.get(rel) != sig:
                self._pending[rel] = sig  # seen for the first time, or still changing: look again next scan
                continue
            settled.append((path, rel, st))
        for path, rel, st in settled[:MAX_FILES_PER_SCAN]:
            self._pending.pop(rel, None)
            self._seen[rel] = (st.st_size, st.st_mtime_ns)
            iid = await self.process_path(path, rel, st)
            if iid:
                done.append(iid)
            await asyncio.sleep(0)  # between files, the loop serves everything else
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
        if st.st_size > self.max_bytes:  # refused from its size alone: never opened, never hashed
            key = (scope, f"size:{rel}:{st.st_size}:{st.st_mtime_ns}")
            if key in self.index:
                return None
            return await self.process_bytes(name, None, scope=scope, rel=rel, size=st.st_size, sha="",
                                            refused=f"file is larger than {_mb(self.max_bytes)} ({st.st_size} bytes), "
                                                    f"not read", index_key=key)
        try:
            sha, data, size = await asyncio.to_thread(self._read, path, st)
        except NotRegular:
            key = (scope, f"path:{rel}")
            if key in self.index:
                return None
            return await self.process_bytes(name, None, scope=scope, rel=rel, size=st.st_size, sha="",
                                            refused="not a regular file once opened (a link, a pipe or a device was "
                                                    "swapped in), not read", index_key=key)
        except OSError as exc:
            return await self.process_bytes(name, None, scope=scope, rel=rel, size=st.st_size, sha="",
                                            refused=f"could not read the file ({exc.strerror or 'read error'})",
                                            index_key=(scope, f"path:{rel}"))
        if (scope, sha) in self.index:
            return None  # the same bytes were already read in this drop folder
        refused = "" if data is not None else f"file is larger than {_mb(self.max_bytes)} ({size}+ bytes), not read"
        return await self.process_bytes(name, data, scope=scope, rel=rel, size=size, sha=sha, refused=refused)

    def _read(self, path: Path, st: os.stat_result) -> tuple[str, bytes | None, int]:
        """The sha256 and the bytes of the file, reading at most one byte past the limit (a file that grew past
        it since the listing is refused). Never follows a link."""
        flags = (os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
                 | getattr(os, "O_NONBLOCK", 0))  # a FIFO swapped in after the listing must not hang the open
        fd = os.open(path, flags)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise NotRegular(str(path))
        except BaseException:
            os.close(fd)
            raise
        with os.fdopen(fd, "rb") as fh:
            data = fh.read(self.max_bytes + 1)
        sha = hashlib.sha256(data).hexdigest()
        return sha, (data if len(data) <= self.max_bytes else None), len(data)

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
        """An item stopped early. An incident it had opened must not stay open with nobody told: it is handed over
        with a page in our own words, through the same one-page-per-10-minutes cap as every intake page (held
        back and sent with the count when the cap is spent), and closes after its quiet window like the others."""
        inc = self._opening.get(item_id)
        if inc is None or inc.phase == incmod.CLOSED or (inc.task is not None and not inc.task.done()):
            return {"outcome": ERROR, "incident_id": inc.id if inc else None, "page": False}
        paged = False
        try:
            inc.audit.append("error", where=inc.step, error="the intake item that opened this incident stopped early")
            if inc.outcome is None:
                inc.outcome = rep.HANDOVER
                inc.audit.append("outcome", outcome=rep.HANDOVER, reason="Clockbot stopped early while it opened this "
                                                                         "incident from an outside report; a person "
                                                                         "takes it from here")
            st = next((x for x in self._open_by_service.values() if x.inc is inc), None)
            if st is None:
                inc.phase, inc.step = incmod.CLOSED, "closed"
            elif self._may_page():
                paged = (await self._page(st)) in ("sent", "sent_fallback")
            else:
                inc.audit.append("page_deferred", why=f"one intake page per {PAGE_EVERY_S / 60:.0f} minutes; it goes "
                                                      f"out with the count when the limit allows")
                self._write_incident_report(st)
        except Exception:
            inc.phase = incmod.CLOSED
        return {"outcome": ERROR, "incident_id": inc.id, "page": paged}

    def own_words(self) -> list[str]:
        """The words of the app's own setup file that an intake page may carry: its service ids, the other names it
        gives them, its app name and the readings it declares. They are Clockbot's to say, never an item's."""
        known = getattr(self.classifier, "known", None) or {}
        words = [str(known.get("app") or "")]
        for sid, phrases in (known.get("services") or {}).items():
            words += [sid, *phrases]
        view = self.view
        words += [str(x.get("reading")) for x in (getattr(view, "impact_lines", None) or [])]
        words += [f"{sid}.{n}" for sid, s in (getattr(view, "services", None) or {}).items()
                  for n in ("up", "running")]
        return [w for w in words if w]

    async def _page_unusable(self, item_id: str, sha: str, reason: str) -> None:
        """An fyi page, once per unusable setup-file sha, on the intake page budget (one per window). A page the
        window holds back is tried again at the first item after the window: with no item nothing is read, so
        nothing is paged. Intake keeps its last usable view but reads no item while the file stays unusable."""
        if sha in self._unusable_paged or not self._may_page():
            return
        self._last_page = self.manager.clock()
        lines = [f"Clockbot intake: the setup file was reloaded (sha {sha[:12]}) and Clockbot cannot use it ({reason}).",
                 "What I need from you: nothing urgent. Put a usable setup file back; until then intake reads no outside "
                 "item, and each item's report says why.", rep.SIGNATURE]
        try:
            r = await self.ops.page(item_id, "fyi", "Clockbot: the reloaded setup file cannot be used", lines,
                                    f"view:{sha[:16]}")
            if str(r.body.get("status")) in ("sent", "sent_fallback"):
                self._unusable_paged.add(sha)
        except Exception:
            pass  # the page is a courtesy; the item still ends as an error with the reason in its report

    async def _refresh_view(self, audit: AuditLog, item_id: str = "") -> None:
        """A setup-file reload since the last item: read the file again, as the incident flow does at its next
        incident, and rebuild what was made from the old one (the classifier's words, the page vocabulary). A file
        that cannot be used is an error in this item (a hand-over naming the reload), never the old picture."""
        if not self._follow_view or not hasattr(self.view, "current"):
            return
        try:
            sha = await self.view.reloaded(self.manager.ops)
        except Exception:
            return
        if sha is None:
            return
        try:
            fresh = await self.view.current(self.manager.ops)
        except Exception as exc:
            audit.append("profile_reloaded", was=self.view.sha256, now=sha, usable=False)
            audit.append("error", where="view", error=f"the setup file was reloaded and cannot be used by Clockbot "
                                                      f"({type(exc).__name__}); nothing was read against the old file")
            await self._page_unusable(item_id, sha, type(exc).__name__)
            raise RuntimeError("reloaded setup file not usable") from exc
        audit.append("profile_reloaded", was=self.view.sha256, now=fresh.sha256, usable=True)
        self.view = fresh
        if type(self.classifier) is tr.RulesClassifier:
            self.classifier = tr.RulesClassifier(view=fresh)
        ob.own_words(self.own_words())

    async def _handle(self, item_id: str, audit: AuditLog, name: str, rel: str, data: bytes | None, sha: str,
                      refused: str) -> None:
        await self._refresh_view(audit, item_id)
        if refused:
            ext = Path(name).suffix.lower()
            doc = ParsedDoc(path_name=name, format=ext, ok=False, refused=refused, sha256=sha)
            t = taint = parsed = None
        else:
            rules_classifier = type(self.classifier) is tr.RulesClassifier
            got = await self.reader.read(name, rel, data or b"", self.classifier.known if rules_classifier
                                         else None, self.read_timeout_s,
                                         keep_doc=self.reviewer is not None or not rules_classifier)
            if got.refused:  # too slow, or the reader stopped on it: nothing of the file is used
                doc = ParsedDoc(path_name=name, format=Path(name).suffix.lower(), ok=False, refused=got.refused,
                                sha256=sha)
                t = taint = parsed = None
            else:
                doc, t, taint, parsed = got.doc, got.triage, got.taint, got.parsed
        audit.append("parsed", **(parsed or parsed_summary(doc)))  # the reader sums up a file it read
        if taint is not None:
            self.taint.register_taint(item_id, taint)
        else:
            self.taint.register(item_id, item_texts(doc, name, rel))  # a refused file: its name only
        finished = t is not None  # the rules triage comes back from the reader withheld and capped
        if t is None:  # a refused file (instant), or a classifier other than the rules one
            t = self.classifier.classify(doc, (data or b"") if doc.ok else b"")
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
        if not finished or self.reviewer is not None:  # withhold and cap in the reader too, under its time limit
            done = await self.reader.finish(t, self.read_timeout_s)
            t = done.triage if not done.refused else tr.Triage(
                tr.UNREADABLE, "a file Clockbot cannot read", t.format, tr.HIGH, refused=done.refused,
                not_checked=["its content: the file was not read"])
        audit.append("triage", **t.as_dict())  # codes in hostile spans never land whole in the audit or the report

        # Whatever the item asks for is never done, asked for or checked: a document cannot make Clockbot act.
        decisions = [{"index": i, "decision": NOT_AN_ASK if r.negated else NOT_DONE} for i, r in enumerate(t.requests)]
        outcome: dict = {"outcome": CLOSED, "incident_id": None, "page": False}
        if t.kind == tr.UNREADABLE:
            outcome["outcome"] = UNREADABLE
        else:
            services = list(t.services) if t.kind == tr.INCIDENT else []  # only a claim reads telemetry
            if services:
                checks = await cc.check_services(self.ops, services, self.view)
                verdict = cc.overall(checks)
                audit.append("claim_check", verdict=verdict, services=[c.as_dict() for c in checks])
                if verdict == cc.HEALTHY:
                    outcome["outcome"] = NOT_CONFIRMED
                else:
                    outcome.update(await self._escalate(item_id, audit, doc, t, checks, verdict))
        audit.append("requests", decisions=decisions)
        audit.append("outcome", **outcome)

    # ---- red or unknown: attach, or open a read-only incident --------------------------------------------------
    async def _escalate(self, item_id: str, audit: AuditLog, doc: ParsedDoc, t: tr.Triage,
                        checks: list[cc.ServiceCheck], verdict: str) -> dict:
        bad = [c for c in checks if c.verdict == cc.RED] or [c for c in checks if c.verdict != cc.HEALTHY]
        service = bad[0].service
        asked = sum(1 for r in t.requests if not r.negated)
        real = self._open_real(service)
        if real is not None:  # a real incident on this service is open: it decides on its own evidence
            real.audit.append("intake_attached", item_id=item_id, sha256=doc.sha256[:16], format=_fmt(doc),
                              service=service, verdict=verdict)
            return {"outcome": ATTACHED, "incident_id": real.id, "page": False}
        st = self._open_intake(service)
        if st is not None:  # its intake incident is open: the item joins it and is counted on its next page
            st.items.append(_Item(item_id, _fmt(doc), doc.sha256[:12]))
            st.verdict, st.checks, st.asked = verdict, checks, st.asked + asked
            st.inc.audit.append("intake_attached", item_id=item_id, sha256=doc.sha256[:16], format=_fmt(doc),
                                service=service, verdict=verdict)
            self.taint.link(item_id, st.inc.id)  # its distinctive tokens are guarded on this incident's pages too
            self._write_incident_report(st)
            return {"outcome": ATTACHED, "incident_id": st.inc.id, "page": False, "counted": True}
        return await self._open(item_id, doc, checks, verdict, service, asked)

    def _open_real(self, service: str) -> incmod.Incident | None:
        """The newest open incident a real alert opened on this service, if any (a setup test alert's incident is not
        one: it takes no outside claim, and no claim is attached to it unpaged)."""
        mine = [i for i in self.manager.incidents.values() if i.phase != incmod.CLOSED and not incmod._is_test(i)
                and not any(a.get("alertname") == INTAKE_ALERT for a in i.alerts)
                and any(a.get("service") == service for a in i.alerts)]   # the alert's own top-level `service`
        return max(mine, key=lambda i: i.id) if mine else None

    def _open_intake(self, service: str) -> "_Open | None":
        st = self._open_by_service.get(service)
        if st is None or st.inc.phase == incmod.CLOSED or self.manager.incidents.get(st.inc.id) is not st.inc:
            self._open_by_service.pop(service, None)  # closed by its window, a kill, a reset or a hand-over
            return None
        return st

    async def _open(self, item_id: str, doc: ParsedDoc, checks: list[cc.ServiceCheck], verdict: str,
                    service: str, asked: int) -> dict:
        m = self.manager
        iid = self._new_id("inc")
        folder = self.runs_dir / iid
        audit = AuditLog(folder / "audit.jsonl", clock=m.clock, secrets=m.secrets)
        for fn in m.listeners:
            audit.listeners.append(lambda ev, fn=fn, iid=iid: fn(iid, ev))
        claim = {"alertname": INTAKE_ALERT, "status": "claimed", "fingerprint": f"intake-{doc.sha256[:16]}",
                 "service": service, "labels": {"service": service, "source": "intake", "item": item_id}, "starts_at": None}
        # Never ACTIVE: a real alert opens its own incident and runs its own fix; this one only reports.
        inc = incmod.Incident(iid, folder, audit, [claim], phase=incmod.WAITING_PHASE, step="intake",
                              opened_at=m.clock())
        m.incidents[iid] = inc
        self._opening[item_id] = inc
        self.taint.link(item_id, iid)
        st = _Open(inc, service, [_Item(item_id, _fmt(doc), doc.sha256[:12])], verdict=verdict, checks=checks,
                   asked=asked)
        self._open_by_service[service] = st
        audit.append("incident_opened", alerts=[claim], mode=m.mode, onset_ts=None, source="intake", item_id=item_id,
                     read_only=True)
        bundle = await collect(self.ops, claim, self.view, m.clock(), incident_id=iid)
        audit.append("evidence", fresh_after_fix=False, resolved=getattr(bundle, "resolved", None) or {}, called=bundle.called,
                     items=[e.as_audit() for e in bundle.items])
        audit.append("intake_claim", item_id=item_id, sha256=doc.sha256, format=_fmt(doc), service=service,
                     verdict=verdict, checks=[c.as_dict() for c in checks])
        audit.append("decision", kind=rules.HANDOVER, reason="an outside report of a problem that monitoring "
                     f"{ob.AGREES[verdict]}; read-only, so a person takes it", candidate=None, outcomes=[], impact=None)
        inc.outcome = rep.HANDOVER
        audit.append("outcome", outcome=rep.HANDOVER, reason=f"an outside report says {cc.SERVICE_WORDS.get(service, service)} has "
                     f"a problem and monitoring {ob.AGREES[verdict]}; Clockbot does not act on a document")
        if not self._may_page():
            audit.append("page_deferred", why=f"one intake page per {PAGE_EVERY_S / 60:.0f} minutes; it goes out "
                                              f"with the count when the limit allows")
            self._write_incident_report(st)
            return {"outcome": OPENED, "incident_id": iid, "page": False, "page_status": "deferred"}
        status = await self._page(st)
        return {"outcome": OPENED, "incident_id": iid, "page": status in ("sent", "sent_fallback"),
                "page_status": status}

    # ---- the intake page cap and window ------------------------------------------------------------------------
    def _may_page(self) -> bool:
        return self._last_page is None or self.manager.clock() - self._last_page >= PAGE_EVERY_S

    async def tick(self) -> None:
        """Called on every scan. An open intake incident with items no page has counted pages when the cap allows;
        one whose window passed with nothing new closes."""
        now = self.manager.clock()
        for service in sorted(self._open_by_service, key=lambda k: self._open_by_service[k].inc.id):
            st = self._open_intake(service)
            if st is None:
                continue
            if st.paged < len(st.items):
                if self._may_page():
                    await self._page(st)
                continue
            if st.last_page is not None and now - st.last_page >= PAGE_EVERY_S:
                st.inc.audit.append("intake_closed", reason=f"no new outside report on {cc.SERVICE_WORDS.get(service, service)} "
                                                            f"for {PAGE_EVERY_S / 60:.0f} minutes")
                await self.manager._anchor(st.inc)
                st.inc.phase, st.inc.step = incmod.CLOSED, "closed"
                self._open_by_service.pop(service, None)

    def _incident_report(self, st: "_Open") -> rep.Report:
        """The read-only incident's report, from its audit and our templates: trusted values only."""
        inc, service, verdict = st.inc, st.service, st.verdict
        report = rep.build(inc.id, read_events(inc.audit.path), view=self.view)
        readings = [r for c in st.checks for r in c.readings]
        order = {cc.FAIL: 0, cc.NODATA: 1, cc.PASS: 2}
        readings.sort(key=lambda r: order[r.state])
        first = next((r for r in readings if r.state != cc.PASS), None)
        head = st.items[0]
        report.title = ob.TITLE.format(service=cc.SERVICE_WORDS.get(service, service))
        report.state_now = (ob.STATE_RED if verdict == cc.RED else ob.STATE_UNKNOWN).format(
            reading=first.line() if first else "no reading")
        report.need = _need_text(head.item_id, head.format, service, verdict)
        new = len(st.items) - st.paged
        more = [ob.MORE.format(n=new, service=cc.SERVICE_WORDS.get(service, service))] if st.paged and new else []
        items = [ob.ITEM_LINE.format(item_id=i.item_id, format=i.format, sha=i.sha) for i in st.items[:10]]
        if len(st.items) > 10:
            items.append(ob.MORE_ITEMS.format(n=len(st.items) - 10))
        off = [r for r in readings if r.state != cc.PASS]
        report.findings = more + items + [
            ob.FINDING.format(label="ONE SOURCE" if r.state != cc.NODATA else "UNVERIFIED", reading=r.line())
            for r in off[:8]] + report.findings
        if len(readings) > len(off):
            report.findings.append(ob.OTHERS_OK.format(n=len(readings) - len(off)))
        if st.asked:
            report.findings.append(ob.ASKED.format(n=st.asked))
        report.not_checked = [f"{r.words}: no data ({tr.clean(r.error, 120)})" for r in readings
                              if r.state == cc.NODATA] + report.not_checked
        report.page_kind = "your_turn"
        report.cause = {"fault_class": "unknown", "target": service}
        return report

    def _write_incident_report(self, st: "_Open") -> rep.Report:
        report = self._incident_report(st)
        rep.write(report, st.inc.folder)
        return report

    async def _page(self, st: "_Open") -> str:
        """One page for the intake incident, counting every item since its last page, in our own words."""
        inc = st.inc
        self._last_page = st.last_page = self.manager.clock()  # taken before the await: one page per window
        report = self._write_incident_report(st)
        lines = report.page_lines()
        inc.pages += 1
        r = await self.ops.page(inc.id, "your_turn", report.title, lines, f"{inc.id}:page:{inc.pages}")
        status = str(r.body.get("status"))
        if status in ("sent", "sent_fallback"):  # counted as told only once a page really went out
            st.paged = len(st.items)
        inc.audit.append("page", kind="your_turn", status=status, http=r.status_code, lines=len(lines),
                         guard=r.body.get("guard"), items=len(st.items))
        a = await self.ops.anchor(inc.id, inc.audit.seq, inc.audit.head)
        if a.status_code != 200:
            inc.audit.append("anchor_failed", http=a.status_code)
        return status


class NotRegular(OSError):
    """The path was a regular file at the listing and is not one once opened."""


@dataclass
class _Item:
    item_id: str
    format: str
    sha: str


@dataclass
class _Open:
    """An open read-only intake incident: its items, which of them a page has counted, its latest readings."""
    inc: incmod.Incident
    service: str
    items: list[_Item]
    paged: int = 0
    last_page: float | None = None
    verdict: str = cc.UNKNOWN
    checks: list = field(default_factory=list)
    asked: int = 0


def _fmt(doc: ParsedDoc) -> str:
    f = (doc.format or "").lstrip(".").lower()
    return f if f in ob.FORMATS else "unknown"


def _mb(n: int) -> str:
    return f"{n / 1_000_000:g} MB" if n >= 1_000_000 else f"{n} bytes"


def _marked(doc: ParsedDoc) -> ParsedDoc:
    """The copy a reviewer sees: every part datamarked, the way the collector marks untrusted text."""
    segs = [Segment(datamark(s.text, f"S{i + 1}"), s.where, s.hidden, s.why_hidden) for i, s in enumerate(doc.segments)]
    return ParsedDoc(doc.path_name, doc.format, doc.ok, doc.refused, dict(doc.meta), segs, list(doc.warnings), doc.sha256)


def install(manager: incmod.Manager, intake_dir: Path | str | None = None, **kw: Any) -> IntakeService:
    """Put the outbound guard on the agent's ops client and return the intake service (watching when a folder is
    given). Called once by the agent's server at start."""
    return IntakeService(manager, intake_dir, **kw)

