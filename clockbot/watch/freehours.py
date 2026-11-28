"""The free-hours decision (P5-7a; design map 4.6): may the poll probe this service?

Render's free plan gives a workspace 750 instance-hours a month, and a 10 s probe keeps a free
service awake about 744 of those hours. When a workspace holds two or more free services, probing
the declared one starves the owner's other free services; without the file's `free_hours: accept`,
a free service is therefore probed only while it is the only free service in its workspace. A paid
service is never affected. A plan or count that cannot be read is treated as unknown and skips the
probe until the facts read again: the caller re-runs this decision at start and every 600 s, so an
unknown plan is re-checked every 10 min and no state is kept here.

`decide(declared, facts, accept) -> dict[str, bool]` is pure: no I/O, no clock, no state.

- `declared`: ids of the services that have a probe (a `health` URL); the answer covers exactly
  these, in no order.
- `facts`: service id -> `{free, workspace, free_in_workspace}` as the platform driver's
  `free_plan_facts` answers it, or `None` / a missing id when the facts could not be read this
  round. `free_in_workspace` counts every free-plan service in that workspace, declared or not —
  the platform key reaches all of them — so this function never counts the file's own services.
  An entry whose `free` is not a bool, or whose `free_in_workspace` is not an int of at least 1
  when `free` is true (the service counts itself), reads as unknown.
- `accept`: the file said `free_hours: accept`; every declared service is probed.

The answer maps each declared id to True (probe allowed) or False (skip: the caller records
`set_probe_skip({sid: "free_hours"})` and logs `probe_refused`). The decision is platform-blind:
any driver that answers the same fact shape gets the same rule (map 4.6, Heroku Eco included when
its driver comes).
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping

# A workspace holding this many free-plan services or more must not have one of them kept awake
# by the probe (map 4.6), unless the file says `free_hours: accept`.
FREE_SERVICES_LIMIT = 2


def decide(declared: Iterable[str], facts: Mapping[str, object], accept: bool) -> dict[str, bool]:
    """One probe decision per declared service: True = probe allowed, False = skip."""
    return {sid: bool(accept) or _probes(facts.get(sid)) for sid in declared}


def _probes(fact: object) -> bool:
    """The decision for one service from its fact entry; unreadable reads as skip."""
    if not isinstance(fact, Mapping):
        return False
    free = fact.get("free")
    if not isinstance(free, bool):
        return False  # the plan cannot be read: skip until it can
    if not free:
        return True  # paid plan: never affected
    count = fact.get("free_in_workspace")
    if isinstance(count, bool) or not isinstance(count, int) or count < 1:
        # The count cannot be read, or it cannot be true: a free service counts itself, so a free
        # entry with a count under 1 contradicts its own plan. Skip until the facts read again.
        return False
    return count < FREE_SERVICES_LIMIT
