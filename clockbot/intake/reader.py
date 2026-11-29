"""Reading one intake file away from the agent's event loop, with a hard time limit.

Parsing, triage and the outbound guard's taint for an item run in a separate process (spawned, so it shares
nothing with the agent but the bytes it is sent). The agent waits for the answer in a thread, so its event loop
keeps serving alerts, approvals and kills meanwhile. A file that takes longer than the limit (10 s) is not read:
the process is killed and a fresh one starts for the next file, and the item closes as "too slow to read safely".
Where the OS allows it, the process also gets a memory cap.

The process is started once and reused; nothing in it ever acts, sends or writes anything.
"""
from __future__ import annotations

import asyncio
import multiprocessing as mp
import threading
from dataclasses import dataclass
from typing import Any

READ_TIMEOUT_S = 10.0
START_TIMEOUT_S = 60.0      # starting the process (imports) is not counted against a file's time
MEMORY_CAP = 1 << 30        # 1 GiB of address space for the reader process, where the OS supports a cap
TAINT_CHARS = 1_000_000

TOO_SLOW = "too slow to read safely: reading it took longer than {s:g} s, so Clockbot stopped and did not read it"
CRASHED = "the reader stopped on this file ({why}), so Clockbot did not read it"


@dataclass
class Result:
    doc: Any = None             # ParsedDoc (without its text unless asked for: the agent needs only its summary)
    triage: Any = None          # Triage, withheld and capped, when the rules classifier ran in the reader
    taint: Any = None           # outbound.ItemTaint (capped)
    parsed: Any = None          # the "parsed" audit event's data, bounded
    refused: str = ""           # why the file was not read (too slow, reader crashed)


def parsed_summary(doc: Any) -> dict:
    """The "parsed" audit event: bounded, whatever the file holds."""
    from . import outbound as ob
    from . import triage as tr
    hidden = []
    for s in doc.segments:
        if s.hidden:
            hidden.append({"where": tr.clean(s.where, 120), "why": s.why_hidden, "words": len(s.text.split())})
            if len(hidden) >= 100:
                break
    from .textchecks import redact
    return {"format": doc.format, "ok": doc.ok, "refused": tr.clean(doc.refused, 200), "parts": len(doc.segments),
            "hidden": hidden, "warnings": [tr.clean(redact(w), 300) for w in doc.warnings[:60]],
            "attachments": [ob.safe_name(str(a.get("name", "")), 120) for a in doc.meta.get("attachments", [])[:30]
                            if isinstance(a, dict)],
            "links": len(doc.meta.get("links") or [])}


def finish_triage(t: Any) -> Any:
    """Secret-looking values redacted, codes in hostile spans withheld, lists capped: linear, and run in the
    reader. Redaction runs here too, so a reviewer's flag or another classifier's quote is covered as well."""
    from . import triage as tr
    return tr.cap(tr.withhold(tr.redact_triage(t)))


def item_texts(doc: Any, name: str, rel: str) -> list[str]:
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


def read_item(name: str, rel: str, data: bytes, known: dict | None, keep_doc: bool = False) -> Result:
    """Parse the file, triage it with the rules classifier (when `known` is given, what the app view says about the
    app, as plain data: withheld and capped
    here too), sum up what was parsed, and work out what of it the outbound guard must never let out. Every step
    whose cost grows with the file runs here, under the time limit. Pure: runs in the reader process."""
    from dataclasses import replace

    from . import outbound as ob
    from . import triage as tr
    from .parse import parse_bytes
    doc = parse_bytes(name, data)
    t = finish_triage(tr.RulesClassifier(known).classify(doc, data)) if known is not None else None
    light = doc if keep_doc else replace(doc, meta={}, segments=[], warnings=[])
    return Result(light, t, ob.item_taint(item_texts(doc, name, rel)), parsed_summary(doc))


JOBS = {"read": read_item, "finish": lambda t: Result(triage=finish_triage(t))}


def _limit_memory() -> None:
    try:
        import resource
        resource.setrlimit(resource.RLIMIT_AS, (MEMORY_CAP, MEMORY_CAP))
    except Exception:
        pass  # no cap on this OS (Windows): the time limit still holds


def _serve(conn: Any) -> None:
    _limit_memory()
    from . import outbound, parse, triage  # noqa: F401  (imported before "ready", not on a file's time)
    conn.send("ready")
    while True:
        try:
            job = conn.recv()
        except (EOFError, OSError):
            return
        try:
            kind, args = job
            conn.send(("ok", JOBS[kind](*args)))
        except MemoryError:
            conn.send(("error", "out of memory"))
        except Exception as exc:
            conn.send(("error", type(exc).__name__))


class Reader:
    """One reader process, started on first use and replaced after a timeout or a crash."""

    def __init__(self) -> None:
        self._proc: Any = None
        self._conn: Any = None
        self._lock = threading.Lock()

    def start(self) -> None:
        with self._lock:
            self._ensure()

    def _ensure(self) -> None:
        if self._proc is not None and self._proc.is_alive():
            return
        self._stop()
        ctx = mp.get_context("spawn")
        parent, child = ctx.Pipe(duplex=True)
        proc = ctx.Process(target=_serve, args=(child,), daemon=True, name="clockbot-intake-reader")
        proc.start()
        child.close()
        self._proc, self._conn = proc, parent
        if not parent.poll(START_TIMEOUT_S) or parent.recv() != "ready":
            self._stop()
            raise RuntimeError("the intake reader process did not start")

    def _stop(self) -> None:
        if self._proc is not None:
            try:
                self._proc.kill()
                self._proc.join(5)
            except Exception:
                pass
        if self._conn is not None:
            try:
                self._conn.close()
            except Exception:
                pass
        self._proc = self._conn = None

    def call(self, job: tuple, timeout_s: float) -> Result:
        """Blocking: send one file, wait at most `timeout_s` for its answer. Run it in a thread."""
        with self._lock:
            try:
                self._ensure()
                self._conn.send(job)
                if not self._conn.poll(timeout_s):
                    self._stop()  # killed mid-file: the next file gets a fresh process
                    return Result(refused=TOO_SLOW.format(s=timeout_s))
                status, value = self._conn.recv()
            except (EOFError, OSError, RuntimeError) as exc:
                self._stop()
                return Result(refused=CRASHED.format(why=type(exc).__name__))
        if status != "ok":
            return Result(refused=CRASHED.format(why=str(value)[:60]))
        return value

    async def read(self, name: str, rel: str, data: bytes, known: dict | None,
                   timeout_s: float = READ_TIMEOUT_S, keep_doc: bool = False) -> Result:
        return await asyncio.to_thread(self.call, ("read", (name, rel, data, known, keep_doc)), timeout_s)

    async def finish(self, triage: Any, timeout_s: float = READ_TIMEOUT_S) -> Result:
        """Withhold and cap a triage made outside the reader (a review added flags, or another classifier)."""
        return await asyncio.to_thread(self.call, ("finish", (triage,)), timeout_s)


READER = Reader()  # one per agent process
