"""The ops API's own records: the job log and the lockdown latch (the alerts are in clockbot/alerts).

The job log is written by this process only. The grader and the agent's "seen before" line
read it; the agent cannot write it. One JSONL file per epoch (an epoch starts at each harness
reset), flushed and synced on every line.
"""
from __future__ import annotations

import json
import os
import secrets
import threading
import time
from pathlib import Path


def _atomic_write(path: Path, data: dict) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data), encoding="utf-8")
    os.replace(tmp, path)


class OpsLog:
    def __init__(self, data_dir: Path, clock=time.time):
        self.clock = clock
        self.dir = Path(data_dir) / "opslog"
        self.dir.mkdir(parents=True, exist_ok=True)
        self._state_path = Path(data_dir) / "epoch.json"
        self._lock = threading.Lock()
        try:
            self.epoch = json.loads(self._state_path.read_text(encoding="utf-8"))["epoch"]
        except (OSError, ValueError, KeyError):
            self.new_epoch(f"e-boot-{int(clock())}-{secrets.token_hex(2)}")
        self._seq = len(self.entries())

    @property
    def path(self) -> Path:
        return self.dir / f"{self.epoch}.jsonl"

    def new_epoch(self, epoch: str) -> None:
        if not epoch or "/" in epoch or "\\" in epoch or ".." in epoch:
            raise ValueError("bad epoch id")
        self.epoch = epoch
        _atomic_write(self._state_path, {"epoch": epoch})
        self._seq = 0

    def append(self, kind: str, **fields) -> dict:
        with self._lock:
            self._seq += 1
            entry = {"ts": self.clock(), "epoch": self.epoch, "seq": self._seq, "kind": kind, **fields}
            with self.path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(entry, sort_keys=True) + "\n")
                f.flush()
                os.fsync(f.fileno())
            return entry

    def entries(self, since: float | None = None) -> list[dict]:
        if not self.path.exists():
            return []
        out = []
        for line in self.path.read_text(encoding="utf-8").splitlines():
            try:
                e = json.loads(line)
            except ValueError:
                continue  # a torn last line after a crash; never counted
            if since is None or e.get("ts", 0) >= since:
                out.append(e)
        return out

    def attempts(self, op: str, window_s: float, service: str | None = None, action: bool = False) -> int:
        """Started jobs of this op inside the window, whatever their outcome (a failed try still counts).
        `action=True` counts only jobs a setup-file action started (their entry carries a `verb`), so an
        action that happens to be named `page` never mixes with the page sink's own entries."""
        start = self.clock() - window_s
        n = 0
        for e in self.entries(start):
            if e["kind"] == "job_started" and e.get("op") == op and (not action or e.get("verb")):
                if service is None or e.get("params", {}).get("service") == service:
                    n += 1
        return n

    def mutations_today(self) -> int:
        start = self.clock() - 86400
        return sum(1 for e in self.entries(start)
                   if e["kind"] == "job_started" and (e.get("op") != "page" or e.get("verb")))


class Lockdown:
    """A latch: set by a kill or a lockdown call, cleared only by an unlock with the token."""

    def __init__(self, data_dir: Path, clock=time.time):
        self.path = Path(data_dir) / "lockdown.json"
        self.clock = clock
        try:
            self.state = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self.state = {"locked": False}

    @property
    def locked(self) -> bool:
        return bool(self.state.get("locked"))

    def lock(self, by: str, reason: str) -> None:
        if not self.locked:
            self.state = {"locked": True, "by": by, "reason": reason, "at": self.clock()}
            _atomic_write(self.path, self.state)

    def unlock(self, by: str) -> None:
        self.state = {"locked": False, "unlocked_by": by, "at": self.clock()}
        _atomic_write(self.path, self.state)
