"""Shared by the compress-twice fix tests: tests/drivers/test_hostfiles_twice_fix1.py and tests/drivers/test_hostfiles_twice_fix2.py
(the legacy arm's copy, tests/opsapi/test_compress_twice_fix1.py, went with that arm in the legacy cut).

`crc_forge` and `holds` were written after the first review's probes (a CRC32 forgery, a live rotation thread); those probe
scripts are not in this repository."""
from __future__ import annotations

import gzip
import os
import threading
import time
import zlib
from pathlib import Path


def holds(root: Path, data: bytes) -> list[str]:
    """Every regular file under `root` whose bytes, or whose gzip content, equal `data` (a log that was not lost)."""
    found = []
    for p in root.rglob("*"):
        if p.is_symlink() or not p.is_file():
            continue
        raw = p.read_bytes()
        if raw == data:
            found.append(str(p.relative_to(root)))
            continue
        try:
            if gzip.decompress(raw) == data:
                found.append(str(p.relative_to(root)) + " (gz)")
        except Exception:  # noqa: BLE001
            pass
    return found


def rollover(d: Path) -> None:
    """What RotatingFileHandler.doRollover does for backups 1..2: app.log.1 -> app.log.2, app.log -> app.log.1."""
    os.replace(d / "app.log.1", d / "app.log.2")
    os.replace(d / "app.log", d / "app.log.1")
    (d / "app.log").write_bytes(b"")


def crc_forge(data: bytes, change_at: int, new: bytes, fix_at: int) -> bytes:
    """`data` with `new` written at change_at and 4 bytes at fix_at chosen so the CRC32 equals crc32(data): the same
    length and the same CRC32 as `data`, other bytes."""
    base = bytearray(data)
    base[change_at:change_at + len(new)] = new
    target = zlib.crc32(data)
    zero = bytes(len(data))

    def lin(b: bytes) -> int:      # CRC32 is affine: crc(x^y) = crc(x)^crc(y)^crc(0)
        return zlib.crc32(b) ^ zlib.crc32(zero)

    cols = []
    for bit in range(32):
        e = bytearray(len(data))
        e[fix_at + bit // 8] = 1 << (bit % 8)
        cols.append(lin(bytes(e)))
    want = zlib.crc32(bytes(base)) ^ target
    basis: dict[int, tuple[int, int]] = {}
    for i in range(32):
        v, m = cols[i], 1 << i
        for hb in sorted(basis, reverse=True):
            if v >> hb & 1:
                v ^= basis[hb][0]
                m ^= basis[hb][1]
        if v:
            basis[v.bit_length() - 1] = (v, m)
    v, m = want, 0
    for hb in sorted(basis, reverse=True):
        if v >> hb & 1:
            v ^= basis[hb][0]
            m ^= basis[hb][1]
    assert v == 0, "no solution"
    for bit in range(32):
        if m >> bit & 1:
            base[fix_at + bit // 8] ^= 1 << (bit % 8)
    return bytes(base)


def zero_bomb(mib: int) -> bytes:
    """A gzip stream that inflates to `mib` MiB of zeros and is a few KB long."""
    comp = zlib.compressobj(9, zlib.DEFLATED, 31)
    chunk = bytes(1 << 20)
    return b"".join(comp.compress(chunk) for _ in range(mib)) + comp.flush()


class Rotator(threading.Thread):
    """The app rotating by renaming, every `period` seconds, while a job runs (RotatingFileHandler's way: every
    app.log.N goes to N+1, app.log to app.log.1, a new app.log is written). `bodies` holds every log ever written."""

    def __init__(self, d: Path, period: float, bodies: dict, body, first_new: int):
        super().__init__()
        self.d, self.period, self.bodies, self.body, self.n = d, period, bodies, body, first_new
        self._stop_ev = threading.Event()

    def run(self) -> None:
        d = self.d
        while not self._stop_ev.is_set():
            time.sleep(self.period)
            k = max([int(p.name.split(".")[-1]) for p in d.iterdir() if p.name.split(".")[-1].isdigit()] + [0])
            for j in range(k, 0, -1):
                try:
                    os.replace(d / f"app.log.{j}", d / f"app.log.{j + 1}")
                except FileNotFoundError:
                    pass                      # the job just took it
            os.replace(d / "app.log", d / "app.log.1")
            self.n += 1
            self.bodies[self.n] = self.body(self.n)
            (d / "app.log").write_bytes(self.bodies[self.n])

    def stop(self) -> None:
        self._stop_ev.set()
        self.join()
