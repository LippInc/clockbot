"""Host disk readings (contract section 5): `disk.<path>.used_ratio` from `shutil.disk_usage`.

Only paths named in the setup file's `when`/`impact` lines exist: any other path reads
not_checked ("not declared"), so a profile can only ever read the disks it declared. A missing
path reads not_checked too.
"""
from __future__ import annotations

import shutil

from clockbot.profile.schema import DISK_READING_RE

from .value import Value, not_checked, ok


def declared_disk_paths(profile) -> list[str]:
    """Paths named by `disk.<path>.used_ratio` readings anywhere in `impact` or an action's
    `when`, plus the `folder` of every `compress_logs` action (the verb checks that folder's
    disk), first-seen order, no duplicates."""
    conds = list(profile.impact)
    for action in profile.actions.values():
        conds.extend(action.when)
    out: list[str] = []
    for cond in conds:
        m = DISK_READING_RE.fullmatch(cond.reading)
        if m and m.group(1) not in out:
            out.append(m.group(1))
    for action in profile.actions.values():
        if action.verb == "compress_logs" and action.folder and action.folder not in out:
            out.append(action.folder)
    return out


def disk_reading_name(path: str) -> str:
    return f"disk.{path}.used_ratio"


def disk_reading(path: str, now: float) -> Value:
    name = disk_reading_name(path)
    try:
        usage = shutil.disk_usage(path)
    except FileNotFoundError:
        return not_checked(name, "host", "no such path", now)
    except OSError as exc:
        return not_checked(name, "host", type(exc).__name__, now)
    if usage.total <= 0:
        return not_checked(name, "host", "no size", now)
    return ok(name, usage.used / usage.total, "host", now)
