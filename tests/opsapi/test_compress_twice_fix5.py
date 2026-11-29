"""compress-twice fix run 5: the stop text and the one verdict (clockbot/drivers/hostfiles.py `verdict`). The tests of the
built-in table's job (clockbot/opsapi/jobs.py `compress_steps`, MED-1b and LOW-2 below) went with that job in the legacy cut;
the same rule on the driver route is tested in tests/opsapi/test_compress_fix2_rule.py and test_compress_fix2_linux.py:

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

