"""Log readings (contract section 5): counts and recent matching lines from a service's logs.

`log_count` counts lines matching the reading's regex in the last 60 s (TRUSTED). `log_text` keeps
the last 5 matching lines, each cut at 300 characters (UNTRUSTED: it is app text, never compared
against a number). Lines come from an injected `LogTail`; the shipped implementation tails
`logs: "file:<abs path>"` services.

Matching runs on pydantic-core's Rust regex engine (linear time, search semantics, no
backtracking), so a pathological pattern cannot stall a line: the engine itself is the guard.
The 50 ms between-line budget stays as a second guard; over budget reads not_checked
("regex too slow"). A pattern the engine refuses (SchemaError) reads not_checked
("bad regex") rather than crashing the poll.
"""
from __future__ import annotations

import functools
import os
import time
from collections import deque
from typing import Protocol

from pydantic_core import SchemaError, SchemaValidator, ValidationError, core_schema

from .value import Value, not_checked, ok

LOG_WINDOW_S = 60.0
REGEX_BUDGET_S = 0.05
LINE_CAP_CHARS = 2000
TEXT_LINES = 5
TEXT_LINE_CHARS = 300


@functools.lru_cache(maxsize=256)
def _compiled(pattern: str) -> SchemaValidator:
    """The pattern as a pydantic-core string validator: the Rust regex engine, compiled once."""
    return SchemaValidator(core_schema.str_schema(pattern=pattern, regex_engine="rust-regex"))


class LogTail(Protocol):
    """Where a service's recent log lines come from. `lines` returns the lines written to the
    service's log since `since` (unix seconds), oldest first; it may be sync or awaitable — the
    caller awaits when `inspect.isawaitable`."""

    def lines(self, service: str, since: float) -> list[str]: ...


def match_lines(pattern: str, lines: list[str],
                budget_s: float = REGEX_BUDGET_S) -> tuple[list[str], str | None]:
    """(matching lines, why). `why` is None when the whole batch was searched; "bad regex" or
    "regex too slow" otherwise, and the caller must answer not_checked."""
    try:
        rx = _compiled(pattern)
    except (SchemaError, ValueError):
        return [], "bad regex"
    started = time.monotonic()
    found: list[str] = []
    for line in lines:
        if time.monotonic() - started > budget_s:
            return found, "regex too slow"
        try:
            rx.validate_python(line[:LINE_CAP_CHARS])
        except ValidationError:
            continue
        found.append(line)
    return found, None


def log_count_value(name: str, pattern: str, lines: list[str], now: float,
                    budget_s: float = REGEX_BUDGET_S) -> Value:
    matches, why = match_lines(pattern, lines, budget_s)
    if why is not None:
        return not_checked(name, "log_count", why, now)
    return ok(name, len(matches), "log_count", now)


def log_text_value(name: str, pattern: str, lines: list[str], now: float,
                   budget_s: float = REGEX_BUDGET_S) -> Value:
    matches, why = match_lines(pattern, lines, budget_s)
    if why is not None:
        return not_checked(name, "log_text", why, now)
    return ok(name, [m[:TEXT_LINE_CHARS] for m in matches[-TEXT_LINES:]], "log_text", now)


class FileLogTail:
    """`LogTail` for services with `logs: "file:<abs path>"` in the setup file.

    Keeps a read offset per service and a buffer of recently read lines, each stamped with the
    time it was read. First call: a plain file carries no timestamps, so the offset starts at the
    file's current size — except when the file was written inside the window (mtime newer than
    `since`), where the last 64 KB are read so recent lines are not missed and a few older lines
    can ride along. Later calls answer exactly the lines appended since the previous call, stamped
    with the time they were read: a line is dropped only once its read time falls out of the
    keep window, never before it was returned. A shrunk file (truncation or rotation) is reread
    from the start.
    """

    READ_MAX_BYTES = 64 * 1024
    KEEP_S = 900.0
    MAX_LINES = 2000

    def __init__(self, paths: dict[str, str], clock=time.time):
        self.paths = dict(paths)
        self.clock = clock
        self._offsets: dict[str, int] = {}
        self._recent: dict[str, deque[tuple[float, str]]] = {}

    @classmethod
    def from_profile(cls, profile, clock=time.time) -> "FileLogTail":
        paths = {}
        for sid, svc in profile.services.items():
            logs = svc.logs
            if isinstance(logs, str) and logs.startswith("file:"):
                paths[sid] = logs[len("file:"):]
        return cls(paths, clock=clock)

    def lines(self, service: str, since: float) -> list[str]:
        now = self.clock()
        recent = self._recent.setdefault(service, deque())
        self._trim(service, now)
        self._read_new(service, since, now)
        return [line for at, line in recent if at >= since]

    def _trim(self, service: str, now: float) -> None:
        recent = self._recent[service]
        while recent and recent[0][0] < now - self.KEEP_S:
            recent.popleft()
        while len(recent) > self.MAX_LINES:
            recent.popleft()

    def _read_new(self, service: str, since: float, now: float) -> None:
        path = self.paths.get(service)
        if path is None:
            return
        try:
            size = os.path.getsize(path)
        except OSError:
            return
        offset = self._offsets.get(service)
        if offset is None:
            self._offsets[service] = size
            try:
                mtime = os.path.getmtime(path)
            except OSError:
                return
            if mtime < since:
                return
            read_from = max(0, size - self.READ_MAX_BYTES)
        else:
            if size < offset:
                offset = 0  # truncated or rotated: start over
            if size == offset:
                return
            read_from = max(offset, size - self.READ_MAX_BYTES)
        try:
            with open(path, "rb") as f:
                f.seek(read_from)
                data = f.read()
        except OSError:
            return
        self._offsets[service] = size
        recent = self._recent.setdefault(service, deque())
        for line in data.decode("utf-8", "replace").splitlines():
            recent.append((now, line))
