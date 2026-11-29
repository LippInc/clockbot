"""Round 2 add-on for the ops API core (contract z25, z27, z18 check): a step killed after its call answered, a
step that is cancelled with nobody asking, the kill wait, and no URL in the log. Each test was shown red first."""
from __future__ import annotations

import asyncio
import logging
import time

import httpx
import pytest

from clockbot.opsapi import app as opsapp, config
from clockbot.opsapi.jobs import Cancelled, Step, StepFailed
from tests.opsapi.test_profile_ops import (AGENT, AwList, FakeDriver, FakeReadings, alert, build, entries,
                                            make_profile, run, web_failing)


@pytest.fixture
def rig(tmp_path, monkeypatch):
    return build(tmp_path, monkeypatch)


async def _first(token):
    return {"first": True}


def _two(fn, wait=None):
    second = Step("second", fn)
    if wait is not None:
        second.longest_wait_s = wait
    return lambda verb, target, params: AwList([Step("first", _first), second])


async def _start(rig, steps, started):
    web_failing(rig)
    await alert(rig)
    rig.driver.steps = steps
    r = await run(rig, "restart_web", wait_s=0)
    jid = r.json()["job_id"]
    await asyncio.wait_for(started.wait(), 2)
    return jid


async def _job(rig, jid):
    return (await rig.client.get(f"/v1/jobs/{jid}", headers=AGENT)).json()


async def _ended(rig, jid):
    for _ in range(200):
        j = await _job(rig, jid)
        if j["status"] != "running":
            return j
        await asyncio.sleep(0.02)
    raise AssertionError("the job never ended")


# ---- (z25) a step killed after its call answered is recorded with its result ---------------------------------
async def test_a_step_killed_after_its_call_answered_is_recorded_cancelled_after_effect_with_its_result(rig):
    started = asyncio.Event()

    async def answered_then_polling(token):
        started.set()
        while True:
            await asyncio.sleep(0.02)
            try:
                token.check()
            except Cancelled:
                raise Cancelled("the call answered 200; the confirm poll was stopped",
                                result={"http_status": 200, "output": "o" * 9000, "trust": "UNTRUSTED"}) from None
    jid = await _start(rig, _two(answered_then_polling, wait=1.0), started)
    k = await rig.client.post("/v1/kill", json={"by": "t"})
    assert k.json()["cancelled"]["confirmed"] is True
    j = await _job(rig, jid)
    rec = [s for s in j["steps"] if s["step"] == "second"]
    assert len(rec) == 1, f"the step that already answered is missing from steps: {j['steps']}"
    rec = rec[0]
    assert rec["status"] == "cancelled_after_effect" and rec["ok"] is False and rec["http_status"] == 200
    assert len(rec["output"]) == 4000 and rec["trust"] == "UNTRUSTED"
    assert rec["note"] == "the call answered 200; the confirm poll was stopped"
    assert j["status"] == "cancelled"
    logged = [e for e in await entries(rig) if e["kind"] == "step_killed"]
    assert len(logged) == 1 and logged[0]["status"] == "cancelled_after_effect"
    assert logged[0]["result"]["http_status"] == 200 and len(logged[0]["result"]["output"]) == 4000


async def test_a_cancelled_with_no_result_is_still_just_killed(rig):
    started = asyncio.Event()

    async def plain(token):
        started.set()
        while True:
            await asyncio.sleep(0.02)
            token.check()
    jid = await _start(rig, _two(plain, wait=1.0), started)
    await rig.client.post("/v1/kill", json={"by": "t"})
    rec = [s for s in (await _job(rig, jid))["steps"] if s["step"] == "second"][0]
    assert rec["killed"] is True and "status" not in rec


async def test_a_result_that_is_not_a_dict_is_ignored_not_a_crash(rig):
    started = asyncio.Event()

    async def odd(token):
        started.set()
        while True:
            await asyncio.sleep(0.02)
            try:
                token.check()
            except Cancelled:
                raise Cancelled("x", result="a string") from None
    jid = await _start(rig, _two(odd, wait=1.0), started)
    await rig.client.post("/v1/kill", json={"by": "t"})
    j = await _ended(rig, jid)
    rec = [s for s in j["steps"] if s["step"] == "second"][0]
    assert j["status"] == "cancelled" and rec["killed"] is True and rec["note"] == "x"


# ---- (z25) any other exception is failed and keeps the result it carried ---------------------------------------
async def test_any_other_exception_is_failed_and_keeps_the_result_it_carried(rig):
    web_failing(rig)
    await alert(rig)

    async def boom(token):
        e = ValueError("secret text that must not reach the record")
        e.result = {"http_status": 502, "output": "bad gateway"}
        raise e
    rig.driver.steps = _two(boom)
    r = await run(rig, "restart_web", wait_s=2)
    j = await _ended(rig, r.json()["job_id"])
    rec = [s for s in j["steps"] if s["step"] == "second"][0]
    assert j["status"] == "failed" and j["error"] == "ValueError"
    assert rec["ok"] is False and rec["http_status"] == 502 and rec["output"] == "bad gateway"
    assert "secret text" not in str(j)


async def test_a_cancelled_error_while_no_kill_was_asked_is_failed_step_cancelled_itself(rig):
    web_failing(rig)
    await alert(rig)

    async def cancels_itself(token):
        raise asyncio.CancelledError()
    rig.driver.steps = _two(cancels_itself)
    r = await run(rig, "restart_web", wait_s=2)
    j = await _ended(rig, r.json()["job_id"])
    assert j["status"] == "failed" and j["why"] == "step_cancelled_itself", j
    rec = [s for s in j["steps"] if s["step"] == "second"][0]
    assert rec["ok"] is False and rec["why"] == "step_cancelled_itself"
    fin = [e for e in await entries(rig) if e["kind"] == "job_finished"][-1]
    assert fin["status"] == "failed" and fin["why"] == "step_cancelled_itself"
    assert rig.app.state.runner.busy is False


async def test_a_task_cancel_after_a_kill_is_still_cancelled_not_failed(rig):
    started = asyncio.Event()

    async def sleeper(token):
        started.set()
        await asyncio.sleep(30)           # does not watch the token: the task cancel ends it
    jid = await _start(rig, _two(sleeper, wait=0.1), started)
    await rig.client.post("/v1/kill", json={"by": "t"})
    j = await _ended(rig, jid)
    assert j["status"] == "cancelled" and "why" not in j


# ---- (z18, check) the kill waits the running step's own longest_wait_s + 1 s, never a fixed 3 s ---------------------
async def _timed_kill(rig, stop_s, declared):
    started = asyncio.Event()

    async def winds_down(token):
        started.set()
        while not token.cancelled:
            await asyncio.sleep(0.02)
        inner = asyncio.ensure_future(asyncio.sleep(stop_s))
        while not inner.done():
            try:
                await asyncio.shield(inner)
            except asyncio.CancelledError:
                pass
        raise Cancelled("wound down")
    jid = await _start(rig, _two(winds_down, wait=declared), started)
    t0 = time.monotonic()
    k = await rig.client.post("/v1/kill", json={"by": "t"})
    return k.json()["cancelled"], time.monotonic() - t0


async def test_a_step_declaring_5_s_is_waited_more_than_3_s(rig):
    c, took = await _timed_kill(rig, stop_s=3.6, declared=5.0)
    assert took >= 3.5 and c["confirmed"] is True and c["result"] == "killed", (took, c)


async def test_a_step_declaring_nothing_is_waited_one_second_and_a_step_declaring_0_2_s_1_2(rig):
    c, took = await _timed_kill(rig, stop_s=3.0, declared=0.2)
    assert 1.1 <= took < 2.0 and c["confirmed"] is False, (took, c)


# ---- (z27) the httpx and httpcore loggers are at WARNING: no URL reaches the log -----------------------------------------
async def test_no_url_reaches_the_log_with_root_logging_at_info(tmp_path, monkeypatch, caplog):
    for name in ("httpx", "httpcore"):
        logging.getLogger(name).setLevel(logging.NOTSET)
    path = tmp_path / "setup" / "clockbot.yaml"            # the ops API runs on a setup file (part 2's legacy lane)
    path.parent.mkdir()
    path.write_text(make_profile(), encoding="utf-8")
    monkeypatch.setenv("CLOCKBOT_PROFILE", str(path))
    s = config.Settings(data_dir=tmp_path / "d", agent_key="agent-test-key", approval_token="approve-test-token",
                        harness_key="h", agent_url="http://agent-host:7100")
    out = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200, json={})))
    caplog.set_level(logging.INFO)
    readings = FakeReadings(time.time)
    app = opsapp.create_app(s, http=out, clock=time.time, drivers={"docker": FakeDriver(readings)}, readings=readings)
    c = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://o")
    k = await c.post("/v1/kill", json={"by": "t"})          # the ops API sends one request through its shared client
    assert k.status_code == 200
    await asyncio.sleep(0.2)
    await c.post("/v1/unlock", json={"by": "t"}, headers={"X-Approval-Token": "approve-test-token"})
    text = caplog.text
    assert "agent-host" not in text and "http://" not in text, text[:500]
    assert logging.getLogger("httpx").getEffectiveLevel() == logging.WARNING
    assert logging.getLogger("httpcore").getEffectiveLevel() == logging.WARNING


# ---- actions round F: a step that cancels itself keeps its result and outcome ------------------------------------------
async def test_a_step_that_cancels_itself_keeps_its_result_and_outcome_and_is_never_recorded_killed(rig):
    web_failing(rig)
    await alert(rig)

    async def cancels_itself(token):
        e = asyncio.CancelledError("inner")
        e.result = {"http_status": 200, "output": "o" * 9000, "outcome": "interrupted_after_call"}
        e.outcome = "interrupted_after_call"
        raise e
    rig.driver.steps = _two(cancels_itself)
    r = await run(rig, "restart_web", wait_s=2)
    j = await _ended(rig, r.json()["job_id"])
    assert j["status"] == "failed" and j["why"] == "step_cancelled_itself" and j["error"] == "step_cancelled_itself"
    rec = [s for s in j["steps"] if s["step"] == "second"][0]
    assert rec["ok"] is False and rec["why"] == "step_cancelled_itself" and "killed" not in rec
    assert rec["http_status"] == 200 and rec["outcome"] == "interrupted_after_call" and len(rec["output"]) == 4000
    assert j["outcome"] == "interrupted_after_call"
    fin = [e for e in await entries(rig) if e["kind"] == "job_finished"][-1]
    assert fin["status"] == "failed" and fin["killed_steps"] == [] and fin["cancelled_steps"] == []
    assert not [e for e in await entries(rig) if e["kind"] == "step_killed"], "a step nobody killed is not 'killed'"
    assert rig.app.state.runner.busy is False


async def test_a_bare_cancelled_error_with_the_token_set_is_a_kill_as_before(rig):
    started = asyncio.Event()

    async def cancelled_by_the_kill(token):
        started.set()
        while not token.cancelled:
            await asyncio.sleep(0.02)
        raise asyncio.CancelledError()        # the step's own task-cancel path after the token was set
    jid = await _start(rig, _two(cancelled_by_the_kill, wait=1.0), started)
    await rig.client.post("/v1/kill", json={"by": "t"})
    j = await _ended(rig, jid)
    rec = [s for s in j["steps"] if s["step"] == "second"][0]
    assert j["status"] == "cancelled" and rec["killed"] is True and "why" not in j


async def test_a_cancelled_with_a_result_is_cancelled_after_effect_even_without_a_text(rig):
    started = asyncio.Event()

    async def silent(token):
        started.set()
        while True:
            await asyncio.sleep(0.02)
            try:
                token.check()
            except Cancelled:
                raise Cancelled(result={"http_status": 204}) from None
    jid = await _start(rig, _two(silent, wait=1.0), started)
    await rig.client.post("/v1/kill", json={"by": "t"})
    rec = [s for s in (await _job(rig, jid))["steps"] if s["step"] == "second"][0]
    assert rec["status"] == "cancelled_after_effect" and rec["http_status"] == 204 and rec["killed"] is True
