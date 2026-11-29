"""compress-land fix run 2, on real files (Linux only: the driver's directory descriptors).

- MED-1: a compress job built from a setup file (the profile route: `hostfiles.compress_steps`, one step per file, run by the
  real JobRunner) stops with the same text as the built-in table's job when the app moves or deletes the files under it, and a job
  where every file is refused never ends as plain `done`;
(the LOW-1 tests of this file are added with their fix.)"""
from __future__ import annotations

import asyncio
import errno
import os

import pytest

from clockbot.drivers import hostfiles
from clockbot.opsapi import gzname, jobs
from clockbot.opsapi.jobs import JobRunner
from clockbot.opsapi.oplog import Lockdown, OpsLog
from tests.opsapi.test_compress_twice_fix4 import A, app_deletes_the_log, app_moves_the_log_away, folder_of, plan

pytestmark = pytest.mark.skipif(not hostfiles.fd_ops(), reason="needs a Linux host (directory file descriptors)")


@pytest.fixture(autouse=True)
def fixed_clock(monkeypatch):
    monkeypatch.setattr(gzname, "utc_stamp", lambda: "20261128T221543Z")


class Tel:                                       # the legacy job's measure step reads the disk
    def disk(self):
        return {"used_ratio": 0.9}


async def run_job(tmp_path, steps) -> dict:
    runner = JobRunner(OpsLog(tmp_path / "data"), Lockdown(tmp_path / "data"))
    task = runner.start("job-1", "compress_logs", {"service": "svc"}, steps)
    await asyncio.wait_for(task, 30)
    return runner.results["job-1"]


# ---- MED-1 ------------------------------------------------------------------------------------------------------------------
async def test_profile_route_all_eight_refused_stops_with_the_stop_text(tmp_path, monkeypatch):
    d = folder_of(tmp_path, {f"app.log.{k}": A for k in range(1, 9)})
    seen = app_moves_the_log_away(monkeypatch, d)
    state = await run_job(tmp_path, hostfiles.compress_steps(str(d)))
    assert state["status"] == "failed" and state["error"] == jobs.rotated_too_fast_text(3, 3), state
    assert len(seen) == 3, seen                                              # the profile route goes in name order: 4..8 were never opened
    assert not [p.name for p in d.iterdir() if p.name.endswith(".gz")]       # no copy left
    assert [f["file"] for f in state["steps"][-1]["files"]] == ["app.log.1", "app.log.2", "app.log.3"]
    assert all((d / f"app.log.{k}").read_bytes() == A for k in (4, 5, 6, 7, 8))


async def test_profile_route_two_refused_of_ten_is_done(tmp_path, monkeypatch):
    d = folder_of(tmp_path, {f"app.log.{k}": A for k in range(1, 11)})
    seen = app_moves_the_log_away(monkeypatch, d, only={"app.log.7", "app.log.4"})
    state = await run_job(tmp_path, hostfiles.compress_steps(str(d)))
    assert state["status"] == "done" and len(state["steps"]) == 10 and len(seen) == 2, state
    assert sum(1 for s in state["steps"] if "refused" in s) == 2


async def test_profile_route_files_the_app_deletes_stop_the_job_and_leave_no_copy(tmp_path, monkeypatch):
    d = folder_of(tmp_path, {f"app.log.{k}": A for k in range(1, 6)})
    app_deletes_the_log(monkeypatch, d)
    state = await run_job(tmp_path, hostfiles.compress_steps(str(d)))
    assert state["status"] == "failed" and "moved or deleted 3 of the 3 files tried" in state["error"], state
    assert not [p.name for p in d.iterdir() if p.name.endswith(".gz")]


async def test_both_routes_give_the_same_error_for_the_same_app(tmp_path, monkeypatch):
    (tmp_path / "l").mkdir()
    (tmp_path / "p").mkdir()
    legacy = folder_of(tmp_path / "l", {f"app.log.{k}": A for k in range(1, 7)})
    prof = folder_of(tmp_path / "p", {f"app.log.{k}": A for k in range(1, 7)})
    app_moves_the_log_away(monkeypatch, legacy)
    s1 = await run_job(tmp_path / "l", jobs.compress_steps(Tel(), plan(legacy)))
    app_moves_the_log_away(monkeypatch, prof)
    s2 = await run_job(tmp_path / "p", hostfiles.compress_steps(str(prof)))
    assert s1["status"] == s2["status"] == "failed" and s1["error"] == s2["error"], (s1["error"], s2["error"])


