"""What the ops API container can truly see: the folders its owner mounted into it.

In the Docker install the ops API is a container, so `shutil.disk_usage("/var/log")` answers for the container's own
overlay root, a tmpfs or Clockbot's own volume, never the owner's host. A disk reading, or a `compress_logs` folder,
therefore counts only when it lies inside a bind or volume mount the owner added to the ops API container; anything
else is refused at start (`clockbot.opsapi.launch`) and read as not_checked afterwards, never as a number.

The mount table is `/proc/self/mountinfo` (`parse_mountinfo` is a pure parser, no shell-out). A path is judged by
the mount that serves it: the last one listed that holds the path (a mount made later hides an earlier one at the
same mount point or above it).
That mount is the owner's unless it is
  - the root (`/`: the image's overlay, or whatever graph driver Docker uses),
  - a pseudo or memory filesystem (tmpfs, proc, sysfs, devpts, cgroup, ...: `/tmp` is one),
  - under `/proc`, `/sys` or `/dev`,
  - a file Docker puts in every container (`/etc/hosts`, `/etc/hostname`, `/etc/resolv.conf`, `/sbin/docker-init`),
  - or Clockbot's own: the data volume and the setup file (`own`).

The host install does not use any of this: the ops API is on the host, and no view is active.
"""
from __future__ import annotations

import os
import posixpath
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass

MOUNTINFO = "/proc/self/mountinfo"
# Files Docker puts in every container: the resolver files, and (compose `init: true`) the host's docker-init binary.
DOCKER_FILES = ("/etc/hosts", "/etc/hostname", "/etc/resolv.conf", "/sbin/docker-init", "/usr/sbin/docker-init")
MEMORY_FS = frozenset({"tmpfs", "ramfs"})
SYSTEM_TREES = ("/proc", "/sys", "/dev")
NOT_FOLDER_FS = frozenset({
    "overlay", "overlayfs", "aufs", "tmpfs", "ramfs", "rootfs", "proc", "sysfs", "devtmpfs", "devpts", "mqueue",
    "cgroup", "cgroup2", "securityfs", "debugfs", "tracefs", "pstore", "configfs", "fusectl", "binfmt_misc",
    "hugetlbfs", "bpf", "nsfs", "autofs", "selinuxfs", "efivarfs", "shm"})
DOCS = 'deploy/docker/README.md, section "Disks and log folders"'

_ESCAPE = re.compile(r"\\([0-7]{3})")


def _unescape(text: str) -> str:
    return _ESCAPE.sub(lambda m: chr(int(m.group(1), 8)), text)


@dataclass(frozen=True)
class Mount:
    mountpoint: str
    root: str                      # the path inside the filesystem that is mounted here (a bind's host subfolder)
    options: frozenset[str]        # per-mount options (rw/ro ...)
    fstype: str
    source: str
    super_options: frozenset[str]  # the filesystem's own options (a read-only filesystem says ro here)

    @property
    def writable(self) -> bool:
        return "rw" in self.options and "ro" not in self.options and "ro" not in self.super_options


def parse_mountinfo(text: str) -> list[Mount]:
    """The mounts of a `/proc/self/mountinfo` text, in file order. A line that is not in the format is skipped:
    `id parent major:minor root mountpoint options [optional fields...] - fstype source super_options`."""
    out: list[Mount] = []
    for line in text.splitlines():
        parts = line.split()
        if len(parts) < 10 or "-" not in parts[6:]:
            continue
        dash = parts.index("-", 6)
        if len(parts) < dash + 4:
            continue
        out.append(Mount(
            mountpoint=_unescape(parts[4]), root=_unescape(parts[3]),
            options=frozenset(parts[5].split(",")), fstype=parts[dash + 1], source=_unescape(parts[dash + 2]),
            super_options=frozenset(parts[dash + 3].split(","))))
    return out


@dataclass(frozen=True)
class Verdict:
    ok: bool
    code: str      # ok | not_mounted | memory_fs | missing | read_only | not_writable | not_readable | relative
    why: str


def _can(path: str, writable: bool) -> bool:
    """This process (its effective user) can enter (a folder) or read `path`, and write in it when `writable`."""
    flags = os.R_OK | (os.X_OK if os.path.isdir(path) else 0) | (os.W_OK if writable else 0)
    if os.access in getattr(os, "supports_effective_ids", ()):
        return os.access(path, flags, effective_ids=True)
    return os.access(path, flags)


def _exists(path: str) -> bool:
    """False only when the path is truly missing. `os.path.exists` also says False on a permission error, which would
    report a folder the ops API user cannot enter as "does not exist"; here that reaches the access test instead."""
    try:
        os.stat(path)
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError:
        return True
    return True


def _own_writable(path: str) -> bool:
    return _can(path, True)


def _resolve(path: str) -> str:
    return os.path.realpath(path) if os.name == "posix" else posixpath.normpath(path)


class ContainerView:
    """The owner's mounts of this container, from a parsed mount table."""

    def __init__(self, table: Iterable[Mount], own: Iterable[str] = ("/data",),
                 realpath: Callable[[str], str] | None = None,
                 access: Callable[[str, bool], bool] | None = None,
                 exists: Callable[[str], bool] | None = None):
        self.table = list(table)
        self.own = frozenset(posixpath.normpath(p) for p in own if p)
        self.realpath = realpath or _resolve
        self.access = access or _can
        # a caller that fakes `access` fakes the file system too: its paths are not on this machine
        self.exists = exists or (_exists if access is None else (lambda _p: True))

    def _owners(self, m: Mount) -> bool:
        mp = m.mountpoint
        if mp == "/" or mp in self.own or mp in DOCKER_FILES:
            return False
        if any(mp == t or mp.startswith(t + "/") for t in SYSTEM_TREES):
            return False
        return m.fstype not in NOT_FOLDER_FS

    def serving(self, path: str) -> Mount | None:
        """The mount that serves an absolute, resolved path: the last one listed that holds it (a later mount at the
        same mount point, or above it, hides an earlier one: `mountinfo` lists mounts in the order they were made)."""
        best: Mount | None = None
        for m in self.table:
            mp = m.mountpoint
            if mp == "/" or path == mp or path.startswith(mp.rstrip("/") + "/"):
                best = m
        return best

    def verdict(self, path: str, writable: bool = False) -> Verdict:
        if not isinstance(path, str) or not path.startswith("/"):
            return Verdict(False, "relative", "not an absolute path")
        try:
            real = posixpath.normpath(self.realpath(path))
        except (OSError, ValueError):
            return Verdict(False, "not_mounted", "cannot be resolved in this container")
        m = self.serving(real)
        if (m is not None and m.fstype in MEMORY_FS and m.mountpoint not in self.own and m.mountpoint not in DOCKER_FILES
                and not any(m.mountpoint == t or m.mountpoint.startswith(t + "/") for t in SYSTEM_TREES)):
            return Verdict(False, "memory_fs", "on a memory filesystem (tmpfs, the container's own or a host one you "
                                               "bound): that is not read as a disk and compress_logs does not work "
                                               "in it, so use a folder on a real disk")
        if m is None or not self._owners(m):
            return Verdict(False, "not_mounted",
                           "not a folder mounted into this container, so it would read the container's own disk")
        if not self.exists(real):
            return Verdict(False, "missing", "does not exist in this container (it is not under the mount's folder: "
                                             "create it on the host, or fix the path)")
        if writable:
            if not m.writable:
                return Verdict(False, "read_only", "on a read-only mount, and this needs a folder the ops API can "
                                                    "write (writable)")
        if not self.access(real, writable):
            uid = os.geteuid() if hasattr(os, "geteuid") else "the ops API's"
            if writable:
                return Verdict(False, "not_writable", f"not writable by the ops API's user (uid {uid}): the folder's "
                                                      "permissions on the host must let that user write")
            return Verdict(False, "not_readable", f"mounted, but the ops API's user (uid {uid}) cannot enter and read "
                                                  "it: it, and every folder above it inside the container, must let that user in")
        return Verdict(True, "ok", "a folder mounted into this container")


def own_mounts(env, profile_path: str = "") -> tuple[str, ...]:
    """Clockbot's own mount points: the data volume (`DATA_DIR`, /data) and the setup file."""
    data = (env.get("DATA_DIR") or "/data").strip() or "/data"
    return tuple(p for p in ("/data", data, profile_path.strip()) if p)


def load_view(path: str = MOUNTINFO, own: Iterable[str] = ("/data",),
              realpath: Callable[[str], str] | None = None,
              access: Callable[[str, bool], bool] | None = None) -> ContainerView:
    """The view from a mountinfo file (OSError when it cannot be read)."""
    with open(path, encoding="utf-8", errors="replace") as fh:
        return ContainerView(parse_mountinfo(fh.read()), own, realpath, access)


def compose_line(path: str, writable: bool) -> str:
    """The compose line that mounts `path` at the same path inside the ops API container."""
    ro = "" if writable else ", read_only: true"
    return f"- {{type: bind, source: {path}, target: {path}{ro}, bind: {{create_host_path: false}}}}"


# ---- the one view the running ops API asks (set by the launcher; None = the ops API is on the host) ------------
_active: ContainerView | None = None
_unreadable: str = ""


def activate(view: ContainerView | None, unreadable: str = "") -> None:
    """Set the view (None: the ops API is on the host). `unreadable` says why the mount table could not be read; the
    view is then empty and refuses everything."""
    global _active, _unreadable
    _active, _unreadable = view, unreadable


def unreadable() -> str:
    return _unreadable


def active() -> ContainerView | None:
    return _active


def folder_problem(path: str) -> str | None:
    """Why `path` is not a folder this process can compress logs in (None: it can). In the container install the folder
    must be inside a writable mount of the owner's that the ops API's user can write; on the host it must be a folder
    this user can write."""
    view = _active
    if view is not None:
        v = view.verdict(path, True)
        return None if v.ok else v.why
    if not os.path.isdir(path):
        return "not a folder here"
    return None if _own_writable(path) else "not writable by the ops API's user (writable is needed)"


def refusal(path: str, writable: bool = False) -> str | None:
    """Why the active view does not see `path` (None: seen, or no view is active)."""
    view = _active
    if view is None:
        return None
    v = view.verdict(path, writable)
    return None if v.ok else v.why
