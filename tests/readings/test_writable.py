"""The `writable` reading (lane detect-write): 1 while the app's service user can still write in a folder, else 0.

COMPUTED from owner, mode, mount and free space; never by writing. Every test runs on any machine: the stat, the statvfs,
the mount table, the user database and the owner names are seams (`clockbot/folderwrite.py`). One real-Linux test at the end.

Each check names its known-bad in the docstring ("Known-bad:"): the wrong behaviour that turns it red.
"""
from __future__ import annotations

import asyncio
import os
import stat as st_mod
import sys
from types import SimpleNamespace

import pytest

from clockbot import folderwrite as fw
from clockbot.readings import NOT_CHECKED, OK, writable_reading, writable_value
from clockbot.readings import writable as writable_mod

NOW = 1_000.0
PATH = "/srv/app/content/images"
SVC_UID, SVC_GID = 1001, 1001
ACCOUNT = fw.Account(SVC_UID, frozenset({SVC_GID}))
RW_MOUNTS = "36 1 8:1 / / rw,relatime shared:1 - ext4 /dev/sda1 rw,errors=remount-ro\n"
RO_MOUNTS = "36 1 8:1 / / rw,relatime shared:1 - ext4 /dev/sda1 ro,errors=remount-ro\n"


def dir_stat(mode=0o755, uid=SVC_UID, gid=SVC_GID, kind=st_mod.S_IFDIR):
    return SimpleNamespace(st_mode=kind | mode, st_uid=uid, st_gid=gid)


def vfs(blocks=1000, bavail=500, files=100, favail=50, flag=0):
    return SimpleNamespace(f_blocks=blocks, f_bavail=bavail, f_files=files, f_favail=favail, f_flag=flag)


class FakeHost:
    """A one-folder host: change its attributes between reads, as a restart or a full disk would."""

    def __init__(self, **kw):
        self.st = kw.get("st", dir_stat())
        self.fs = kw.get("fs", vfs())
        self.mounts = kw.get("mounts", RW_MOUNTS)
        self.raises = None

    def stat(self, path):
        if self.raises:
            raise self.raises
        return self.st

    def statvfs(self, path):
        return self.fs

    def seams(self):
        return dict(stat=self.stat, statvfs=self.statvfs, realpath=lambda p: p, mountinfo=lambda: self.mounts,
                    names=lambda uid, gid: ({0: "root", SVC_UID: "appsvc"}.get(uid, str(uid)),
                                            {0: "root", SVC_GID: "appsvc"}.get(gid, str(gid))))

    def read(self, user="appsvc", group=None, account=None):
        acct = account if account is not None else (lambda u, g: ACCOUNT)
        return writable_value("web.writable_images", PATH, user, group, NOW, account=acct, **self.seams())


def test_a_writable_folder_reads_1_and_is_trusted():
    v = FakeHost().read()
    assert (v.state, v.value, v.source, v.trust, v.why) == (OK, 1, "writable", "TRUSTED", None)


def test_owner_changed_to_root_with_mode_755_reads_0_with_the_owner_detail():
    """The planted fault: the same folder reads 1, then its owner becomes root with mode 755 and the service user is
    not root: 0, and the detail names owner, mode and user. Known-bad: a reading that only looks the folder exists
    (reads 1 after the change), or one that compares the owner with a snapshot (no 0 without a snapshot)."""
    host = FakeHost()
    assert host.read().value == 1
    host.st = dir_stat(0o755, uid=0, gid=0)
    v = host.read()
    assert (v.state, v.value, v.trust) == (OK, 0, "TRUSTED")
    assert v.why == "owner is root:root, mode 755, user appsvc cannot write"


def test_a_legitimate_reown_to_the_service_user_never_reads_0():
    """Known-bad: a snapshot compare of owners (a restart that re-owns the folder to the user still reads 1)."""
    host = FakeHost(st=dir_stat(0o700, uid=0, gid=0))
    assert host.read().value == 0
    host.st = dir_stat(0o700, uid=SVC_UID, gid=SVC_GID)
    assert host.read().value == 1


def test_root_may_write_a_folder_whatever_its_mode():
    """Known-bad: mode bits applied to root too (a root service reads 0 on a 000 folder it can write)."""
    host = FakeHost(st=dir_stat(0o000, uid=5, gid=5))
    assert host.read(user="root", account=lambda u, g: fw.Account(0, frozenset({0}))).value == 1


def test_group_write_counts_for_a_group_member_and_needs_search_too():
    """Known-bad: only the owner bits read (a group-writable folder reads 0), or `w` without `x` counts."""
    host = FakeHost(st=dir_stat(0o775, uid=0, gid=SVC_GID))
    assert host.read().value == 1
    host.st = dir_stat(0o760, uid=0, gid=SVC_GID)       # group may write but not enter: no file can be made
    assert host.read().value == 0
    host.st = dir_stat(0o757, uid=0, gid=5)             # others may: the user is neither owner nor in the group
    assert host.read().value == 1
    host.st = dir_stat(0o707, uid=0, gid=SVC_GID)       # POSIX uses the group class, which says no
    assert host.read().value == 0


def test_a_read_only_filesystem_reads_0_from_the_superblock_options():
    host = FakeHost(mounts=RO_MOUNTS)
    v = host.read()
    assert (v.value, v.why) == (0, "filesystem is read-only")


def test_the_per_mount_statvfs_flag_never_says_read_only():
    """The host ops API runs with ProtectSystem=strict: statvfs says ST_RDONLY for every folder it sees. Known-bad: a
    reading that takes `f_flag & ST_RDONLY` (every folder reads 0, so every healthy app would page)."""
    host = FakeHost(fs=vfs(flag=1), mounts=RW_MOUNTS)       # 1 == ST_RDONLY
    assert host.read().value == 1


def test_the_mount_that_serves_the_folder_is_the_longest_holder_and_ties_go_to_the_last_listed():
    """The mount that serves a folder is the one with the longest mount point that holds it (a deeper mount shadows the
    ones above it); two at the same point: the last listed hides the earlier. Known-bad: the last LISTED holder wins even
    when a deeper mount listed before it serves the folder (a later `/ ro` line pages a writable folder)."""
    text = RW_MOUNTS + "40 36 8:2 / /srv rw shared:2 - ext4 /dev/sdb1 ro\n"
    host = FakeHost(mounts=text)
    assert host.read().why == "filesystem is read-only"
    other = FakeHost(mounts=text + "41 40 8:3 / /srv/app rw shared:3 - ext4 /dev/sdc1 rw\n")
    assert other.read().value == 1
    tie = FakeHost(mounts=RW_MOUNTS + "40 36 8:2 / /srv/app/content rw shared:2 - ext4 /dev/sdb1 rw\n"
                   "41 40 8:3 / /srv/app/content ro shared:3 - ext4 /dev/sdc1 ro\n")
    assert tie.read().why == "filesystem is read-only"          # the same mount point twice: the last listed wins
    late = FakeHost(mounts=RW_MOUNTS + "40 36 8:2 / /srv/app rw shared:2 - ext4 /dev/sdb1 rw\n"
                    "41 40 8:3 / / ro shared:3 - ext4 /dev/sdc1 ro\n")
    assert late.read().value == 1


def test_a_mount_line_with_an_empty_source_field_is_parsed():
    """Some mounts (a bind, a move) leave the source field empty: two spaces where it would be. Known-bad: the line is
    skipped as too short, so a read-only mount on the folder's path is never seen (reads 1 on a ro mount)."""
    text = RW_MOUNTS + "70 25 0:99 / /srv/app rw - tmpfs  ro\n"
    assert FakeHost(mounts=text).read().why == "filesystem is read-only"


def test_a_mount_moved_by_mount_move_reads_its_own_options():
    """A `mount --move` leaves the source field empty and every field after the `-` shifts left. Known-bad: fixed field
    positions read the wrong word, so the moved mount's own `ro` (or `rw`) is missed."""
    moved = ("25 1 8:1 / / rw - ext4 /dev/sda1 rw\n"
             "30 60 8:17 / /srv/data ro - ext4 /dev/sdb1 ro\n"
             "60 25 8:33 / /srv rw - ext4 /dev/sdc1 rw\n")
    assert fw.read_only_mount(moved, "/srv/data/x") is True
    assert fw.read_only_mount(moved, "/opt/elsewhere") is False


def test_no_free_blocks_reads_0():
    v = FakeHost(fs=vfs(bavail=0)).read()
    assert (v.value, v.why) == (0, "no free blocks")


def test_a_root_service_counts_the_reserved_blocks_too():
    """LOW-4. Known-bad: `f_bavail` applied to a root unit too (ext4 holds blocks back for root: a root service on a
    disk with only its reserved blocks left reads 0 and pages a healthy app)."""
    reserved = SimpleNamespace(f_blocks=1000, f_bavail=0, f_bfree=200, f_files=100, f_favail=50, f_flag=0)
    root = fw.Account(0, frozenset({0}))
    assert FakeHost(fs=reserved).read(user="root", account=lambda u, g: root).value == 1
    empty = SimpleNamespace(f_blocks=1000, f_bavail=0, f_bfree=0, f_files=100, f_favail=50, f_flag=0)
    assert FakeHost(fs=empty).read(user="root", account=lambda u, g: root).why == "no free blocks"
    assert FakeHost(fs=reserved).read().why == "no free blocks"     # a non-root user: the reserved blocks stay locked


def test_group_set_uses_getgrouplist_on_the_group_and_drops_the_passwd_gid(monkeypatch):
    """LOW-3. Known-bad: the passwd primary gid stays in the set when the unit sets Group= (the folder is owned by the
    Group= group; a stale passwd gid can make a group-writable folder read 1 for a user who is not in it)."""
    fake_pwd = SimpleNamespace(getpwnam=lambda n: SimpleNamespace(pw_name=n, pw_uid=1001, pw_gid=33),
                               getpwuid=lambda u: SimpleNamespace(pw_name="appsvc", pw_uid=u, pw_gid=33))
    fake_grp = SimpleNamespace(getgrnam=lambda n: SimpleNamespace(gr_name=n, gr_gid=44),
                               getgrgid=lambda g: SimpleNamespace(gr_name="g", gr_gid=g))
    monkeypatch.setitem(sys.modules, "pwd", fake_pwd)
    monkeypatch.setitem(sys.modules, "grp", fake_grp)
    monkeypatch.setattr(os, "getgrouplist", lambda name, gid: [gid, 55], raising=False)
    assert fw.lookup_account("appsvc", "www-data") == fw.Account(1001, frozenset({44, 55}))   # 33 is NOT in the set
    assert fw.lookup_account("appsvc", None) == fw.Account(1001, frozenset({33, 55}))         # no Group=: the passwd gid leads


def test_a_numeric_user_with_no_passwd_entry_keeps_its_group_set(monkeypatch):
    """LOW-3. Known-bad: Group= dropped for a numeric User= with no passwd entry (a rootless service has no passwd
    entry; the unit's group is all it has), and getgrouplist's failure losing the group."""
    def no_entry(uid):
        raise KeyError(uid)
    def broken(name, gid):
        raise OSError("no user database entry")
    fake_pwd = SimpleNamespace(getpwuid=no_entry)
    fake_grp = SimpleNamespace(getgrnam=lambda n: SimpleNamespace(gr_name=n, gr_gid=44),
                               getgrgid=lambda g: SimpleNamespace(gr_name="g", gr_gid=g))
    monkeypatch.setitem(sys.modules, "pwd", fake_pwd)
    monkeypatch.setitem(sys.modules, "grp", fake_grp)
    monkeypatch.setattr(os, "getgrouplist", broken, raising=False)
    assert fw.lookup_account("1001", "www-data") == fw.Account(1001, frozenset({44}))
    assert fw.lookup_account("1001", None) == fw.Account(1001, frozenset())


def test_no_free_inodes_reads_0():
    v = FakeHost(fs=vfs(favail=0)).read()
    assert (v.value, v.why) == (0, "no free inodes")


def test_a_filesystem_with_no_inode_limit_or_no_size_is_not_full():
    """btrfs and some fuse mounts report f_files 0 and f_blocks 0. Known-bad: `f_favail > 0` alone (every such folder
    reads 0: a false page on a healthy app)."""
    assert FakeHost(fs=vfs(files=0, favail=0)).read().value == 1
    assert FakeHost(fs=vfs(blocks=0, bavail=0)).read().value == 1


def test_a_folder_that_is_gone_reads_0():
    host = FakeHost()
    host.raises = FileNotFoundError(2, "gone")
    v = host.read()
    assert (v.state, v.value, v.why) == (OK, 0, "folder is gone")


def test_a_folder_that_cannot_be_reached_reads_0_not_a_missing_reading():
    """A missing impact reading makes every incident a hand-over (rules.py read_impact). Known-bad: EACCES on stat as
    not_checked."""
    host = FakeHost()
    host.raises = PermissionError(13, "denied")
    v = host.read()
    assert (v.state, v.value, v.why) == (OK, 0, "folder cannot be reached")


def test_a_stat_that_says_nothing_about_the_folder_is_not_checked():
    """An I/O error or a dead mount is neither a 1 nor a 0. Known-bad: any OSError as 0."""
    host = FakeHost()
    host.raises = OSError(5, "I/O error")
    v = host.read()
    assert (v.state, v.value, v.why) == (NOT_CHECKED, None, "OSError")


def test_a_file_where_the_folder_was_reads_0():
    v = FakeHost(st=dir_stat(kind=st_mod.S_IFREG)).read()
    assert (v.value, v.why) == (0, "path is not a folder")


def test_an_unknown_user_is_not_checked_never_a_0():
    v = FakeHost().read(account=lambda u, g: None)
    assert (v.state, v.value, v.why) == (NOT_CHECKED, None, "the user is unknown here")


def test_the_real_name_lookup_keeps_plain_names_only(monkeypatch):
    """The detail is read by a model: an owner name out of the user database that is not plain text never reaches it.
    Known-bad: the raw name in the detail."""
    fake_pwd = SimpleNamespace(getpwuid=lambda uid: SimpleNamespace(pw_name="a b\nc"))
    fake_grp = SimpleNamespace(getgrgid=lambda gid: SimpleNamespace(gr_name="ok_group"))
    monkeypatch.setitem(sys.modules, "pwd", fake_pwd)
    monkeypatch.setitem(sys.modules, "grp", fake_grp)
    assert fw.lookup_names(7, 8) == ("7", "ok_group")


def test_the_detail_is_short():
    host = FakeHost(st=dir_stat(0o755, uid=0, gid=0))
    v = host.read(user="u" * 64)
    assert len(v.why) <= fw.DETAIL_MAX


def test_a_user_that_is_not_a_plain_name_is_not_shown():
    host = FakeHost(st=dir_stat(0o755, uid=0, gid=0))
    v = host.read(user="bad user\n")
    assert "bad user" not in v.why and "the service user" in v.why


def test_reading_through_the_declared_reading_object():
    host = FakeHost(st=dir_stat(0o755, uid=0, gid=0))
    reading = SimpleNamespace(writable=PATH, user="appsvc", group=None)
    v = writable_reading("web.writable_images", reading, NOW, account=lambda u, g: ACCOUNT, **host.seams())
    assert (v.value, v.name) == (0, "web.writable_images")


async def test_a_hung_stat_reads_not_checked_and_a_second_call_reads_busy(monkeypatch):
    """Known-bad: the stat on the event loop (the tick hangs) or a new stat started on top of the hung one."""
    import threading
    gate = threading.Event()

    def hang(*a, **k):
        gate.wait(5)
        return ok_value

    ok_value = writable_mod.ok("x", 1, "writable", NOW)
    monkeypatch.setattr(writable_mod, "writable_reading", hang)
    reading = SimpleNamespace(writable=PATH, user="u", group=None)
    first = await writable_mod.writable_reading_async("web.w", reading, NOW, timeout_s=0.05)
    assert (first.state, first.why) == (NOT_CHECKED, "timeout")
    second = await writable_mod.writable_reading_async("web.w", reading, NOW, timeout_s=0.05)
    assert (second.state, second.why) == (NOT_CHECKED, "busy")
    gate.set()
    await asyncio.sleep(0.2)


# ---- the one real-Linux test ---------------------------------------------------------------------------------------------
@pytest.mark.skipif(not sys.platform.startswith("linux") or not hasattr(os, "geteuid"), reason="Linux only: real modes and users")
def test_a_real_folder_reads_1_then_0_after_chmod(tmp_path):
    """Known-bad: a reading that does not look at the mode bits. Not run as root (root may write anything)."""
    if os.geteuid() == 0:
        pytest.skip("root may write any folder")
    folder = tmp_path / "data"
    folder.mkdir()
    acct = fw.lookup_account(str(os.geteuid()))
    assert acct is not None
    os.chmod(folder, 0o755)
    ok_v = writable_value("r", str(folder), str(os.geteuid()), None, NOW)
    assert (ok_v.state, ok_v.value) == (OK, 1), ok_v
    os.chmod(folder, 0o555)
    try:
        bad = writable_value("r", str(folder), str(os.geteuid()), None, NOW)
    finally:
        os.chmod(folder, 0o755)
    assert (bad.state, bad.value) == (OK, 0) and "cannot write" in bad.why, bad
