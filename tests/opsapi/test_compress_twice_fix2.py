"""compress-twice fix run 2, the legacy arm's counts (clockbot/opsapi/telemetry.py): a name that vanishes between the listing
and the stat (the app rotating by renaming) is skipped, never a crash (MED-1 and the same race in `disk()`); and a kill that
changed nothing is not recorded as one that did (LOW-4). The driver's copies are in tests/drivers/test_hostfiles_twice_fix2.py,
which also holds the job-level tests (this file's ran the built-in table's compress job, deleted by the legacy cut).
These tests run on Windows too (they only list folders)."""
from __future__ import annotations

import gzip
import os
from pathlib import Path

import httpx
import pytest

from clockbot.drivers import hostfiles  # noqa: F401  (imported before a test patches os.rename: `fd_ops()` is decided at import)
from clockbot.opsapi import config, jobs, telemetry
from clockbot.opsapi.jobs import Cancelled, CancelToken

A = b"round A of app.log.1\n" * 100


def folder_of(tmp_path, names) -> Path:
    d = tmp_path / "blue"
    d.mkdir()
    for n in names:
        (d / n).write_bytes(A)
    return d


def test_a_name_that_vanishes_between_the_listing_and_the_stat_is_skipped_by_the_count(tmp_path, monkeypatch):
    d = folder_of(tmp_path, ["app.log", "app.log.1", "app.log.2", "app.log.3"])
    real = Path.lstat

    def vanishing(self, *a, **k):
        if self.name == "app.log.2":
            raise FileNotFoundError(2, "gone")
        return real(self, *a, **k)

    monkeypatch.setattr(Path, "lstat", vanishing)
    assert sorted(p.name for p in telemetry.rotated_files(d)) == ["app.log.1", "app.log.3"]


async def test_a_name_that_vanishes_between_is_file_and_stat_does_not_crash_the_disk_reading(tmp_path, monkeypatch):
    root = tmp_path / "logs"
    for color in ("blue", "green"):
        (root / color).mkdir(parents=True)
    blue = root / "blue"
    for n in ("app.log", "app.log.1", "app.log.2"):
        (blue / n).write_bytes(A)
    monkeypatch.setattr(telemetry, "volume_usage", lambda r: (32 * 1024 * 1024, 30 * 1024 * 1024))
    tel = telemetry.Telemetry(config.Settings(data_dir=tmp_path / "data", log_root=root), httpx.AsyncClient())
    real_is_file = Path.is_file
    # app.log.2 passes is_file(), then is gone when its size is read
    monkeypatch.setattr(Path, "is_file", lambda self, *a, **k: True if self.name == "app.log.2" else real_is_file(self, *a, **k))
    real_stat = Path.stat

    def vanishing(self, *a, **k):
        if self.name == "app.log.2":
            raise FileNotFoundError(2, "gone")
        return real_stat(self, *a, **k)

    monkeypatch.setattr(Path, "stat", vanishing)
    d = tel.disk()
    names = sorted(x["name"] for x in d["folders"]["shop-blue"])
    assert "app.log.2" not in names and "app.log.1" in names


async def test_the_disk_reading_lists_a_kept_log_with_its_size_and_never_as_rotated(tmp_path, monkeypatch):
    root = tmp_path / "logs"
    for color in ("blue", "green"):
        (root / color).mkdir(parents=True)
    blue = root / "blue"
    for n in ("app.log", "app.log.1"):
        (blue / n).write_bytes(A)
    (blue / "app.log.1.clockbot-kept-0123456789ab").write_bytes(A * 3)
    monkeypatch.setattr(telemetry, "volume_usage", lambda r: (32 * 1024 * 1024, 30 * 1024 * 1024))
    tel = telemetry.Telemetry(config.Settings(data_dir=tmp_path / "data", log_root=root), httpx.AsyncClient())
    files = {x["name"]: x for x in tel.disk()["folders"]["shop-blue"]}
    kept = files["app.log.1.clockbot-kept-0123456789ab"]
    assert kept["bytes"] == len(A) * 3 and kept["rotated"] is False
    assert [p.name for p in telemetry.rotated_files(blue)] == ["app.log.1"]

