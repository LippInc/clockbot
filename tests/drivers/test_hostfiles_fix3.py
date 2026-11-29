"""compress-land fix run 3 (Linux only: directory file descriptors).

- MED-1: `compress_one` marks (`"moved": True`) only the refusals that mean the app changed the file under us; a symlink or a
  hard-linked file is refused without the mark;
- LOW-1: when both races hit one file, the result keeps both kept files: the app's file under `kept_as` / `was_named`, our own
  `.gz` copy's stand-in under `copy_kept_as` / `copy_was_named`."""
from __future__ import annotations

import os

import pytest

from clockbot.drivers import hostfiles as hf
from clockbot.opsapi import gzname
from tests.drivers.test_hostfiles_fix2 import OWNER, owner_file_lands_on_our_copy
from tests.drivers.test_hostfiles_twice_fix4 import A, B, delete_before_the_take_away, folder_of, one, swap_before_the_take_away

pytestmark = pytest.mark.skipif(not hf.fd_ops(), reason="needs a Linux host (directory file descriptors)")


@pytest.fixture(autouse=True)
def fixed_clock(monkeypatch):
    monkeypatch.setattr(gzname, "utc_stamp", lambda: "20261128T221543Z")


# ---- MED-1 --------------------------------------------------------------------------------------------------------------------
def test_a_symlink_and_a_hard_link_are_refused_without_the_moved_mark(tmp_path):
    d = folder_of(tmp_path, {})
    (tmp_path / "elsewhere").write_bytes(A)
    os.symlink(tmp_path / "elsewhere", d / "app.log.1")
    os.link(tmp_path / "elsewhere", d / "app.log.2")
    for name, why in (("app.log.1", "is a symlink"), ("app.log.2", "has other names")):
        got = one(d, name)
        assert got["refused"].startswith(why) and "moved" not in got, got
    assert not [p for p in d.iterdir() if p.name.endswith(".gz")]


def test_every_refusal_that_means_the_app_changed_the_file_carries_the_moved_mark(tmp_path, monkeypatch):
    d = folder_of(tmp_path, {"app.log.1": A})
    swap_before_the_take_away(monkeypatch, d, "app.log.1", B)          # the app rotated in the last instant: the name leads to another file
    got = one(d)
    assert got["refused"] == hf.CHANGED and got["moved"] is True, got
    d2 = tmp_path / "second"
    d2.mkdir()
    (d2 / "app.log.1").write_bytes(A)
    delete_before_the_take_away(monkeypatch, d2, "app.log.1")           # the app deleted it (its own pruning)
    got = one(d2)
    assert got["refused"] == hf.CHANGED and got["moved"] is True, got


# ---- LOW-1 --------------------------------------------------------------------------------------------------------------------
def test_when_both_races_hit_one_file_the_result_names_both_kept_files(tmp_path, monkeypatch):
    d = folder_of(tmp_path, {"app.log.1": A})
    swap_before_the_take_away(monkeypatch, d, "app.log.1", B)           # race 1: the app's file is not the one we read: kept under a private name
    owner_file_lands_on_our_copy(monkeypatch, d)                        # race 2: an owner's file lands on our copy's name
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
    # the app's file (kept by the take-away)
    assert got["was_named"] == "app.log.1" and got["kept_as"].startswith("app.log.1.clockbot-kept-"), got
    assert (d / got["kept_as"]).read_bytes() == B
    # the owner's file at our copy's name (kept by the removal)
    assert got["copy_was_named"] == "app.log.1.gz" and got["copy_kept_as"].startswith("app.log.1.gz.clockbot-kept-"), got
    assert (d / got["copy_kept_as"]).read_bytes() == OWNER
    assert got["kept_as"] != got["copy_kept_as"]
    assert sorted(p.name for p in d.iterdir()) == sorted([got["kept_as"], got["copy_kept_as"], "app.log.1.gz"]), \
        sorted(p.name for p in d.iterdir())                              # nothing else left, nothing lost
