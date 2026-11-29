"""The readings source (contract section 5): `read(name)`, `tick(now)`, `run(stop_event)`.

`read` answers from the rings and does no I/O — alert evaluation and the ops API can call it any
number of times without touching the app; the newest sample wins, at most 30 s old, else
not_checked ("stale" / "no samples").

`tick(now)` is one poll of everything at once: every service's probe and driver state (two
sources, run side by side), every declared reading, disk and kit disk, and the agent control
(a TCP connect), all under one whole-tick deadline of `deadline_s` (9 s: a source still running
at the deadline is cancelled and reads not_checked, why `timeout`). Then the blind verdict
(`blind.judge`) runs on what came back; a blind tick stores every probed service's `up` and
`latency_s`, and every declared probe that failed to connect, as not_checked, why `watcher_blind`,
and `clockbot.blind` reads 1 (else 0). Then the samples are stored, stamped with the tick time, and
last each tick hook runs with that time. A source that raises is stored as not_checked with the
exception's name, so one broken source never stops a tick.

`run` ticks on a fixed grid, one tick every `poll_s` from the first: the next tick is due a whole
period after the last one was due, never a period after it finished, so the cadence does not
drift. A tick that overruns skips the grid times it passed; they are never queued.

The blocking calls (a disk stat, a log file read, a sync driver's `state()`) run on the
readings package's own pool, one call in flight per source (`runtime.run_sync`): a call that
has not returned by the next tick reads not_checked, why `busy`, and past its deadline `timeout`.
They never use the loop's default executor, which the probes' name lookups share. Probes, the
agent control and kit disks are sockets on the loop.

`refresh(names, now)` is the read-through: it reads the named readings fresh, applies the blind
rewrite when the last tick was blind, and stores the samples so `held` sees them. `count`,
`value_at` and `tick_times` ignore them: they speak only of ticks. (A sync driver's `state()`
admits one call at a time: a `refresh` that overlaps a tick's own read of the same driver reads
`busy` on one side. Every shipped driver is async, so this touches third-party sync drivers only.)
"""
from __future__ import annotations

import asyncio
import inspect
import logging
import time
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass

from clockbot.profile.schema import DISK_READING_RE, SERVICE_READINGS

from .blind import CONNECT_CAUSES, judge
from .host import (declared_disk_paths, disk_reading_async, disk_reading_name, kit_disk_paths,
                   kit_disk_reading)
from .logs import LOG_WINDOW_S, FileLogTail, LogBusy, log_count_value, log_text_value
from .promql import PromqlQueries
from .probe import _split, probe_body, probe_health, probe_reading
from .ring import _OPS, POLL_S, RING_KEEP_S, Rings, TickLog
from .runtime import RUNTIME_KEYS, runtime_readings
from .writable import writable_reading_async
from .value import OK, Value, not_checked, ok

READ_MAX_AGE_S = 30.0
# Map 1.7 "Poll deadline 9 s" (the lead's H2 answer): one deadline for the whole tick, 1 s of room
# in the 10 s tick. The health probe (8 s, probe.py) and the driver state (5 s, runtime.py) each
# fit inside it because they run side by side, not one after the other.
TICK_DEADLINE_S = 9.0
# Map 1.6 (b1): the agent control, a TCP connect to the agent's health address, fails when it does
# not connect within 3 s.
CONTROL_TIMEOUT_S = 3.0
# The cancelled sources get this long to end after the deadline. A source that honours its
# cancellation ends in the same loop turn, so this costs nothing; it only bounds a source that
# swallows the cancellation (that one is left to finish on its own).
CANCEL_GRACE_S = 0.1
# Map 1.8: a tick's poll ends by 9 s and "the rule runs right after", inside the 1 s of room the
# 10 s period leaves. Hooks are never cancelled (a rule stopped half way is worse than a late
# one); one that takes longer than that is logged.
HOOK_WARN_S = 1.0
# `run()` stamps ticks on a grid and re-anchors it to the wall clock when the wall clock has moved
# this far against the loop's own clock since the anchor: a step (NTP, a resume), not jitter (which
# is milliseconds) and not a late tick (the loop's clock moves with it). It must stay small: the
# grid then trails the wall clock by at most this much, and `refresh()` stamps with the wall clock,
# so a read-through during a poll arrives at most `deadline_s + REANCHOR_S` ahead of the tick's own
# samples (the rings' late-arrival tolerance).
REANCHOR_S = 1.0
BLIND_READING = "clockbot.blind"  # map 1.6: 1 on a blind tick, else 0
BLIND_WHY = "watcher_blind"       # map 1.6: why the rewritten samples read not_checked
TIMEOUT_WHY = "timeout"           # why a source past the deadline reads not_checked
BUSY_WHY = "busy"                 # why a log read still in flight from an earlier tick reads

# `<service>.<name>` readings `read()` answers: the file's built-ins, and the three the hold-offs
# read (`acting`, `asleep`, `release_at`), which a setup file cannot name.
_SERVICE_NAMES = frozenset(SERVICE_READINGS) | frozenset(RUNTIME_KEYS)

log = logging.getLogger(__name__)

# Swapped in tests for a control connect that never finishes.
_open_connection = asyncio.open_connection


def _ring_keep_s(profile, poll_s: float) -> float:
    """The ring keeps at least 15 minutes, or the profile's longest `for_s` (over `impact` and
    every action's `when`) plus two poll periods — a `held` window must stay provable."""
    conds = list(getattr(profile, "impact", None) or [])
    for action in (getattr(profile, "actions", None) or {}).values():
        conds.extend(getattr(action, "when", None) or [])
    largest = max((c.for_s for c in conds), default=0)
    return max(RING_KEEP_S, largest + 2 * poll_s)


@dataclass
class _Unit:
    """One source of a tick: `run` answers its values; `names` and `source` say what it reads
    not_checked as when it raises or runs past the deadline. `static` is an answer that needs no
    I/O (a skipped probe, a service with no health url)."""

    names: list[str]
    source: str
    run: Callable[[], Awaitable[list]] | None = None
    static: list | None = None


def _consume(task: asyncio.Task) -> None:
    """Done-callback for a cancelled source: read its outcome so nothing is logged as unseen."""
    if not task.cancelled():
        task.exception()


def _host_port(url: str) -> tuple[str, int | None] | None:
    """(host with one trailing dot stripped, effective port) or None when the URL has no host."""
    u, host, port = _split(url)
    if u is None or not host:
        return None
    host = host.removesuffix(".")
    if not host:
        return None
    if port is None:
        scheme = (u.scheme or "").lower()
        if scheme == "https":
            port = 443
        elif scheme == "http":
            port = 80
    return host, port


class ReadingsSource:
    def __init__(self, profile, drivers, http, clock=time.time, poll_s=POLL_S,
                 deadline_s=TICK_DEADLINE_S, control=None, log_tail=None):
        if not poll_s > 0:
            raise ValueError(f"poll_s must be above 0 seconds, not {poll_s!r}")
        if not deadline_s > 0:
            raise ValueError(f"deadline_s must be above 0 seconds, not {deadline_s!r}")
        if control is not None and not (
                isinstance(control, tuple) and len(control) == 3 and control[0] == "tcp"
                and isinstance(control[1], str) and control[1]
                and isinstance(control[2], int) and not isinstance(control[2], bool)
                and 0 < control[2] < 65536):
            raise ValueError(
                f"control must be None or (\"tcp\", host, port) with a port from 1 to 65535, "
                f"not {control!r}")
        self.profile = profile
        self.drivers = drivers or {}
        self.http = http
        self.clock = clock
        self.poll_s = poll_s
        self.deadline_s = deadline_s
        self.control = control
        keep_s = _ring_keep_s(profile, poll_s)
        # A tick's samples are stored when its poll ends, stamped with its start: a read-through
        # sample taken meanwhile is newer by up to the deadline and must not wipe the series.
        self.rings = Rings(keep_s=keep_s, reorder_s=deadline_s + REANCHOR_S)
        self.ticks = TickLog(keep_s=keep_s, reorder_s=deadline_s + REANCHOR_S)
        self.promql = PromqlQueries(profile, http)
        self.disk_paths = declared_disk_paths(profile)
        self.kit_paths = kit_disk_paths(profile)
        self.log_tail = log_tail if log_tail is not None else FileLogTail.from_profile(profile, clock=clock)
        self._log_locks: dict[str, asyncio.Lock] = {}
        self._hooks: list[Callable] = []
        self._probe_skip: dict[str, str] = {}
        self._blind = False

    # ---- reading --------------------------------------------------------------------------

    def read(self, name: str) -> Value:
        """The latest ring value for `name`, at most 30 s old. No I/O: everything answers from
        memory."""
        now = self.clock()
        if name == BLIND_READING:
            return self.rings.latest(name, now, READ_MAX_AGE_S)
        m = DISK_READING_RE.fullmatch(name)
        if m:
            if m.group(1) in self.disk_paths or m.group(1) in self.kit_paths:
                return self.rings.latest(name, now, READ_MAX_AGE_S)
            return not_checked(name, "host", "not declared", now)
        if name in self.profile.readings or self._builtin_service(name) is not None:
            return self.rings.latest(name, now, READ_MAX_AGE_S)
        return not_checked(name, "readings", "unknown reading", now)

    def _builtin_service(self, name: str):
        """(service, builtin) when `name` is `<service>.<builtin>` for a built-in reading, else None."""
        svc, sep, builtin = name.partition(".")
        if sep and builtin and svc in self.profile.services and builtin in _SERVICE_NAMES:
            return svc, builtin
        return None

    def held(self, name: str, op: str, value, for_s: float, now: float | None = None) -> str:
        """Did the reading satisfy `op value` over the whole last `for_s` seconds? One of
        MET | NOT_MET | not_checked."""
        return self.rings.held(name, op, value, for_s,
                               self.clock() if now is None else now, poll_s=self.poll_s)

    def count(self, name: str, op: str, value, start: float, end: float) -> tuple[int, int]:
        """`(hits, ticks)` over the ticks stamped in `(start, end]` (map 1.2). `ticks` is the
        number of scheduled ticks there, a skipped one included; `hits` is the number of the
        reading's tick samples that are checked numbers satisfying `op value`. Read-through
        samples never count."""
        if op not in _OPS:
            raise ValueError(f"count: op must be one of {', '.join(_OPS)}, not {op!r}")
        return self.rings.count(name, op, value, start, end), len(self.ticks.times(start, end))

    def value_at(self, name: str, t: float) -> Value | None:
        """The last tick sample stamped at or before `t`, at most `2 * poll_s` older; else None."""
        return self.rings.value_at(name, t, poll_s=self.poll_s)

    def tick_times(self, start: float, end: float) -> list[float]:
        """The scheduled ticks in `(start, end]`, oldest first (a tick an overrun skipped is one)."""
        return self.ticks.times(start, end)

    def add_tick_hook(self, fn: Callable) -> None:
        """Register `fn(now)` (sync or async) to run after every tick's samples are stored, with
        the tick time, in registration order."""
        if not callable(fn):
            raise TypeError(f"add_tick_hook needs a callable, not {type(fn).__name__}")
        self._hooks.append(fn)

    def set_probe_skip(self, skip: Mapping[str, str]) -> None:
        """Replace the set of services whose health probe is not made: `{service id: why}`. A
        skipped service makes no request; its `up` and `latency_s` read not_checked with that why
        (the free-hours guard gives `free_hours`), and it is left out of the blind verdict."""
        if not isinstance(skip, Mapping):
            raise TypeError(f"set_probe_skip needs a mapping of service id to why, "
                            f"not {type(skip).__name__}")
        for sid, why in skip.items():
            if sid not in self.profile.services:
                raise ValueError(f"set_probe_skip: {sid!r} is not a declared service")
            if not isinstance(why, str) or not why:
                raise ValueError(f"set_probe_skip: the why for {sid!r} must be a non-empty "
                                 f"string, not {why!r}")
        self._probe_skip = dict(skip)

    # ---- the tick -------------------------------------------------------------------------

    async def poll_once(self, now: float | None = None) -> None:
        """One tick at `now` (the clock's time when not given): `tick`, kept under its old name."""
        await self.tick(self.clock() if now is None else now)

    async def tick(self, now: float) -> None:
        """Poll everything at once under the whole-tick deadline, judge blindness, store the
        samples stamped `now`, then run each hook with `now`."""
        keys = self._tick_keys()
        results = await self._execute(keys, now)
        skip = dict(self._probe_skip)
        probes, running = {}, {}
        for sid, svc in self.profile.services.items():
            if svc.health and sid not in skip:
                probes[sid] = results[("probe", sid)][0]
            for v in results[("state", sid)]:
                if v.name == f"{sid}.running":
                    running[sid] = v
        control_ok = results[("control",)][0] if self.control is not None else None
        blind = judge(probes, running, control_ok)
        values: list[Value] = []
        for key in keys:
            if key[0] != "control":
                values.extend(results[key])
        if blind:
            values = self._rewrite_blind(values, probed=probes)
        values.append(ok(BLIND_READING, 1 if blind else 0, "runtime", now))
        self._blind = blind
        for v in values:
            self.rings.append(v, tick=True)
        self.ticks.add(now)
        loop = asyncio.get_running_loop()
        hooks_began = loop.time()
        for hook in list(self._hooks):
            try:
                out = hook(now)
                if inspect.isawaitable(out):
                    await out
            except Exception as exc:  # a broken hook never stops the clock
                log.warning("readings tick hook raised %s", type(exc).__name__)
        took = loop.time() - hooks_began
        if took > HOOK_WARN_S:
            log.warning("readings tick hooks took %.1f s (over %.1f s)", took, HOOK_WARN_S)

    async def refresh(self, names: Iterable[str], now: float) -> dict[str, Value]:
        """The read-through: read each named reading fresh (its source's whole answer is stored),
        stamped `now`, with the blind rewrite when the last tick was blind. The samples enter
        `held` and `read`, never `count`, `value_at` or `tick_times`. Returns name to Value; a name
        that is not a reading answers not_checked ("unknown reading") and is not stored."""
        names = list(names)
        keys: list[tuple] = []
        for name in names:
            key = self._unit_key(name)
            if key is not None and key not in keys:
                keys.append(key)
        results = await self._execute(keys, now)
        values = [v for key in keys for v in results[key]]
        if self._blind:
            probed = {sid for sid, svc in self.profile.services.items()
                      if svc.health and sid not in self._probe_skip}
            values = self._rewrite_blind(values, probed=probed)
        for v in values:
            self.rings.append(v)
        by_name = {v.name: v for v in values}
        out: dict[str, Value] = {}
        for name in names:
            if name in by_name:
                out[name] = by_name[name]
            elif name == BLIND_READING:
                out[name] = self.read(name)
            else:
                out[name] = not_checked(name, "readings", "unknown reading", now)
        return out

    def _rewrite_blind(self, values: list[Value], probed) -> list[Value]:
        """A blind answer: every probed service's `up` and `latency_s`, and every declared probe
        that failed with a connect-class cause, become not_checked (`watcher_blind`)."""
        blind_names = set()
        for sid in probed:
            blind_names.update((f"{sid}.up", f"{sid}.latency_s"))
        out = []
        for v in values:
            reading = self.profile.readings.get(v.name)
            failed_probe = (reading is not None and reading.kind == "probe" and v.state == OK
                            and v.value == 0 and v.cause in CONNECT_CAUSES)
            if v.name in blind_names or failed_probe:
                v = not_checked(v.name, "probe", BLIND_WHY, v.at)
            out.append(v)
        return out

    # ---- the sources of a tick ------------------------------------------------------------

    def _tick_keys(self) -> list[tuple]:
        """Every source of a tick, in the profile's fixed order: per service its probe and state,
        then the declared readings, host disks, kit disks, and the control."""
        keys: list[tuple] = []
        for sid in self.profile.services:
            keys += [("probe", sid), ("state", sid)]
        keys += [("reading", rid) for rid in self.profile.readings]
        keys += [("disk", path) for path in self.disk_paths]
        keys += [("kit", path) for path in self.kit_paths]
        if self.control is not None:
            keys.append(("control",))
        return keys

    def _unit_key(self, name: str) -> tuple | None:
        """The source that answers the reading `name`, or None for a name that is no reading
        (and for `clockbot.blind`, which only a tick sets)."""
        built = self._builtin_service(name)
        if built is not None:
            sid, builtin = built
            return ("probe", sid) if builtin in ("up", "latency_s", "tls_days") else ("state", sid)
        if name in self.profile.readings:
            return ("reading", name)
        m = DISK_READING_RE.fullmatch(name)
        if m and m.group(1) in self.disk_paths:
            return ("disk", m.group(1))
        if m and m.group(1) in self.kit_paths:
            return ("kit", m.group(1))
        return None

    def _unit(self, key: tuple, now: float) -> _Unit:
        kind = key[0]
        if kind == "probe":
            sid = key[1]
            svc = self.profile.services[sid]
            up_name, latency_name = f"{sid}.up", f"{sid}.latency_s"
            tls_name = f"{sid}.tls_days"
            names = [up_name, latency_name, tls_name]
            why = self._probe_skip.get(sid)
            if why is not None:
                return _Unit(names, "probe", static=[not_checked(n, "probe", why, now) for n in names])
            if not svc.health:
                return _Unit(names, "probe",
                             static=[not_checked(n, "probe", "no health url", now) for n in names])

            async def probe() -> list[Value]:
                try:
                    return list(await probe_health(svc.health, self.http, now, up_name,
                                                   latency_name, tls_name=tls_name))
                except Exception as exc:
                    return [not_checked(n, "probe", type(exc).__name__, now) for n in names]
            return _Unit(names, "probe", run=probe)
        if kind == "state":
            sid = key[1]
            svc = self.profile.services[sid]

            async def state() -> list[Value]:
                return await runtime_readings(sid, self.drivers.get(svc.platform.kind), now, svc=svc)
            return _Unit([f"{sid}.{k}" for k in RUNTIME_KEYS], "runtime", run=state)
        if kind == "reading":
            rid = key[1]
            reading = self.profile.readings[rid]

            async def declared() -> list[Value]:
                return [await self._declared_value(rid, reading, now)]
            return _Unit([rid], reading.kind, run=declared)
        if kind == "disk":
            path = key[1]
            name = disk_reading_name(path)

            async def disk() -> list[Value]:
                # On the readings pool under the disk deadline (timeout, then busy while the stat
                # hangs): never the loop and never its default executor.
                return [await disk_reading_async(path, now)]
            return _Unit([name], "host", run=disk)
        if kind == "kit":
            path = key[1]

            async def kit() -> list[Value]:
                return [await kit_disk_reading(self.promql, path, now)]
            return _Unit([disk_reading_name(path)], "promql", run=kit)

        async def control() -> list:
            _kind, host, port = self.control
            try:
                _reader, writer = await asyncio.wait_for(_open_connection(host, port),
                                                         CONTROL_TIMEOUT_S)
            except (asyncio.TimeoutError, TimeoutError, OSError):
                return [False]
            writer.close()
            try:
                await writer.wait_closed()
            except OSError:
                pass
            return [True]
        return _Unit([], "control", run=control)

    async def _execute(self, keys: list[tuple], now: float) -> dict[tuple, list]:
        """Run every source of `keys` at once under the one deadline. A source that raises reads
        not_checked with the exception's name; one still running at the deadline is cancelled and
        reads not_checked, `timeout`. (The control answers None when it was cut off: not proven
        failed.)"""
        units = {key: self._unit(key, now) for key in keys}
        tasks: dict[tuple, asyncio.Task] = {}

        async def guard(unit: _Unit) -> list:
            try:
                return list(await unit.run())
            except Exception as exc:  # one broken source never stops a tick
                return self._failed(unit, type(exc).__name__, now)

        for key, unit in units.items():
            if unit.run is not None:
                tasks[key] = asyncio.ensure_future(guard(unit))
        pending: set[asyncio.Task] = set()
        try:
            if tasks:
                _done, pending = await asyncio.wait(tasks.values(), timeout=self.deadline_s)
                for task in pending:
                    task.cancel()
                    task.add_done_callback(_consume)
                if pending:
                    await asyncio.wait(pending, timeout=CANCEL_GRACE_S)
        except BaseException:
            for task in tasks.values():
                task.cancel()
                task.add_done_callback(_consume)
            raise
        results: dict[tuple, list] = {}
        for key, unit in units.items():
            task = tasks.get(key)
            if task is None:
                results[key] = unit.static
            elif task in pending:
                results[key] = self._failed(unit, TIMEOUT_WHY, now)
            else:
                results[key] = task.result()
        return results

    @staticmethod
    def _failed(unit: _Unit, why: str, now: float) -> list:
        if unit.source == "control":
            return [None]
        return [not_checked(n, unit.source, why, now) for n in unit.names]

    async def run(self, stop_event) -> None:
        """Tick every `poll_s` seconds on a fixed grid until `stop_event` is set: the first tick
        at once, each next one due a whole period after the last one was due. A tick that ends
        past the next due time skips the due times it passed (they stay in `tick_times`), it never
        queues them. Each tick, and each skipped time, is stamped at its grid time: the first
        tick's `clock()` plus a whole number of periods. Stamps read off `clock()` at every start
        jitter by milliseconds, and a `held` window of two periods then misses its covering sample
        about one time in three, which delays every alert by a tick. A tick that starts late (the
        loop was starved) keeps its grid stamp. When the wall clock has moved more than
        `REANCHOR_S` against the loop's own clock since the anchor, the grid is re-anchored to
        `clock()`. The event's wait doubles as the sleep, so a stop is noticed at
        once. A tick that raises anyway is logged with the exception's name, stays in
        `tick_times`, and the loop carries on."""
        loop = asyncio.get_running_loop()
        period = self.poll_s
        anchor_loop, anchor_wall, n = loop.time(), self.clock(), 0
        while not stop_event.is_set():
            if self.poll_s != period:  # the period was changed: a new grid from here
                period = self.poll_s
                anchor_loop, anchor_wall, n = loop.time(), self.clock(), 0
            now = anchor_wall + n * period
            wall = self.clock()
            skew = (wall - anchor_wall) - (loop.time() - anchor_loop)
            if abs(skew) > REANCHOR_S:  # the wall clock stepped against the loop's: a new grid
                anchor_loop, anchor_wall, n, now = loop.time(), wall, 0, wall
            try:
                await self.tick(now)
            except Exception as exc:
                self.ticks.add(now)  # a scheduled tick that ran, though it stored nothing
                log.warning("readings tick skipped a cycle: %s", type(exc).__name__)
            n += 1
            while anchor_loop + n * period < loop.time():  # an overrun: not queued
                self.ticks.add(anchor_wall + n * period)
                n += 1
            try:
                await asyncio.wait_for(stop_event.wait(),
                                       max(0.0, anchor_loop + n * period - loop.time()))
            except (asyncio.TimeoutError, TimeoutError):
                pass

    def _skip_why_for_url(self, url: str | None) -> str | None:
        if not url or not self._probe_skip:
            return None
        target = _host_port(url)
        if target is None:
            return None
        for sid, why in self._probe_skip.items():
            svc = self.profile.services.get(sid)
            if svc is not None and svc.health and _host_port(svc.health) == target:
                return why
        return None

    async def _declared_value(self, rid: str, reading, now: float) -> Value:
        if reading.kind == "promql":
            return await self.promql.read(rid, reading.promql, now)
        if reading.kind == "probe":
            why = self._skip_why_for_url(reading.probe)
            if why is not None:
                return not_checked(rid, "probe", why, now)
            return await probe_reading(reading.probe, self.http, now, rid, reading)
        if reading.kind == "http_body":
            why = self._skip_why_for_url(reading.http_body)
            if why is not None:
                return not_checked(rid, "http_body", why, now)
            return await probe_body(reading.http_body, self.http, now, rid)
        if reading.kind == "writable":
            return await writable_reading_async(rid, reading, now)
        return await self._log_value(rid, reading, now)

    async def _log_value(self, rid: str, reading, now: float) -> Value:
        if self.log_tail is None or reading.service is None:
            return not_checked(rid, reading.kind, "no log source", now)
        try:
            alines = getattr(self.log_tail, "alines", None)
            if alines is not None:  # the file read on the readings pool, under its own deadline
                # One read of a service's log at a time: the pool admits one call per source, so
                # two readings on the same log would find each other busy.
                async with self._log_locks.setdefault(reading.service, asyncio.Lock()):
                    lines = await alines(reading.service, now - LOG_WINDOW_S)
            else:
                lines = self.log_tail.lines(reading.service, now - LOG_WINDOW_S)
                if inspect.isawaitable(lines):
                    lines = await lines
        except LogBusy:
            return not_checked(rid, reading.kind, BUSY_WHY, now)
        except (asyncio.TimeoutError, TimeoutError):
            return not_checked(rid, reading.kind, TIMEOUT_WHY, now)
        except Exception as exc:
            return not_checked(rid, reading.kind, type(exc).__name__, now)
        lines = list(lines)
        if reading.kind == "log_count":
            return log_count_value(rid, reading.log_count, lines, now)
        return log_text_value(rid, reading.log_text, lines, now)


