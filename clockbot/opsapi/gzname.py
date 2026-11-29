"""The compress rule for a rotated log whose `.gz` is already there: one place, used by both homes.

An app that rotates by renaming (`app.log` -> `app.log.1`, the old `app.log.1` -> `app.log.2`) makes the same rotated
names again, so the `.gz` of an earlier compress sits beside a new file of the same name. The rule, for `<name>` with
`<name>.gz` present:

1. If `<name>.gz` reads back, whole, to exactly the bytes of `<name>` (compared byte for byte, stopping at the
   first difference or when it would inflate past the log's length), an earlier compress was cut off between
   publishing the copy and deleting the original: delete the original and say so (`finished an earlier compress`).
2. Otherwise compress to a new name, `<name>.<UTC yyyymmddTHHMMSSZ>.gz`; if that exists (or its temp does), the
   same with `-2` to `-9` before `.gz`; if all nine are taken, skip the file with a reason.
3. An existing `.gz` is never overwritten, appended to, or deleted. The new names never match a rotated-log pattern
   (they end in `.gz`), so a later compress never takes one for a log.

Where it lives: this module holds the name list and `gz_matches`, the one byte-exact, bounded match test.
The product driver, `clockbot/drivers/hostfiles.py` (`verdict`, `compress_one`, `rotated_files`), and the legacy arm,
`clockbot/opsapi/jobs.py` (`_gzip_one`, which calls the driver's `compress_one`: the legacy arm has no file code of its
own) and `telemetry.rotated_files` (which asks the driver's `verdict`) follow it.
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


def gz_matches(read_gz: Callable[[int], bytes], read_plain: Callable[[int], bytes], size: int) -> bool:
    """True only when the gzip stream `read_gz` yields decompresses, whole, to exactly the `size` bytes `read_plain`
    yields. Byte for byte, in chunks: it stops at the first byte that differs, and as soon as the stream would inflate
    past `size` (so the time spent is bounded by the log, never by what an old `.gz` inflates to). A stream that is cut
    short, has a bad checksum or trailer, or has bytes after its end is not a match. Neither reader is written to."""
    inflate, total = zlib.decompressobj(31), 0

    def plain(n: int) -> bytes:
        buf = b""
        while len(buf) < n:
            more = read_plain(n - len(buf))
            if not more:
                break
            buf += more
        return buf

    try:
        while data := read_gz(CHUNK):
            while data:
                part = inflate.decompress(data, CHUNK)
                total += len(part)
                if total > size or (part and plain(len(part)) != part):
                    return False
                if inflate.eof:
                    if inflate.unused_data:
                        return False
                    break
                data = inflate.unconsumed_tail
    except zlib.error:
        return False
    return inflate.eof and not inflate.unused_data and total == size
