"""Can a service user still write into a folder? One rule, used twice: by the `writable` reading (the ops API asks it every
tick) and by `init` (which asks it once, at setup, to draft only folders that work now).

STANDARD LIBRARY ONLY (`init` imports it, and `init` may not import the loader, pydantic or PyYAML).

The answer is COMPUTED from what the host says about the folder; no test file is written and no privilege is used:

  1. the folder exists and is a folder        (stat; gone -> "folder is gone", no access -> "folder cannot be reached")
  2. the service user may write and enter it  (owner, group or other mode bits; root may always)
  3. the filesystem is not read-only          (the superblock options of `/proc/self/mountinfo`, never `statvfs`'s per-mount
                                               flag: the host ops API runs with ProtectSystem=strict, which makes every
                                               folder it sees a read-only bind mount)
  4. blocks are free for a user who is not root  (`f_bavail > 0`; a root unit counts the ext4 reserved blocks too:
     `f_bfree > 0`)
  5. inodes are free                          (`f_favail > 0`; a filesystem with no inode limit reports `f_files == 0`: free)

`judge` returns the first condition that failed, in words: "owner is root:root, mode 755, user appsvc cannot write".
A stat that fails in a way that says nothing about the folder (an I/O error, a dead mount) is UNKNOWN: never a 0, never
a 1. Owners are never compared with a snapshot: a restart may legitimately re-own a folder; only "can it write now"
counts. A POSIX ACL or an immutable flag is not read: a folder those make unwritable still reads 1 (a missed fault, never
a false page).

Seams (all injectable, so the tests run on any machine): `stat`, `statvfs`, `realpath`, `mountinfo` (-> text) and `names`
(uid, gid -> (owner, group)).
"""
from __future__ import annotations

import os
import posixpath
import re
import stat as _stat
from collections.abc import Callable
from dataclasses import dataclass

MOUNTINFO = "/proc/self/mountinfo"
YES, NO, UNKNOWN = "yes", "no", "unknown"
DETAIL_MAX = 120            # what the readings route keeps of a detail
_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_.-]{0,31}")   # an owner name a detail may show; any other is shown as its number

GONE = "folder is gone"
UNREACHABLE = "folder cannot be reached"
NOT_A_FOLDER = "path is not a folder"
READ_ONLY = "filesystem is read-only"
NO_BLOCKS = "no free blocks"
NO_INODES = "no free inodes"


@dataclass(frozen=True)
class Account:
    uid: int
    gids: frozenset


@dataclass(frozen=True)
class Verdict:
    state: str          # YES | NO | UNKNOWN
    detail: str = ""    # NO: the first condition that failed; UNKNOWN: the short reason (an exception's name)


def lookup_account(user: str, group: str | None = None) -> Account | None:
    """The uid and every group id of the service user as the host's user database says; None when this machine has no
    user database or knows no such user (a numeric user with no entry is its number). `group` is the unit's Group=: the
    group set is then `getgrouplist(user, Group=)` — the unit's group leads and the passwd primary gid is NOT added to it
    (a deployment gives the service's folders to the Group= group, not to the login's). A numeric user with no passwd
    entry keeps its Group= as its only group; a failing `getgrouplist` leaves just the main gid."""
    try:
        import grp
        import pwd
    except ImportError:
        return None
    uid, main, name = None, None, user
    try:
        entry = pwd.getpwuid(int(user)) if user.isdigit() else pwd.getpwnam(user)
        uid, main, name = entry.pw_uid, entry.pw_gid, entry.pw_name
    except KeyError:
        if not user.isdigit():
            return None
        uid = int(user)
    if group:
        try:
            main = grp.getgrgid(int(group)).gr_gid if group.isdigit() else grp.getgrnam(group).gr_gid
        except KeyError:
            return None
    if main is None:
        return Account(uid, frozenset())
    try:
        gids = frozenset(os.getgrouplist(name, main))
    except (AttributeError, OSError):
        gids = frozenset({main})
    return Account(uid, gids)


def lookup_names(uid: int, gid: int) -> tuple[str, str]:
    """(owner, group) as a detail shows them: the name when it is a plain one, else the number."""
    owner, group = str(uid), str(gid)
    try:
        import grp
        import pwd
        owner = pwd.getpwuid(uid).pw_name
        group = grp.getgrgid(gid).gr_name
    except (ImportError, KeyError):
        pass
    return (owner if _NAME.fullmatch(owner) else str(uid)), (group if _NAME.fullmatch(group) else str(gid))


def read_mountinfo() -> str:
    try:
        with open(MOUNTINFO, encoding="utf-8", errors="replace") as fh:
            return fh.read()
    except OSError:
        return ""


def real_path(path: str) -> str:
    return posixpath.normpath(os.path.realpath(path)) if os.name == "posix" else posixpath.normpath(path)


_ESCAPE = re.compile(r"\\([0-7]{3})")


def read_only_mount(mountinfo_text: str, real: str) -> bool:
    """The filesystem that serves `real` says `ro` in its own (superblock) options. The mount that serves a path is the
    one with the longest mount point that holds it (a deeper mount shadows the ones above it); two at the same mount
    point: the last listed hides the earlier. The fields after the `-` are split on single spaces: an empty source field
    (two spaces, after a `mount --move` or a bind without a source) collapses under `.split()`, so the superblock options
    are read as the third word after the `-` however wide the gap. A text with no such mount, or an empty one, says
    False: a check that cannot be made never pages."""
    best: str | None = None
    best_len = 0
    for line in mountinfo_text.splitlines():
        head, sep, tail = line.partition(" - ")
        if not sep:
            continue
        hp = head.split()
        if len(hp) < 5:
            continue
        words = tail.split(" ")
        sopts = words[2] if len(words) > 2 else ""
        mp = _ESCAPE.sub(lambda m: chr(int(m.group(1), 8)), hp[4])
        if (mp == "/" or real == mp or real.startswith(mp.rstrip("/") + "/")) and len(mp) >= best_len:
            best = sopts
            best_len = len(mp)
    return best is not None and "ro" in best.split(",")


def may_write(st, account: Account) -> bool:
    """The user may create a file in this folder: write and search (`x`) on the one class that decides it. Root may
    always. POSIX picks one class: the owner's bits when the user owns it, else the group's when the user is in the
    group, else the others'."""
    if account.uid == 0:
        return True
    return _class_bits(st, account) & 3 == 3


def may_search(st, account: Account) -> bool:
    """The user may step through this folder (`x`); root always."""
    if account.uid == 0:
        return True
    return _class_bits(st, account) & 1 == 1


def _class_bits(st, account: Account) -> int:
    if st.st_uid == account.uid:
        return (st.st_mode >> 6) & 7
    if st.st_gid in account.gids:
        return (st.st_mode >> 3) & 7
    return st.st_mode & 7


def _gone_or_unreachable(exc: OSError) -> str | None:
    if isinstance(exc, (FileNotFoundError, NotADirectoryError)):
        return GONE
    if isinstance(exc, PermissionError):
        return UNREACHABLE
    return None


def judge(path: str, account: Account, shown_user: str, *, stat: Callable = os.stat, statvfs: Callable | None = None,
          realpath: Callable | None = None, mountinfo: Callable | None = None, names: Callable | None = None) -> Verdict:
    """YES, NO (with the first failed condition) or UNKNOWN (with the short reason) for `path` and this account.
    `shown_user` is the name a detail shows for the user."""
    statvfs = statvfs or getattr(os, "statvfs", None)
    if statvfs is None:
        return Verdict(UNKNOWN, "no statvfs here")
    try:
        st = stat(path)
    except OSError as exc:
        why = _gone_or_unreachable(exc)
        return Verdict(NO, why) if why else Verdict(UNKNOWN, type(exc).__name__)
    if not _stat.S_ISDIR(st.st_mode):
        return Verdict(NO, NOT_A_FOLDER)
    if not may_write(st, account):
        owner, group = (names or lookup_names)(st.st_uid, st.st_gid)
        shown = shown_user if _NAME.fullmatch(shown_user) or shown_user.isdigit() else "the service user"
        return Verdict(NO, f"owner is {owner}:{group}, mode {st.st_mode & 0o777:o}, user {shown} cannot write"[:DETAIL_MAX])
    # the filesystem's own options: never statvfs's per-mount flag (the ops API's namespace makes every mount read-only)
    real = (realpath or real_path)(path)
    if read_only_mount((mountinfo or read_mountinfo)(), real):
        return Verdict(NO, READ_ONLY)
    try:
        fs = statvfs(path)
    except OSError as exc:
        why = _gone_or_unreachable(exc)
        return Verdict(NO, why) if why else Verdict(UNKNOWN, type(exc).__name__)
    free = getattr(fs, "f_bfree", getattr(fs, "f_bavail", 1)) if account.uid == 0 else fs.f_bavail
    if getattr(fs, "f_blocks", 1) > 0 and free <= 0:
        return Verdict(NO, NO_BLOCKS)
    if getattr(fs, "f_files", 1) > 0 and fs.f_favail <= 0:     # f_files == 0: this filesystem has no inode limit
        return Verdict(NO, NO_INODES)
    return Verdict(YES)
