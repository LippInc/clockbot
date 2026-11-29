"""compress-twice fix run 4, the legacy job (clockbot/opsapi/jobs.py `compress_steps`): MED-2b, the job stops when the app
rotates its logs faster than compressing can free space, and says so as a failed job (the agent's existing path:
`op_result` not done -> hand over with the job's error text -> the page). Linux only (the driver's directory fds)."""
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


async def test_the_job_stops_after_three_refused_files_and_says_the_app_rotates_too_fast(tmp_path, monkeypatch):
    d = folder_of(tmp_path, {f"app.log.{k}": A for k in range(1, 8)} | {"app.log": b"live"})
    seen = app_moves_the_log_away(monkeypatch, d)
    steps = jobs.compress_steps(None, plan(d))
    with pytest.raises(StepFailed) as got:
        await steps[0].fn(CancelToken())
    text = str(got.value)
    assert text == jobs.rotated_too_fast_text(3, 3), text
    assert len(seen) == 3, seen                                         # it stopped: files 4..1 were never opened
    names = sorted(p.name for p in d.iterdir())
    assert not [n for n in names if n.endswith(".gz")], names           # the copies of the refused files were removed
    assert all((d / f"app.log.{k}").read_bytes() == A for k in (1, 2, 3, 4))
    assert all((d / f"app.log.{k}.away").read_bytes() == A for k in (5, 6, 7))


async def test_one_refused_file_does_not_stop_the_job(tmp_path, monkeypatch):
    d = folder_of(tmp_path, {f"app.log.{k}": A for k in range(1, 6)})
    app_moves_the_log_away(monkeypatch, d, only={"app.log.3"})
    res = await jobs.compress_steps(None, plan(d))[0].fn(CancelToken())
    kinds = sorted(("refused" if "refused" in f else "done") for f in res["files"])
    assert kinds == ["done", "done", "done", "done", "refused"], res
    assert res["bytes_freed"] > 0


async def test_a_job_whose_files_the_app_deletes_stops_after_three_and_leaves_no_copy(tmp_path, monkeypatch):
    """Fix run 5: the app prunes (deletes) each log while it is taken away; our copy is removed, not kept (so net bytes freed
    is never below 0 because of a kept copy), and the job stops by the refusal rule."""
    d = folder_of(tmp_path, {f"app.log.{k}": A for k in range(1, 6)})
    seen = app_deletes_the_log(monkeypatch, d)
    with pytest.raises(StepFailed, match="moved or deleted 3 of the 3 files tried"):
        await jobs.compress_steps(None, plan(d))[0].fn(CancelToken())
    assert len(seen) == 3
    assert not [p.name for p in d.iterdir() if p.name.endswith(".gz")]


async def test_a_job_with_a_first_file_that_frees_nothing_and_no_refusal_does_not_stop(tmp_path):
    d = folder_of(tmp_path, {"app.log.5": b"", "app.log.4": b"x", "app.log.3": A, "app.log.2": A, "app.log.1": A})
    res = await jobs.compress_steps(None, plan(d))[0].fn(CancelToken())     # fix run 5: the tiny ones are skipped, not compressed
    assert len(res["files"]) == 3 and all("bytes_before" in f for f in res["files"]), res


async def test_the_stop_reaches_the_owner_as_a_failed_job_with_the_plain_text(tmp_path, monkeypatch):
    """What the agent reads: the job's status is failed and its error is the text (`incident.py` hands over with
    "... did not complete (<error>)"; the owner is paged)."""
    d = folder_of(tmp_path, {f"app.log.{k}": A for k in range(1, 6)})
    app_moves_the_log_away(monkeypatch, d)
    runner = JobRunner(OpsLog(tmp_path / "data"), Lockdown(tmp_path / "data"))
    class Tel:                                       # the measure step reads the disk
        def disk(self):
            return {"used_ratio": 0.9}

    task = runner.start("job-1", "compress_logs", {"service": "shop-blue"}, jobs.compress_steps(Tel(), plan(d)))
    await asyncio.wait_for(task, 30)
    state = runner.results["job-1"]
    assert state["status"] == "failed" and state["error"] == jobs.rotated_too_fast_text(3, 3), state
