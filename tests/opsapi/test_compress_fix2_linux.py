"""compress-land fix run 2, on real files (Linux only: the driver's directory descriptors).

- MED-1: a compress job built from a setup file (the profile route: `hostfiles.compress_steps`, one step per file, run by the
  real JobRunner) stops with the same text as the built-in table's job when the app moves or deletes the files under it, and a job
  where every file is refused never ends as plain `done`;
- LOW-1: a built-in-table job that fails partway keeps the record of the files it already compressed."""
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


# ---- LOW-1 ------------------------------------------------------------------------------------------------------------------
def deny_open(monkeypatch, name):
    real = os.open

    def deny(path, flags, *a, **k):          # `name` cannot be opened: that file fails the job
        if path == name and "dir_fd" in k:
            raise PermissionError(errno.EACCES, "Permission denied")
        return real(path, flags, *a, **k)

    monkeypatch.setattr(os, "open", deny)


async def test_a_legacy_job_that_fails_partway_keeps_the_record_of_the_files_it_compressed(tmp_path, monkeypatch):
    d = folder_of(tmp_path, {f"app.log.{k}": A for k in range(1, 9)})
    deny_open(monkeypatch, "app.log.6")                                       # after 8 and 7 were done
    state = await run_job(tmp_path, jobs.compress_steps(Tel(), plan(d)))
    assert state["status"] == "failed" and "app.log.6: cannot be opened" in state["error"], state
    rec = state["steps"][0]
    assert rec["step"] == "compress" and rec["ok"] is False, rec
    assert [f["file"] for f in rec["files"] if "bytes_before" in f] == ["app.log.8", "app.log.7"], rec
    assert rec["bytes_freed"] > 0
    assert not (d / "app.log.8").exists() and (d / "app.log.8.gz").exists() and (d / "app.log.6").exists()


async def test_a_legacy_job_whose_first_file_fails_keeps_the_plain_record(tmp_path, monkeypatch):
    d = folder_of(tmp_path, {f"app.log.{k}": A for k in range(1, 4)})
    deny_open(monkeypatch, "app.log.3")
    state = await run_job(tmp_path, jobs.compress_steps(Tel(), plan(d)))
    assert state["status"] == "failed" and state["steps"][0] == {"step": "compress", "ok": False}, state["steps"]


# ---- fix run 3, MED-1: symlinks and hard links named like rotated logs are refused and recorded, and never stop the job -----------
def _only_the_real_log_is_compressed(d, state):
    assert state["status"] == "done" and not state.get("error"), state
    assert (d / "app.log.1.gz").exists() and not (d / "app.log.1").exists()      # the real rotated log was compressed
    assert [s["file"] for s in state["steps"]] == ["app.log.1", "app.log.2", "app.log.3", "app.log.4"], state["steps"]
    assert all("refused" in s and "moved" not in s for s in state["steps"][1:]), state["steps"]   # in the record, not counted


async def test_profile_route_one_real_log_and_three_symlinks_is_done(tmp_path):
    d = folder_of(tmp_path, {"app.log.1": A})
    (tmp_path / "elsewhere").write_bytes(A)
    for k in (2, 3, 4):
        os.symlink(tmp_path / "elsewhere", d / f"app.log.{k}")
    state = await run_job(tmp_path, hostfiles.compress_steps(str(d)))
    _only_the_real_log_is_compressed(d, state)
    assert [s["refused"] for s in state["steps"][1:]] == ["is a symlink"] * 3
    assert (tmp_path / "elsewhere").read_bytes() == A and all((d / f"app.log.{k}").is_symlink() for k in (2, 3, 4))


async def test_profile_route_one_real_log_and_three_hard_linked_logs_is_done(tmp_path):
    d = folder_of(tmp_path, {"app.log.1": A})
    (tmp_path / "elsewhere").write_bytes(A)
    for k in (2, 3, 4):
        os.link(tmp_path / "elsewhere", d / f"app.log.{k}")
    state = await run_job(tmp_path, hostfiles.compress_steps(str(d)))
    _only_the_real_log_is_compressed(d, state)
    assert all(s["refused"].startswith("has other names") for s in state["steps"][1:]), state["steps"]
    assert all((d / f"app.log.{k}").read_bytes() == A for k in (2, 3, 4))      # no hard-linked log was deleted


async def test_profile_route_three_symlinks_and_three_changed_of_four_real_files_stops_on_three_changed_vs_one_done(
        tmp_path, monkeypatch):
    d = folder_of(tmp_path, {f"app.log.{k}": A for k in (4, 5, 6, 7)})
    (tmp_path / "elsewhere").write_bytes(A)
    for k in (1, 2, 3):
        os.symlink(tmp_path / "elsewhere", d / f"app.log.{k}")
    app_moves_the_log_away(monkeypatch, d, only={"app.log.5", "app.log.6", "app.log.7"})
    state = await run_job(tmp_path, hostfiles.compress_steps(str(d)))
    assert state["status"] == "failed" and state["error"] == jobs.rotated_too_fast_text(3, 4), state   # 3 changed + 1 done = 4 real files tried; the 3 symlinks were refused for what they are, not tried
