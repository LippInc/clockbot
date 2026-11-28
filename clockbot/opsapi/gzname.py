"""The compress rule for a rotated log whose `.gz` is already there: one place, used by both homes.

An app that rotates by renaming (`app.log` -> `app.log.1`, the old `app.log.1` -> `app.log.2`) makes the same rotated
names again, so the `.gz` of an earlier compress sits beside a new file of the same name. The rule, for `<name>` with
`<name>.gz` present:

1. If `<name>.gz` reads back, whole, to exactly the bytes of `<name>` (same byte count and CRC32), an earlier compress
   was cut off between publishing the copy and deleting the original: delete the original and say so
   (`finished an earlier compress`).
2. Otherwise compress to a new name, `<name>.<UTC yyyymmddTHHMMSSZ>.gz`; if that exists (or its temp does), the
   same with `-2` to `-9` before `.gz`; if all nine are taken, skip the file with a reason.
3. An existing `.gz` is never overwritten, appended to, or deleted. The new names never match a rotated-log pattern
   (they end in `.gz`), so a later compress never takes one for a log.

Where it lives: this module holds the name list and the two digests (so the byte count and CRC32 are computed one way).
The product driver, `clockbot/drivers/hostfiles.py` (`verdict`, `compress_one`, `rotated_files`), and the legacy arm,
`clockbot/opsapi/jobs.py` (`_gzip_one`) and `telemetry.rotated_files` both call it; each does its own I/O (file
descriptors in the driver, paths in the legacy arm).
"""
from __future__ import annotations

import time
import zlib
from typing import Callable

STAMP_FORMAT = "%Y%m%dT%H%M%SZ"
SUFFIXES = tuple(f"-{k}" for k in range(2, 10))
CHUNK = 256 * 1024
FINISHED = "finished an earlier compress"
NO_FREE_NAME = "a .gz copy already exists and every new name for a second copy is taken"


def utc_stamp() -> str:
    return time.strftime(STAMP_FORMAT, time.gmtime())


def later_gz_names(name: str) -> list[str]:
    """The nine names a second compressed copy of `name` may take, in order (the clock is read once)."""
    stamp = utc_stamp()
    return [f"{name}.{stamp}.gz"] + [f"{name}.{stamp}{s}.gz" for s in SUFFIXES]


def free_later_name(name: str, taken: Callable[[str], bool]) -> str | None:
    """The first of `later_gz_names(name)` that is free: neither it nor its `.tmp` is `taken`; None when all are."""
    for n in later_gz_names(name):
        if not taken(n) and not taken(n + ".tmp"):
            return n
    return None


def plain_digest(read: Callable[[int], bytes]) -> tuple[int, int]:
    """(byte count, CRC32) of the bytes `read(size)` returns until it returns nothing."""
    n = crc = 0
    while chunk := read(CHUNK):
        n += len(chunk)
        crc = zlib.crc32(chunk, crc)
    return n, crc & 0xFFFFFFFF


def gz_digest(read: Callable[[int], bytes]) -> tuple[int, int] | None:
    """(byte count, CRC32) of what a gzip stream holds once decompressed whole, or None when it does not read back:
    a zlib error, a stream cut short, or bytes after the end of the first gzip member (never guessed at)."""
    inflate, n, crc = zlib.decompressobj(31), 0, 0
    try:
        while data := read(CHUNK):
            while data:
                part = inflate.decompress(data, CHUNK)
                n += len(part)
                crc = zlib.crc32(part, crc)
                data = inflate.unconsumed_tail
    except zlib.error:
        return None
    if not inflate.eof or inflate.unused_data:
        return None
    return n, crc & 0xFFFFFFFF
