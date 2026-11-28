"""How long a client of `POST /v1/kill` waits for its answer.

The ops API answers a kill after the running job's steps have stopped, at most each step's own `longest_wait_s` plus
slack (contract z18), which can be longer than a typed timeout: a Docker restart declares 40 s. So a client asks
`/v1/state` first: `running_job.kill_wait_s` is the worst case for the job that is running now, computed from the
steps it holds. The client waits that plus a margin. The lock is set before the wait, so a client that gives up
early has still locked everything; this only keeps it from reporting an error for a kill that worked.
"""
from __future__ import annotations

import math

KILL_CLIENT_MARGIN_S = 10.0   # on top of the ops API's own bound: network and scheduling
KILL_CLIENT_FLOOR_S = 30.0    # the wait when no job runs (the ops API answers at once) or the state is unreadable


def kill_timeout(state: object) -> float:
    """Seconds to wait for the kill answer, given the JSON of `/v1/state` (or anything: a bad value gives the floor)."""
    job = state.get("running_job") if isinstance(state, dict) else None
    wait = job.get("kill_wait_s") if isinstance(job, dict) else None
    if isinstance(wait, bool) or not isinstance(wait, (int, float)) or not math.isfinite(wait) or wait < 0:
        return KILL_CLIENT_FLOOR_S
    return max(KILL_CLIENT_FLOOR_S, float(wait) + KILL_CLIENT_MARGIN_S)
