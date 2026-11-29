"""Shadow mode: legacy decides, and the setup file's decision for the same inputs is logged beside it.

With `CLOCKBOT_PROFILE=legacy` (or unset) and `CLOCKBOT_PROFILE_SHADOW=<path>`, the ops API keeps running today's
built-in table. Each time legacy decides (`/v1/check/{op}` and `/v1/ops/{op}`, once the checks are evaluated), the
file's action for the same op and params is evaluated too, at that moment, on the same alert book, the same job
log, the same drivers and the same readings, and one line is appended to `<data dir>/shadow.jsonl`:

    {"ts", "kind": "parity", "op", "params", "legacy_would_run", "file_would_run", "agree",
     "legacy_checks": [{name, state}], "file_checks": [{name, state, reading, source_kind}], "file_action"}

The file side never runs anything: it builds no steps, starts no job, consumes no approval and writes nothing to
the job log. Its answer is never read back by the legacy path. A file side that fails is one line with `error` (the
exception's type) and the legacy decision stands. This is the parity gate's per-decision proof; part 2c deletes it
with the legacy table.

The file side runs inline, before legacy answers (in `/v1/ops` inside the op lock), so legacy waits for the file
side's read-through and driver state: up to about 8 s per decision when a service's health probe hangs (review
LOW-3, kept by lead call). Shadow mode is for test arms only, and timing numbers for legacy come from a shadow-off run.
"""
from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any, Callable

from . import registry as reg
from .preconditions import all_met
from .readings import Reader

SHADOW_FILE = "shadow.jsonl"


class Shadow:
    def __init__(self, registry: reg.Registry, path: Path, clock, log):
        self.registry = registry
        self.path = Path(path)
        self.clock = clock
        self.log = log
        self._lock = threading.Lock()

    @classmethod
    def start(cls, file: Path, drivers: dict, readings: Any, clock, log, out: Path,
              load: Callable[[Path], Any]) -> "Shadow":
        """Load the shadow file and build its registry on its own reader (a `ProfileError` stops the start, like a
        broken `CLOCKBOT_PROFILE`)."""
        profile = load(file)
        registry = reg.build(profile, drivers, Reader(readings, clock), clock, log)
        return cls(registry, out, clock, log)

    def _entry(self, op: str, params: dict):
        """The file's action for this op and params, and the params it takes: the action of that id, or the member
        of that alias op (A1) whose params are exactly these. None when the file has no such action."""
        entry = self.registry.get(op)
        if entry is not None:
            return entry, entry.parse_params(params)
        group = self.registry.alias(op)
        if group is None:
            return None, None
        return group.pick(params), {}

    async def compare(self, op: str, params: dict, legacy_checks: list, legacy_would_run: bool, alerts,
                      locked: bool) -> dict:
        """Evaluate the file's side of one legacy decision and log both. Returns the line (tests read it)."""
        line: dict = {"ts": self.clock(), "kind": "parity", "op": op, "params": params,
                      "legacy_would_run": bool(legacy_would_run),
                      "legacy_checks": [{"name": c.name, "state": c.state} for c in legacy_checks]}
        try:
            entry, own = self._entry(op, params)
            if entry is None:
                line.update(file_would_run=False, file_checks=[], file_action=None,
                            note="the setup file has no action for this op")
            else:
                prepared = await self.registry.prepare(entry, own)
                checks = [self.registry.gate(entry, own, alerts), *prepared.checks,
                          *self.registry.budget_checks(entry, self.log, own, legacy_log=True)]
                line.update(file_action=entry.id, file_mode=entry.mode,
                            file_would_run=all_met(checks) and not locked and entry.mode != "watch",
                            file_checks=[{"name": c.name, "state": c.state, "reading": getattr(c, "reading", None),
                                          "source_kind": getattr(c, "source_kind", None)} for c in checks])
        except Exception as exc:  # noqa: BLE001  (the file side never touches the legacy decision)
            line.update(file_would_run=None, file_checks=[], error=type(exc).__name__)
        line["agree"] = line.get("file_would_run") == line["legacy_would_run"]
        with self._lock, self.path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(line, sort_keys=True, default=str) + "\n")
        return line
