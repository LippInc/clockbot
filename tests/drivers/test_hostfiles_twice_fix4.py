"""compress-twice fix run 4, the product driver (clockbot/drivers/hostfiles.py):

- MED-1: a rotated name that is not valid UTF-8 (`app\\xff.log.1`) must not break compress (the length check of the private
  name used `str.encode()`, which raises on a surrogate-escaped name, after the `.gz` was published);
- MED-2a: a refused publish removes our finished copy while the original still exists (it costs nothing, like doing nothing);
  (fix run 5 made this always: the copy is removed also when the app has already deleted the original, so there is no
  `copy_kept` / `copy_kept_bytes` any more);
- LOW-1 (as fix run 4 had it; `copy_kept_bytes` is gone since fix run 5): the guard path, the long-name fallback on the not-ours path, and the forced step of the double
  rollover test really runs.
The legacy arm's job-level tests are in tests/opsapi/test_compress_twice_fix4.py."""
from __future__ import annotations

import gzip
import logging.handlers
import os
import re

import pytest

from clockbot.drivers import hostfiles as hf
from clockbot.opsapi import gzname
from tests.ct_helpers import holds

pytestmark = pytest.mark.skipif(not hasattr(os, "O_DIRECTORY") or not hasattr(os, "fchmod"),
                                reason="needs a Linux host (directory file descriptors)")

STAMP = "20261128T221543Z"
A = b"round A of app.log.1, to be compressed\n" * 200
B = b"round B: the file that is at the name when the app has rotated\n" * 150
C = b"round C: the log after that\n" * 100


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


def swap_before_the_take_away(monkeypatch, d, name, body):
    """The app has put another file at `name` right before the take-away rename (the name no longer leads to the file read)."""
    real, hit = os.rename, []

    def hook(src, dst, *a, **k):
        if src == name and "src_dir_fd" in k and not hit:
            hit.append(1)
            (d / "swap.tmp").write_bytes(body)
            os.replace(d / "swap.tmp", d / name)
        return real(src, dst, *a, **k)

    monkeypatch.setattr(os, "rename", hook)
    return hit


def delete_before_the_take_away(monkeypatch, d, name):
    """The app has deleted the original (its own backupCount pruning) right before the take-away rename."""
    real, hit = os.rename, []

    def hook(src, dst, *a, **k):
        if src == name and "src_dir_fd" in k and not hit:
            hit.append(1)
            os.unlink(d / name)
        return real(src, dst, *a, **k)

    monkeypatch.setattr(os, "rename", hook)
    return hit


def delete_after_the_publish(monkeypatch, d, name):
    """The app deletes the original right after our copy is published, before the guard's stat (the guard path)."""
    real, hit = os.link, []

    def hook(src, dst, *a, **k):
        out = real(src, dst, *a, **k)
        if str(dst).endswith(".gz") and not hit:
            hit.append(1)
            os.unlink(d / name)
        return out

    monkeypatch.setattr(os, "link", hook)
    return hit


# ---- MED-1: a name that is not valid UTF-8 -------------------------------------------------------------------------------
try:
    BAD = os.fsdecode(b"app\xff.log.1")
except UnicodeDecodeError:        # a host whose filesystem encoding cannot hold such a name (Windows)
    BAD = None


def make_bad(d, body):
    if BAD is None:
        pytest.skip("this host cannot name a file that is not valid UTF-8")
    try:
        with open(os.path.join(os.fsencode(str(d)), b"app\xff.log.1"), "wb") as f:
            f.write(body)
    except (OSError, UnicodeEncodeError):
        pytest.skip("this filesystem refuses a name that is not valid UTF-8")


def test_a_rotated_name_that_is_not_utf8_is_compressed_and_deleted(tmp_path):
    d = tmp_path / "logs"
    d.mkdir()
    make_bad(d, A)
    got = one(d, BAD)
    assert got["bytes_before"] == len(A) and not (d / BAD).exists(), got
    assert gzip.decompress((d / (BAD + ".gz")).read_bytes()) == A


def test_the_same_through_the_job_steps_and_a_second_job_works_too(tmp_path):
    import asyncio
    from clockbot.drivers.systemd import SystemdDriver
    from clockbot.opsapi.jobs import CancelToken
    from tests.drivers.fakes import FakeRun
    d = tmp_path / "logs"
    d.mkdir()
    make_bad(d, A)
    (d / "app.log.2").write_bytes(A)
    for _ in range(2):
        steps = SystemdDriver(run=FakeRun()).steps("compress_logs", "cb-sample-web.service", {}, folder=str(d))
        assert len(steps) == 2
        for st in steps:
            asyncio.run(st.fn(CancelToken()))
        make_bad(d, B)                       # the app makes the same names again
        (d / "app.log.2").write_bytes(B)
    assert not [p for p in d.iterdir() if p.name.endswith(".tmp")]


def test_a_not_utf8_name_that_is_not_ours_is_kept_whole_under_a_kept_name(tmp_path, monkeypatch):
    d = tmp_path / "logs"
    d.mkdir()
    make_bad(d, A)
    swap_before_the_take_away(monkeypatch, d, BAD, B)
    got = one(d, BAD)
    assert got["refused"] == hf.CHANGED and got["was_named"] == BAD, got
    assert (d / got["kept_as"]).read_bytes() == B and ".clockbot-kept-" in got["kept_as"]
    assert holds(tmp_path, B) and not (d / (BAD + ".gz")).exists()      # fix run 5: A is gone (the app replaced it), no copy of it is left


# ---- MED-2a: a refused publish removes our copy while the original still exists ----------------------------------------------
SHAPES = {
    "first name": ({"app.log": C, "app.log.1": A}, "app.log.1.gz"),
    "stamped": ({"app.log": C, "app.log.1": A, "app.log.1.gz": gzip.compress(b"an older round")}, f"app.log.1.{STAMP}.gz"),
}


@pytest.mark.parametrize("path", list(SHAPES))
def test_a_refused_publish_removes_our_copy_while_the_original_still_exists(tmp_path, monkeypatch, path):
    files, new_gz = SHAPES[path]
    d = folder_of(tmp_path, files)
    before = sorted(p.name for p in d.iterdir())
    real_rename, hit = os.rename, []

    def rotate_then_rename(src, dst, *a, **k):          # the app renames the log away (it still exists, as app.log.2)
        if src == "app.log.1" and not hit:
            hit.append(1)
            os.replace(d / "app.log.1", d / "app.log.2")
            os.replace(d / "app.log", d / "app.log.1")
        return real_rename(src, dst, *a, **k)

    monkeypatch.setattr(os, "rename", rotate_then_rename)
    got = one(d)
    assert hit and got["refused"] == hf.CHANGED, got
    assert "copy_kept" not in got and "copy_kept_bytes" not in got, got           # nothing kept: it costs nothing
    assert not (d / new_gz).exists(), sorted(p.name for p in d.iterdir())           # our copy is gone
    assert (d / "app.log.2").read_bytes() == A                                       # the original still exists
    names = sorted(p.name for p in d.iterdir())
    assert [n for n in names if n not in before and not n.startswith("app.log.1.clockbot-kept-")] == ["app.log.2"], names


@pytest.mark.parametrize("path", list(SHAPES))
def test_the_guard_path_removes_our_copy_too_when_the_name_only_moved(tmp_path, monkeypatch, path):
    files, new_gz = SHAPES[path]
    d = folder_of(tmp_path, files)
    real_link, hit = os.link, []

    def link_then_rotate(src, dst, *a, **k):            # after the publish, before the guard's stat: the name moves
        out = real_link(src, dst, *a, **k)
        if str(dst).endswith(".gz") and not hit:
            hit.append(1)
            os.replace(d / "app.log.1", d / "app.log.2")
        return out

    monkeypatch.setattr(os, "link", link_then_rotate)
    got = one(d)
    assert hit and got["refused"] == hf.CHANGED and "copy_kept" not in got, got
    assert not (d / new_gz).exists() and (d / "app.log.2").read_bytes() == A


@pytest.mark.parametrize("path", list(SHAPES))
def test_the_copy_is_removed_too_when_the_app_already_deleted_the_original_on_the_guard_path(tmp_path, monkeypatch, path):
    """Fix run 5 (MED-1a): a refused publish ALWAYS removes our copy. This used to keep it ("the only copy")."""
    files, new_gz = SHAPES[path]
    d = folder_of(tmp_path, files)
    hit = delete_after_the_publish(monkeypatch, d, "app.log.1")
    got = one(d)
    assert hit and got["refused"] == hf.CHANGED, got
    assert "copy_kept" not in got and "copy_kept_bytes" not in got, got
    assert not (d / new_gz).exists(), sorted(p.name for p in d.iterdir())


@pytest.mark.parametrize("path", list(SHAPES))
def test_the_copy_is_removed_too_when_the_app_deleted_the_original_before_the_take_away(tmp_path, monkeypatch, path):
    files, new_gz = SHAPES[path]
    d = folder_of(tmp_path, files)
    hit = delete_before_the_take_away(monkeypatch, d, "app.log.1")
    got = one(d)
    assert hit and got["refused"] == hf.CHANGED, got
    assert "copy_kept" not in got and "copy_kept_bytes" not in got, got
    assert not (d / new_gz).exists(), sorted(p.name for p in d.iterdir())


# ---- LOW-1(c): the long-name fallback, on the not-ours path -------------------------------------------------------------------
@pytest.mark.parametrize("stem_len,prefix", [(228, "x.clockbot-kept-"), (229, ".clockbot-del-")])
def test_a_long_name_is_kept_under_a_private_name_when_it_is_not_ours(tmp_path, monkeypatch, stem_len, prefix):
    name = "x" * (stem_len - len(".log.1")) + ".log.1"
    assert len(name) == stem_len
    d = folder_of(tmp_path, {name: A})
    hit = swap_before_the_take_away(monkeypatch, d, name, B)
    got = one(d, name)
    assert hit and got["refused"] == hf.CHANGED and got["was_named"] == name, got
    kept = got["kept_as"]
    assert len(os.fsencode(kept)) <= 255 and (d / kept).read_bytes() == B
    if prefix.startswith(".clockbot-del-"):
        assert kept.startswith(".clockbot-del-")          # too long to add the infix to: the short private name
    else:
        assert kept.startswith(name + ".clockbot-kept-")
    c = {c.name: c for c in hf.check_folder("web", str(d), "systemd")}["folder_leftovers:web"]
    assert c.state == "not_met" and kept in c.detail, c


def test_the_long_name_fallback_keeps_the_log_that_is_there_and_no_copy_of_the_one_the_app_replaced(tmp_path, monkeypatch):
    name = "x" * (229 - len(".log.1")) + ".log.1"
    d = folder_of(tmp_path, {name: A})
    swap_before_the_take_away(monkeypatch, d, name, B)
    one(d, name)
    assert holds(tmp_path, B)                              # B under the private name
    assert not [p for p in d.iterdir() if p.name.endswith(".gz")]       # fix run 5: our copy of A is removed


# ---- LOW-1(b): the double rollover test's forced steps really run -----------------------------------------------------------
@pytest.mark.parametrize("path", ["first name", "stamped", "finish"])
def test_a_second_real_rollover_while_the_not_ours_file_is_away_from_its_name_loses_no_log(tmp_path, monkeypatch, path):
    shapes = {"first name": {"app.log": B, "app.log.1": A},
              "stamped": {"app.log": B, "app.log.1": A, "app.log.1.gz": gzip.compress(b"an older round")},
              "finish": {"app.log": B, "app.log.1": A, "app.log.1.gz": gzip.compress(A)}}
    d = folder_of(tmp_path, shapes[path])
    class Counting(logging.handlers.RotatingFileHandler):        # counts the rollovers CPython's code really did
        rolls = 0

        def doRollover(self):
            type(self).rolls += 1
            return super().doRollover()

    h = Counting(d / "app.log", maxBytes=1, backupCount=10, delay=True)
    real_rename, real_stat, state = os.rename, os.stat, {"r1": 0, "r2": 0}

    def our_rename(src, dst, *a, **k):
        if src == "app.log.1" and "src_dir_fd" in k and not state["r1"]:
            state["r1"] += 1
            h.doRollover()                       # rollover #1: A -> app.log.2, B -> app.log.1
            (d / "app.log").write_bytes(C)       # the app writes its next log
        return real_rename(src, dst, *a, **k)

    def our_stat(name, *a, **k):
        if re.match(r"^app\.log\.1\.clockbot-kept-", str(name)) and not state["r2"]:
            state["r2"] += 1
            h.doRollover()                       # rollover #2 while B is away from app.log.1
        return real_stat(name, *a, **k)

    monkeypatch.setattr(os, "rename", our_rename)
    monkeypatch.setattr(os, "stat", our_stat)
    try:
        got = one(d)
    finally:
        monkeypatch.setattr(os, "stat", real_stat)
        h.close()
    assert state["r1"] == 1 and state["r2"] == 1 and Counting.rolls == 2, (state, Counting.rolls)    # both forced steps really ran
    for label, body in (("A", A), ("B", B), ("C", C)):
        assert holds(tmp_path, body), (path, label, got, sorted(p.name for p in d.iterdir()))
    assert got["kept_as"].startswith("app.log.1.clockbot-kept-") and (d / got["kept_as"]).read_bytes() == B
