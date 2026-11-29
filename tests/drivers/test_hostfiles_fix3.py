"""compress-land fix run 3 (Linux only: directory file descriptors).

- MED-1: `compress_one` marks (`"moved": True`) only the refusals that mean the app changed the file under us; a symlink or a
  hard-linked file is refused without the mark.
"""
from __future__ import annotations

import os

import pytest

from clockbot.drivers import hostfiles as hf
from clockbot.opsapi import gzname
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
