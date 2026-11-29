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
import re
import time
from datetime import datetime, timezone
from collections import deque
from typing import Protocol

from pydantic_core import SchemaError, SchemaValidator, ValidationError, core_schema

from clockbot.drivers import logshape

from .runtime import SourceBusy, run_sync
from .value import Value, not_checked, ok

LOG_WINDOW_S = 60.0
LOG_READ_TIMEOUT_S = 2.0  # `alines`: one deadline for the file read, on the readings pool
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


class LogSourceMissing(Exception):
    """The service has no `file:` log path, or the file cannot be stated or opened."""


class LogBusy(SourceBusy):
    """The log file's previous read is still running (a hung mount); no new one was started."""


class LogIncomplete(Exception):
    """Lines inside the requested window were not seen: the tail started too late, a read
    skipped bytes, or the line cap dropped the oldest. The caller must answer not_checked."""


class FileLogTail:
    """`LogTail` for services with `logs: "file:<abs path>"` in the setup file.

    A plain file carries no timestamps, so honesty comes from what the tail has actually seen.
    The first call only records the file's size and the time the tail started watching — it reads
    nothing, and `lines` raises `LogIncomplete` while the requested window reaches back before
    that start: counting lines the tail never saw would invent a number. From then on every call
    reads exactly what was appended since the last one (only whole lines: a line still being
    written waits for its newline), each line stamped with its read time; a line is dropped only
    once its read time falls out of the keep window. Any skip — a read that had to start past the
    offset (over the 1 MiB read cap, and the bytes are not read at all), or a trim that dropped a
    line inside the cap of 10,000 — is remembered, and `lines` raises `LogIncomplete` while that
    skip time is still inside the window. The clock stepping back restarts the warm-up: stamps
    from the old clock mean nothing against the new one. A shrunk file (truncation or rotation) is
    reread from its start, but only the last 1 MiB of it: a shrunk file still over the cap is
    never read whole, the skip is recorded and `lines` raises `LogIncomplete` for the window. A
    service without a `file:` path, or a file that cannot be stated or opened, raises
    `LogSourceMissing`. The caller (`_log_value`) turns every raise into a not_checked value
    naming the exception, so silence never reads as "no errors".
    """

    READ_MAX_BYTES = 1024 * 1024
    KEEP_S = 900.0
    MAX_LINES = 10000

    def __init__(self, paths: dict[str, str], clock=time.time):
        self.paths = dict(paths)
        self.clock = clock
        self._offsets: dict[str, int] = {}
        self._started: dict[str, float] = {}   # when the tail began watching each file
        self._lost_at: dict[str, float] = {}   # when lines were last skipped inside the window
        self._recent: dict[str, deque[tuple[float, str]]] = {}
        self._last_now: dict[str, float] = {}  # the clock at each file's previous call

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
        if service not in self.paths:
            raise LogSourceMissing(f"{service} has no file log")
        if now < self._last_now.get(service, now):
            # The clock stepped back: every stamp kept so far belongs to a clock that no longer
            # applies (lines would count as "in the window" from the future). Watch afresh.
            self._recent.pop(service, None)
            self._lost_at.pop(service, None)
            self._started[service] = now
        self._last_now[service] = now
        self._read_new(service, now)
        # Trim after the read, so a burst read this call is capped this call: the drop is
        # recorded in `_lost_at` now, not on some later call that may never come.
        self._trim(service, now)
        if self._started.get(service, now) > since:
            raise LogIncomplete("the tail has not watched the whole window yet")
        if self._lost_at.get(service, -1.0) >= since:
            raise LogIncomplete("lines inside the window were skipped")
        return [line for at, line in self._recent[service] if at >= since]

    async def alines(self, service: str, since: float) -> list[str]:
        """`lines`, run on the readings pool under `LOG_READ_TIMEOUT_S` so a slow or hung disk
        never stalls the event loop. While a read of this file is still running a new call raises
        `LogBusy`, and past the deadline `TimeoutError`; the caller turns either into not_checked."""
        try:
            return await run_sync(("log", id(self), service), self.lines, service, since,
                                  timeout_s=LOG_READ_TIMEOUT_S)
        except SourceBusy:
            raise LogBusy(service) from None

    def _trim(self, service: str, now: float) -> None:
        recent = self._recent.setdefault(service, deque())
        while recent and recent[0][0] < now - self.KEEP_S:
            recent.popleft()
        while len(recent) > self.MAX_LINES:
            lost = recent.popleft()
            self._lost_at[service] = max(self._lost_at.get(service, -1.0), lost[0])

    def _read_new(self, service: str, now: float) -> None:
        path = self.paths[service]
        try:
            size = os.path.getsize(path)
        except OSError as exc:
            raise LogSourceMissing(type(exc).__name__) from None
        offset = self._offsets.get(service)
        if offset is None:
            # First sight of this file: only start watching, read nothing.
            self._offsets[service] = size
            self._started[service] = now
            return
        if size < offset:
            offset = 0  # truncated or rotated: start over
        if size == offset:
            return
        read_from = max(offset, size - self.READ_MAX_BYTES)
        skipped = read_from > offset
        if skipped:
            self._lost_at[service] = now  # bytes were skipped; a window covering them is a guess
        try:
            with open(path, "rb") as f:
                f.seek(read_from)
                data = f.read(size - read_from)  # never past the size the offset will record
        except OSError as exc:
            raise LogSourceMissing(type(exc).__name__) from None
        # Whole lines only: bytes after the last newline are a line still being written, left for
        # the next call. A full read with no newline at all is one line longer than the cap, which
        # can never finish inside a read: take it and say the window is not whole.
        cut = data.rfind(b"\n") + 1
        if cut == 0 and len(data) >= self.READ_MAX_BYTES:
            cut = len(data)
            self._lost_at[service] = now
        self._offsets[service] = read_from + cut
        data = data[:cut]
        recent = self._recent.setdefault(service, deque())
        for line in data.decode("utf-8", "replace").splitlines():
            recent.append((now, line))


_STAMP = re.compile(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.(\d+))?(Z|[+-]\d\d:\d\d) ")


def _line_time(line: str) -> float | None:
    """The RFC 3339 time a driver puts in front of a log line (Docker's `timestamps=1`, the journal's own stamp), as unix
    seconds, or None when the line has none."""
    m = _STAMP.match(line)
    if not m:
        return None
    base, frac, tz = m.groups()
    try:
        dt = datetime.fromisoformat(f"{base}.{(frac or '0')[:6].ljust(6, '0')}{'+00:00' if tz == 'Z' else tz}")
        return dt.astimezone(timezone.utc).timestamp()
    except (ValueError, OverflowError, OSError):
        return None


class DriverLogTail:
    """`LogTail` for services with `logs: "docker"` or `logs: "systemd"`: the driver is asked for the window each time.

    `sources` maps a service id to (driver, profile Service). The driver's `logs_window` does the read: Docker with
    `since=<unix>`, systemd with `--since=@<unix>`, the container or unit taken from the setup file and never from the
    caller. The same honesty as `FileLogTail`: a window that did not fit the caps (1 MiB, 10,000 lines) raises
    `LogIncomplete` (older lines inside the window were dropped, so a count would be a guess); a source that cannot be read
    (no container, a refused or failed read, a journal this user cannot read) raises `LogSourceMissing`; a service with no
    source raises `LogSourceMissing`. The caller turns every raise into a not_checked value, so silence never reads as
    "no errors". Lines come back masked and capped by the driver."""

    MAX_LINES = logshape.WINDOW_MAX_LINES
    MAX_BYTES = logshape.WINDOW_MAX_BYTES

    def __init__(self, sources: dict, clock=time.time):
        self.sources = dict(sources)
        self.clock = clock

    async def lines(self, service: str, since: float) -> list[str]:
        from clockbot.drivers.base import DriverError   # drivers import the ops API; the readings layer must not need them to load
        src = self.sources.get(service)
        if src is None:
            raise LogSourceMissing(f"{service} has no docker or systemd log source")
        driver, svc = src
        try:
            # one more than the cap: when it comes back full, older lines inside the window were left out
            found, cut = await driver.logs_window(svc, tail=self.MAX_LINES + 1, max_lines=self.MAX_LINES,
                                                  since=since, max_bytes=self.MAX_BYTES)
        except DriverError as exc:
            raise LogSourceMissing(str(exc)) from None
        if cut:
            raise LogIncomplete("lines inside the window did not fit the read cap")
        out = []
        for line in found:
            at = _line_time(line)
            if at is None or at >= since:
                out.append(line)
        return out

    alines = lines


class RoutedLogTail:
    """One `LogTail` for a whole profile: each service goes to the tail that reads its `logs:` source."""

    def __init__(self, kinds: dict[str, str], why: dict[str, str], file_tail: FileLogTail, driver_tail: DriverLogTail):
        self.kinds, self.why = dict(kinds), dict(why)
        self.file_tail, self.driver_tail = file_tail, driver_tail

    async def lines(self, service: str, since: float) -> list[str]:
        kind = self.kinds.get(service)
        if kind == "file":
            return await self.file_tail.alines(service, since)   # on the readings pool, under its own deadline
        if kind in ("docker", "systemd"):
            return await self.driver_tail.lines(service, since)
        raise LogSourceMissing(self.why.get(service, f"{service} has no log source"))

    alines = lines


def log_tail_for(profile, drivers: dict, clock=time.time) -> RoutedLogTail:
    """The `LogTail` for a profile: `file:<path>` services are read from the file, `docker` and `systemd` ones through the
    driver of that kind in `drivers` (a map of kind to driver, e.g. `{"docker": DockerDriver(...)}`), `none` and unset ones
    not at all (reads raise `LogSourceMissing`). A service that says `docker` but whose platform is not docker, or whose
    kind has no driver, is never guessed at: it too raises `LogSourceMissing`, naming why."""
    kinds: dict[str, str] = {}
    why: dict[str, str] = {}
    sources: dict = {}
    for sid, svc in profile.services.items():
        logs = svc.logs
        if isinstance(logs, str) and logs.startswith("file:"):
            kinds[sid] = "file"
        elif logs in ("docker", "systemd"):
            platform = getattr(getattr(svc, "platform", None), "kind", None)
            if platform != logs:
                why[sid] = f"{sid} says `logs: {logs}` but its platform is {platform}"
            elif drivers.get(logs) is None:
                why[sid] = f"no {logs} driver was given to read {sid}'s logs"
            else:
                kinds[sid] = logs
                sources[sid] = (drivers[logs], svc)
        else:
            why[sid] = f"{sid} has no log source (logs: {logs or 'not set'})"
    return RoutedLogTail(kinds, why, FileLogTail.from_profile(profile, clock=clock), DriverLogTail(sources, clock=clock))
