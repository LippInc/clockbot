"""`SourceError`, and the old disk listing.

`SourceError` is what a failed read raises (the job runner records it as a failed step). The rest, `Telemetry.disk`,
`rotated_files` and `volume_usage`, is the built-in table's disk listing, kept only for
tests/agent/test_disk_evidence.py (part 2's legacy lane, scope 6: see config.INVENTORY). The ops API reads the app
through the setup file's drivers and readings (`clockbot/readings`), and lists folders with
`clockbot.drivers.hostfiles`.
"""
from __future__ import annotations

import os
import re
import shutil
import time
from pathlib import Path

import httpx

from . import config, gzname

ROTATED = re.compile(r"^app\.log\.(\d{1,4})$")


class SourceError(Exception):
    def __init__(self, source: str, detail: str):
        super().__init__(f"{source}: {detail}")
        self.source = source
        self.detail = detail


class Telemetry:
    def __init__(self, settings: config.Settings, http: httpx.AsyncClient, clock=time.time):
        self.s = settings
        self.http = http
        self.clock = clock

    # ---- disk (the log volume is mounted here) ----------------------------------------------
    def disk(self) -> dict:
        root = self.s.log_root
        try:
            size, used = volume_usage(root)
        except OSError as exc:
            raise SourceError("disk", type(exc).__name__) from exc
        folders = {}
        for svc in config.SHOP_SERVICES:
            d = root / config.INVENTORY[svc]["color"]
            files = []
            if d.is_dir():
                # One definition of "rotated" for the reading and the precondition: rotated_files.
                rotated = {p.name for p in rotated_files(d)}
                for p in sorted(d.iterdir()):
                    try:
                        if p.is_file() and not p.is_symlink():
                            files.append({"name": p.name, "bytes": p.stat().st_size, "rotated": p.name in rotated})
                    except FileNotFoundError:
                        continue          # the app renamed it away while the folder was read
            folders[svc] = files
        return {"size_bytes": size, "used_bytes": used, "used_ratio": (used / size) if size else None,
                "folders": folders}


def volume_usage(root: Path) -> tuple[int, int]:
    """(size, used) in bytes of the filesystem holding `root`."""
    if hasattr(os, "statvfs"):
        st = os.statvfs(root)
        return st.f_blocks * st.f_frsize, (st.f_blocks - st.f_bfree) * st.f_frsize
    du = shutil.disk_usage(root)
    return du.total, du.used


def rotated_files(folder: Path) -> list[Path]:
    """Rotated logs in one allowlisted folder: `app.log.<n>` only, and only what the compress job would act on: the driver's
    `hostfiles.verdict` decides (a regular file with one name, no leftover `.gz.tmp`). A file whose `.gz` is there counts
    (the job acts on it, see gzname) unless all nine names for a second copy are taken. A file under `TINY_BYTES` is left out
    (compressing it frees no real space), as `hostfiles.rotated_files` does."""
    if not folder.is_dir() or folder.is_symlink():
        return []
    from clockbot.drivers import hostfiles    # the one rule (a cycle if imported at load: hostfiles imports opsapi)
    found = []
    entries = list(folder.iterdir())
    names = {p.name for p in entries}
    for p in entries:
        m = ROTATED.match(p.name)
        if m and p.is_file() and not p.is_symlink() and p.resolve().parent == folder.resolve():
            no_free = p.name + ".gz" in names and gzname.free_later_name(p.name, names.__contains__) is None
            try:
                st = p.lstat()
            except FileNotFoundError:
                continue                  # the app renamed it away after the listing (it rotates by renaming): not a crash
            if hostfiles.verdict(st, p.name + ".gz.tmp" in names, no_free) is None:
                found.append((int(m.group(1)), p))
    return [p for _, p in sorted(found, reverse=True)]
