"""Fix run 1 (review of lane/docker-disks): overmounts, escapes, ties, Docker's init binary, tmpfs wording, missing folders."""
from __future__ import annotations

import posixpath

import pytest

from clockbot.readings import mounts
from clockbot.readings.mounts import ContainerView, parse_mountinfo
from tests.readings.test_mounts import SAMPLE, view  # noqa: F401  (the fixture)

TAB, NL, BACKSLASH = chr(9), chr(10), chr(92)


def test_parser_reads_octal_escapes_and_several_optional_fields():
    ms = {m.mountpoint: m for m in parse_mountinfo(SAMPLE)}
    assert "/srv/tab" + TAB + "name" in ms and "/srv/nl" + NL + "x" in ms
    assert "/srv/back" + BACKSLASH + "slash" in ms                          # \011 \012 \134
    assert ms["/srv/hidden/child"].fstype == "ext4"
    assert ms["/srv/hidden/child"].options == frozenset({"rw", "relatime"})   # optional fields are not options


@pytest.mark.parametrize("path", ["/srv/tab" + TAB + "name/x", "/srv/nl" + NL + "x", "/srv/back" + BACKSLASH + "slash"])
def test_escaped_mount_points_are_judged_like_any_other(view, path):  # noqa: F811
    assert view.verdict(path).ok


def test_a_mount_hidden_by_a_later_mount_is_not_the_one_judged(view):  # noqa: F811
    # /srv/hidden/child is a bind, but a tmpfs was mounted over /srv/hidden after it
    got = view.verdict("/srv/hidden/child/x")
    assert not got.ok and got.code == "memory_fs"


def test_a_tie_at_one_mount_point_goes_to_the_last_listed(view):  # noqa: F811
    assert view.verdict("/srv/dup").code == "memory_fs"
    assert view.verdict("/srv/dup/x").code == "memory_fs"


def test_docker_init_is_not_the_owners_mount(view):  # noqa: F811
    # `init: true` makes Docker bind the host's docker-init binary at /sbin/docker-init: ext4, a host file system
    assert view.verdict("/sbin/docker-init").code == "not_mounted"


def test_a_host_tmpfs_the_owner_did_bind_is_told_why_not_to_add_a_line_it_has(view):  # noqa: F811
    got = view.verdict("/mnt/membind")
    assert got.code == "memory_fs" and "tmpfs" in got.why and "add" not in got.why.lower()


def test_a_missing_folder_in_a_good_mount_says_it_does_not_exist_not_permissions():
    present = {"/srv/app/uploads"}
    v = ContainerView(parse_mountinfo(SAMPLE), own=("/data",), realpath=posixpath.normpath,
                      access=lambda p, w: p in present, exists=lambda p: p in present)
    gone = v.verdict("/srv/app/uploads/gone", writable=True)
    assert not gone.ok and gone.code == "missing" and "does not exist" in gone.why and "permission" not in gone.why
    assert v.verdict("/srv/app/uploads", writable=True).ok


def test_a_folder_the_user_cannot_traverse_is_not_told_it_is_missing(monkeypatch):
    """N3: `os.path.exists` says False on a permission error; an existing folder under a parent the ops API user cannot
    enter must reach the access test and be refused as unreadable, not as missing."""
    import os

    def stat(path, *a, **k):
        raise PermissionError(13, "Permission denied")
    monkeypatch.setattr(os, "stat", stat)
    v = ContainerView(parse_mountinfo(SAMPLE), own=("/data",), realpath=posixpath.normpath,
                      access=lambda p, w: False, exists=mounts._exists)
    got = v.verdict("/srv/app/uploads/sub")
    assert not got.ok and got.code == "not_readable" and "does not exist" not in got.why


@pytest.mark.parametrize("err,expect", [(FileNotFoundError, False), (NotADirectoryError, False),
                                        (PermissionError, True)])
def test_exists_counts_only_a_missing_path_as_missing(monkeypatch, err, expect):
    import os

    def stat(path, *a, **k):
        raise err(2, "x")
    monkeypatch.setattr(os, "stat", stat)
    assert mounts._exists("/anything") is expect
