"""Review-fix tests for the ops API core (lane p1-fix). Each test asserts the safe behaviour and was shown red on
the code before its fix; the probes P1..P10 come from the Opus review of lane/p1-core."""
from __future__ import annotations

import asyncio

import pytest

from clockbot.opsapi import config
from tests.opsapi.test_opsapi import env, fire, log_kinds, op_body  # noqa: F401  (env is a fixture)
from tests.opsapi.test_opsapi import AGENT as L_AGENT, TOKEN as L_TOKEN
from tests.opsapi.test_profile_ops import (AGENT, TOKEN, AwDict, AwList, Step, alert, approved, build, entries,
                                            healthy, make_profile, run, settle, states, web_failing)
from clockbot.opsapi.jobs import StepFailed


@pytest.fixture
def rig(tmp_path, monkeypatch):
    return build(tmp_path, monkeypatch)


# ---- item 1 (H1): an approval has a use window, dies with kill and lockdown, and is bound to its declaration --

async def test_p1_an_approved_unused_approval_does_not_survive_kill_and_a_week(rig):
    healthy(rig)
    await alert(rig)
    aid = await approved(rig, "restart_any", {"service": "web"})
    r = await run(rig, "restart_any", {"service": "web"}, approval_id=aid)
    assert r.json()["reason"] == "precondition_not_met"       # evidence refused; approval kept (contract)
    await rig.client.post("/v1/kill", json={"by": "t"})
    await rig.client.post("/v1/unlock", json={"by": "t"}, headers=TOKEN)
    await alert(rig, status="resolved")
    rig.clock.t += 7 * 86400
    web_failing(rig)
    late = await run(rig, "restart_any", {"service": "web"}, approval_id=aid)
    assert late.status_code == 409, "a week-old approval, after a kill, released a restart with no alert firing"
    assert late.json()["reason"] == "approval_invalid"


async def test_p1b_an_approval_does_not_carry_over_a_reload_that_changes_the_action(rig):
    rig.readings.set("db.up", 1)
    await alert(rig)
    aid = await approved(rig, "maint_on")
    assert (await run(rig, "maint_on", approval_id=aid)).json()["reason"] == "precondition_not_met"
    changed = make_profile().replace("body: {enabled: true}", "body: {enabled: true, purge_cache: everything}")
    assert changed != make_profile()
    rig.path.write_text(changed, encoding="utf-8")
    assert (await rig.client.post("/v1/reload", headers=TOKEN)).status_code == 200
    rig.readings.set("db.up", 0)
    r = await run(rig, "maint_on", approval_id=aid)
    assert r.status_code == 409, "an approval asked under the old file released the new file's action"
    assert r.json()["reason"] == "approval_invalid" and "declaration changed" in r.json()["detail"]
    assert rig.driver.steps_calls == []


async def test_a_reload_that_changes_nothing_about_the_action_keeps_its_approval(rig):
    web_failing(rig)
    await alert(rig)
    aid = await approved(rig, "restart_any", {"service": "web"})
    other = make_profile().replace("hold_s: 30", "hold_s: 31")      # another part of the file changed
    rig.path.write_text(other, encoding="utf-8")
    assert (await rig.client.post("/v1/reload", headers=TOKEN)).status_code == 200
    r = await run(rig, "restart_any", {"service": "web"}, approval_id=aid)
    assert r.status_code == 200, r.text


async def test_an_approval_is_usable_until_900_s_after_it_was_decided_and_not_after(rig):
    assert config.APPROVAL_USE_S == 900
    web_failing(rig)
    await alert(rig)
    aid = await approved(rig, "restart_any", {"service": "web"})
    rig.clock.t += 899
    await alert(rig)  # keep an alert in force; the alert gate is not what this test is about
    ok = await run(rig, "restart_any", {"service": "web"}, approval_id=aid)
    assert ok.status_code == 200, ok.text
    aid2 = await approved(rig, "restart_any", {"service": "web"})
    rig.clock.t += 901
    r = await run(rig, "restart_any", {"service": "web"}, approval_id=aid2)
    assert r.status_code == 409 and r.json()["reason"] == "approval_invalid"
    assert r.json()["detail"] == "approval expired"
    assert (await rig.client.get(f"/v1/approvals/{aid2}")).json()["used"] is False


async def test_kill_voids_every_unused_approval_pending_and_approved_with_an_audit_line_each(rig):
    web_failing(rig)
    await alert(rig)
    a_ok = await approved(rig, "restart_any", {"service": "web"})
    a_used_before = await approved(rig, "restart_any", {"service": "db"})
    pend = (await rig.client.post("/v1/approvals", json={"incident_id": "inc-test-1", "op": "restart_any",
            "params": {"service": "web"}, "question": "q", "pick": "p"}, headers=AGENT)).json()["id"]
    await rig.client.post("/v1/kill", json={"by": "t"})
    ids = sorted(e["approval_id"] for e in await entries(rig) if e["kind"] == "approval_voided")
    assert ids == sorted([a_ok, a_used_before, pend])
    await rig.client.post("/v1/unlock", json={"by": "t"}, headers=TOKEN)
    r = await run(rig, "restart_any", {"service": "web"}, approval_id=a_ok)
    assert r.status_code == 409 and r.json()["reason"] == "approval_invalid"
    assert rig.driver.steps_calls == []


async def test_lockdown_voids_unused_approvals_too_and_an_used_one_is_left_alone(rig):
    web_failing(rig)
    await alert(rig)
    used = await approved(rig, "restart_any", {"service": "web"})
    assert (await run(rig, "restart_any", {"service": "web"}, approval_id=used)).status_code == 200
    unused = await approved(rig, "restart_any", {"service": "web"})
    await rig.client.post("/v1/lockdown", json={"by": "t"})
    voided = [e["approval_id"] for e in await entries(rig) if e["kind"] == "approval_voided"]
    assert voided == [unused]
    await rig.client.post("/v1/unlock", json={"by": "t"}, headers=TOKEN)
    assert (await run(rig, "restart_any", {"service": "web"}, approval_id=unused)).json()["reason"] == "approval_invalid"


async def test_legacy_mode_an_approval_expires_and_the_kill_voids_it(env):  # noqa: F811
    app, client, world, clock, s = env
    await fire(client, "ShopMemoryHigh")

    async def ask_and_approve():
        r = await client.post("/v1/approvals", json={"incident_id": "inc-test-1", "op": "restart_service",
                              "params": {"service": "shop-blue"}, "question": "q", "pick": "p"}, headers=L_AGENT)
        aid = r.json()["id"]
        await client.post(f"/v1/approvals/{aid}/decide", json={"decision": "approve"}, headers=L_TOKEN)
        return aid

    async def use(aid, key):
        return await client.post("/v1/ops/restart_service", json=op_body({"service": "shop-blue"}, key=key,
                                 approval_id=aid), headers=L_AGENT)

    world.metric("memory_ratio", "blue", 0.1)               # evidence refuses; the approval stays unused
    aid = await ask_and_approve()
    assert (await use(aid, "idem-key-lg01")).json()["reason"] == "precondition_not_met"
    clock.t += config.APPROVAL_USE_S + 1
    world.metric("memory_ratio", "blue", 0.9)
    late = await use(aid, "idem-key-lg02")
    assert late.status_code == 409 and late.json()["detail"] == "approval expired" and world.restarts == []
    aid2 = await ask_and_approve()
    await client.post("/v1/kill", json={"by": "t"})
    await client.post("/v1/unlock", json={"by": "t"}, headers=L_TOKEN)
    after = await use(aid2, "idem-key-lg03")
    assert after.status_code == 409 and world.restarts == []
    assert (await client.get(f"/v1/approvals/{aid2}")).json()["status"] != "approved"


# ---- item 2 (M1): a request queued behind a reload is judged by the file in force when it holds the lock -----

def _slow_db_resolve(rig, entered, gate):
    orig = rig.driver.resolve

    def resolve(service):
        if getattr(service, "platform", None) is not None and service.platform.service == "db" or service == "db":
            async def slow():
                entered.set()
                await gate.wait()
                return orig(service)
            return slow()
        return orig(service)
    rig.driver.resolve = resolve


async def _queue_behind_a_reload(rig, new_text, request):
    web_failing(rig)
    await alert(rig)
    gate, entered = asyncio.Event(), asyncio.Event()
    _slow_db_resolve(rig, entered, gate)
    b = asyncio.create_task(run(rig, "restart_any", {"service": "db"}))      # holds op_lock
    await asyncio.wait_for(entered.wait(), 2)
    rig.path.write_text(new_text, encoding="utf-8")
    c = asyncio.create_task(rig.client.post("/v1/reload", headers=TOKEN))    # queues on op_lock
    await asyncio.sleep(0.1)
    a = asyncio.create_task(request())                                       # queues behind the reload
    await asyncio.sleep(0.1)
    gate.set()
    await b
    rc = await c
    assert rc.status_code == 200, rc.text
    return await a


async def test_p2_a_request_queued_behind_a_reload_obeys_the_new_mode(rig):
    ra = await _queue_behind_a_reload(rig, make_profile(restart_web_mode="watch"), lambda: run(rig, "restart_web"))
    assert ra.json().get("reason") == "mode_watch", "restart_web ran in the mode the reload had just removed"
    assert rig.driver.steps_calls == []


async def test_a_request_queued_behind_a_reload_that_removed_its_action_is_unknown_op(rig):
    ra = await _queue_behind_a_reload(rig, make_profile(include_level=False),
                                      lambda: run(rig, "set_level", {"level": "info"}))
    assert ra.status_code == 404 and ra.json()["reason"] == "unknown_op"


async def test_a_request_queued_behind_a_reload_is_checked_against_the_new_params(rig):
    narrowed = make_profile().replace("params: {level: {enum: [info, debug]}}", "params: {level: {enum: [info]}}")
    assert narrowed != make_profile()
    ra = await _queue_behind_a_reload(rig, narrowed, lambda: run(rig, "set_level", {"level": "debug"}))
    assert ra.status_code == 422 and ra.json()["reason"] == "bad_params"


async def test_a_request_queued_behind_a_reload_that_changed_nothing_still_runs(rig):
    ra = await _queue_behind_a_reload(rig, make_profile(), lambda: run(rig, "restart_web"))
    assert ra.status_code == 200 and ra.json()["status"] == "done", ra.text
