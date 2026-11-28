"""Round 4 for the ops API core (round 3 re-review N1-N3 and the actions review's pending note). Each test was
shown red on 573d247 first."""
from __future__ import annotations

import asyncio

import pytest

from clockbot.opsapi.jobs import Cancelled, Step, StepFailed
from tests.opsapi.test_profile_ops import AGENT, AwList, alert, build, entries, run, web_failing


@pytest.fixture
def rig(tmp_path, monkeypatch):
    return build(tmp_path, monkeypatch)


async def _first(token):
    return {"first": True}


def _steps(*fns, wait=1.0):
    def make(verb, target, params):
        out = [Step("first", _first)]
        for i, fn in enumerate(fns):
            st = Step(("second", "third", "fourth")[i], fn)
            st.longest_wait_s = wait
            out.append(st)
        return AwList(out)
    return make


async def _start(rig, steps, started):
    web_failing(rig)
    await alert(rig)
    rig.driver.steps = steps
    r = await run(rig, "restart_web", wait_s=0)
    await asyncio.wait_for(started.wait(), 2)
    return r.json()["job_id"]


async def _job(rig, jid):
    return (await rig.client.get(f"/v1/jobs/{jid}", headers=AGENT)).json()


async def _ended(rig, jid):
    for _ in range(200):
        j = await _job(rig, jid)
        if j["status"] != "running":
            return j
        await asyncio.sleep(0.02)
    raise AssertionError("never ended")


# ---- N1: Cancelled(text, result) and Cancelled(text, result=result) both carry the result ---------------------------
RESULT = {"http_status": 200, "outcome": "cancelled_after_call", "output": "the call answered", "trust": "UNTRUSTED"}


@pytest.mark.parametrize("form", ["positional", "keyword"])
async def test_n1_both_forms_of_cancelled_record_cancelled_after_effect(rig, form):
    started = asyncio.Event()

    async def runner_like(token):
        started.set()
        while True:
            await asyncio.sleep(0.02)
            try:
                token.check()
            except Cancelled:
                text = "act: killed while waiting, and the step result is attached"
                if form == "positional":
                    raise Cancelled(text, dict(RESULT)) from None
                raise Cancelled(text, result=dict(RESULT)) from None
    jid = await _start(rig, _steps(runner_like), started)
    await rig.client.post("/v1/kill", json={"by": "t"})
    j = await _ended(rig, jid)
    rec = [s for s in j["steps"] if s["step"] == "second"][0]
    assert rec["status"] == "cancelled_after_effect" and rec["http_status"] == 200
    assert rec["output"] == "the call answered" and rec["trust"] == "UNTRUSTED"
    assert rec["note"] == "act: killed while waiting, and the step result is attached", rec["note"]
    assert "(" not in rec["note"] and "http_status" not in rec["note"], "the result leaked into the text"
    logged = [e for e in await entries(rig) if e["kind"] == "step_killed"][-1]
    assert logged["status"] == "cancelled_after_effect" and logged["result"]["http_status"] == 200


def test_n1_the_signature_takes_text_then_result():
    assert Cancelled().result is None and str(Cancelled()) == ""
    assert Cancelled("t").result is None and str(Cancelled("t")) == "t"
    assert Cancelled("t", {"a": 1}).result == {"a": 1} and str(Cancelled("t", {"a": 1})) == "t"
    assert Cancelled(result={"a": 1}).result == {"a": 1} and str(Cancelled(result={"a": 1})) == ""


# ---- N2: the 422 handler never echoes a key name the sender made up ----------------------------------------------------
async def test_n2_an_unexpected_key_is_named_only_as_unexpected(rig):
    secret_key = "sk-THISKEYNAMEMUSTNOTCOMEBACK1234567890"
    r = await rig.client.post("/v1/approvals", json={"incident_id": "inc-test-1", "op": "restart_any", "params": {},
                                                     "question": "q", "pick": "p", secret_key: 1}, headers=AGENT)
    assert r.status_code == 422
    assert secret_key not in r.text and "THISKEY" not in r.text
    assert any(e["loc"][-1] == "<unexpected key>" and e["type"] == "extra_forbidden" for e in r.json()["detail"])


async def test_n2_declared_field_names_and_list_positions_stay_in_loc(rig):
    r = await rig.client.post("/v1/page", json={"incident_id": "inc-a-1", "kind": "fyi", "title": "t", "lines": [1],
                                                "idempotency_key": "idem-key-0001"}, headers=AGENT)
    locs = [e["loc"] for e in r.json()["detail"]]
    assert r.status_code == 422 and ["body", "lines", 0] in locs, locs
    r = await rig.client.post("/v1/approvals", json={"incident_id": "inc-test-1"}, headers=AGENT)
    assert ["body", "op"] in [e["loc"] for e in r.json()["detail"]]


async def test_n2_a_surrogate_key_name_is_not_echoed_either(rig):
    body = b'{"incident_id": "inc-test-1", "\\ud800key": 1}'
    r = await rig.client.post("/v1/approvals", content=body, headers={**AGENT, "Content-Type": "application/json"})
    # pydantic itself refuses a name it cannot read as text, without naming it (a guard: green before and after)
    assert r.status_code == 422 and "ud800" not in r.text.lower() and "key" not in str([e["loc"] for e in r.json()["detail"]])


# ---- N3: a kill keeps the result a CancelledError carries -----------------------------------------------------------------
async def test_n3_a_cancelled_error_with_a_result_under_a_kill_keeps_it(rig):
    started = asyncio.Event()

    async def cancelled_by_the_kill(token):
        started.set()
        while not token.cancelled:
            await asyncio.sleep(0.02)
        e = asyncio.CancelledError("inner text that is not the note")
        e.result = {"http_status": 202, "output": "o" * 9000}
        raise e
    jid = await _start(rig, _steps(cancelled_by_the_kill), started)
    await rig.client.post("/v1/kill", json={"by": "t"})
    j = await _ended(rig, jid)
    rec = [s for s in j["steps"] if s["step"] == "second"][0]
    assert j["status"] == "cancelled" and rec["killed"] is True and rec["status"] == "cancelled_after_effect"
    assert rec["http_status"] == 202 and len(rec["output"]) == 4000
    assert "inner text" not in rec["note"] and "started, not finished" in rec["note"]


# ---- the actions review: a step that is recorded leaves `pending` -----------------------------------------------------------
async def test_a_failed_step_is_not_left_in_pending_but_the_steps_that_never_ran_are(rig):
    web_failing(rig)
    await alert(rig)

    async def boom(token):
        raise StepFailed("exit code 3")

    async def never(token):
        return {}
    rig.driver.steps = _steps(boom, never)
    r = await run(rig, "restart_web", wait_s=2)
    j = await _ended(rig, r.json()["job_id"])
    assert j["status"] == "failed" and j["pending"] == ["third"], j["pending"]
    assert [s["step"] for s in j["steps"]] == ["first", "second"]


async def test_a_step_that_cancelled_itself_is_not_left_in_pending(rig):
    web_failing(rig)
    await alert(rig)

    async def cancels_itself(token):
        raise asyncio.CancelledError()
    rig.driver.steps = _steps(cancels_itself)
    r = await run(rig, "restart_web", wait_s=2)
    j = await _ended(rig, r.json()["job_id"])
    assert j["why"] == "step_cancelled_itself" and j["pending"] == []
    fin = [e for e in await entries(rig) if e["kind"] == "job_finished"][-1]
    assert fin["cancelled_steps"] == []


async def test_a_step_killed_is_still_removed_from_pending_once(rig):
    started = asyncio.Event()

    async def plain(token):
        started.set()
        while True:
            await asyncio.sleep(0.02)
            token.check()

    async def never(token):
        return {}
    jid = await _start(rig, _steps(plain, never), started)
    k = (await rig.client.post("/v1/kill", json={"by": "t"})).json()["cancelled"]
    j = await _ended(rig, jid)
    assert j["pending"] == ["third"] and k["killed_steps"] == ["second"] and k["cancelled_steps"] == ["third"]
