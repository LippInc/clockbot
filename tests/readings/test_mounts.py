"""What the ops API container can truly see: its own owner's mounts, read from /proc/self/mountinfo.

The samples are the shape Docker writes (overlay root, /proc, /dev, tmpfs, Docker's own file mounts, the opsdata
volume, the setup file, and the folders an owner mounts). A path is visible only when the mount that serves it is a
bind or volume the owner added; Clockbot's own mounts, the overlay root and tmpfs are not.
"""
from __future__ import annotations

import posixpath

import pytest

from clockbot.readings import mounts
from clockbot.readings.mounts import ContainerView, parse_mountinfo

SAMPLE = r"""
1500 1100 0:120 / / rw,relatime master:400 - overlay overlay rw,lowerdir=/var/lib/docker/overlay2/l/AAA,upperdir=/var/lib/docker/overlay2/x/diff,workdir=/var/lib/docker/overlay2/x/work
1501 1500 0:123 / /proc rw,nosuid,nodev,noexec,relatime - proc proc rw
1502 1500 0:124 / /dev rw,nosuid - tmpfs tmpfs rw,size=65536k,mode=755
1503 1502 0:125 / /dev/pts rw,nosuid,noexec,relatime - devpts devpts rw,gid=5,mode=620,ptmxmode=666
1504 1500 0:126 / /sys ro,nosuid,nodev,noexec,relatime - sysfs sysfs ro
1505 1504 0:127 / /sys/fs/cgroup ro,nosuid,nodev,noexec,relatime - cgroup2 cgroup rw
1507 1502 0:128 / /dev/shm rw,nosuid,nodev,noexec,relatime - tmpfs shm rw,size=65536k
1508 1500 8:1 /var/lib/docker/volumes/deploy_opsdata/_data /data rw,relatime - ext4 /dev/sda1 rw,discard
1509 1500 8:1 /root/clockbot.yaml /etc/clockbot/clockbot.yaml ro,relatime - ext4 /dev/sda1 rw,discard
1510 1500 8:1 /var/lib/docker/containers/abc/resolv.conf /etc/resolv.conf rw,relatime - ext4 /dev/sda1 rw,discard
1511 1500 8:1 /var/lib/docker/containers/abc/hostname /etc/hostname rw,relatime - ext4 /dev/sda1 rw,discard
1512 1500 8:1 /var/lib/docker/containers/abc/hosts /etc/hosts rw,relatime - ext4 /dev/sda1 rw,discard
1513 1500 0:129 / /tmp rw,nosuid,nodev,noexec,relatime - tmpfs tmpfs rw
1514 1500 8:17 /srv/app/logs /srv/app/logs ro,relatime - ext4 /dev/sdb1 rw
1515 1500 8:17 /srv/app/uploads /srv/app/uploads rw,relatime - ext4 /dev/sdb1 rw
1516 1500 8:1 /var/lib/docker/volumes/applogs/_data /var/log/app rw,relatime - ext4 /dev/sda1 rw,discard
1517 1500 0:131 / /mnt/nas rw,relatime - nfs4 srv:/export rw,vers=4.2
1518 1500 8:17 /srv/frozen /srv/frozen rw,relatime - ext4 /dev/sdb1 ro
1519 1500 8:17 /srv/with\040space /srv/with\040space rw,relatime - ext4 /dev/sdb1 rw
1520 1500 0:132 / /scratch rw,relatime - tmpfs tmpfs rw
1521 1500 8:17 /srv/app/uploads/inner /srv/app/uploads/inner ro,relatime - ext4 /dev/sdb1 rw
1522 1500 8:17 /srv/h/child /srv/hidden/child rw,relatime shared:1 master:2 - ext4 /dev/sdb1 rw
1523 1500 0:133 / /srv/hidden rw,relatime - tmpfs tmpfs rw
1524 1500 8:1 /usr/bin/docker-init /sbin/docker-init ro,relatime - ext4 /dev/sda1 rw,discard
1525 1500 8:17 /srv/tab\011name /srv/tab\011name rw,relatime shared:3 master:4 propagate_from:5 - ext4 /dev/sdb1 rw
1526 1500 8:17 /srv/nl\012x /srv/nl\012x rw,relatime - ext4 /dev/sdb1 rw
1527 1500 8:17 /srv/back\134slash /srv/back\134slash rw,relatime - ext4 /dev/sdb1 rw
1528 1500 0:134 / /mnt/membind rw,relatime - tmpfs tmpfs rw
1529 1500 8:17 /srv/dup /srv/dup rw,relatime - ext4 /dev/sdb1 rw
1530 1500 0:135 / /srv/dup rw,relatime - tmpfs tmpfs rw
"""


@pytest.fixture
def view():
    return ContainerView(parse_mountinfo(SAMPLE), own=("/data", "/etc/clockbot/clockbot.yaml"),
                         realpath=posixpath.normpath, access=lambda p, w: True)


def test_parser_reads_fields_options_and_octal_escapes():
    ms = {m.mountpoint: m for m in parse_mountinfo(SAMPLE)}
    assert ms["/"].fstype == "overlay"
    assert ms["/srv/app/logs"].root == "/srv/app/logs" and ms["/srv/app/logs"].fstype == "ext4"
    assert "ro" in ms["/srv/app/logs"].options and "rw" in ms["/srv/app/logs"].super_options
    assert "/srv/with space" in ms                      # \040 is a space
    assert ms["/var/log/app"].root == "/var/lib/docker/volumes/applogs/_data"


def test_parser_skips_a_line_it_cannot_read():
    got = parse_mountinfo("garbage\n\n1 2 3:4 / /x rw - ext4 /dev/x rw\nshort - line\n")
    assert [m.mountpoint for m in got] == ["/x"]


@pytest.mark.parametrize("path", ["/", "/var", "/var/log", "/var/log/syslog", "/tmp", "/tmp/x", "/data", "/data/runs",
                                  "/etc/clockbot/clockbot.yaml", "/etc/hosts", "/etc/resolv.conf", "/proc",
                                  "/proc/1", "/sys/fs/cgroup", "/dev/shm", "/app", "/scratch", "/home/app"])
def test_not_the_owners_mounts_are_not_visible(view, path):
    # the overlay root, tmpfs, pseudo filesystems, Docker's file mounts and Clockbot's own are not the owner's folders
    assert view.verdict(path).ok is False
    assert view.verdict(path).code == ("memory_fs" if path in ("/tmp", "/tmp/x", "/scratch") else "not_mounted")


@pytest.mark.parametrize("path", ["/srv/app/logs", "/srv/app/logs/sub", "/srv/app/uploads", "/var/log/app",
                                  "/var/log/app/x/y", "/mnt/nas", "/srv/with space", "/srv/frozen"])
def test_the_owners_binds_volumes_and_network_mounts_are_visible(view, path):
    assert view.verdict(path).ok is True


def test_a_path_is_judged_by_the_mount_that_serves_it(view):
    # /srv/app/uploads/inner is a read-only mount stacked inside a writable one
    assert view.verdict("/srv/app/uploads/other", writable=True).ok
    v = view.verdict("/srv/app/uploads/inner/x", writable=True)
    assert not v.ok and v.code == "read_only"


def test_writable_needs_a_read_write_mount_and_a_read_write_filesystem(view):
    assert view.verdict("/srv/app/uploads", writable=True).ok
    ro_bind = view.verdict("/srv/app/logs", writable=True)
    assert not ro_bind.ok and ro_bind.code == "read_only" and "writable" in ro_bind.why
    ro_fs = view.verdict("/srv/frozen", writable=True)
    assert not ro_fs.ok and ro_fs.code == "read_only"
    assert view.verdict("/srv/app/logs", writable=False).ok       # a reading needs no write


def test_writable_also_needs_the_ops_api_user_to_be_able_to_write(view):
    v = ContainerView(parse_mountinfo(SAMPLE), own=("/data",), realpath=posixpath.normpath, access=lambda p, w: w is False)
    got = v.verdict("/srv/app/uploads", writable=True)
    assert not got.ok and got.code == "not_writable" and "writable" in got.why
    assert v.verdict("/srv/app/uploads", writable=False).ok        # a reading never asks


def test_a_symlink_out_of_the_mount_is_judged_where_it_lands():
    links = {"/srv/app/logs/escape": "/var/log"}
    v = ContainerView(parse_mountinfo(SAMPLE), own=("/data",), access=lambda p, w: True,
                      realpath=lambda p: links.get(p, p))
    assert v.verdict("/srv/app/logs/escape").code == "not_mounted"


def test_relative_and_empty_paths_are_not_visible(view):
    assert view.verdict("srv/app/logs").ok is False
    assert view.verdict("").ok is False


def test_an_unreadable_mount_table_sees_nothing():
    assert ContainerView([], own=()).verdict("/srv/app/logs").ok is False


def test_load_view_reads_the_file_it_is_given(tmp_path):
    f = tmp_path / "mountinfo"
    f.write_text(SAMPLE, encoding="utf-8")
    v = mounts.load_view(str(f), own=("/data",), realpath=posixpath.normpath, access=lambda p, w: True)
    assert v.verdict("/srv/app/logs").ok and not v.verdict("/var/log").ok
    with pytest.raises(OSError):
        mounts.load_view(str(tmp_path / "missing"))


def test_compose_lines_name_the_same_path_on_both_sides():
    ro = mounts.compose_line("/var/log/app", writable=False)
    rw = mounts.compose_line("/srv/app/logs", writable=True)
    assert "source: /var/log/app, target: /var/log/app" in ro and "read_only: true" in ro
    assert "source: /srv/app/logs, target: /srv/app/logs" in rw and "read_only" not in rw


def test_an_active_view_refuses_what_it_cannot_see_and_none_refuses_nothing(view):
    try:
        mounts.activate(None)
        assert mounts.refusal("/var/log") is None
        mounts.activate(view)
        assert "mounted" in mounts.refusal("/var/log")
        assert mounts.refusal("/srv/app/logs") is None
    finally:
        mounts.activate(None)


def test_a_mounted_folder_the_ops_api_user_cannot_enter_is_not_readable():
    # a bind can be mounted yet unreachable: a parent folder inside the container (the image's /root is private) or the
    # folder's own mode keeps the ops API's user out, so every stat would fail; the reading is refused up front
    v = ContainerView(parse_mountinfo(SAMPLE), own=("/data",), realpath=posixpath.normpath, access=lambda p, w: False)
    got = v.verdict("/srv/app/logs")
    assert not got.ok and got.code == "not_readable" and "uid" in got.why


@pytest.mark.skipif(not hasattr(__import__("os"), "geteuid") or __import__("os").name != "posix", reason="needs posix modes")
def test_can_enters_a_folder_and_reads_a_plain_file(tmp_path):
    d = tmp_path / "logs"
    d.mkdir()
    f = d / "app.log"
    f.write_text("x", encoding="utf-8")
    f.chmod(0o644)                                    # a file with no execute bit is still readable
    assert mounts._can(str(d), False) and mounts._can(str(f), False)
    assert mounts._can(str(d), True)
    assert not mounts._can(str(tmp_path / "missing"), False)


