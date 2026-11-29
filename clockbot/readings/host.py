"""Host disk readings (contract section 5): `disk.<path>.used_ratio`, which is
`1 - available/total` from `shutil.disk_usage` — what a process can still write, so the blocks a
filesystem keeps back for root count as used, not as free.

Only paths the setup file names exist: a path in a `when`/`impact` line, a `compress_logs` folder,
or an entry of the builtin alert source's `disks`. Any other path reads not_checked ("not
declared"), so a profile can only ever read the disks it declared. A missing path reads
not_checked too.

A `disks` entry `{path, from: kit}` is not read on this host (that would measure Clockbot's own
container): its used ratio is one instant query against the kit's node_exporter, read here. The
disk-filling forecast is not asked of the kit: it comes from Clockbot's own history of this
reading, for every source.
"""
from __future__ import annotations

import asyncio
import shutil
from collections.abc import Mapping

from clockbot.profile.schema import DISK_READING_RE

from . import mounts
from .runtime import SourceBusy, run_sync
from .value import Value, not_checked, ok

DISK_TIMEOUT_S = 2.0


def _builtin_disks(profile) -> list[tuple[str, bool]]:
    """(path, is_kit) for every entry of the builtin source's `disks`, in file order. An entry is
    a plain path, or a `{path, from}` mapping or object whose `from` is `kit` for a kit disk. A
    profile with no builtin source, or a source with no `disks`, has none."""
    alerts = getattr(profile, "alerts", None)
    out: list[tuple[str, bool]] = []
    for source in getattr(alerts, "sources", None) or []:
        if getattr(source, "kind", None) != "builtin":
            continue
        for entry in getattr(source, "disks", None) or []:
            if isinstance(entry, str):
                out.append((entry, False))
            elif isinstance(entry, Mapping):
                origin = entry.get("from") or entry.get("from_")
                out.append((entry["path"], origin == "kit"))
            else:
                origin = getattr(entry, "from_", None) or getattr(entry, "from", None)
                out.append((entry.path, origin == "kit"))
    return out


def _compress_folders(action) -> list[str]:
    """The folder of each target of a compress_logs action, exactly as the loader stored it: the
    action's `folder` is one path or a map {target: path} (z11), so each target is asked
    (`folder_for`); a target the map does not name has none. Never stripped or re-read here, so the
    disk reading is named by the value the triggers ask for. A schema without `folder_for` has a
    plain string `folder`."""
    if action.verb != "compress_logs":
        return []
    folder_for = getattr(action, "folder_for", None)
    if folder_for is not None and getattr(action, "targets", None):
        return [f for f in map(folder_for, action.targets) if f]
    folder = getattr(action, "folder", None)
    return [folder] if isinstance(folder, str) and folder else []


def kit_disk_paths(profile) -> list[str]:
    """The builtin source's `{path, from: kit}` disks, in file order."""
    return [path for path, kit in _builtin_disks(profile) if kit]


def declared_disk_paths(profile) -> list[str]:
    """Paths read on this host: those named by `disk.<path>.used_ratio` readings anywhere in
    `impact` or an action's `when`, the `folder` of every `compress_logs` action (the verb checks
    that folder's disk) and the builtin source's plain `disks`; first-seen order, no duplicates.
    A path the builtin source reads from the kit is left out: the kit is where its ratio comes from."""
    conds = list(profile.impact)
    for action in profile.actions.values():
        conds.extend(action.when)
    out: list[str] = []
    for cond in conds:
        m = DISK_READING_RE.fullmatch(cond.reading)
        if m and m.group(1) not in out:
            out.append(m.group(1))
    for action in profile.actions.values():
        for folder in _compress_folders(action):
            if folder not in out:
                out.append(folder)
    for path, kit in _builtin_disks(profile):
        if not kit and path not in out:
            out.append(path)
    kit_paths = set(kit_disk_paths(profile))
    return [path for path in out if path not in kit_paths]


def disk_reading_name(path: str) -> str:
    return f"disk.{path}.used_ratio"


def disk_reading(path: str, now: float) -> Value:
    name = disk_reading_name(path)
    unseen = mounts.refusal(path)   # in the Docker install: a path the owner did not mount is the container's own disk
    if unseen is not None:
        return not_checked(name, "host", unseen, now)
    try:
        usage = shutil.disk_usage(path)
    except FileNotFoundError:
        return not_checked(name, "host", "no such path", now)
    except OSError as exc:
        return not_checked(name, "host", type(exc).__name__, now)
    if usage.total <= 0:
        return not_checked(name, "host", "no size", now)
    # `free` is what a process may still write (f_bavail), so the blocks reserved for root are not
    # in it: they count as used. `used` (f_blocks - f_bfree) leaves them out while `total`
    # (f_blocks) keeps them, so used / total would count them as neither used nor free.
    return ok(name, 1 - usage.free / usage.total, "host", now)


async def disk_reading_async(path: str, now: float, timeout_s: float | None = None) -> Value:
    """`disk_reading` on the readings pool under a deadline (`DISK_TIMEOUT_S`): a stat on a dead
    mount hangs a thread, never the event loop and never the loop's shared executor. While the
    last stat of this path is still hanging, a new one is not started: the reading is not_checked
    ("busy"); past the deadline it is not_checked ("timeout")."""
    name = disk_reading_name(path)
    try:
        return await run_sync(("disk", path), disk_reading, path, now,
                              timeout_s=DISK_TIMEOUT_S if timeout_s is None else timeout_s)
    except SourceBusy:
        return not_checked(name, "host", "busy", now)
    except (asyncio.TimeoutError, TimeoutError):
        return not_checked(name, "host", "timeout", now)
    except Exception as exc:  # a broken stat is one reading, not a dead poll
        return not_checked(name, "host", type(exc).__name__, now)


def _label(path: str) -> str:
    """A PromQL double-quoted string body: the path cannot end the string or add a matcher."""
    return path.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def kit_disk_used_query(path: str) -> str:
    """The instant query for a kit disk's used ratio."""
    mount = f'mountpoint="{_label(path)}"'
    return (f"1 - max(node_filesystem_avail_bytes{{{mount}}})"
            f" / max(node_filesystem_size_bytes{{{mount}}})")


async def kit_disk_reading(promql, path: str, now: float) -> Value:
    """A kit disk's `disk.<path>.used_ratio`: one sample from the kit's Prometheus (`promql` is a
    `PromqlQueries`), so zero or several samples, or no Prometheus, read not_checked."""
    return await promql.read(disk_reading_name(path), kit_disk_used_query(path), now)
