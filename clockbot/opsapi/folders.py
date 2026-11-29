"""The start and `/v1/reload` folder check (`launch.build` and `app.py`), so a disk line or `compress_logs` folder
added later and applied with a reload meets the same refusal as one in the file at start.

- Container install: every declared disk path and `compress_logs` folder must be a folder the ops API container truly
  sees (`clockbot.readings.mounts`). One reason per path, naming the path and the exact compose line to add.
- Host install (`CLOCKBOT_HOST_DRIVERS=1`): every `compress_logs` folder must exist, be a folder, and be writable and
  readable by the ops API process (`os.access(path, os.W_OK)`, which also refuses a read-only path under
  `ProtectSystem=strict`: access(2) checks the mount's read-only flag; compressing reads the files too), and every declared disk path must exist and be reachable (disk use is statvfs, which needs no read permission on the
  folder itself). One reason per path, naming the path and the drop-in steps.
"""
from __future__ import annotations

import os
import stat
from collections.abc import Mapping

from clockbot.profile import Profile, Reason
from clockbot.readings import mounts
from clockbot.readings.host import _compress_folders, declared_disk_paths

HOST_FLAG = "CLOCKBOT_HOST_DRIVERS"


def on_host(env: Mapping[str, str] = os.environ) -> bool:
    """True when the ops API was told it runs on the host (`CLOCKBOT_HOST_DRIVERS=1`)."""
    return str(env.get(HOST_FLAG, "")).strip() == "1"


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


def _host_access(path: str, mode: int) -> bool:
    if os.access in getattr(os, "supports_effective_ids", ()):
        return os.access(path, mode, effective_ids=True)
    return os.access(path, mode)


def host_reasons(profile: Profile) -> list[Reason]:
    """One reason per declared path the ops API process on the host cannot reach or (for `compress_logs`) write
    and read."""
    out: list[Reason] = []
    for folder, (where, writable) in needs(profile).items():
        try:
            st = os.stat(folder)
        except (FileNotFoundError, NotADirectoryError):
            out.append(Reason(where, None, f"{folder} does not exist on this host (create the folder or fix the path "
                                           "in the setup file)"))
            continue
        except OSError:
            st = None
        if st is not None and writable and not stat.S_ISDIR(st.st_mode):
            out.append(Reason(where, None, f"{folder} is not a folder (compress_logs needs a directory)"))
            continue
        if writable:
            if not _host_access(folder, os.W_OK):
                out.append(Reason(where, None,
                                  f"{folder} is not writable by the ops API process (`clockbot-opsapi.service` runs "
                                  "with ProtectSystem=strict, or folder permissions forbid writes): run "
                                  "`sudo systemctl edit clockbot-opsapi`, add `[Service]` and "
                                  f"`ReadWritePaths={folder}`, then `sudo systemctl restart clockbot-opsapi` (and "
                                  "make sure the ops API user may write there); see deploy/host/README.md"))
                continue
            if not _host_access(folder, os.R_OK):
                out.append(Reason(where, None,
                                  f"{folder} is not readable by the ops API process: give the ops API user read and "
                                  f"execute permission on {folder} (and execute permission on its parent folders)"))
        elif st is None:
            # A disk reading is `shutil.disk_usage` (statvfs): it needs the path reachable, not the folder readable,
            # so a database's own 0700 data folder still reads. Only a path the ops API cannot reach is refused.
            out.append(Reason(where, None,
                              f"{folder} cannot be reached by the ops API process: give the ops API user execute "
                              "permission on its parent folders"))
    return out
