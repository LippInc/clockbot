"""Runtime readings (contract section 6) from the platform driver's `state(service)`.

Eight readings per service: `running`, `starts_10m`, `oom`, `memory_ratio`, `last_change_at`, and the
three the hold-offs read, `acting`, `asleep` and `release_at` (none of those can be named in a setup
file). A bool becomes 0 or 1; any other non-number reads not_checked ("wrong type"). The
driver is handed the profile's `Service` object (what drivers are written against); the reading
names still use the service id. The driver may answer sync or async: an `async def state` is
awaited under one `STATE_TIMEOUT_S` deadline, a sync one runs in `asyncio.to_thread` under the
same deadline — a slow driver never blocks the poll loop, and a hung one reads not_checked
("timeout") instead of stalling it. A key the driver does not report reads not_checked ("driver
does not report it") — a missing fact is never a zero — and a driver that raises reads all of them
not_checked: a broken driver must not look like an outage.
"""
from __future__ import annotations

import asyncio
import inspect
import math

from .value import Value, not_checked, ok

RUNTIME_KEYS = ("running", "starts_10m", "oom", "memory_ratio", "last_change_at",
                "acting", "asleep", "release_at")
STATE_TIMEOUT_S = 5.0


async def runtime_readings(service: str, driver, now: float, svc=None) -> list[Value]:
    if driver is None:
        return [not_checked(f"{service}.{k}", "runtime", "no driver", now) for k in RUNTIME_KEYS]
    arg = service if svc is None else svc
    try:
        if inspect.iscoroutinefunction(driver.state):
            state = await asyncio.wait_for(driver.state(arg), STATE_TIMEOUT_S)
        else:
            state = await asyncio.wait_for(asyncio.to_thread(driver.state, arg), STATE_TIMEOUT_S)
            if inspect.isawaitable(state):
                state = await asyncio.wait_for(state, STATE_TIMEOUT_S)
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
            out.append(not_checked(name, "runtime", "driver does not report it", now))
        elif isinstance(raw, bool):
            out.append(ok(name, int(raw), "runtime", now))
        elif isinstance(raw, (int, float)):
            out.append(ok(name, raw, "runtime", now) if math.isfinite(raw)
                       else not_checked(name, "runtime", "non-finite", now))
        else:
            out.append(not_checked(name, "runtime", "wrong type", now))
    return out
