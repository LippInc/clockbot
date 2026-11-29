"""The container install's folder check: every declared disk path and `compress_logs` folder must be a folder the
ops API container truly sees (`clockbot.readings.mounts`).

One check, two callers: the start (`launch.build`) and `/v1/reload` (`app.py`), so a disk line added later and applied
with a reload meets the same refusal as one in the file at start. One reason per path, naming the path and the exact
compose line to add. Nothing here runs on the host install (no view is active there).
"""
from __future__ import annotations

from clockbot.profile import Profile, Reason
from clockbot.readings import mounts
from clockbot.readings.host import _compress_folders, declared_disk_paths

HOST_FLAG = "CLOCKBOT_HOST_DRIVERS"


def needs(profile: Profile) -> dict[str, tuple[str, bool]]:
    """path -> (where it is declared, whether it must be writable): a compress folder is asked writable, a disk
    reading read-only; a path that is both is asked writable."""
    out: dict[str, tuple[str, bool]] = {}
    for aid, action in profile.actions.items():
        for folder in _compress_folders(action):
            out[folder] = (f"actions.{aid}.folder", True)
    for disk in declared_disk_paths(profile):
        out.setdefault(disk, (f"disk.{disk}.used_ratio", False))
    return out


def _reason(where: str, path: str, writable: bool, verdict: mounts.Verdict) -> Reason:
    line = mounts.compose_line(path, writable)
    if verdict.code == "relative":
        return Reason(where, None, f"{path} must be an absolute path (the same path inside the ops API container as on "
                                   f"the host); see {mounts.DOCS}")
    if verdict.code in ("not_writable", "not_readable", "missing"):
        return Reason(where, None, f"{path} {verdict.why}. See {mounts.DOCS}" if verdict.code == "missing"
                      else f"{path} is {verdict.why}. See {mounts.DOCS}")
    if verdict.code == "memory_fs":
        return Reason(where, None, f"{path} is {verdict.why}. See {mounts.DOCS}")
    if verdict.code == "read_only":
        return Reason(where, None, f"{path} is on a read-only mount, and compress_logs needs the folder writable: make "
                                   f"its volumes line under `opsapi:` in deploy/docker/compose.yml writable (no "
                                   f"read_only), as {line} ; see {mounts.DOCS}")
    what = "compress_logs needs it writable" if writable else "a disk reading needs it read-only, no more"
    return Reason(where, None, f"{path} is not a folder the ops API container can see (it would read the container's "
                               f"own disk, not yours); {what}. Add under `opsapi:` `volumes:` in "
                               f"deploy/docker/compose.yml: {line} ; see {mounts.DOCS}")


def reasons(profile: Profile, view: mounts.ContainerView, unreadable: str | None = None) -> list[Reason]:
    """One reason per declared path the view does not accept (none when everything is seen). `unreadable` is why the
    mount table could not be read (default: what `mounts.activate` was told); then every path is refused."""
    unreadable = mounts.unreadable() if unreadable is None else unreadable
    out: list[Reason] = []
    for folder, (where, writable) in needs(profile).items():
        if unreadable:
            out.append(Reason(where, None, f"cannot check that this container sees {folder}: {mounts.MOUNTINFO} is "
                                           f"unreadable ({unreadable}); if this ops API runs on the host, not in a "
                                           f"container, it is started with {HOST_FLAG}=1"))
            continue
        verdict = view.verdict(folder, writable)
        if not verdict.ok:
            out.append(_reason(where, folder, writable, verdict))
    return out
