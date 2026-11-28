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
        if service.platform.service == "db":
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


# ---- item 3 (M2): a for_s line needs samples that cover the window with no gap over MAX_SAMPLE_GAP_S -----------
import re

from clockbot.opsapi import readings as rd_mod
from clockbot.opsapi.readings import Reader
from tests.opsapi.test_registry_unit import Clock as UClock, Readings as UReadings


def _when_rows(resp):
    return [(c["name"], c["state"], c["detail"]) for c in resp.json()["checks"] if c["name"].startswith("when")]


async def test_p4_for_s_is_not_met_from_two_samples_61_s_apart(rig):
    assert rd_mod.MAX_SAMPLE_GAP_S == 30
    healthy(rig)
    rig.readings.set("db.up", 1)
    await rig.client.post("/v1/check/maint_off", json={}, headers=AGENT)
    rig.clock.t += 30
    rig.readings.set("db.up", 0)   # db is down for 30 s; nobody asked the ops API in between
    rig.clock.t += 30
    rig.readings.set("db.up", 1)
    rig.clock.t += 1
    rows = _when_rows(await rig.client.post("/v1/check/maint_off", json={}, headers=AGENT))
    assert all(s != "met" for _, s, _ in rows), rows
    assert rows[0][1] == "not_checked" and re.search(r"no sample for \d+ s at \d\d:\d\d:\d\d UTC", rows[0][2]), rows


async def test_for_s_is_met_when_the_samples_are_30_s_apart_and_not_when_31(rig):
    healthy(rig)
    rig.readings.set("db.up", 1)
    for step, want in ((30, "met"), (31, "not_checked")):
        rig.clock.t += 1000
        for _ in range(3):
            await rig.client.post("/v1/check/maint_off", json={}, headers=AGENT)
            rig.clock.t += step
        rows = _when_rows(await rig.client.post("/v1/check/maint_off", json={}, headers=AGENT))
        assert rows[0][1] == want, (step, rows)


async def test_the_last_sample_to_now_counts_as_a_gap():
    clock = UClock()
    src = UReadings(clock)
    src.values["x"] = 1
    r = Reader(src, clock)
    for _ in range(3):
        await r.get("x")
        clock.t += 30
    assert r.judge_held("x", lambda v: v == 1, 60)[0] == "met"   # samples at 0, 30, 60; now is 90, 30 after the last
    clock.t += 5
    state, why = r.judge_held("x", lambda v: v == 1, 60)
    assert state == "not_checked" and why.startswith("no sample for 35 s at "), (state, why)
    assert r.held("x", lambda v: v == 1, 60)[0] is False


async def test_a_value_that_broke_inside_the_span_is_not_met_even_with_samples_all_along():
    clock = UClock()
    src = UReadings(clock)
    r = Reader(src, clock)
    for v in (1, 1, 0, 1, 1):
        src.values["x"] = v
        await r.get("x")
        clock.t += 20
    clock.t -= 20
    assert r.judge_held("x", lambda v: v == 1, 60)[0] == "not_met"


async def test_p9_ring_wrap_the_message_names_the_dropped_samples_and_the_true_reach(rig):
    healthy(rig)
    rig.readings.set("db.up", 1)
    for _ in range(450):           # 450 checks in 45 s: the 400-sample ring is full and has dropped the oldest
        await rig.client.post("/v1/check/maint_off", json={}, headers=AGENT)
        rig.clock.t += 0.1
    rig.clock.t += 20
    rows = _when_rows(await rig.client.post("/v1/check/maint_off", json={}, headers=AGENT))
    assert rows[0][1] == "not_checked", rows
    detail = rows[0][2]
    assert "400" in detail and "dropped" in detail, detail
    reach = int(re.search(r"reach back only (\d+) s", detail).group(1))
    assert reach <= 59, f"the message claims {reach} s of reach for a 60 s span it did not cover: {detail}"


async def test_after_a_flood_a_few_sparse_checks_prove_the_span(rig):
    healthy(rig)
    rig.readings.set("db.up", 1)
    for _ in range(450):
        await rig.client.post("/v1/check/maint_off", json={}, headers=AGENT)
        rig.clock.t += 0.1
    for _ in range(4):
        rig.clock.t += 20
        c = await rig.client.post("/v1/check/maint_off", json={}, headers=AGENT)
    assert _when_rows(c)[0][1] == "met", _when_rows(c)


# ---- item 4 (M3): a rollback needs the previous_release_id it is checked against, and logs release_id -----------
import httpx

from clockbot.opsapi import app as opsapp
from tests.opsapi.test_profile_ops import Clock, FakeDriver, FakeReadings

ROLLBACK_EXTRA = "  rollback_api: {verb: rollback, targets: [api], mode: auto}\n"


def rollback_profile() -> str:
    t = make_profile(extra_actions=ROLLBACK_EXTRA)
    t = t.replace("impact:", "  api:\n    platform: {kind: k8s, namespace: notes, deployment: api}\n"
                             "    health: \"http://api:8000/healthz\"\n    rollback_safe: true\nimpact:", 1)
    return t.replace("HighErrorRate: [", "ApiDown: [rollback_api]\n  HighErrorRate: [", 1)


async def _rollback(tmp_path, monkeypatch, **release):
    path = tmp_path / "setup" / "clockbot.yaml"
    path.parent.mkdir(parents=True)
    path.write_text(rollback_profile(), encoding="utf-8")
    monkeypatch.setenv("CLOCKBOT_PROFILE", str(path))
    monkeypatch.setenv("AM_TOKEN", "hook-test-token")
    clock = Clock()
    rd = FakeReadings(clock)
    docker, k8s = FakeDriver(rd), FakeDriver(rd)
    state = {"release_at": clock() - 120, "previous_release_live_s": 7200, "previous_release_pinned": 1,
             "previous_release_available": 1, **release}
    k8s.state = lambda svc: AwDict({k: v for k, v in state.items() if v is not None})
    from clockbot.opsapi import config as cfg
    s = cfg.Settings(data_dir=tmp_path / "data", log_root=tmp_path / "logs", platform_key="pk", project="clockbot",
                     agent_key="agent-test-key", approval_token="approve-test-token", harness_key="h",
                     webhook_token="hook-test-token")
    app = opsapp.create_app(s, http=httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200))),
                            clock=clock, drivers={"docker": docker, "k8s": k8s}, readings=rd)
    c = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://o")
    rd.set("api.up", 0)
    await c.post("/v1/alerts/webhook", json={"alerts": [{"status": "firing", "fingerprint": "f1",
                 "labels": {"alertname": "ApiDown", "service": "api"},
                 "startsAt": "2027-01-15T08:00:00Z"}]},  # point 14: the alertmanager adapter needs the start time
                 headers={"Authorization": "Bearer hook-test-token"})
    r = await c.post("/v1/ops/rollback_api", json={"params": {}, "incident_id": "inc-p7",
                     "idempotency_key": "idem-p7-0001"}, headers=AGENT)
    return r, k8s, app


async def test_p7_rollback_without_previous_release_id_is_not_met_before_any_job(tmp_path, monkeypatch):
    r, k8s, app = await _rollback(tmp_path, monkeypatch)
    assert r.status_code == 409 and r.json()["reason"] == "precondition_not_met", r.text
    row = [c for c in r.json()["checks"] if c["name"] == "previous_release_id"]
    assert len(row) == 1 and row[0]["state"] == "not_met" and "not checked" in row[0]["detail"], r.json()["checks"]
    assert k8s.steps_calls == [] and "job_started" not in [e["kind"] for e in app.state.log.entries()]


@pytest.mark.parametrize("bad", ["", "two words", "rev\nision", 7, "x" * 300])
async def test_a_previous_release_id_that_is_not_id_shaped_is_not_met(tmp_path, monkeypatch, bad):
    r, k8s, _ = await _rollback(tmp_path, monkeypatch, previous_release_id=bad)
    assert r.status_code == 409 and k8s.steps_calls == []
    assert {c["name"]: c["state"] for c in r.json()["checks"]}["previous_release_id"] == "not_met"


@pytest.mark.parametrize("good", ["rev-41", "sha256:ab12cd34", "v1.2.3", "a1b2c3d"])
async def test_a_rollback_with_its_release_ids_runs_with_them_and_logs_the_release_id(tmp_path, monkeypatch, good):
    r, k8s, app = await _rollback(tmp_path, monkeypatch, previous_release_id=good, release_id="rev-42")
    assert r.status_code == 200 and r.json()["status"] == "done", r.text
    assert k8s.steps_calls[0].params["previous_release_id"] == good
    assert k8s.steps_calls[0].params["release_id"] == "rev-42"
    started = [e for e in app.state.log.entries() if e["kind"] == "job_started"][0]
    assert started["plan"]["release_id"] == "rev-42" and started["plan"]["previous_release_id"] == good


# ---- item 5 (M4): scale runs the count that was requested (and approved), never now + 1 ------------------------
from tests.opsapi import test_registry_unit as ru
from clockbot.opsapi.preconditions import MET, NOT_MET


@pytest.mark.parametrize("asked,now", [("4", 2), ("1", 3), ("2", 1)])
async def test_scale_target_is_the_requested_count_in_the_plan_and_the_steps(tmp_path, asked, now):
    w = ru.world(tmp_path)
    ru.healthy(w)
    w.set(api__memory_ratio=0.9)
    w.k8s.state_map["api"] = {"replicas": now}
    checks, p = await w.prepare_raw("scale_api", {"replicas": asked})
    assert checks["room_to_scale"].state == MET, checks["room_to_scale"].detail
    assert p.step_params["replicas"] == int(asked) and p.plan == {"service": "api", "from_replicas": now,
                                                                    "to_replicas": int(asked)}


@pytest.mark.parametrize("asked", ["2", "5", "0", "", "three", "2.5"])
async def test_scale_refuses_the_current_count_a_count_outside_min_max_and_a_count_that_is_not_a_number(tmp_path, asked):
    w = ru.world(tmp_path)
    ru.healthy(w)
    w.set(api__memory_ratio=0.9)
    w.k8s.state_map["api"] = {"replicas": 2}
    checks, p = await w.prepare_raw("scale_api", {"replicas": asked})
    assert checks["room_to_scale"].state == NOT_MET, checks["room_to_scale"].detail
    if asked == "5":
        assert "1" in checks["room_to_scale"].detail and "4" in checks["room_to_scale"].detail


async def test_scale_with_no_count_asked_is_not_met_not_a_crash(tmp_path):
    w = ru.world(tmp_path)
    ru.healthy(w)
    w.set(api__memory_ratio=0.9)
    w.k8s.state_map["api"] = {"replicas": 2}
    checks, _ = await w.prepare_raw("scale_api", {})
    assert checks["room_to_scale"].state == NOT_MET and "replicas" in checks["room_to_scale"].detail


@ru.needs_replicas_param
async def test_the_approval_for_a_count_runs_that_count_through_the_api(tmp_path, monkeypatch):
    r = ru.app_rig(tmp_path, monkeypatch)
    ru.healthy(r.w)
    r.w.set(api__memory_ratio=0.93)
    r.w.k8s.state_map["api"] = {"replicas": 2}
    await ru.fire(r)
    want = {"replicas": "4"}
    ask = await r.client.post("/v1/approvals", headers=AGENT, json={
        "incident_id": "inc-t-1", "op": "scale_api", "params": want, "question": "q", "pick": "p"})
    aid = ask.json()["id"]
    await r.client.post(f"/v1/approvals/{aid}/decide", headers=TOKEN, json={"decision": "approve"})
    resp = await ru.op(r, "scale_api", want, key="idem-key-0002", approval_id=aid)
    assert resp.status_code == 200, resp.text
    assert r.w.k8s.steps_calls[0][2]["replicas"] == 4


# ---- item 6 (M5): no job stays running; a control character in a param value is refused -----------------------
def _steps_with(fn):
    async def first(token):
        return {"first": True}
    return lambda verb, target, params: AwList([Step("first", first), Step("boom", fn)])


async def _failed_job(rig, fn):
    web_failing(rig)
    await alert(rig)
    rig.driver.steps = _steps_with(fn)
    r = await run(rig, "restart_web", wait_s=2)
    jid = r.json()["job_id"]
    await asyncio.sleep(0.05)
    j = (await rig.client.get(f"/v1/jobs/{jid}", headers=AGENT)).json()
    fin = [e for e in await entries(rig) if e["kind"] == "job_finished"]
    return j, fin, rig.app.state.runner


async def test_p3a_a_step_raising_valueerror_does_not_leave_the_job_running(rig):
    async def boom(token):
        raise ValueError("embedded null byte at /srv/secret/path")
    j, fin, runner = await _failed_job(rig, boom)
    assert j["status"] == "failed" and fin[-1]["status"] == "failed" and runner.busy is False
    assert j["error"] == "ValueError", "any other exception is recorded by its type only, never its text"
    assert "secret" not in str(fin[-1])


async def test_a_step_failed_records_its_text(rig):
    async def boom(token):
        raise StepFailed("exit code 3")
    j, fin, _ = await _failed_job(rig, boom)
    assert j["status"] == "failed" and j["error"] == "exit code 3"


async def test_a_driver_error_by_the_contract_class_name_records_its_text(rig):
    class DriverError(Exception):       # clockbot.drivers.base is not on this branch; the runner matches the name
        pass

    class Refused(DriverError):
        pass

    async def boom(token):
        raise Refused("deployment api not found in namespace notes")
    j, _, runner = await _failed_job(rig, boom)
    assert j["status"] == "failed" and j["error"] == "deployment api not found in namespace notes"
    assert runner.busy is False


async def test_a_lookalike_that_is_not_a_driver_error_is_type_only(rig):
    class NotDriverError(Exception):
        pass

    async def boom(token):
        raise NotDriverError("token=abc123")
    j, _, _ = await _failed_job(rig, boom)
    assert j["error"] == "NotDriverError"


async def test_a_failed_job_frees_the_runner_for_the_next_request(rig):
    async def boom(token):
        raise KeyError("x")
    await _failed_job(rig, boom)
    rig.driver.steps = FakeDriver.steps.__get__(rig.driver)
    r = await run(rig, "restart_web", wait_s=2)
    assert r.json().get("reason") != "busy", r.text


NUL_EXTRA = """  note_it:
    verb: run_action
    targets: [web]
    argv: ["/usr/bin/logger", "{msg}"]
    params: {msg: {regex: "^.{1,40}$", max_len: 40}}
    when: [{reading: web.up, op: "==", value: 0}]
    mode: ask
"""


@pytest.mark.parametrize("bad", ["a\u0000b", "a\u0001b", "a\u001fb", "a\x1bb[0m", "\u0000"])
async def test_p10_a_control_character_in_a_param_value_is_refused_naming_the_param(tmp_path, monkeypatch, bad):
    r = build(tmp_path, monkeypatch, text=make_profile(extra_actions=NUL_EXTRA))
    c = await r.client.post("/v1/check/note_it", json={"params": {"msg": bad}}, headers=AGENT)
    assert c.status_code == 422 and "msg" in str(c.json()), c.text
    o = await run(r, "note_it", {"msg": bad})
    assert o.status_code == 422 and o.json()["reason"] == "bad_params" and "msg" in o.json()["detail"]
    assert r.driver.steps_calls == []


# A free-text value with spaces or a tab goes into an http body, not an argv: loader round 6 refuses whitespace and
# shell characters in a free regex value that becomes an argv element, and that is the loader's rule, not ours.
NOTE_BODY_EXTRA = """  note_it:
    verb: set_switch
    targets: [web]
    http: {method: POST, url_env: NOTE_URL, body: {note: "{msg}"}}
    params: {msg: {regex: "^.{1,40}$", max_len: 40}}
    when: [{reading: web.up, op: "==", value: 0}]
    mode: ask
"""


async def test_a_tab_and_ordinary_text_in_a_param_value_are_allowed(tmp_path, monkeypatch):
    r = build(tmp_path, monkeypatch, text=make_profile(extra_actions=NOTE_BODY_EXTRA))
    for good in ("a\tb", "plain text, with: punctuation", "caf\u00e9"):
        c = await r.client.post("/v1/check/note_it", json={"params": {"msg": good}}, headers=AGENT)
        assert c.status_code == 200, (good, c.text)
