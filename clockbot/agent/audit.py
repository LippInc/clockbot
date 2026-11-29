"""The audit log: one append-only JSONL file per incident, each event chained to the one before.

Every event carries `prev` (the hash of the previous event) and `hash` (sha256 of the event's own
canonical JSON without the hash). `verify` recomputes the chain and names the first bad line, so an
edited, deleted, reordered or inserted line is caught. Truncation at the end is caught by comparing
with the head hashes the agent anchors in the ops API, a volume the agent cannot write.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

GENESIS = "0" * 64
SECRET_KEYS = re.compile(r"(api[_-]?key|token|secret|password|authorization|x-agent-key|x-approval-token)", re.I)
SECRET_VALUES = [re.compile(r"sk-ant-[A-Za-z0-9_\-]{8,}")]
REDACTED = "[redacted]"


def canonical(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str).encode("utf-8")


def event_hash(event: dict) -> str:
    body = {k: v for k, v in event.items() if k != "hash"}
    return hashlib.sha256(canonical(body)).hexdigest()


def redact(value: Any, extra: tuple[str, ...] = ()) -> Any:
    """Remove secrets before anything is written: by key name, by known key shapes, by exact value."""
    if isinstance(value, dict):
        return {k: (REDACTED if SECRET_KEYS.search(str(k)) and v not in (None, "", [], {}) else redact(v, extra))
                for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [redact(v, extra) for v in value]
    if isinstance(value, str):
        out = value
        for pat in SECRET_VALUES:
            out = pat.sub(REDACTED, out)
        for secret in extra:
            if secret and len(secret) >= 8:
                out = out.replace(secret, REDACTED)
        return out
    return value


class AuditLog:
    """Single writer per incident. Appends are flushed and fsynced before append() returns."""

    def __init__(self, path: Path, clock: Callable[[], float] = time.time, secrets: tuple[str, ...] = ()):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.clock = clock
        self.secrets = tuple(s for s in secrets if s)
        self._lock = threading.Lock()
        self.seq = -1
        self.head = GENESIS
        self.listeners: list[Callable[[dict], None]] = []
        if self.path.exists():
            result = verify(self.path)
            if not result.ok:
                raise ValueError(f"refusing to append to a broken audit log: {result.reason}")
            if result.events:
                self.seq = result.events[-1]["seq"]
                self.head = result.events[-1]["hash"]

    def append(self, type_: str, **data: Any) -> dict:
        with self._lock:
            event = {"seq": self.seq + 1, "ts": round(self.clock(), 6), "type": type_,
                     "data": redact(data, self.secrets), "prev": self.head}
            event["hash"] = event_hash(event)
            line = canonical(event).decode("utf-8") + "\n"
            with open(self.path, "a", encoding="utf-8", newline="\n") as fh:
                fh.write(line)
                fh.flush()
                os.fsync(fh.fileno())
            self.seq, self.head = event["seq"], event["hash"]
        for listener in list(self.listeners):
            try:
                listener(event)
            except Exception:  # a broken listener (the dashboard stream) never stops the incident
                pass
        return event


@dataclass
class VerifyResult:
    ok: bool
    events: list[dict] = field(default_factory=list)
    bad_line: int | None = None  # 1-based line number of the first bad line
    reason: str = ""


def verify(path: Path, anchors: list[dict] | None = None) -> VerifyResult:
    """Check the whole chain. With anchors (seq + hash pairs kept outside the agent), also catch truncation."""
    path = Path(path)
    if not path.exists():
        return VerifyResult(False, reason=f"{path.name} does not exist")
    events: list[dict] = []
    prev = GENESIS
    with open(path, "r", encoding="utf-8", newline="") as fh:
        lines = fh.read().split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    for i, line in enumerate(lines, start=1):
        if line.endswith("\r"):  # a Windows copy of the file may have CRLF line endings; they carry no content
            line = line[:-1]
        try:
            ev = json.loads(line)
        except ValueError:
            return VerifyResult(False, events, i, f"line {i} is not valid JSON")
        if not isinstance(ev, dict) or not {"seq", "ts", "type", "data", "prev", "hash"} <= ev.keys():
            return VerifyResult(False, events, i, f"line {i} is missing audit fields")
        if ev["seq"] != i - 1:
            return VerifyResult(False, events, i, f"line {i} has seq {ev['seq']}, expected {i - 1} (a line was removed, added or moved)")
        if ev["prev"] != prev:
            return VerifyResult(False, events, i, f"line {i} does not chain to line {i - 1}")
        if event_hash(ev) != ev["hash"]:
            return VerifyResult(False, events, i, f"line {i} was changed after it was written (hash mismatch)")
        if canonical(ev).decode("utf-8") != line:
            return VerifyResult(False, events, i, f"line {i} is not in canonical form")
        events.append(ev)
        prev = ev["hash"]
    for a in anchors or []:
        seq, h = a.get("seq"), a.get("hash")
        if not isinstance(seq, int) or seq >= len(events):
            return VerifyResult(False, events, None, f"anchored event {seq} is missing: the log was cut short")
        if events[seq]["hash"] != h:
            return VerifyResult(False, events, seq + 1, f"line {seq + 1} does not match its anchor")
    return VerifyResult(True, events)


def read_events(path: Path) -> list[dict]:
    with open(path, "r", encoding="utf-8") as fh:
        return [json.loads(line) for line in fh if line.strip()]
