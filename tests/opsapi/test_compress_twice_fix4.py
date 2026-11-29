"""compress-twice fix run 4: the helpers the compress tests share (a folder, a plan, an app that moves or deletes its logs
while they are compressed). Its own tests ran the built-in table's compress job (clockbot/opsapi/jobs.py `compress_steps`),
which the legacy cut deleted; the driver route's are in tests/drivers/test_hostfiles_twice_fix4.py and
tests/opsapi/test_compress_fix2_linux.py."""
from __future__ import annotations

import asyncio
import os

import pytest

from clockbot.drivers import hostfiles
from clockbot.opsapi import gzname, jobs
from clockbot.opsapi.jobs import CancelToken, JobRunner, StepFailed
from clockbot.opsapi.oplog import Lockdown, OpsLog
from tests.ct_helpers import holds

pytestmark = pytest.mark.skipif(not hostfiles.fd_ops(), reason="needs a Linux host (directory file descriptors)")

STAMP = "20261128T221543Z"
A = b"the log of the first round: payment ok\n" * 300


@pytest.fixture(autouse=True)
def fixed_clock(monkeypatch):
    monkeypatch.setattr(gzname, "utc_stamp", lambda: STAMP)


def folder_of(tmp_path, files: dict):
    d = tmp_path / "blue"
    d.mkdir()
    for name, body in files.items():
        (d / name).write_bytes(body)
    return d


def plan(d):
    return {"folder": str(d), "files": sorted(p.name for p in d.iterdir() if p.name.startswith("app.log."))}


def app_moves_the_log_away(monkeypatch, d, only=None):
    """For each rotated file (or the names in `only`), right before it is taken away the app renames it (it still exists under
    another name) and makes a new file at the name: the compress of that file is refused, and costs nothing."""
    real, seen = os.rename, set()

    def hook(src, dst, *a, **k):
        if "src_dir_fd" in k and src.startswith("app.log.") and "." not in src[len("app.log."):] and src not in seen \
                and (only is None or src in only):
            seen.add(src)
            os.replace(d / src, d / (src + ".away"))
            (d / src).write_bytes(b"the app's new file at this name\n")
        return real(src, dst, *a, **k)

    monkeypatch.setattr(os, "rename", hook)
    return seen


def app_deletes_the_log(monkeypatch, d):
    """Right before each rotated file is taken away the app deletes it (its own pruning): our finished copy is the only one."""
    real, seen = os.rename, set()

    def hook(src, dst, *a, **k):
        if "src_dir_fd" in k and src.startswith("app.log.") and "." not in src[len("app.log."):] and src not in seen:
            seen.add(src)
            os.unlink(d / src)
        return real(src, dst, *a, **k)

    monkeypatch.setattr(os, "rename", hook)
    return seen

