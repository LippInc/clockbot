"""Round 5 for the ops API core: the kill answer follows the job's recorded status (actions round G, 'For p1').
Each test was shown red on e25d45e first."""
from __future__ import annotations

import asyncio

import pytest

from clockbot.opsapi.jobs import Step, StepFailed
from tests.opsapi.test_profile_ops import AGENT, AwList, alert, build, entries, run, web_failing


@pytest.fixture
def rig(tmp_path, monkeypatch):
    return build(tmp_path, monkeypatch)


async def _first(token):
    return {"first": True}


async def _kill_during(rig, fn, *, wait=1.0, extra=()):
    """Run a job whose last-but-extra step is `fn` (token-blind), kill it while it runs; return (answer, job)."""
    web_failing(rig)
    await alert(rig)
    started = asyncio.Event()

    async def wrapped(token):
        started.set()
        return await fn(token)
    st = Step("second", wrapped)
    st.longest_wait_s = wait
    rig.driver.steps = lambda verb, target, params: AwList([Step("first", _first), st, *extra])
    r = await run(rig, "restart_web", wait_s=0)
    await asyncio.wait_for(started.wait(), 2)
    k = await rig.client.post("/v1/kill", json={"by": "t"})
    j = (await rig.client.get(f"/v1/jobs/{r.json()['job_id']}", headers=AGENT)).json()
    return k.json()["cancelled"], j


async def test_a_last_step_that_ends_by_itself_inside_the_kill_wait_is_done_in_the_answer(rig):
    async def ends_by_itself(token):
        await asyncio.sleep(0.3)             # never looks at the token; answers 0.3 s into the wait
        return {"http_status": 200}
    k, j = await _kill_during(rig, ends_by_itself)
    assert j["status"] == "done", j
    assert k["result"] == "done" and k["job_status"] == "done" and k["confirmed"] is True
    assert k["killed_steps"] == [] and k["cancelled_steps"] == []
    assert k["note"] == "the job ended by itself before the kill took effect"
    done = [e for e in await entries(rig) if e["kind"] == "kill_done"][-1]
    assert done["cancelled"]["result"] == "done" and done["cancelled"]["note"] == k["note"]


async def test_a_last_step_that_fails_by_itself_inside_the_kill_wait_is_failed_in_the_answer(rig):
    async def fails(token):
        await asyncio.sleep(0.2)
        raise StepFailed("exit code 3")
    k, j = await _kill_during(rig, fails)
    assert j["status"] == "failed"
    assert k["result"] == "failed" and k["job_status"] == "failed" and k["confirmed"] is True
    assert "ended by itself before the kill took effect" in k["note"]


async def test_a_job_the_kill_stopped_still_reads_killed(rig):
    async def watches(token):
        while True:
            await asyncio.sleep(0.02)
            token.check()
    k, j = await _kill_during(rig, watches)
    assert j["status"] == "cancelled" and k["result"] == "killed" and k["killed_steps"] == ["second"]
    assert "note" not in k


async def test_a_step_that_ended_inside_the_wait_with_more_steps_after_it_reads_killed_the_job_was_cancelled(rig):
    async def ends_by_itself(token):
        await asyncio.sleep(0.3)
        return {}

    async def after(token):
        return {}
    k, j = await _kill_during(rig, ends_by_itself, extra=(Step("third", after),))
    assert j["status"] == "cancelled" and k["result"] == "killed"      # the record says cancelled
    assert k["killed_steps"] == [] and k["cancelled_steps"] == ["third"]


async def test_a_step_killed_after_its_effect_reads_killed(rig):
    from clockbot.opsapi.jobs import Cancelled

    async def after_effect(token):
        while True:
            await asyncio.sleep(0.02)
            try:
                token.check()
            except Cancelled:
                raise Cancelled("answered; poll stopped", result={"http_status": 200}) from None
    k, j = await _kill_during(rig, after_effect)
    rec = [s for s in j["steps"] if s["step"] == "second"][0]
    assert rec["status"] == "cancelled_after_effect" and k["result"] == "killed"


async def test_an_unconfirmed_kill_is_still_not_confirmed_and_has_no_done_note(rig):
    async def stubborn(token):
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            await asyncio.shield(asyncio.sleep(2.0))
        return {}
    k, j = await _kill_during(rig, stubborn, wait=0.2)
    assert k["result"] == "kill sent, not confirmed" and k["confirmed"] is False and "note" not in k
