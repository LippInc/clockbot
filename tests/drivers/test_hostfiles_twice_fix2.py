"""compress-twice fix run 2, the product driver (clockbot/drivers/hostfiles.py):

- the delete is rename-first (the stat-then-unlink window is closed): the name is moved to a private `.clockbot-del-<random>`
  in the same folder, that is compared with the file that was read, and only then unlinked; a file that is not ours is
  linked back under its old name (never overwriting), or left under the private name and reported by both names;
- a name that vanishes while the folder is listed is skipped, not a whole-folder error;
- the message for a temp that is in the way does not claim it is a leftover;
- the setup check names a leftover private delete name.
The legacy arm's counts are in tests/opsapi/test_compress_twice_fix2.py."""
from __future__ import annotations

import gzip
import os

import pytest

from clockbot.drivers import hostfiles as hf
from clockbot.opsapi import gzname
from clockbot.opsapi.jobs import StepFailed
from tests.ct_helpers import holds, rollover

pytestmark = pytest.mark.skipif(not hasattr(os, "O_DIRECTORY") or not hasattr(os, "fchmod"),
                                reason="needs a Linux host (directory file descriptors)")

STAMP = "20261128T221543Z"
A = b"round A of app.log.1, to be compressed\n" * 200
B = b"round B: the next log, the app renamed it to app.log.1 just now\n" * 150


@pytest.fixture(autouse=True)
def fixed_clock(monkeypatch):
    monkeypatch.setattr(gzname, "utc_stamp", lambda: STAMP)


def folder_of(tmp_path, files: dict):
    d = tmp_path / "logs"
    d.mkdir()
    for name, body in files.items():
        (d / name).write_bytes(body)
    return d


def one(d, name="app.log.1"):
    st = os.stat(d)
    return hf.compress_one(str(d), (st.st_dev, st.st_ino), name, lambda: False)


def rotate_in_the_window(monkeypatch, d):
    """The app rotates right before the code takes the name away or unlinks it (whichever it does first): app.log.1 becomes
    app.log.2 (the file that was read), app.log becomes app.log.1 (the next log, B)."""
    real_unlink, real_rename, hit = os.unlink, os.rename, []

    def rotate_then_unlink(name, *a, **k):
        if name == "app.log.1" and not hit:
            hit.append(1)
            rollover(d)
        return real_unlink(name, *a, **k)

    def rotate_then_rename(src, dst, *a, **k):
        if src == "app.log.1" and not hit:
            hit.append(1)
            rollover(d)
        return real_rename(src, dst, *a, **k)

    monkeypatch.setattr(os, "unlink", rotate_then_unlink)
    monkeypatch.setattr(os, "rename", rotate_then_rename)
    return hit


SHAPES = {
    "first name": {"app.log": B, "app.log.1": A},
    "stamped": {"app.log": B, "app.log.1": A, "app.log.1.gz": gzip.compress(b"an older round")},
    "finish": {"app.log": B, "app.log.1": A, "app.log.1.gz": gzip.compress(A)},
}


@pytest.mark.parametrize("path", list(SHAPES))
def test_a_rotation_in_the_window_between_the_check_and_the_delete_loses_no_log(tmp_path, monkeypatch, path):
    d = folder_of(tmp_path, SHAPES[path])
    hit = rotate_in_the_window(monkeypatch, d)
    got = one(d)
    assert hit, "the window was never reached"
    assert holds(tmp_path, A), (path, got, sorted(p.name for p in d.iterdir()))
    assert holds(tmp_path, B), (path, got, sorted(p.name for p in d.iterdir()))
    names = sorted(p.name for p in d.iterdir())
    assert not [n for n in names if n.startswith(".clockbot-del-")], names           # the file was put back, not left hidden


@pytest.mark.parametrize("path", list(SHAPES))
def test_a_file_that_is_not_ours_goes_back_under_its_old_name(tmp_path, monkeypatch, path):
    d = folder_of(tmp_path, SHAPES[path])
    rotate_in_the_window(monkeypatch, d)
    one(d)
    assert (d / "app.log.1").read_bytes() == B           # the next log is back where the app put it


@pytest.mark.parametrize("path", list(SHAPES))
def test_when_the_old_name_is_taken_meanwhile_the_file_stays_under_the_private_name_and_both_are_reported(tmp_path, monkeypatch, path):
    d = folder_of(tmp_path, SHAPES[path])
    rotate_in_the_window(monkeypatch, d)
    real_link, hit = os.link, []

    def taken_then_link(src, dst, *a, **k):
        if str(src).startswith(".clockbot-del-") and dst == "app.log.1" and not hit:
            hit.append(1)
            (d / "app.log.1").write_bytes(b"the app made a new app.log.1 meanwhile")
        return real_link(src, dst, *a, **k)

    monkeypatch.setattr(os, "link", taken_then_link)
    got = one(d)
    assert hit and got.get("refused") and got["was_named"] == "app.log.1", got
    private = got["kept_as"]
    assert private.startswith(".clockbot-del-") and (d / private).read_bytes() == B       # B is kept, under the private name
    assert (d / "app.log.1").read_bytes() == b"the app made a new app.log.1 meanwhile"   # nothing overwritten
    assert holds(tmp_path, A)


@pytest.mark.parametrize("path", ["first name", "stamped", "finish"])
def test_with_no_rotation_the_file_is_deleted_and_no_private_name_is_left(tmp_path, path):
    d = folder_of(tmp_path, SHAPES[path])
    got = one(d)
    assert "refused" not in got, got
    assert not (d / "app.log.1").exists()
    assert not [p.name for p in d.iterdir() if p.name.startswith(".clockbot-del-")]


def test_a_hard_linked_log_is_put_back_not_deleted(tmp_path, monkeypatch):
    d = folder_of(tmp_path, SHAPES["first name"])
    real_rename, hit = os.rename, []

    def link_then_rename(src, dst, *a, **k):
        if src == "app.log.1" and not hit:
            hit.append(1)
            os.link(d / "app.log.1", tmp_path / "second-name")       # a second name appears right before the delete
        return real_rename(src, dst, *a, **k)

    monkeypatch.setattr(os, "rename", link_then_rename)
    got = one(d)
    assert got.get("refused") and (d / "app.log.1").read_bytes() == A and (tmp_path / "second-name").read_bytes() == A


def test_a_crash_between_the_rename_and_the_unlink_leaves_the_log_under_a_private_name_the_check_names(tmp_path, monkeypatch):
    d = folder_of(tmp_path, SHAPES["first name"])

    class Crash(BaseException):
        pass

    real_unlink = os.unlink

    def die(name, *a, **k):
        if str(name).startswith(".clockbot-del-"):
            raise Crash()
        return real_unlink(name, *a, **k)

    monkeypatch.setattr(os, "unlink", die)
    with pytest.raises(Crash):
        one(d)
    monkeypatch.setattr(os, "unlink", real_unlink)
    [private] = [p.name for p in d.iterdir() if p.name.startswith(".clockbot-del-")]
    assert (d / private).read_bytes() == A                                            # the log is whole, only renamed
    got = {c.name: c for c in hf.check_folder("web", str(d), "systemd")}["folder_leftovers:web"]
    assert got.state == "not_met" and private in got.detail, got


# ---- a vanished name while the folder is listed: skipped, not a whole-folder error -------------------------------------
def test_a_name_that_vanishes_between_the_listing_and_the_stat_is_skipped_by_rotated_files(tmp_path, monkeypatch):
    d = folder_of(tmp_path, {"app.log": A, "app.log.1": A, "app.log.2": A, "app.log.3": A})
    real_scandir = os.scandir

    class Listing:
        def __init__(self, path):
            self._cm = real_scandir(path)

        def __enter__(self):
            it = self._cm.__enter__()
            entries = list(it)
            os.unlink(d / "app.log.2")           # the app renames it away after the listing
            return iter(entries)

        def __exit__(self, *a):
            return self._cm.__exit__(*a)

    monkeypatch.setattr(os, "scandir", lambda path: Listing(path))
    assert hf.rotated_files(str(d)) == ["app.log.1", "app.log.3"]


def test_a_folder_that_is_not_a_directory_is_still_a_named_error(tmp_path):
    with pytest.raises(hf.DriverError, match="not a directory"):
        hf.rotated_files(str(tmp_path / "missing"))


# ---- the message for a temp in the way ----------------------------------------------------------------------------------
def test_a_temp_in_the_way_is_not_called_a_leftover_it_may_be_another_jobs(tmp_path):
    d = folder_of(tmp_path, {"app.log.1": A, "app.log.1.gz.tmp": b"another job's live temp"})
    with pytest.raises(StepFailed) as got:
        one(d)
    text = str(got.value)
    assert "is in the way" in text and "another compress job may be running" in text and "you can remove" in text, text
    assert "remove it by hand" not in text
    assert (d / "app.log.1.gz.tmp").read_bytes() == b"another job's live temp"
    d2 = tmp_path / "two"
    d2.mkdir()
    (d2 / "app.log.1").write_bytes(A)
    (d2 / "app.log.1.gz").write_bytes(gzip.compress(B))
    (d2 / "app.log.1.gz.tmp").write_bytes(b"x")
    with pytest.raises(StepFailed, match="another compress job may be running"):
        one(d2)
