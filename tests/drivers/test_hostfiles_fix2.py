"""compress-land fix run 2, LOW-2: removing our own refused copy (`hostfiles._remove_published`) renames it first and compares the
renamed file, as the original's delete does, so a file another process put at that `.gz` name in that instant is never deleted.
Linux only (directory file descriptors)."""
from __future__ import annotations

import os

import pytest

from clockbot.drivers import hostfiles as hf
from clockbot.opsapi import gzname
from tests.drivers.test_hostfiles_twice_fix4 import A, delete_before_the_take_away, folder_of, one

pytestmark = pytest.mark.skipif(not hf.fd_ops(), reason="needs a Linux host (directory file descriptors)")

OWNER = b"the owner's own file, put at our copy's name by another tool\n" * 20


@pytest.fixture(autouse=True)
def fixed_clock(monkeypatch):
    monkeypatch.setattr(gzname, "utc_stamp", lambda: "20261128T221543Z")


def owner_file_lands_on_our_copy(monkeypatch, d, name="app.log.1"):
    """Right before our removal first touches `<name>.gz` (a rename, or in the old code an unlink), another process renames its
    own file onto that name (so our copy is gone from the name and the owner's file is there)."""
    gz = name + ".gz"
    real_rename, real_unlink, hit = os.rename, os.unlink, []

    def swap():
        if not hit:
            hit.append(1)
            (d / "owner.tmp").write_bytes(OWNER)
            os.replace(d / "owner.tmp", d / gz)

    def rename(src, dst, *a, **k):
        if src == gz and "src_dir_fd" in k:
            swap()
        return real_rename(src, dst, *a, **k)

    def unlink(path, *a, **k):
        if path == gz and "dir_fd" in k:
            swap()
        return real_unlink(path, *a, **k)

    monkeypatch.setattr(os, "rename", rename)
    monkeypatch.setattr(os, "unlink", unlink)
    return hit


def test_a_file_put_at_our_copys_name_in_the_gap_is_never_deleted(tmp_path, monkeypatch):
    d = folder_of(tmp_path, {"app.log.1": A})
    delete_before_the_take_away(monkeypatch, d, "app.log.1")        # the refusal path: the app pruned the log while we compressed it
    hit = owner_file_lands_on_our_copy(monkeypatch, d)
    got = one(d)
    assert hit and got["refused"] == hf.CHANGED, (hit, got)
    assert (d / "app.log.1.gz").read_bytes() == OWNER, "the owner's file was deleted or replaced"
    assert sorted(p.name for p in d.iterdir()) == ["app.log.1.gz"], sorted(p.name for p in d.iterdir())
    assert "copy_kept_as" not in got


def test_when_the_name_is_taken_again_the_owners_file_stays_whole_under_a_named_private_name(tmp_path, monkeypatch):
    d = folder_of(tmp_path, {"app.log.1": A})
    delete_before_the_take_away(monkeypatch, d, "app.log.1")
    owner_file_lands_on_our_copy(monkeypatch, d)
    real_link, linked = os.link, []

    def link(src, dst, *a, **k):             # a second owner file takes the name before the first is linked back
        if dst == "app.log.1.gz" and "dst_dir_fd" in k and str(src).startswith("app.log.1.gz.clockbot-kept-") and not linked:
            linked.append(1)
            (d / "second.tmp").write_bytes(b"another file\n")
            os.replace(d / "second.tmp", d / "app.log.1.gz")
        return real_link(src, dst, *a, **k)

    monkeypatch.setattr(os, "link", link)
    got = one(d)
    assert linked and got["refused"] == hf.CHANGED, got
    assert got["copy_was_named"] == "app.log.1.gz" and got["copy_kept_as"].startswith("app.log.1.gz.clockbot-kept-"), got
    assert (d / got["copy_kept_as"]).read_bytes() == OWNER                          # whole, never deleted
    assert (d / "app.log.1.gz").read_bytes() == b"another file\n"              # never overwritten
    assert hf._leftover_of_rotated(got["copy_kept_as"])                             # the setup check names it
    assert "kept_as" not in got and "was_named" not in got, got                # those two keys are the app's own file


def test_our_own_refused_copy_is_still_removed(tmp_path, monkeypatch):
    d = folder_of(tmp_path, {"app.log.1": A})
    delete_before_the_take_away(monkeypatch, d, "app.log.1")
    got = one(d)
    assert got["refused"] == hf.CHANGED and sorted(p.name for p in d.iterdir()) == [], got
