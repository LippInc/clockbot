"""Ops API tests. The negative cases come first: each one feeds a bad request and requires a refusal.

Part 2's legacy lane moved this file off the built-in shop table onto a setup file: the app is test_profile_ops's
test app (web and db on Docker, `restart_web` auto, `restart_any` ask, `maint_on` ask, one `HighErrorRate`
runbook), built with its fake driver and readings. The checks that were about the shop's own four ops (the
switch-back, restart, flag and compress preconditions, and the shop's /v1/summary) went with the table: the file's
templates and the agent's read side test that ground now (test_p2_templates.py, test_profile_ops.py,
test_agentview.py; the part-2 legacy return lists each one).
"""
from __future__ import annotations

import asyncio

import httpx
import pytest

from clockbot.opsapi import app as opsapp
from clockbot.opsapi import config, preconditions
from clockbot.opsapi import registry as reg
from tests.opsapi.test_profile_ops import (AGENT, TOKEN, Rig, alert, approval_used, build, healthy, settle,
                                            make_profile, start_held_job, web_failing)

HARNESS = {"X-Harness-Key": "harness-test-key"}


@pytest.fixture
def env(tmp_path, monkeypatch) -> Rig:
    return build(tmp_path, monkeypatch)


def op_body(params=None, key="idem-key-0001", **kw):
    return {"params": params or {}, "incident_id": "inc-test-1", "idempotency_key": key, **kw}


def log_kinds(app):
    return [(e["kind"], e.get("op"), e.get("reason"), e.get("status")) for e in app.state.log.entries()]


def second_app(env: Rig, tmp_path, **settings):
    """Another app on the same setup file (CLOCKBOT_PROFILE is still set) with its own settings."""
    s = config.Settings(**{"data_dir": tmp_path / "second", "agent_key": "agent-test-key",
                           "approval_token": "approve-test-token", "harness_key": "harness-test-key", **settings})
    app = opsapp.create_app(s, http=httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200))),
                            clock=env.clock, drivers={"docker": env.driver}, readings=env.readings)
    return app, httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://opsapi")


# ---- negative tests -------------------------------------------------------------------------

async def test_unknown_op_is_refused_and_logged(env):
    r = await env.client.post("/v1/ops/delete_database", json=op_body(), headers=AGENT)
    assert r.status_code == 404
    assert ("refused", "delete_database", "unknown_op", None) in log_kinds(env.app)


async def test_extra_top_level_field_is_refused(env):
    r = await env.client.post("/v1/ops/restart_web", json=op_body(force=True), headers=AGENT)
    assert r.status_code == 422 and r.json()["reason"] == "bad_params"


@pytest.mark.parametrize("headers", [{}, {"X-Agent-Key": "wrong"}, {"X-Agent-Key": ""}])
async def test_ops_need_the_agent_key(env, headers):
    r = await env.client.post("/v1/ops/restart_web", json=op_body(), headers=headers)
    assert r.status_code == 401


async def test_empty_configured_key_refuses_everyone(env, tmp_path):
    _, c = second_app(env, tmp_path, agent_key="")
    assert (await c.post("/v1/ops/restart_web", json=op_body(), headers={"X-Agent-Key": ""})).status_code == 401


def test_all_met_on_empty_list_is_false():
    assert preconditions.all_met([]) is False


async def test_webhook_needs_its_token(env):
    for headers in ({"Authorization": "Bearer nope"}, {}):
        r = await env.client.post("/v1/alerts/webhook", json={"alerts": []}, headers=headers)
        assert r.status_code == 401 and r.json() == {"refused": "bad_signature"}


async def test_harness_routes_refuse_the_agent_key(env):
    r = await env.client.post("/harness/reset", json={"epoch": "e-test-2"}, headers=AGENT)
    assert r.status_code == 401


# ---- idempotency, the kill switch, lockdown ---------------------------------------------------

async def test_same_idempotency_key_runs_once(env):
    web_failing(env)
    await alert(env)
    r1 = await env.client.post("/v1/ops/restart_web", json=op_body(), headers=AGENT)
    r2 = await env.client.post("/v1/ops/restart_web", json=op_body(), headers=AGENT)
    assert r1.status_code == 200 and r1.json()["job_id"] == r2.json()["job_id"]
    assert len(env.driver.steps_calls) == 1


async def test_a_retry_that_lands_while_the_first_request_runs_gets_the_first_job(env, monkeypatch):
    # Review finding: the key was only checked before the op lock, so a concurrent retry was refused as busy
    # (or, for an op that can pass twice, could run again).
    web_failing(env)
    await alert(env)
    real = reg.Registry.prepare

    async def slow(self, *a, **kw):  # hold the first request inside the lock long enough for the retry to arrive
        await asyncio.sleep(0.05)
        return await real(self, *a, **kw)
    monkeypatch.setattr(reg.Registry, "prepare", slow)
    r1, r2 = await asyncio.gather(env.client.post("/v1/ops/restart_web", json=op_body(), headers=AGENT),
                                  env.client.post("/v1/ops/restart_web", json=op_body(), headers=AGENT))
    assert r1.status_code == r2.status_code == 200, (r1.text, r2.text)
    assert r1.json()["job_id"] == r2.json()["job_id"]
    assert [k for k, *_ in log_kinds(env.app)].count("job_started") == 1


async def test_kill_during_a_running_job_means_its_next_step_never_runs(env):
    job_id = await start_held_job(env)
    for _ in range(50):
        if "hold" in env.driver.ran:
            break
        await asyncio.sleep(0.01)
    k = await env.client.post("/v1/kill", json={"by": "test"})
    assert k.status_code == 200
    assert "last" in k.json()["cancelled"]["cancelled_steps"]
    await asyncio.sleep(0.05)
    assert "last" not in env.driver.ran
    job = await env.client.get(f"/v1/jobs/{job_id}", headers=AGENT)
    assert job.json()["status"] == "cancelled"
    assert any(p.endswith("/control/kill") for _, p in env.http_calls)
    # Locked down: every change is refused until a human unlocks with the token.
    env.driver.hold = None
    again = await env.client.post("/v1/ops/restart_web", json=op_body(key="idem-key-0002"), headers=AGENT)
    assert again.status_code == 409 and again.json()["reason"] == "lockdown"
    assert (await env.client.post("/v1/unlock", json={"by": "x"})).status_code == 401
    assert (await env.client.post("/v1/unlock", json={"by": "x"}, headers=AGENT)).status_code == 401
    assert (await env.client.post("/v1/unlock", json={"by": "x"}, headers=TOKEN)).status_code == 200
    again = await env.client.post("/v1/ops/restart_web", json=op_body(key="idem-key-0003"), headers=AGENT)
    assert again.status_code == 200 and again.json()["status"] == "done"


async def test_lockdown_survives_an_ops_api_restart(env, tmp_path):
    await env.client.post("/v1/kill", json={"by": "test"})
    app2, _ = second_app(env, tmp_path, data_dir=env.settings.data_dir)
    assert app2.state.lockdown.locked


async def test_second_change_while_one_runs_is_refused(env):
    job_id = await start_held_job(env)
    r = await env.client.post("/v1/ops/restart_any", json=op_body({"service": "db"}, key="idem-key-0009"),
                              headers=AGENT)
    assert r.status_code == 409 and r.json()["reason"] == "busy"
    env.driver.hold.set()
    await settle(env, job_id)


async def test_page_is_allowed_in_lockdown(tmp_path, monkeypatch):
    # A file with no `page:` line: the page is local only, so "sent" means lockdown let it through (with make_profile's
    # ntfy line and no NTFY_URL the answer would be send_failed, the sink's business, not lockdown's).
    text = make_profile()
    assert text.count("page: {kind: ntfy, url_env: NTFY_URL}\n") == 1
    env = build(tmp_path, monkeypatch, text=text.replace("page: {kind: ntfy, url_env: NTFY_URL}\n", ""))
    await env.client.post("/v1/lockdown", json={"by": "test"})
    r = await env.client.post("/v1/page", json={"incident_id": "inc-test-1", "kind": "your_turn", "title": "t",
                                                "lines": ["a"], "idempotency_key": "page-key-001"}, headers=AGENT)
    assert r.status_code == 200 and r.json()["status"] == "sent"
    pages = (await env.client.get("/v1/pages")).json()["pages"]
    assert pages[0]["signed"].startswith("Clockbot")


# ---- approvals --------------------------------------------------------------------------------

async def test_approval_releases_only_the_exact_op_once(env):
    """An approval adds a human yes to checks that must read met when the op runs; it never stands in for them."""
    healthy(env)  # telemetry does not justify a restart: a human's yes cannot change that
    await alert(env)
    ask = await env.client.post("/v1/approvals", json={"incident_id": "inc-test-1", "op": "restart_any",
                                                       "params": {"service": "web"}, "question": "restart?",
                                                       "pick": "no"}, headers=AGENT)
    aid = ask.json()["id"]
    body = op_body({"service": "web"}, approval_id=aid)
    r = await env.client.post("/v1/ops/restart_any", json=body, headers=AGENT)
    assert r.status_code == 409 and r.json()["reason"] == "approval_invalid"  # still pending
    decide = f"/v1/approvals/{aid}/decide"
    assert (await env.client.post(decide, json={"decision": "approve"}, headers=AGENT)).status_code == 401
    assert (await env.client.post(decide, json={"decision": "approve"}, headers=TOKEN)).status_code == 200
    wrong = op_body({"service": "db"}, key="idem-key-ap02", approval_id=aid)
    assert (await env.client.post("/v1/ops/restart_any", json=wrong, headers=AGENT)).status_code == 409
    # Approved, but web is healthy: the evidence is not met, so the op is refused and nothing restarts.
    unjustified = await env.client.post("/v1/ops/restart_any", json=op_body({"service": "web"}, key="idem-key-ap05",
                                                                            approval_id=aid), headers=AGENT)
    assert unjustified.status_code == 409 and unjustified.json()["reason"] == "precondition_not_met"
    assert env.driver.steps_calls == []
    assert await approval_used(env, aid) is False  # the approval is still usable
    # The evidence now reads met: the same approval releases the run, once.
    web_failing(env)
    ok = await env.client.post("/v1/ops/restart_any", json=op_body({"service": "web"}, key="idem-key-ap03",
                                                                   approval_id=aid), headers=AGENT)
    assert ok.status_code == 200 and len(env.driver.steps_calls) == 1
    assert await approval_used(env, aid) is True
    reuse = await env.client.post("/v1/ops/restart_any", json=op_body({"service": "web"}, key="idem-key-ap04",
                                                                      approval_id=aid), headers=AGENT)
    assert reuse.status_code == 409
    assert len(env.driver.steps_calls) == 1


async def test_unanswered_approval_is_a_denial(env):
    ask = await env.client.post("/v1/approvals", json={"incident_id": "inc-test-1", "op": "restart_any",
                                                       "params": {"service": "web"}, "question": "q", "pick": "p"},
                                headers=AGENT)
    env.clock.t += config.APPROVAL_HOLD_S + 1
    a = (await env.client.get(f"/v1/approvals/{ask.json()['id']}")).json()
    assert a["status"] == "denied" and a["decided_by"] == "timeout"


async def _ask(env, incident="inc-test-1"):
    r = await env.client.post("/v1/approvals", json={"incident_id": incident, "op": "restart_any",
                                                     "params": {"service": "web"}, "question": "May I?",
                                                     "pick": "yes", "readings": []}, headers=AGENT)
    assert r.status_code == 200
    return r.json()["id"]


async def test_the_kill_switch_denies_every_pending_approval(env):
    aid = await _ask(env)
    await env.client.post("/v1/kill", json={"by": "test"})
    a = (await env.client.get(f"/v1/approvals/{aid}")).json()
    assert a["status"] == "denied" and a["decided_by"] == "kill switch"
    decide = f"/v1/approvals/{aid}/decide"
    assert (await env.client.post(decide, json={"decision": "approve"}, headers=TOKEN)).status_code == 409
    assert "approvals_denied" in [k[0] for k in log_kinds(env.app)]
    await env.client.post("/v1/unlock", json={"by": "cleanup"}, headers=TOKEN)


async def test_only_the_asking_incident_can_withdraw_and_then_nobody_can_approve(env):
    aid = await _ask(env)
    withdraw = f"/v1/approvals/{aid}/withdraw"
    assert (await env.client.post(withdraw, json={"incident_id": "inc-test-1"})).status_code == 401
    assert (await env.client.post(withdraw, json={"incident_id": "inc-other"}, headers=AGENT)).status_code == 409
    r = await env.client.post(withdraw, json={"incident_id": "inc-test-1"}, headers=AGENT)
    assert r.status_code == 200 and r.json()["status"] == "withdrawn"
    decide = f"/v1/approvals/{aid}/decide"
    assert (await env.client.post(decide, json={"decision": "approve"}, headers=TOKEN)).status_code == 409


# ---- harness reset and audit anchors ----------------------------------------------------------

async def test_harness_reset_starts_a_new_epoch_and_clears_budgets(env):
    web_failing(env)
    await alert(env)
    for i in range(2):
        r = await env.client.post("/v1/ops/restart_web", json=op_body(key=f"idem-key-h{i:04d}"), headers=AGENT)
        assert r.status_code == 200
    spent = await env.client.post("/v1/ops/restart_web", json=op_body(key="idem-key-h0008"), headers=AGENT)
    assert spent.status_code == 409  # the file's 2/h
    r = await env.client.post("/harness/reset", json={"epoch": "e-test-2"}, headers=HARNESS)
    assert r.status_code == 200 and env.app.state.log.epoch == "e-test-2"
    assert any(p.endswith("/control/reset") for _, p in env.http_calls)
    await alert(env)
    r = await env.client.post("/v1/ops/restart_web", json=op_body(key="idem-key-h0009"), headers=AGENT)
    assert r.status_code == 200


async def test_an_anchor_is_kept_and_written_to_the_job_log(env):
    r = await env.client.post("/v1/audit/anchor", json={"incident_id": "inc-a-1", "seq": 4, "hash": "ab" * 32},
                              headers=AGENT)
    assert r.status_code == 200
    assert ("anchor", None, None, None) in log_kinds(env.app)
    got = (await env.client.get("/v1/audit/anchors/inc-a-1")).json()["anchors"]
    assert [a["seq"] for a in got] == [4]
    r = await env.client.post("/v1/audit/anchor", json={"incident_id": "inc-a-1", "seq": 5, "hash": "ab" * 32})
    assert r.status_code == 401


# ---- the closed op list and the approval token (SAFETY.md, guardrails table) ----------------

async def test_the_op_list_is_the_files_ids_and_nothing_else(env):
    assert (await env.client.post("/v1/check/restart_web", json={}, headers=AGENT)).status_code == 200
    # The built-in table's four ops are gone: only the file's ids answer.
    for legacy_id in ("switch_back", "restart_service", "compress_logs", "set_flag"):
        r = await env.client.post(f"/v1/check/{legacy_id}", json={}, headers=AGENT)
        assert r.status_code == 404, legacy_id
        r = await env.client.post(f"/v1/ops/{legacy_id}", json=op_body(), headers=AGENT)
        assert r.status_code == 404, legacy_id
    assert env.driver.steps_calls == []
    # rollback and scale exist as verbs a file can bind; delete, pay, refund, deploy, send_email, exec and
    # any-flag are not verbs, and no file can add one.
    from clockbot.profile import VERBS
    assert {"rollback", "scale"} <= set(VERBS)
    for never in ("delete", "pay", "refund", "deploy", "send_email", "exec", "set_flag_any"):
        assert never not in VERBS


@pytest.mark.parametrize("op", ["delete", "delete_file", "pay", "refund", "deploy", "send_email", "exec",
                                "set_flag_any"])
async def test_no_route_deletes_pays_deploys_or_sends(env, op):
    r = await env.client.post(f"/v1/ops/{op}", json=op_body(), headers=AGENT)
    assert r.status_code == 404
    assert not [e for e in env.app.state.log.entries() if e["kind"] == "job_started"]
    assert env.driver.steps_calls == []


async def test_empty_approval_token_refuses_every_decision_and_unlock(env, tmp_path):
    _, c = second_app(env, tmp_path, approval_token="")
    before = (await c.get("/v1/state")).json()["lockdown"]
    assert (await c.post("/v1/kill", json={"by": "test"})).status_code == 200
    locked = (await c.get("/v1/state")).json()["lockdown"]
    assert locked != before
    for token in ("", "approved", "anything"):
        h = {"X-Approval-Token": token}
        assert (await c.post("/v1/unlock", json={"by": "test"}, headers=h)).status_code == 401
        r = await c.post("/v1/approvals/apr-0000000000000000/decide", json={"decision": "approve", "by": "t"}, headers=h)
        assert r.status_code == 401
    assert (await c.get("/v1/state")).json()["lockdown"] == locked
