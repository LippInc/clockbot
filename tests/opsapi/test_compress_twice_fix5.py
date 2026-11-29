"""compress-twice fix run 5, the legacy job (clockbot/opsapi/jobs.py `compress_steps`) and the one verdict
(clockbot/drivers/hostfiles.py `verdict`):

- MED-1b: the job stops only when refusals >= 3 AND refusals >= the files that worked (a job that frees space goes on);
- LOW-1: the stop's text is under 300 characters, true for its one reason, and reaches the owner's page whole, tested through the
  real `clockbot.agent.report.build` and `clockbot.pages.clean.clean_page`;
- LOW-2: a stopped job's record keeps which files were compressed (`result = total()`);
- the 64-byte skip in `verdict`: a file that small is left alone by the count and the job alike (compressing it costs more than it
  frees), so the 5 ms starve row ends at or below doing nothing.
The refused-copy rule (always removed) is in tests/drivers/test_hostfiles_twice_fix4.py. Job tests need a Linux host."""
from __future__ import annotations

import asyncio
import gzip
import logging.handlers
import os
import re
from pathlib import Path

import pytest

from clockbot.agent import report as rep
from clockbot.drivers import hostfiles
from clockbot.opsapi import gzname, jobs, telemetry
from clockbot.opsapi.jobs import CancelToken, JobRunner, StepFailed
from clockbot.opsapi.oplog import Lockdown, OpsLog
from clockbot.pages import clean
from tests.opsapi.test_compress_twice_fix4 import app_moves_the_log_away, folder_of, plan

LINUX = pytest.mark.skipif(not hostfiles.fd_ops(), reason="needs a Linux host (directory file descriptors)")
STAMP = "20261128T221543Z"
A = b"the log of the first round: payment ok\n" * 300


@pytest.fixture(autouse=True)
def fixed_clock(monkeypatch):
    monkeypatch.setattr(gzname, "utc_stamp", lambda: STAMP)


# ---- LOW-1: the text ------------------------------------------------------------------------------------------------------
def page_of(reason: str) -> list[str]:
    """What `clockbot.agent.report.build` and `clean.clean_page` make of an incident that ended in a hand-over with `reason`."""
    ev = [{"type": "incident_opened", "ts": 1.0, "data": {"alerts": [{"alertname": "ShopLogVolumeFull"}]}},
          {"type": "op_result", "ts": 2.0, "data": {"op": "compress_logs", "params": {"service": "shop-blue"}, "status": "failed"}},
          {"type": "outcome", "ts": 3.0, "data": {"outcome": rep.HANDOVER, "reason": reason}}]
    r = rep.build("inc-ct5-1", ev)
    title, lines, dropped = clean.clean_page(r.title, r.page_lines())
    assert dropped == 0, lines
    return lines


@pytest.mark.parametrize("refused,tried", [(3, 3), (3, 7), (12, 20), (99, 99)])
@pytest.mark.parametrize("lead", ["did not complete", "was approved but did not complete"])
def test_the_stop_text_is_short_true_and_reaches_the_page_whole(refused, tried, lead):
    text = jobs.rotated_too_fast_text(refused, tried)
    assert len(text) < 300, len(text)
    assert f"moved or deleted {refused} of the {tried} files" in text and "so the job stopped" in text, text
    assert "frees no space" not in text, text      # false when some files compressed before the stop
    assert "a person should look at how the app rotates its logs" in text, text
    words = rep.op_words("compress_logs", {"service": "shop-blue"})
    lines = page_of(f"{words} {lead} ({text})")
    carrying = [ln for ln in lines if "compress" in ln]
    assert carrying and all(text in ln for ln in carrying), carrying      # the whole sentence is on every line that tells it
    assert all(len(ln) <= clean.LINE_MAX for ln in lines)


# ---- MED-1b: the rule --------------------------------------------------------------------------------------------------------
@LINUX
async def test_three_refusals_do_not_stop_a_job_that_compressed_more_files(tmp_path, monkeypatch):
    d = folder_of(tmp_path, {f"app.log.{k}": A for k in range(1, 9)})
    app_moves_the_log_away(monkeypatch, d, only={"app.log.4", "app.log.3", "app.log.2"})     # 8,7,6,5 work; 4,3,2 are refused
    res = await jobs.compress_steps(None, plan(d))[0].fn(CancelToken())
    kinds = [("refused" if "refused" in f else "done") for f in res["files"]]
    assert kinds == ["done"] * 4 + ["refused"] * 3 + ["done"], kinds
    assert res["bytes_freed"] > 0


@LINUX
async def test_the_job_stops_when_the_refusals_catch_up_with_the_files_that_worked(tmp_path, monkeypatch):
    d = folder_of(tmp_path, {f"app.log.{k}": A for k in range(1, 9)})
    app_moves_the_log_away(monkeypatch, d, only={"app.log.6", "app.log.5", "app.log.4"})     # 8,7 work; 6,5,4 refused: 3 >= 2
    with pytest.raises(StepFailed) as got:
        await jobs.compress_steps(None, plan(d))[0].fn(CancelToken())
    assert str(got.value) == jobs.rotated_too_fast_text(3, 5), str(got.value)
    assert not (d / "app.log.3.gz").exists() and (d / "app.log.3").exists()      # nothing after the stop was touched


@LINUX
async def test_the_job_stops_when_the_refusals_equal_the_files_that_worked(tmp_path, monkeypatch):
    d = folder_of(tmp_path, {f"app.log.{k}": A for k in range(1, 9)})
    app_moves_the_log_away(monkeypatch, d, only={"app.log.5", "app.log.4", "app.log.3"})     # 8,7,6 work; 5,4,3 refused: 3 >= 3
    with pytest.raises(StepFailed) as got:
        await jobs.compress_steps(None, plan(d))[0].fn(CancelToken())
    assert str(got.value) == jobs.rotated_too_fast_text(3, 6)


@LINUX
async def test_one_rotation_at_the_backup_count_does_not_stop_a_job_that_frees_space(tmp_path, monkeypatch):
    """The reviewer's `falsestop full`: a real RotatingFileHandler (backupCount 5) rotates once while the first file (the
    highest number, the one its pruning deletes) is published. One refused file; the job goes on and the folder ends smaller."""
    d = tmp_path / "blue"
    d.mkdir()
    bodies = {k: (f"#{k} the log of round {k}: payment ok\n".encode()) * 3000 for k in range(1, 6)}
    for k, body in bodies.items():
        (d / f"app.log.{k}").write_bytes(body)
    (d / "app.log").write_bytes(b"live\n" * 300)
    before = sum(p.stat().st_size for p in d.iterdir())
    h = logging.handlers.RotatingFileHandler(d / "app.log", maxBytes=1, backupCount=5, delay=True)
    real_link, fired = os.link, []

    def link_then_one_rotation(src, dst, *a, **k):
        out = real_link(src, dst, *a, **k)
        if str(dst).endswith(".gz") and not fired:
            fired.append(1)
            h.doRollover()
            (d / "app.log").write_bytes(b"quiet from now on\n" * 20)
        return out

    monkeypatch.setattr(os, "link", link_then_one_rotation)
    try:
        res = await jobs.compress_steps(None, plan(d))[0].fn(CancelToken())
    finally:
        monkeypatch.setattr(os, "link", real_link)
        h.close()
    assert fired and sum(1 for f in res["files"] if "refused" in f) == 1 and len(res["files"]) == 5, res
    assert res["bytes_freed"] > 0
    assert sum(p.stat().st_size for p in d.iterdir()) < before                 # net positive: below doing nothing


# ---- LOW-2: the record of a stopped job -----------------------------------------------------------------------------------------
@LINUX
async def test_a_stopped_job_keeps_which_files_were_compressed(tmp_path, monkeypatch):
    d = folder_of(tmp_path, {f"app.log.{k}": A for k in range(1, 9)})
    app_moves_the_log_away(monkeypatch, d, only={"app.log.6", "app.log.5", "app.log.4"})
    with pytest.raises(StepFailed) as got:
        await jobs.compress_steps(None, plan(d))[0].fn(CancelToken())
    result = got.value.result
    assert [f["file"] for f in result["files"] if "bytes_before" in f] == ["app.log.8", "app.log.7"], result
    assert result["bytes_freed"] > 0 and len(result["files"]) == 5


@LINUX
async def test_the_job_record_of_a_stopped_job_lists_the_compressed_files(tmp_path, monkeypatch):
    d = folder_of(tmp_path, {f"app.log.{k}": A for k in range(1, 9)})
    app_moves_the_log_away(monkeypatch, d, only={"app.log.6", "app.log.5", "app.log.4"})

    class Tel:
        def disk(self):
            return {"used_ratio": 0.9}

    runner = JobRunner(OpsLog(tmp_path / "data"), Lockdown(tmp_path / "data"))
    task = runner.start("job-5", "compress_logs", {"service": "shop-blue"}, jobs.compress_steps(Tel(), plan(d)))
    await asyncio.wait_for(task, 30)
    state = runner.results["job-5"]
    assert state["status"] == "failed" and state["error"] == jobs.rotated_too_fast_text(3, 5), state
    step = next(s for s in state["steps"] if s["step"] == "compress")
    assert [f["file"] for f in step["files"] if "bytes_before" in f] == ["app.log.8", "app.log.7"], step
    assert step["bytes_freed"] > 0


# ---- the 64-byte skip: one rule, count and job agree --------------------------------------------------------------------------
@pytest.mark.parametrize("size,skipped", [(0, True), (1, True), (5, True), (63, True), (64, False), (65, False)])
def test_verdict_skips_a_file_under_64_bytes(tmp_path, size, skipped):
    p = tmp_path / "app.log.1"
    p.write_bytes(b"x" * size)
    got = hostfiles.verdict(os.lstat(p))
    if skipped:
        assert got is not None and got[0] == "skipped" and "64 bytes" in got[1], got
    else:
        assert got is None


def test_the_count_leaves_a_tiny_file_out_in_both_homes(tmp_path):
    d = tmp_path / "logs"
    d.mkdir()
    (d / "app.log.1").write_bytes(b"live\n")                 # 5 bytes: nothing to free
    (d / "app.log.2").write_bytes(b"x" * 64)
    (d / "app.log.3").write_bytes(A)
    assert hostfiles.rotated_files(str(d)) == ["app.log.2", "app.log.3"]
    assert [p.name for p in telemetry.rotated_files(Path(d))] == ["app.log.3", "app.log.2"]      # newest-highest first


@LINUX
def test_the_job_skips_the_tiny_file_the_count_leaves_out(tmp_path):
    d = tmp_path / "logs"
    d.mkdir()
    (d / "app.log.1").write_bytes(b"live\n")
    (d / "app.log.2").write_bytes(A)
    st = os.stat(d)
    got = hostfiles.compress_one(str(d), (st.st_dev, st.st_ino), "app.log.1", lambda: False)
    assert "skipped" in got and "64 bytes" in got["skipped"], got
    assert (d / "app.log.1").read_bytes() == b"live\n" and not (d / "app.log.1.gz").exists()
    assert hostfiles.rotated_files(str(d)) == ["app.log.2"]


@LINUX
async def test_the_legacy_job_ends_at_or_below_doing_nothing_on_tiny_rotated_files(tmp_path):
    """The 5 ms starve row: the rotated files are the app's tiny new log (5 bytes), whose gzip is larger than the file."""
    d = tmp_path / "blue"
    d.mkdir()
    for k in range(1, 7):
        (d / f"app.log.{k}").write_bytes(b"live\n")
    (d / "app.log.7").write_bytes(A)
    (d / "app.log").write_bytes(b"live\n")
    before = sum(p.stat().st_size for p in d.iterdir())
    res = await jobs.compress_steps(None, {"folder": str(d), "files": sorted(p.name for p in d.iterdir())})[0].fn(CancelToken())
    assert [f["file"] for f in res["files"]] == ["app.log.7"], res        # the count (and so the job) never lists the tiny ones
    assert sum(p.stat().st_size for p in d.iterdir()) <= before - res["bytes_freed"] and res["bytes_freed"] > 0
    assert sum(p.stat().st_size for p in d.iterdir()) < before
