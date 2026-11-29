"""The `writable` reading: 1 while the app's service user can still write into a folder, else 0 (TRUSTED, like the disk
reading). The rule is `clockbot/folderwrite.py` (the same code `init` runs once at setup): COMPUTED from the folder's
owner, mode, mount and free space, never by writing a file.

A folder that is gone or cannot be reached is a real 0 with its detail, not a missing reading: a missing impact reading
makes every incident a hand-over. A reading that cannot be computed at all (the user is unknown here, no user database on
this machine, a stat that fails in a way that says nothing about the folder) is not_checked: never a 0, never a 1.

The detail names the first condition that failed and rides on the Value's `why` (`value_dict` passes it on for this
source). In the Docker install the ops API is a container: a folder the owner did not mount into it is the container's
own, and reads not_checked (as a disk does); the draft never writes this reading there.
"""
from __future__ import annotations

import asyncio

from clockbot import folderwrite as fw

from . import mounts
from .runtime import SourceBusy, run_sync
from .value import Value, not_checked, ok

WRITABLE_TIMEOUT_S = 2.0
SOURCE = "writable"


def writable_value(rid: str, path: str, user: str, group: str | None, now: float, *, account=None, **seams) -> Value:
    """The reading `rid` for `path`, as `user` (and `group`, when the unit sets one): 1, or 0 with the detail of the
    first failed condition, or not_checked. `seams`: stat, statvfs, realpath, mountinfo, names (see `folderwrite.judge`);
    `account` (user, group -> Account | None)."""
    acct = (account or fw.lookup_account)(user, group)
    if acct is None:
        return not_checked(rid, SOURCE, "the user is unknown here", now)
    v = fw.judge(path, acct, user, **seams)
    if v.state == fw.YES:
        return ok(rid, 1, SOURCE, now)
    if v.state == fw.NO:
        return Value(value=0, state="ok", source=SOURCE, at=now, trust="TRUSTED", name=rid, why=v.detail)
    return not_checked(rid, SOURCE, v.detail, now)


def writable_reading(rid: str, reading, now: float, **seams) -> Value:
    """`writable_value` for a declared `writable` reading (the loader's `Reading`)."""
    unseen = mounts.refusal(reading.writable)
    if unseen is not None:
        return not_checked(rid, SOURCE, unseen, now)
    return writable_value(rid, reading.writable, reading.user, reading.group, now, **seams)


async def writable_reading_async(rid: str, reading, now: float, timeout_s: float | None = None) -> Value:
    """`writable_reading` on the readings pool under a deadline: a stat on a dead mount hangs a thread, never the event
    loop. While the last stat of this reading is still hanging, a new one is not started: not_checked ("busy"); past the
    deadline, not_checked ("timeout")."""
    try:
        return await run_sync(("disk", "writable:" + rid), writable_reading, rid, reading, now,
                              timeout_s=WRITABLE_TIMEOUT_S if timeout_s is None else timeout_s)
    except SourceBusy:
        return not_checked(rid, SOURCE, "busy", now)
    except (asyncio.TimeoutError, TimeoutError):
        return not_checked(rid, SOURCE, "timeout", now)
    except Exception as exc:  # a broken stat is one reading, not a dead poll
        return not_checked(rid, SOURCE, type(exc).__name__, now)
