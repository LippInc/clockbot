"""compress-land fix run 3 (Linux only: directory file descriptors).

- MED-1: `compress_one` marks (`"moved": True`) only the refusals that mean the app changed the file under us; a symlink or a
  hard-linked file is refused without the mark;
- LOW-1: when both races hit one file, the result keeps both kept files: the app's file under `kept_as` / `was_named`, our own
  `.gz` copy's stand-in under `copy_kept_as` / `copy_was_named`."""
from __future__ import annotations

import gzip
import os

import pytest

from clockbot.drivers import hostfiles as hf
from clockbot.opsapi import gzname
from tests.drivers.test_hostfiles_fix2 import OWNER, owner_file_lands_on_our_copy
from tests.drivers.test_hostfiles_twice_fix4 import (A, B, delete_after_the_publish, delete_before_the_take_away, folder_of, one,
                                                     swap_before_the_take_away)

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


# one hook per path that returns `hostfiles._moved(...)`; each makes the app change the file at that instant (fix run 4, LOW-1)
def rename_before_the_open(monkeypatch, d, name, body):
    """The app rotates by rename between our `stat` and our `open`: the name then leads to another file (`:424`)."""
    real, hit = os.open, []

    def hook(path, flags, *a, **k):
        if path == name and "dir_fd" in k and not flags & os.O_CREAT and not hit:
            hit.append(1)
            (d / "swap.tmp").write_bytes(body)
            os.replace(d / "swap.tmp", d / name)
        return real(path, flags, *a, **k)

    monkeypatch.setattr(os, "open", hook)


def delete_after_the_copy_is_checked(monkeypatch, d, name):
    """A whole `.gz` is beside the log (the finish-earlier path); the app deletes the log after that check, before the guard."""
    real = hf._is_complete_copy

    def hook(*a, **k):
        out = real(*a, **k)
        os.unlink(d / name)
        return out

    monkeypatch.setattr(hf, "_is_complete_copy", hook)


def a_file_lands_at_the_copys_name_before_the_link(monkeypatch, d, name):
    """Another file takes `<name>.gz` just before our publish (`os.link`), which then finds the name taken (`:626`)."""
    real, hit = os.link, []

    def hook(src, dst, *a, **k):
        if dst == name + ".gz" and str(src).endswith(".gz.tmp") and not hit:
            hit.append(1)
            (d / "owner.tmp").write_bytes(OWNER)
            os.replace(d / "owner.tmp", d / dst)
        return real(src, dst, *a, **k)

    monkeypatch.setattr(os, "link", hook)


def the_temp_is_swapped_before_the_link(monkeypatch, d, name):
    """Another file replaces our temp copy's name just before the publish: the link makes `<name>.gz` that other file (`:638`)."""
    real, hit = os.link, []

    def hook(src, dst, *a, **k):
        if str(src).endswith(".gz.tmp") and not hit:
            hit.append(1)
            (d / "swap.tmp").write_bytes(OWNER)
            os.replace(d / "swap.tmp", d / src)
        return real(src, dst, *a, **k)

    monkeypatch.setattr(os, "link", hook)


def swap(monkeypatch, d, name):
    swap_before_the_take_away(monkeypatch, d, name, B)       # the app rotated in the last instant: the name leads to another file


MOVED_PATHS = [          # id, the hook, a whole .gz beside the log at the start, the start of the refusal text
    ("opened_after_a_rename_424", lambda m, d, n: rename_before_the_open(m, d, n, B), False, "changed while being opened"),
    ("finish_earlier_guard_562", delete_after_the_copy_is_checked, True, hf.CHANGED),
    ("finish_earlier_take_away_565", swap, True, hf.CHANGED),
    ("copy_name_taken_626", a_file_lands_at_the_copys_name_before_the_link, False, "app.log.1.gz appeared while compressing"),
    ("temp_swapped_638", the_temp_is_swapped_before_the_link, False, "the temporary copy was replaced while compressing"),
    ("publish_guard_651", delete_after_the_publish, False, hf.CHANGED),
    ("take_away_swap_654", swap, False, hf.CHANGED),
    ("take_away_delete_654", delete_before_the_take_away, False, hf.CHANGED),
]


@pytest.mark.parametrize("hook,whole_gz,text", [p[1:] for p in MOVED_PATHS], ids=[p[0] for p in MOVED_PATHS])
def test_every_refusal_that_means_the_app_changed_the_file_carries_the_moved_mark(tmp_path, monkeypatch, hook, whole_gz, text):
    d = folder_of(tmp_path, {"app.log.1": A})
    if whole_gz:
        (d / "app.log.1.gz").write_bytes(gzip.compress(A))
    hook(monkeypatch, d, "app.log.1")
    got = one(d)
    assert got["refused"].startswith(text) and got["moved"] is True, got
    assert "kind" not in got, got                      # changed under us, not refused for what the file is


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
