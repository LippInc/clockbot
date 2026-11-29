"""compress-land fix run 2, MED-1: the compress job built from a setup file (hostfiles `compress_steps`, one step per file) has
the same stop rule as the built-in table's job, from one shared count (`jobs.CompressTally`). These tests run on any host: the
file work is replaced by canned per-file results. The same rule on real files (Linux only) is in
tests/opsapi/test_compress_fix2_linux.py."""
from __future__ import annotations

import asyncio

from clockbot.drivers import hostfiles
from clockbot.opsapi import jobs
from clockbot.opsapi.jobs import CompressTally, JobRunner
from clockbot.opsapi.oplog import Lockdown, OpsLog

REFUSED = "the log changed during compress; nothing deleted"


def worked(name):
    return {"file": name, "bytes_before": 1000, "bytes_after": 100}


def refused(name):
    """What the driver returns when the app changed the file under us (`hostfiles._moved`): it carries `moved`."""
    return {"file": name, "refused": REFUSED, "moved": True}


def refused_for_what_it_is(name, why="is a symlink"):
    """A refusal that is about the file itself (a symlink, a second hard link): the app changed nothing, so no `moved`; the
    driver marks it `"kind": "what"` (what the file is), and the stop text does not count it as a file tried."""
    return {"file": name, "refused": why, "kind": "what"}


def skipped_for_what_it_is(name):
    """A skip that is about the file itself (under the size floor): the driver marks it the same way."""
    return {"file": name, "skipped": "is under 64 bytes: compressing it would free no space", "kind": "what"}


def skipped(name):
    return {"file": name, "skipped": "is under 64 bytes: compressing it would free no space"}


async def run_profile_job(tmp_path, monkeypatch, results: list[dict]) -> dict:
    """The steps a setup file's compress job is made of, run by the real JobRunner; the step of each name gets its canned result."""
    names = [r["file"] for r in results]
    by_name = dict(zip(names, results))
    monkeypatch.setattr(hostfiles, "compress_one", lambda root, ident, name, stop: dict(by_name[name]))
    runner = JobRunner(OpsLog(tmp_path / "data"), Lockdown(tmp_path / "data"))
    task = runner.start("job-1", "compress_logs", {"service": "svc"}, hostfiles._file_steps("/x", (1, 1), names))
    await asyncio.wait_for(task, 30)
    return runner.results["job-1"]


async def test_a_profile_job_where_all_eight_files_are_refused_is_stopped_not_done(tmp_path, monkeypatch):
    state = await run_profile_job(tmp_path, monkeypatch, [refused(f"app.log.{k}") for k in range(8, 0, -1)])
    assert state["status"] == "failed", state["status"]
    assert state["error"] == jobs.rotated_too_fast_text(3, 3), state["error"]
    last = state["steps"][-1]
    assert last["ok"] is False and [f["file"] for f in last["files"]] == ["app.log.8", "app.log.7", "app.log.6"], last
    assert len(state["steps"]) == 3 and len(state["pending"]) == 5      # the files after the stop were never tried


async def test_two_refused_files_of_ten_leave_the_profile_job_done(tmp_path, monkeypatch):
    rs = [worked(f"app.log.{k}") for k in range(10, 0, -1)]
    rs[3], rs[6] = refused("app.log.7"), refused("app.log.4")
    state = await run_profile_job(tmp_path, monkeypatch, rs)
    assert state["status"] == "done" and len(state["steps"]) == 10, state


async def test_three_refused_do_not_stop_a_profile_job_that_compressed_more_files(tmp_path, monkeypatch):
    rs = [worked(f"app.log.{k}") for k in range(8, 0, -1)]
    for i in (4, 5, 6):                                   # 8,7,6,5 worked; 4,3,2 refused: 3 < 4 worked; 1 worked
        rs[i] = refused(rs[i]["file"])
    state = await run_profile_job(tmp_path, monkeypatch, rs)
    assert state["status"] == "done", state


async def test_the_profile_job_stops_when_the_refusals_equal_the_files_that_worked(tmp_path, monkeypatch):
    rs = [worked("app.log.8"), worked("app.log.7"), worked("app.log.6")] + [refused(f"app.log.{k}") for k in (5, 4, 3)] \
        + [worked("app.log.2")]
    state = await run_profile_job(tmp_path, monkeypatch, rs)
    assert state["status"] == "failed" and state["error"] == jobs.rotated_too_fast_text(3, 6), state
    last = state["steps"][-1]
    assert [f["file"] for f in last["files"] if "bytes_before" in f] == ["app.log.8", "app.log.7", "app.log.6"], last
    assert last["bytes_freed"] == 3 * 900


async def test_skipped_files_count_as_tried_only(tmp_path, monkeypatch):
    rs = [skipped("app.log.5"), skipped("app.log.4"), refused("app.log.3"), refused("app.log.2"), refused("app.log.1")]
    state = await run_profile_job(tmp_path, monkeypatch, rs)
    assert state["status"] == "failed" and state["error"] == jobs.rotated_too_fast_text(3, 5), state


async def test_a_file_a_kill_left_alone_is_not_a_file_tried(tmp_path, monkeypatch):
    rs = [refused("app.log.4"), refused("app.log.3"), {"file": "app.log.2", "cancelled": "kill seen: nothing changed"},
          refused("app.log.1")]
    state = await run_profile_job(tmp_path, monkeypatch, rs)
    assert state["status"] == "failed" and state["error"] == jobs.rotated_too_fast_text(3, 3), state


def test_the_tally_is_the_one_rule_for_both_routes():
    t = CompressTally()
    for k in range(2):
        t.add(refused(f"a{k}"))
    assert t.stop() is None                                # 2 refused: not yet
    t.add(refused("a2"))
    err = t.stop()
    assert err is not None and str(err) == jobs.rotated_too_fast_text(3, 3) and len(err.result["files"]) == 3
    fresh = CompressTally()
    assert fresh.stop() is None and fresh.total() == {"files": [], "bytes_freed": 0}     # empty: no stop, no crash


# ---- fix run 3, MED-1: only a refusal that means "the app changed the file" counts toward the stop ---------------------------------
async def test_a_symlink_or_hard_link_refusal_is_recorded_but_never_stops_a_job_that_worked(tmp_path, monkeypatch):
    rs = [worked("app.log.1")] + [refused_for_what_it_is(f"app.log.{k}") for k in (2, 3, 4)]
    state = await run_profile_job(tmp_path, monkeypatch, rs)
    assert state["status"] == "done" and not state.get("error"), state
    assert [s["file"] for s in state["steps"]] == ["app.log.1", "app.log.2", "app.log.3", "app.log.4"]
    assert [s["refused"] for s in state["steps"][1:]] == ["is a symlink"] * 3         # every refusal stays in the record


async def test_the_stop_counts_the_files_the_app_changed_not_the_ones_refused_for_what_they_are(tmp_path, monkeypatch):
    # 3 symlinks, then 4 real files: 1 compressed, 3 changed under us. The stop is "3 changed vs 1 done", reached at the last
    # file; counting the symlinks would have stopped it after the third one, before any real file was tried. The text counts the
    # 4 real files Clockbot tried, not the 3 symlinks it only looked at.
    rs = [refused_for_what_it_is(f"app.log.{k}") for k in (7, 6, 5)] + [worked("app.log.4")] \
        + [refused(f"app.log.{k}") for k in (3, 2, 1)]
    state = await run_profile_job(tmp_path, monkeypatch, rs)
    assert state["status"] == "failed" and state["error"] == jobs.rotated_too_fast_text(3, 4), state
    assert len(state["steps"]) == 7 and not state["pending"], state


async def test_two_files_changed_among_three_symlinks_is_done(tmp_path, monkeypatch):
    rs = [refused_for_what_it_is(f"app.log.{k}") for k in (6, 5, 4)] + [refused("app.log.3"), refused("app.log.2"),
                                                                       worked("app.log.1")]
    state = await run_profile_job(tmp_path, monkeypatch, rs)
    assert state["status"] == "done", state


def test_the_tally_counts_only_the_marked_refusals():
    t = CompressTally()
    for k in range(5):
        t.add(refused_for_what_it_is(f"a{k}"))
    assert t.stop() is None and len(t.done) == 5          # 5 refused for what they are: no stop
    for k in range(2):
        t.add(refused(f"m{k}"))
    assert t.stop() is None                                # 2 changed: not yet
    t.add(refused("m2"))
    err = t.stop()
    assert err is not None and str(err) == jobs.rotated_too_fast_text(3, 3)      # 8 results, 3 of them real files


async def test_files_the_driver_refused_or_skipped_for_what_they_are_are_not_files_tried(tmp_path, monkeypatch):
    rs = [refused_for_what_it_is("app.log.9"), skipped_for_what_it_is("app.log.8"), skipped_for_what_it_is("app.log.7"),
          worked("app.log.6"), refused("app.log.5"), refused("app.log.4"), refused("app.log.3")]
    state = await run_profile_job(tmp_path, monkeypatch, rs)
    assert state["status"] == "failed" and state["error"] == jobs.rotated_too_fast_text(3, 4), state    # 1 done + 3 changed


def test_the_tally_leaves_out_what_the_driver_marked_what():
    t = CompressTally()
    for k in range(3):
        t.add(refused(f"m{k}"))
    t.add(refused_for_what_it_is("s"))
    t.add(skipped_for_what_it_is("t"))
    t.add({"file": "g", "skipped": "the file is gone"})       # a real file that was tried and was gone: counted
    err = t.stop()
    assert err is not None and str(err) == jobs.rotated_too_fast_text(3, 4), str(err)
