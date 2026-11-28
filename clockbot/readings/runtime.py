"""Runtime readings (contract section 6) from the platform driver's `state(service)`.

Five readings per service: `running`, `starts_10m`, `oom`, `memory_ratio`, `last_change_at`. The
driver may answer sync or async (awaited when `inspect.isawaitable`). A key the driver does not
report reads not_checked ("driver does not report it") — a missing fact is never a zero — and a
driver that raises reads all five not_checked: a broken driver must not look like an outage.
"""
from __future__ import annotations

import inspect
import math

from .value import Value, not_checked, ok

RUNTIME_KEYS = ("running", "starts_10m", "oom", "memory_ratio", "last_change_at")


async def runtime_readings(service: str, driver, now: float) -> list[Value]:
    if driver is None:
        return [not_checked(f"{service}.{k}", "runtime", "no driver", now) for k in RUNTIME_KEYS]
    try:
        state = driver.state(service)
        if inspect.isawaitable(state):
            state = await state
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
