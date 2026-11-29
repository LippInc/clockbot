"""compress-twice fix run 1, the product driver (clockbot/drivers/hostfiles.py): L2 (the setup check names a leftover
temp of a stamped name), L3 (a byte-exact "already compressed" match) and L4 (bounded by the log, not by the old .gz).
The legacy arm's copy is tests/opsapi/test_compress_twice_fix1.py."""
from __future__ import annotations

import gzip
import os
import zlib

import pytest

from clockbot.drivers import hostfiles as hf
from clockbot.opsapi import gzname
from tests.ct_helpers import crc_forge, holds, rollover, zero_bomb

pytestmark = pytest.mark.skipif(not hasattr(os, "O_DIRECTORY") or not hasattr(os, "fchmod"),
                                reason="needs a Linux host (directory file descriptors)")

STAMP = "20261128T221543Z"
A = b"round A of app.log.1, already compressed once\n" * 200
B = b"round B: the live log that the app is about to rotate\n" * 150


@pytest.fixture(autouse=True)
def fixed_clock(monkeypatch):
    monkeypatch.setattr(gzname, "utc_stamp", lambda: STAMP)


def folder_of(tmp_path, files: dict):
    d = tmp_path / "logs"
    d.mkdir()
    for name, body in files.items():
        (d / name).write_bytes(body)
    return d


def ident(d):
    st = os.stat(d)
    return (st.st_dev, st.st_ino)


def one(d, name="app.log.1", stop=lambda: False):
    return hf.compress_one(str(d), ident(d), name, stop)


# ---- L3 ---------------------------------------------------------------------------------------------------------------
def test_a_forged_gz_with_the_same_length_and_crc32_never_lets_the_log_go(tmp_path):
    real = b"2026-11-28 17:10:01 ERROR payment 4411 declined for order 99812\n" * 50
    fake = crc_forge(real, 20, b"INFO  payment 4411 approved  ", 200)
    assert len(fake) == len(real) and zlib.crc32(fake) == zlib.crc32(real) and fake != real
    forged = gzip.compress(fake)
    d = folder_of(tmp_path, {"app.log.1": real, "app.log.1.gz": forged})
    got = one(d)
    assert "finished" not in got, got
    assert (d / "app.log.1.gz").read_bytes() == forged
    assert gzip.decompress((d / f"app.log.1.{STAMP}.gz").read_bytes()) == real


def test_the_first_and_the_last_byte_of_the_log_each_decide(tmp_path):
    for i in (0, len(A) - 1):
        other = bytearray(A)
        other[i] ^= 1
        d = tmp_path / f"f{i}"
        d.mkdir()
        (d / "app.log.1").write_bytes(A)
        (d / "app.log.1.gz").write_bytes(gzip.compress(bytes(other)))
        assert "finished" not in one(d)


def test_a_genuine_complete_copy_still_finishes_and_a_log_longer_than_one_chunk_too(tmp_path):
    big = os.urandom(gzname.CHUNK * 2 + 123)
    d = folder_of(tmp_path, {"app.log.1": big, "app.log.1.gz": gzip.compress(big)})
    assert one(d) == {"file": "app.log.1", "finished": gzname.FINISHED, "bytes_freed": len(big)}


# ---- L4 ---------------------------------------------------------------------------------------------------------------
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
    got = one(d)
    monkeypatch.setattr(zlib, "decompressobj", real)
    assert seen["out"] <= 10 + 2 * gzname.CHUNK, f"inflated {seen['out']} bytes to compare with a 10-byte log"
    assert "finished" not in got and (d / "app.log.1.gz").read_bytes() == bomb


def test_a_gz_with_a_lot_after_its_end_is_not_finished(tmp_path):
    d = folder_of(tmp_path, {"app.log.1": A, "app.log.1.gz": gzip.compress(A) + b"x" * (gzname.CHUNK * 4)})
    assert "finished" not in one(d)


# ---- the rotation check, on the driver too ------------------------------------------------------------------------------
def test_a_rotation_after_the_complete_copy_check_never_deletes_the_next_log(tmp_path, monkeypatch):
    d = folder_of(tmp_path, {"app.log": B, "app.log.1": A, "app.log.1.gz": gzip.compress(A)})
    attr = "gz_matches" if hasattr(gzname, "gz_matches") else "plain_digest"
    real, done = getattr(gzname, attr), []

    def wrapped(*a, **k):
        res = real(*a, **k)
        if not done:
            done.append(1)
            rollover(d)
        return res

    monkeypatch.setattr(gzname, attr, wrapped)
    got = one(d)
    assert done and not ("bytes_freed" in got and got["bytes_freed"] != len(A)), got
    assert holds(tmp_path, A) and holds(tmp_path, B)


# ---- L2 ----------------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("suffix", [f".{STAMP}.gz.tmp", f".{STAMP}-2.gz.tmp", f".{STAMP}-9.gz.tmp", ".gz.tmp"])
def test_the_check_names_a_leftover_temp_of_a_stamped_name(tmp_path, suffix):
    d = folder_of(tmp_path, {"app.log.1": A, "app.log.1.gz": gzip.compress(B)})
    partial = gzip.compress(A)[:100]                          # what a killed compress leaves: part of a real gzip
    (d / f"app.log.1{suffix}").write_bytes(partial)
    got = {c.name: c for c in hf.check_folder("web", str(d), "systemd")}["folder_leftovers:web"]
    assert got.state == "not_met" and f"app.log.1{suffix}" in got.detail, got
    assert (d / f"app.log.1{suffix}").read_bytes() == partial                   # named, never deleted


def test_the_check_does_not_name_a_temp_that_is_not_ours(tmp_path):
    d = folder_of(tmp_path, {"app.log.1": A})
    for n in ("notes.20261128T221543Z.gz.tmp", "app.log.20261128T221543Z.gz.tmp", "app.log.1.hello.gz.tmp",
              "app.log.1.20261128T221543Z-1.gz.tmp", "app.log.1.20261128T221543Z-10.gz.tmp"):
        (d / n).write_bytes(b"x")
    got = {c.name: c for c in hf.check_folder("web", str(d), "systemd")}["folder_leftovers:web"]
    assert got.state == "met", got
