"""Runtime readings (contract section 6) from the platform driver's `state(service)`.

Nine readings per service: `running`, `starts_10m`, `oom`, `memory_ratio`, `last_change_at`, and the
four the hold-offs read, `acting`, `asleep`, `release_at` and `rollout_at` (the newest ReplicaSet of
any kind, k8s; a platform with no rollouts does not report it). The three that are not built-ins
cannot be named in a setup file. A bool becomes 0 or 1; any other non-number reads not_checked ("wrong type"). The
driver is handed the profile's `Service` object (what drivers are written against); the reading
names still use the service id. The driver may answer sync or async: an `async def state` is
awaited under one `STATE_TIMEOUT_S` deadline, a sync one runs on the package's own thread pool
(`run_sync`) under the same deadline — a slow driver never blocks the poll loop, and a hung one
reads not_checked ("timeout") instead of stalling it. A sync driver whose last call has not
returned is not called again: its readings are not_checked ("busy"). A key the driver does not report reads not_checked ("driver
does not report it", plus the driver's own `<key>_why` when it gives one) — a missing fact is never a zero — and a driver that raises reads all of them
not_checked: a broken driver must not look like an outage.
"""
from __future__ import annotations

import asyncio
import concurrent.futures
import inspect
import math
import threading

from .value import Value, not_checked, ok

RUNTIME_KEYS = ("running", "starts_10m", "oom", "memory_ratio", "last_change_at",
                "acting", "asleep", "release_at", "rollout_at")
STATE_TIMEOUT_S = 5.0
HOST_BASIS = "of the host's memory: the service has no memory limit"   # the Value's `basis` of a no-limit memory_ratio

# The readings package's own threads for blocking calls (a sync driver's `state()`, a disk stat, a
# log file read). They never go through the loop's default executor: that one also resolves host
# names for the health probes, so hung driver threads parked there made every healthy service
# read `up 0`. At most one call per source is in flight (`run_sync`), so the threads never outnumber
# the sources however often a dead one is polled; each kind of call (a driver state, a disk stat, a
# log read) has a pool of its own, large enough to hold a thread for every source, so dead drivers
# cannot blind the disk and log readings, nor the other way round. A pool starts threads on demand.
POOL_WORKERS = 64
_pools = {kind: concurrent.futures.ThreadPoolExecutor(max_workers=POOL_WORKERS,
                                                      thread_name_prefix=f"readings-{kind}")
          for kind in ("state", "disk", "log")}
_in_flight: dict = {}
_in_flight_lock = threading.Lock()


class SourceBusy(Exception):
    """The source's previous call is still running; no new one was started."""


def _close_abandoned(future) -> None:
    if not future.cancelled() and future.exception() is None and inspect.iscoroutine(future.result()):
        future.result().close()


def _forget(key, future) -> None:
    with _in_flight_lock:
        if _in_flight.get(key) is future:
            del _in_flight[key]


async def run_sync(key, fn, *args, timeout_s: float):
    """`fn(*args)` on the readings pool, under one deadline. `key` names the source: its first item is the kind
    ("state", "disk" or "log"), then what identifies it (a driver and service, a disk path, a log
    file): while its last call has not returned, a new call raises
    `SourceBusy` and starts nothing. Past the deadline the caller gets `TimeoutError`; a call that
    was still queued is cancelled, one already running finishes on its own and keeps the source
    busy until then."""
    with _in_flight_lock:
        previous = _in_flight.get(key)
        if previous is not None and not previous.done():
            raise SourceBusy(str(key[0]))
        future = _pools[key[0]].submit(fn, *args)
        _in_flight[key] = future
    future.add_done_callback(lambda f: _forget(key, f))
    try:
        return await asyncio.wait_for(asyncio.wrap_future(future), timeout_s)
    except BaseException:
        # Nobody awaits the answer any more: a coroutine it returns later is closed, not dropped.
        future.add_done_callback(_close_abandoned)
        raise


async def runtime_readings(service: str, driver, now: float, svc=None) -> list[Value]:
    if driver is None:
        return [not_checked(f"{service}.{k}", "runtime", "no driver", now) for k in RUNTIME_KEYS]
    arg = service if svc is None else svc
    try:
        if inspect.iscoroutinefunction(driver.state):
            state = await asyncio.wait_for(driver.state(arg), STATE_TIMEOUT_S)
        else:
            loop = asyncio.get_running_loop()
            deadline = loop.time() + STATE_TIMEOUT_S
            state = await run_sync(("state", id(driver), service), driver.state, arg,
                                   timeout_s=STATE_TIMEOUT_S)
            if inspect.isawaitable(state):  # one deadline for the whole call, not one per half
                state = await asyncio.wait_for(state, max(deadline - loop.time(), 0.0))
    except SourceBusy:
        return [not_checked(f"{service}.{k}", "runtime", "busy", now) for k in RUNTIME_KEYS]
    except (asyncio.TimeoutError, TimeoutError):
        return [not_checked(f"{service}.{k}", "runtime", "timeout", now) for k in RUNTIME_KEYS]
    except Exception as exc:  # the driver is the app's side: any raise reads "not checked"
        return [not_checked(f"{service}.{k}", "runtime", type(exc).__name__, now)
                for k in RUNTIME_KEYS]
    if not isinstance(state, dict):
        return [not_checked(f"{service}.{k}", "runtime", "bad state", now) for k in RUNTIME_KEYS]
    out: list[Value] = []
    for key in RUNTIME_KEYS:
        name = f"{service}.{key}"
        raw = state.get(key)
        if raw is None:
            reason = state.get(f"{key}_why")   # a driver may say why it has no number (never a number itself)
            out.append(not_checked(name, "runtime", "driver does not report it"
                                   + (f": {reason[:200]}" if isinstance(reason, str) and reason else ""), now))
        elif isinstance(raw, bool):
            out.append(ok(name, int(raw), "runtime", now))
        elif isinstance(raw, (int, float)):
            basis = HOST_BASIS if key == "memory_ratio" and state.get("memory_ratio_of") == "host" else None
            out.append(ok(name, raw, "runtime", now, basis=basis) if math.isfinite(raw)
                       else not_checked(name, "runtime", "non-finite", now))
        else:
            out.append(not_checked(name, "runtime", "wrong type", now))
    return out
