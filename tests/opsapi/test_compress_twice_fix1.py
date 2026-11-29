"""compress-twice fix run 1, the legacy arm (clockbot/opsapi/jobs.py): H1, M1, L1, P-H1 (the legacy arm does its file work
through the product driver's `hostfiles.compress_one`) and L3, L4 (a byte-exact, bounded "already compressed" match).

Linux only (the driver's directory file descriptors). The driver's copy of the L3/L4 tests (and L2) is in
tests/drivers/test_hostfiles_twice_fix1.py."""
from __future__ import annotations

import gzip
import os
import zlib
from pathlib import Path

import pytest

from clockbot.drivers import hostfiles
from clockbot.opsapi import gzname, jobs, telemetry
from clockbot.opsapi.jobs import CancelToken, StepFailed
from tests.ct_helpers import Rotator, crc_forge, holds, rollover, zero_bomb

pytestmark = pytest.mark.skipif(not hostfiles.fd_ops(), reason="needs a Linux host (directory file descriptors)")

STAMP = "20261128T221543Z"
A = b"round A of app.log.1, already compressed once\n" * 200
B = b"round B: the live log that the app is about to rotate\n" * 150


@pytest.fixture(autouse=True)
def fixed_clock(monkeypatch):
    monkeypatch.setattr(gzname, "utc_stamp", lambda: STAMP)


def folder_of(tmp_path, files: dict) -> Path:
    d = tmp_path / "blue"
    d.mkdir()
    for name, body in files.items():
        (d / name).write_bytes(body)
    return d


# ---- H1 + base P-M1: the app rotates while a job runs: nothing is deleted that was not copied ---------------------------
def after_the_match_check(monkeypatch, action):
    """Run `action()` once, right after the code decided a `.gz` is a complete copy (the last step of that check: `plain_digest` before the byte-exact rewrite, `gz_matches` after it)."""
    done = []
    for name in ("plain_digest", "gz_matches"):
        real = getattr(gzname, name, None)
        if real is None:
            continue

        def wrapped(*a, _real=real, **k):
            res = _real(*a, **k)
            if not done:
                done.append(1)
                action()
            return res

        monkeypatch.setattr(gzname, name, wrapped)
    return done


def test_a_rotation_after_the_complete_copy_check_never_deletes_the_next_log(tmp_path, monkeypatch):
    d = folder_of(tmp_path, {"app.log": B, "app.log.1": A, "app.log.1.gz": gzip.compress(A)})
    hit = after_the_match_check(monkeypatch, lambda: rollover(d))
    got = jobs._gzip_one(d / "app.log.1")
    assert hit, "the check was never reached"
    assert not ("bytes_freed" in got and got["bytes_freed"] != len(A)), got    # never "freed" the size of the wrong file
    assert holds(tmp_path, A) and holds(tmp_path, B), (got, sorted(p.name for p in d.iterdir()))


def test_a_rotation_after_the_first_copy_check_never_deletes_the_next_log(tmp_path, monkeypatch):
    d = folder_of(tmp_path, {"app.log": B, "app.log.1": A})
    real_link = os.link

    def rotate_then_link(*a, **k):                  # the app rotates after the copy is written, before the original goes
        rollover(d)
        return real_link(*a, **k)

    monkeypatch.setattr(os, "link", rotate_then_link)
    real_replace = os.replace

    def rotate_then_replace(src, dst, *a, **k):     # (the old code published with os.replace)
        if str(dst).endswith(".gz"):
            rollover(d)
        return real_replace(src, dst, *a, **k)

    monkeypatch.setattr(os, "replace", rotate_then_replace)
    try:
        jobs._gzip_one(d / "app.log.1")
    except StepFailed:
        pass
    assert holds(tmp_path, A) and holds(tmp_path, B), sorted(p.name for p in d.iterdir())


async def test_five_jobs_while_the_app_rotates_every_60_ms_lose_no_log(tmp_path):
    """The second-round shape (every name already has an older round's .gz), the app renaming the logs under the job."""
    total_lost = 0
    for r in range(5):
        root = tmp_path / f"r{r}"
        d = root / "blue"
        d.mkdir(parents=True)
        bodies: dict[int, bytes] = {}

        def body(i):
            return (f"tag {i:06d} ".encode() * 2000) + os.urandom(300 * 1024)

        n = 12
        for i in range(n):
            bodies[i] = body(i)
            (d / f"app.log.{n - i}").write_bytes(bodies[i])
        bodies[n] = body(n)
        (d / "app.log").write_bytes(bodies[n])
        for j in range(1, 40):
            (d / f"app.log.{j}.gz").write_bytes(gzip.compress(f"older round {j}".encode()))
        rot = Rotator(d, 0.06, bodies, body, n)
        rot.start()
        try:
            counted = [p.name for p in telemetry.rotated_files(d)]
            steps = jobs.compress_steps(None, {"folder": str(d), "files": counted})
            try:
                res = await steps[0].fn(CancelToken())
            except StepFailed:
                res = {"files": [], "bytes_freed": 0}
        finally:
            rot.stop()
        lost = [i for i, b in bodies.items() if not holds(root, b)]
        total_lost += len(lost)
        for f in res["files"]:
            assert not ("bytes_freed" in f and "finished" not in f), f
        assert not lost, f"round {r}: lost logs {lost}"
    assert total_lost == 0


# ---- M1 + L1 + base P-H1: the temp file ----------------------------------------------------------------------------------
async def test_a_symlink_planted_at_the_first_temp_name_is_never_written_through(tmp_path):
    d = folder_of(tmp_path, {"app.log.1": A})
    victim = tmp_path / "ops.env"
    victim.write_text("SECRET=1\n")
    os.symlink(victim, d / "app.log.1.gz.tmp")
    with pytest.raises(StepFailed, match="leftover"):
        jobs._gzip_one(d / "app.log.1")
    assert victim.read_text() == "SECRET=1\n" and (d / "app.log.1").read_bytes() == A
    assert (d / "app.log.1.gz.tmp").is_symlink() and not (d / "app.log.1.gz").exists()


async def test_the_same_through_the_job_and_with_a_gz_already_there(tmp_path):
    d = folder_of(tmp_path, {"app.log.1": A, "app.log.1.gz": gzip.compress(B), "app.log.2": A})
    victim = tmp_path / "ops.env"
    victim.write_text("SECRET=1\n")
    os.symlink(victim, d / "app.log.2.gz.tmp")
    steps = jobs.compress_steps(None, {"folder": str(d), "files": ["app.log.1", "app.log.2"]})
    res = await steps[0].fn(CancelToken())          # the count leaves app.log.2 out (its leftover temp): the job never opens it
    assert [f["file"] for f in res["files"]] == ["app.log.1"] and (d / "app.log.2").read_bytes() == A
    assert victim.read_text() == "SECRET=1\n" and (d / "app.log.2.gz.tmp").is_symlink() and holds(tmp_path, A)


def test_a_symlink_swapped_in_at_the_new_name_temp_after_it_is_created_is_never_written_through(tmp_path, monkeypatch):
    d = folder_of(tmp_path, {"app.log.1": A, "app.log.1.gz": gzip.compress(B)})
    victim = tmp_path / "ops.env"
    victim.write_text("SECRET=1\n")
    real_open, swapped = os.open, []

    def swapping_open(path, flags, *a, **k):
        fd = real_open(path, flags, *a, **k)
        if flags & os.O_EXCL and str(path).endswith(".gz.tmp") and not swapped:
            swapped.append(1)
            dfd = k.get("dir_fd")
            os.unlink(path, dir_fd=dfd)
            os.symlink(victim, path, dir_fd=dfd)
        return fd

    monkeypatch.setattr(os, "open", swapping_open)
    try:
        jobs._gzip_one(d / "app.log.1")
    except StepFailed:
        pass
    assert swapped and victim.read_text() == "SECRET=1\n"
    assert holds(tmp_path, A)


def test_a_new_name_that_appears_before_the_publish_is_kept_and_no_temp_is_left(tmp_path, monkeypatch):
    d = folder_of(tmp_path, {"app.log.1": A, "app.log.1.gz": gzip.compress(B)})
    real_link = os.link

    def appear(src, dst, *a, **k):
        (d / Path(str(dst)).name).write_bytes(b"theirs")
        return real_link(src, dst, *a, **k)

    monkeypatch.setattr(os, "link", appear)
    got = jobs._gzip_one(d / "app.log.1")
    assert "skipped" in got or "refused" in got, got
    assert (d / f"app.log.1.{STAMP}.gz").read_bytes() == b"theirs" and (d / "app.log.1").read_bytes() == A
    assert sorted(p.name for p in d.iterdir()) == sorted(["app.log.1", "app.log.1.gz", f"app.log.1.{STAMP}.gz"])


def test_a_gz_that_appears_before_the_first_publish_is_never_overwritten(tmp_path, monkeypatch):
    d = folder_of(tmp_path, {"app.log.1": A})
    real_link, real_replace = os.link, os.replace

    def appear_link(src, dst, *a, **k):
        (d / Path(str(dst)).name).write_bytes(b"theirs")
        return real_link(src, dst, *a, **k)

    def appear_replace(src, dst, *a, **k):
        (d / Path(str(dst)).name).write_bytes(b"theirs")
        return real_replace(src, dst, *a, **k)

    monkeypatch.setattr(os, "link", appear_link)
    monkeypatch.setattr(os, "replace", appear_replace)
    try:
        jobs._gzip_one(d / "app.log.1")
    except StepFailed:
        pass
    assert (d / "app.log.1.gz").read_bytes() == b"theirs" and (d / "app.log.1").read_bytes() == A


# ---- L3: byte-exact ---------------------------------------------------------------------------------------------------
def test_a_forged_gz_with_the_same_length_and_crc32_never_lets_the_log_go(tmp_path):
    real = b"2026-11-28 17:10:01 ERROR payment 4411 declined for order 99812\n" * 50
    fake = crc_forge(real, 20, b"INFO  payment 4411 approved  ", 200)
    assert len(fake) == len(real) and zlib.crc32(fake) == zlib.crc32(real) and fake != real
    forged = gzip.compress(fake)
    d = folder_of(tmp_path, {"app.log.1": real, "app.log.1.gz": forged})
    got = jobs._gzip_one(d / "app.log.1")
    assert "finished" not in got, got
    assert (d / "app.log.1.gz").read_bytes() == forged
    assert holds(tmp_path, real)
    assert gzip.decompress((d / f"app.log.1.{STAMP}.gz").read_bytes()) == real       # moved to a verified copy of the real bytes


def test_a_genuine_complete_copy_still_finishes_the_earlier_compress(tmp_path):
    d = folder_of(tmp_path, {"app.log.1": A, "app.log.1.gz": gzip.compress(A)})
    got = jobs._gzip_one(d / "app.log.1")
    assert got == {"file": "app.log.1", "finished": gzname.FINISHED, "bytes_freed": len(A)}


# ---- L4: bounded -----------------------------------------------------------------------------------------------------------
def test_an_old_gz_that_inflates_to_far_more_than_the_log_is_not_inflated_past_the_log(tmp_path, monkeypatch):
    bomb = zero_bomb(8)
    d = folder_of(tmp_path, {"app.log.1": b"ten bytes!", "app.log.1.gz": bomb})
    seen = {"out": 0}
    real = zlib.decompressobj

    class Counting:
        def __init__(self, *a):
            self._o = real(*a)

        def decompress(self, data, max_length=0):
            out = self._o.decompress(data, max_length)
            seen["out"] += len(out)
            return out

        def __getattr__(self, name):
            return getattr(self._o, name)

    monkeypatch.setattr(zlib, "decompressobj", lambda *a: Counting(*a))
    got = jobs._gzip_one(d / "app.log.1")
    monkeypatch.setattr(zlib, "decompressobj", real)
    assert seen["out"] <= 10 + 2 * gzname.CHUNK, f"inflated {seen['out']} bytes to compare with a 10-byte log"
    assert "finished" not in got and (d / "app.log.1.gz").read_bytes() == bomb
