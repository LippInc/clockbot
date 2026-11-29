"""compress-twice fix runs 2 and 3, the product driver (clockbot/drivers/hostfiles.py):

- the delete is rename-first (no stat-then-unlink window): the name is moved, atomically, to `<name>.clockbot-kept-<hex>` in
  the same folder, that file is compared with the one that was read, and only then unlinked;
- a file that is not ours is NEVER put back under the old name (the app's rotation deletes and renames that name: CPython's
  `doRollover` can remove a file we just put back). It stays whole under the kept name, which the app never touches, and the
  result carries `kept_as` and `was_named`; the setup check names it;
- a name that vanishes while the folder is listed is skipped, not a whole-folder error;
- the message for a temp that is in the way does not claim it is a leftover.
The legacy arm's counts are in tests/opsapi/test_compress_twice_fix2.py."""
from __future__ import annotations

import gzip
import logging.handlers
import os
import re

import pytest

from clockbot.drivers import hostfiles as hf
from clockbot.opsapi import gzname, telemetry
from clockbot.opsapi.jobs import StepFailed
from tests.ct_helpers import holds, rollover

pytestmark = pytest.mark.skipif(not hasattr(os, "O_DIRECTORY") or not hasattr(os, "fchmod"),
                                reason="needs a Linux host (directory file descriptors)")

STAMP = "20261128T221543Z"
A = b"round A of app.log.1, to be compressed\n" * 200
B = b"round B: the next log, the app renamed it to app.log.1 just now\n" * 150
C = b"round C: the log after that\n" * 100
KEPT = re.compile(r"^app\.log\.1\.clockbot-kept-[0-9a-f]{12}$")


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


def kept_names(d):
    return sorted(p.name for p in d.iterdir() if KEPT.match(p.name))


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


@pytest.mark.parametrize("path", list(SHAPES))
def test_a_file_that_is_not_ours_is_kept_whole_under_a_name_the_app_never_rotates(tmp_path, monkeypatch, path):
    d = folder_of(tmp_path, SHAPES[path])
    rotate_in_the_window(monkeypatch, d)
    got = one(d)
    assert got["refused"] == hf.CHANGED and got["was_named"] == "app.log.1", got
    assert KEPT.match(got["kept_as"]) and (d / got["kept_as"]).read_bytes() == B     # whole, under a descriptive private name
    assert not (d / "app.log.1").exists()                                              # never put back under a name the app rotates
    assert kept_names(d) == [got["kept_as"]]


@pytest.mark.parametrize("path", list(SHAPES))
def test_the_app_making_the_old_name_again_never_overwrites_or_is_overwritten(tmp_path, monkeypatch, path):
    d = folder_of(tmp_path, SHAPES[path])
    rotate_in_the_window(monkeypatch, d)
    real_stat, hit = os.stat, []

    def make_it_again(name, *a, **k):          # after the take-away rename, before anything else: the app writes app.log.1
        if str(name).startswith("app.log.1.clockbot-kept-") and not hit:
            hit.append(1)
            (d / "app.log.1").write_bytes(b"the app made a new app.log.1 meanwhile")
        return real_stat(name, *a, **k)

    monkeypatch.setattr(os, "stat", make_it_again)
    got = one(d)
    monkeypatch.setattr(os, "stat", real_stat)
    assert hit and got.get("kept_as"), got
    assert (d / got["kept_as"]).read_bytes() == B
    assert (d / "app.log.1").read_bytes() == b"the app made a new app.log.1 meanwhile"
    assert holds(tmp_path, A)


@pytest.mark.parametrize("path", list(SHAPES))
@pytest.mark.parametrize("mode", ["relink-gap", "taken"])
def test_two_real_rollovers_within_microseconds_lose_no_log(tmp_path, monkeypatch, path, mode):
    """The reviewer's forced repro, with CPython's own `RotatingFileHandler.doRollover` for both rollovers. Rollover #1 lands
    between the guard and the take-away; rollover #2 runs while the not-ours file is away from its name, and (the old code)
    the link back lands in the gap of #2's `exists(app.log.1) -> remove` check. B must be held on every path."""
    d = folder_of(tmp_path, SHAPES[path])
    h = logging.handlers.RotatingFileHandler(d / "app.log", maxBytes=1, backupCount=10, delay=True)
    real_rename, real_link, state = os.rename, os.link, {"r1": False, "r2": False}

    def our_rename(src, dst, *a, **k):
        if src == "app.log.1" and "src_dir_fd" in k and not state["r1"]:
            state["r1"] = True
            h.doRollover()                       # rollover #1: A -> app.log.2, B -> app.log.1
            (d / "app.log").write_bytes(C)       # the app writes its next log
        return real_rename(src, dst, *a, **k)

    def our_link(src, dst, *a, **k):             # only an implementation that links back ever gets here
        if "src_dir_fd" in k and dst == "app.log.1" and (str(src).startswith(".clockbot-del-") or ".clockbot-kept-" in str(src)):
            if not state["r2"]:
                state["r2"] = True
                if mode == "taken":
                    (d / "app.log.1").write_bytes(b"the app made app.log.1 again\n")
                    return real_link(src, dst, *a, **k)
                seen, real_rf = {"n": 0}, h.rotation_filename

                def rf(name):
                    if name == h.baseFilename + ".1":
                        seen["n"] += 1
                        if seen["n"] == 2:       # the loop is done (it skipped the missing app.log.1): the link lands now
                            state["link"] = real_link(src, dst, *a, **k)
                            state["gap"] = True
                    return real_rf(name)

                h.rotation_filename = rf
                try:
                    h.doRollover()               # rollover #2, CPython's code, with the link-back in its gap
                finally:
                    h.rotation_filename = real_rf
                return state.get("link")
        return real_link(src, dst, *a, **k)

    monkeypatch.setattr(os, "rename", our_rename)
    monkeypatch.setattr(os, "link", our_link)
    try:
        got = one(d)
    finally:
        h.close()
    assert state["r1"], "rollover 1 never happened"
    if state["r2"] and mode == "relink-gap":      # only code that links back ever gets here: then the forced step must have run
        assert state.get("gap") and "link" in state, f"the forced link-back step did not run: {state}"
    for label, body in (("A", A), ("B", B), ("C", C)):
        assert holds(tmp_path, body), (path, mode, label, got, sorted(p.name for p in d.iterdir()))


@pytest.mark.parametrize("path", ["first name", "stamped", "finish"])
def test_with_no_rotation_the_file_is_deleted_and_no_kept_name_is_left(tmp_path, path):
    d = folder_of(tmp_path, SHAPES[path])
    got = one(d)
    assert "refused" not in got, got
    assert not (d / "app.log.1").exists()
    assert not [p.name for p in d.iterdir() if ".clockbot-" in p.name]


def test_a_hard_linked_log_is_kept_under_the_kept_name_and_never_deleted(tmp_path, monkeypatch):
    d = folder_of(tmp_path, SHAPES["first name"])
    real_rename, hit = os.rename, []

    def link_then_rename(src, dst, *a, **k):
        if src == "app.log.1" and not hit:
            hit.append(1)
            os.link(d / "app.log.1", tmp_path / "second-name")       # a second name appears right before the delete
        return real_rename(src, dst, *a, **k)

    monkeypatch.setattr(os, "rename", link_then_rename)
    got = one(d)
    assert got.get("refused") and (d / got["kept_as"]).read_bytes() == A and (tmp_path / "second-name").read_bytes() == A


def test_a_crash_between_the_rename_and_the_unlink_leaves_the_log_under_the_kept_name_the_check_names(tmp_path, monkeypatch):
    d = folder_of(tmp_path, SHAPES["first name"])

    class Crash(BaseException):
        pass

    real_unlink = os.unlink

    def die(name, *a, **k):
        if ".clockbot-kept-" in str(name):
            raise Crash()
        return real_unlink(name, *a, **k)

    monkeypatch.setattr(os, "unlink", die)
    with pytest.raises(Crash):
        one(d)
    monkeypatch.setattr(os, "unlink", real_unlink)
    [private] = kept_names(d)
    assert (d / private).read_bytes() == A                                            # the log is whole, only renamed
    got = {c.name: c for c in hf.check_folder("web", str(d), "systemd")}["folder_leftovers:web"]
    assert got.state == "not_met" and private in got.detail, got


def test_the_check_names_a_kept_log_and_the_old_private_name_and_a_gz_tmp_together(tmp_path):
    d = folder_of(tmp_path, {"app.log.1": A, "app.log.2": A})
    (d / "app.log.1.clockbot-kept-0123456789ab").write_bytes(B)
    (d / ".clockbot-del-0123456789ab").write_bytes(B)
    (d / "app.log.2.gz.tmp").write_bytes(b"x")
    got = {c.name: c for c in hf.check_folder("web", str(d), "systemd")}["folder_leftovers:web"]
    assert got.state == "not_met"
    for n in ("app.log.1.clockbot-kept-0123456789ab", ".clockbot-del-0123456789ab", "app.log.2.gz.tmp"):
        assert n in got.detail, got.detail
    assert (d / "app.log.1.clockbot-kept-0123456789ab").read_bytes() == B            # named, never deleted


def test_a_kept_name_is_not_a_rotated_name_and_not_counted_or_compressed(tmp_path):
    d = folder_of(tmp_path, {"app.log": B, "app.log.1": A})
    for n in ("app.log.1.clockbot-kept-0123456789ab", "app.log.12.clockbot-kept-0a1b2c3d4e5f", "syslog.3.clockbot-kept-123456789012"):
        assert not hf.ROTATED_RE.fullmatch(n), n
        assert not telemetry.ROTATED.match(n), n
        (d / n).write_bytes(B)
    assert hf.rotated_files(str(d)) == ["app.log.1"]


def test_a_very_long_name_still_gets_a_private_name(tmp_path):
    long = "x" * 225 + ".log.1"
    d = folder_of(tmp_path, {long: A})
    real_rename = os.rename
    seen = []

    def spy(src, dst, *a, **k):
        seen.append(dst)
        return real_rename(src, dst, *a, **k)

    os.rename = spy
    try:
        got = one(d, long)
    finally:
        os.rename = real_rename
    assert "refused" not in got and not (d / long).exists() and len(seen[0].encode()) <= 255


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
