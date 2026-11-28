"""The readings source (contract section 5): `read(name)`, `poll_once(now)`, `run(stop_event)`.

`read` answers from the rings and does no I/O — alert evaluation and the ops API can call it any
number of times without touching the app; the newest sample wins, at most 30 s old, else
not_checked ("stale" / "no samples"). `poll_once` refreshes every reading once — probes, runtime
state, Prometheus queries, declared disks, logs — and appends to the rings; a source that raises
is appended as not_checked with the exception's name, so one broken source never stops a poll.
`run` polls every 10 s until the stop event is set.
"""
from __future__ import annotations

import asyncio
import inspect
import logging
import time

from clockbot.profile.schema import DISK_READING_RE, SERVICE_READINGS

from .host import declared_disk_paths, disk_reading, disk_reading_name
from .logs import LOG_WINDOW_S, FileLogTail, log_count_value, log_text_value
from .promql import PromqlQueries
from .probe import probe_body, probe_health, probe_reading
from .ring import POLL_S, RING_KEEP_S, Rings
from .runtime import RUNTIME_KEYS, runtime_readings
from .value import Value, not_checked

READ_MAX_AGE_S = 30.0
DISK_TIMEOUT_S = 2.0

log = logging.getLogger(__name__)


def _ring_keep_s(profile, poll_s: float) -> float:
    """The ring keeps at least 15 minutes, or the profile's longest `for_s` (over `impact` and
    every action's `when`) plus two poll periods — a `held` window must stay provable."""
    conds = list(getattr(profile, "impact", None) or [])
    for action in (getattr(profile, "actions", None) or {}).values():
        conds.extend(getattr(action, "when", None) or [])
    largest = max((c.for_s for c in conds), default=0)
    return max(RING_KEEP_S, largest + 2 * poll_s)


class ReadingsSource:
    def __init__(self, profile, drivers, http, clock=time.time, log_tail=None, poll_s=POLL_S):
        self.profile = profile
        self.drivers = drivers or {}
        self.http = http
        self.clock = clock
        self.poll_s = poll_s
        self.rings = Rings(keep_s=_ring_keep_s(profile, poll_s))
        self.promql = PromqlQueries(profile, http)
        self.disk_paths = declared_disk_paths(profile)
        self.log_tail = log_tail if log_tail is not None else FileLogTail.from_profile(profile, clock=clock)

    def read(self, name: str) -> Value:
        """The latest ring value for `name`, at most 30 s old. No I/O: everything answers from
        memory."""
        now = self.clock()
        m = DISK_READING_RE.fullmatch(name)
        if m:
            if m.group(1) in self.disk_paths:
                return self.rings.latest(name, now, READ_MAX_AGE_S)
            return not_checked(name, "host", "not declared", now)
        if name in self.profile.readings or self._builtin_service(name) is not None:
            return self.rings.latest(name, now, READ_MAX_AGE_S)
        return not_checked(name, "readings", "unknown reading", now)

    def _builtin_service(self, name: str):
        """(service, builtin) when `name` is `<service>.<builtin>` for a built-in reading, else None."""
        svc, sep, builtin = name.partition(".")
        if sep and builtin and svc in self.profile.services and builtin in SERVICE_READINGS:
            return svc, builtin
        return None

    def held(self, name: str, op: str, value, for_s: float, now: float | None = None) -> str:
        """Did the reading satisfy `op value` over the whole last `for_s` seconds? One of
        MET | NOT_MET | not_checked."""
        return self.rings.held(name, op, value, for_s,
                               self.clock() if now is None else now, poll_s=self.poll_s)

    async def poll_once(self, now: float | None = None) -> None:
        """Refresh every reading once and append to the rings. The sources poll concurrently —
        one coroutine per service, declared reading and disk path — so slow sources overlap
        instead of adding up. Appends keep the profile's fixed order (services, declared
        readings, disk paths) and every value carries the poll's start time `now`."""
        now = self.clock() if now is None else now

        async def service_values(sid: str, svc) -> list[Value]:
            try:
                return list(await self._poll_service(sid, svc, now))
            except Exception as exc:  # one broken source never stops the poll
                names = [f"{sid}.up", f"{sid}.latency_s",
                         *(f"{sid}.{k}" for k in RUNTIME_KEYS)]
                return [not_checked(n, "runtime", type(exc).__name__, now) for n in names]

        async def declared_value(rid: str, reading) -> list[Value]:
            try:
                return [await self._declared_value(rid, reading, now)]
            except Exception as exc:
                return [not_checked(rid, reading.kind, type(exc).__name__, now)]

        async def disk_value(path: str) -> list[Value]:
            try:
                return [await asyncio.wait_for(asyncio.to_thread(disk_reading, path, now),
                                               DISK_TIMEOUT_S)]
            except Exception as exc:  # a broken disk stat is one reading, not a dead poll
                return [not_checked(disk_reading_name(path), "host", type(exc).__name__, now)]

        coros = [service_values(sid, svc) for sid, svc in self.profile.services.items()]
        coros += [declared_value(rid, reading) for rid, reading in self.profile.readings.items()]
        coros += [disk_value(path) for path in self.disk_paths]
        results = await asyncio.gather(*coros, return_exceptions=True)
        for batch in results:
            if isinstance(batch, BaseException):
                raise batch  # cancellation (or a wrapper bug) must not be swallowed
            for value in batch:
                self.rings.append(value)

    async def run(self, stop_event) -> None:
        """Poll every `poll_s` seconds until `stop_event` is set. The event's wait doubles as the
        sleep, so a stop is noticed immediately instead of after the current nap. A poll that
        raises anyway is logged with the exception's name and the loop carries on."""
        while not stop_event.is_set():
            try:
                await self.poll_once()
            except Exception as exc:
                log.warning("readings poll skipped a cycle: %s", type(exc).__name__)
            try:
                await asyncio.wait_for(stop_event.wait(), self.poll_s)
            except (asyncio.TimeoutError, TimeoutError):
                pass

    async def _poll_service(self, sid: str, svc, now: float) -> list[Value]:
        up_name, latency_name = f"{sid}.up", f"{sid}.latency_s"
        if svc.health:
            try:
                up, latency = await probe_health(svc.health, self.http, now, up_name, latency_name)
            except Exception as exc:
                up = not_checked(up_name, "probe", type(exc).__name__, now)
                latency = not_checked(latency_name, "probe", type(exc).__name__, now)
        else:
            up = not_checked(up_name, "probe", "no health url", now)
            latency = not_checked(latency_name, "probe", "no health url", now)
        return [up, latency,
                *(await runtime_readings(sid, self.drivers.get(svc.platform.kind), now, svc=svc))]

    async def _declared_value(self, rid: str, reading, now: float) -> Value:
        if reading.kind == "promql":
            return await self.promql.read(rid, reading.promql, now)
        if reading.kind == "probe":
            return await probe_reading(reading.probe, self.http, now, rid)
        if reading.kind == "http_body":
            return await probe_body(reading.http_body, self.http, now, rid)
        return await self._log_value(rid, reading, now)

    async def _log_value(self, rid: str, reading, now: float) -> Value:
        if self.log_tail is None or reading.service is None:
            return not_checked(rid, reading.kind, "no log source", now)
        try:
            lines = self.log_tail.lines(reading.service, now - LOG_WINDOW_S)
            if inspect.isawaitable(lines):
                lines = await lines
        except Exception as exc:
            return not_checked(rid, reading.kind, type(exc).__name__, now)
        lines = list(lines)
        if reading.kind == "log_count":
            return log_count_value(rid, reading.log_count, lines, now)
        return log_text_value(rid, reading.log_text, lines, now)
