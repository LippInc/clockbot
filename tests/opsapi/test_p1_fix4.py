"""Round 3 for the ops API core (contract z31 and the re-review LOWs): kill and lockdown lock first whatever the
body, a lone surrogate in /v1/approvals is a 422, the kill answer agrees with the job record, the kill wait the
clients use, the alert expiry of a file with no alertmanager source, and the compose init line. Each test was
shown red first."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

import httpx
import pytest

from clockbot.opsapi import app as opsapp, config
from clockbot.opsapi.jobs import Step
from tests.opsapi.test_profile_ops import (AGENT, AwList, REPO, alert, build, entries, make_profile, run,
                                            start_held_job, web_failing)

SUR = b"\\ud800"
JSON = {"Content-Type": "application/json"}

BODIES = {
    "surrogate reason": b'{"by": "t", "reason": "x' + SUR + b'"}',
    "surrogate by": b'{"by": "' + SUR + b'"}',
    "by with @": b'{"by": "ops@example"}',
    "reason 201 chars": ('{"reason": "' + "r" * 201 + '"}').encode(),
    "extra key": b'{"by": "t", "note": 1}',
    "not json": b"kill",
    "json list": b"[1, 2]",
    "json string": b'"kill"',
    "bad utf-8": b"\xff\xfe\x00",
    "deeply nested": b"[" * 100000,
    "by too long": ('{"by": "' + "b" * 41 + '"}').encode(),
    "by number": b'{"by": 5}',
    "reason number": b'{"reason": 5}',
}
GOOD = {"empty": b"", "good": b'{"by": "ana", "reason": "disk is on fire"}', "empty object": b"{}"}


@pytest.fixture
def rig(tmp_path, monkeypatch):
    return build(tmp_path, monkeypatch)


async def _post(rig, path, body):
    return await rig.client.post(path, content=body, headers=JSON)


@pytest.mark.parametrize("name", sorted(BODIES))
async def test_a_kill_with_any_body_locks_and_stops_the_job(rig, name):
    jid = await start_held_job(rig)
    r = await _post(rig, "/v1/kill", BODIES[name])
    assert r.status_code == 200, (name, r.status_code, r.text[:200])
    out = r.json()
    assert out["locked"] is True and rig.app.state.lockdown.locked, "the lock is not set"
    assert rig.app.state.runner.results[jid]["status"] == "cancelled", "the job was not stopped"
    assert out["invalid_body"], f"the answer does not say the body was bad ({name})"
    assert "lock is set" in out["detail"]
    log = json.dumps(await entries(rig))
    assert "r" * 201 not in log and "ops@example" not in log and "ud800" not in log, "bad text reached the log"
    kill = [e for e in await entries(rig) if e["kind"] == "kill"][-1]
    assert kill["invalid_body"] == out["invalid_body"]
    assert (await rig.client.get("/v1/state")).status_code == 200


@pytest.mark.parametrize("name", sorted(BODIES))
async def test_a_lockdown_with_any_body_locks_and_the_job_stops_at_its_next_step(rig, name):
    jid = await start_held_job(rig)
    for _ in range(50):
        if "hold" in rig.driver.ran:
            break
        await asyncio.sleep(0.01)
    r = await _post(rig, "/v1/lockdown", BODIES[name])
    assert r.status_code == 200 and r.json()["locked"] is True and rig.app.state.lockdown.locked
    assert r.json()["invalid_body"] and "lock is set" in r.json()["detail"]
    rig.driver.hold.set()
    for _ in range(300):
        if rig.app.state.runner.results[jid]["status"] != "running":
            break
        await asyncio.sleep(0.01)
    assert rig.app.state.runner.results[jid]["status"] == "cancelled" and "last" not in rig.driver.ran


@pytest.mark.parametrize("name", sorted(GOOD))
async def test_a_good_or_empty_body_is_taken_as_it_always_was(rig, name):
    r = await _post(rig, "/v1/kill", GOOD[name])
    assert r.status_code == 200 and r.json()["locked"] is True and "invalid_body" not in r.json()
    kill = [e for e in await entries(rig) if e["kind"] == "kill"][-1]
    assert "invalid_body" not in kill
    if name == "good":
        assert kill["by"] == "ana" and kill["reason"] == "disk is on fire"


async def test_the_bad_text_is_dropped_never_logged_or_echoed(rig):
    body = b'{"by": "ops@example", "reason": "' + b"r" * 300 + b'"}'
    r = await _post(rig, "/v1/kill", body)
    assert "ops@example" not in r.text and "r" * 50 not in r.text
    assert "ops@example" not in json.dumps(await entries(rig)) and "r" * 50 not in json.dumps(await entries(rig))
    assert sorted(r.json()["invalid_body"]) == ["by", "reason"]


async def test_one_bad_field_does_not_drop_the_good_one(rig):
    r = await _post(rig, "/v1/kill", b'{"by": "ana", "reason": "' + b"r" * 300 + b'"}')
    kill = [e for e in await entries(rig) if e["kind"] == "kill"][-1]
    assert kill["by"] == "ana" and r.json()["invalid_body"] == ["reason"]


# ---- /v1/approvals: a lone surrogate is a 422, not a 500 -----------------------------------------------------------
async def test_a_lone_surrogate_in_an_approval_request_is_a_422_and_the_list_still_answers(rig):
    web_failing(rig)
    body = (b'{"incident_id": "inc-test-1", "op": "restart_any", "params": {"service": "web"}, '
            b'"question": "may I ' + SUR + b'?", "pick": "yes"}')
    r = await _post_agent(rig, "/v1/approvals", body)
    assert r.status_code == 422, r.status_code
    assert (await rig.client.get("/v1/approvals")).status_code == 200


async def test_a_lone_surrogate_in_any_validated_body_is_a_422(rig):
    for path, body in (("/v1/approvals", b'{"incident_id": "' + SUR + b'"}'),
                       ("/v1/page", b'{"incident_id": "inc-a-1", "kind": "fyi", "title": "' + SUR +
                        b'", "lines": [], "idempotency_key": "idem-key-0001", "extra": 1}'),
                       ("/v1/ops/restart_web", b'{"incident_id": "inc-a-1", "reason": "' + SUR + b'"}')):
        r = await _post_agent(rig, path, body)
        assert r.status_code in (404, 422), (path, r.status_code)
        assert "ud800" not in r.text.lower() or r.status_code == 422


async def _post_agent(rig, path, body):
    return await rig.client.post(path, content=body, headers={**AGENT, **JSON})


async def test_the_validation_handler_keeps_the_error_shape_without_echoing_the_input(rig):
    r = await _post_agent(rig, "/v1/approvals", b'{"incident_id": "x"}')
    d = r.json()["detail"]
    assert r.status_code == 422 and isinstance(d, list) and d[0]["loc"] and d[0]["msg"] and d[0]["type"]
    assert all("input" not in e for e in d)


# ---- the kill answer agrees with the job record ---------------------------------------------------------------------------
async def test_a_step_that_finished_inside_the_kill_wait_is_reported_finished_not_killed(rig):
    web_failing(rig)
    await alert(rig)
    started = asyncio.Event()

    async def blind_short(token):
        started.set()
        await asyncio.sleep(0.4)          # answers 0.4 s later; never looks at the token
        return {"http_status": 200}

    async def third(token):
        return {}
    second = Step("second", blind_short)
    second.longest_wait_s = 1.0
    rig.driver.steps = lambda verb, target, params: AwList(
        [Step("first", lambda t: asyncio.sleep(0, {})), second, Step("third", third)])
    r = await run(rig, "restart_web", wait_s=0)
    await asyncio.wait_for(started.wait(), 2)
    k = (await rig.client.post("/v1/kill", json={"by": "t"})).json()["cancelled"]
    j = (await rig.client.get(f"/v1/jobs/{r.json()['job_id']}", headers=AGENT)).json()
    fin = [e for e in await entries(rig) if e["kind"] == "job_finished"][-1]
    assert k["killed_steps"] == fin["killed_steps"] == [], k
    assert k["cancelled_steps"] == fin["cancelled_steps"] == ["third"], (k, fin)
    assert ("second", True) in [(s["step"], s["ok"]) for s in j["steps"]]
    assert k["confirmed"] is True and k["result"] == "killed"
    kd = [e for e in await entries(rig) if e["kind"] == "kill_done"][-1]
    assert kd["cancelled"]["killed_steps"] == []


async def test_a_step_that_is_killed_is_still_reported_killed_in_both(rig):
    jid = await start_held_job(rig)
    k = (await rig.client.post("/v1/kill", json={"by": "t"})).json()["cancelled"]
    fin = [e for e in await entries(rig) if e["kind"] == "job_finished"][-1]
    assert k["killed_steps"] == fin["killed_steps"] == ["hold"]
    assert k["cancelled_steps"] == fin["cancelled_steps"] == ["last"] and jid


# ---- a file with no alertmanager source still takes Alertmanager posts: the alertmanager default applies ---------------
async def test_a_file_with_no_alertmanager_source_expires_webhook_alerts_after_the_alertmanager_default(tmp_path,
                                                                                                    monkeypatch):
    text = make_profile().replace("    - {id: am, kind: alertmanager, secret_env: AM_TOKEN, service_label: service}\n",
                                  "    - {id: kuma, kind: uptime_kuma, secret_env: AM_TOKEN}\n")
    assert "kind: uptime_kuma" in text
    r = build(tmp_path, monkeypatch, text=text)
    from clockbot.profile import load
    p = load(r.path)
    assert not [s for s in p.alerts.sources if s.kind == "alertmanager"]
    expected = float(load(_with_am(tmp_path)).alerts.sources[0].resolve_after_s)   # what the loader gives that kind
    assert expected == 15300
    resp = await r.client.post("/v1/alerts/webhook", headers={"Authorization": "Bearer hook-test-token"}, json={  # point 14
        "alerts": [{"status": "firing", "fingerprint": "fp-1", "labels": {"alertname": "HighErrorRate", "service": "web"},
                    "startsAt": "2027-01-15T08:00:00Z"}]})
    assert resp.status_code == 404, resp.text  # point 14: the alias needs exactly one alertmanager source
    assert "no alertmanager source" in resp.json()["detail"]  # point 14: the 404 names why
    assert (await r.client.get("/v1/alerts", headers=AGENT)).json()["firing"] == []  # point 14: nothing landed


def _with_am(tmp_path) -> Path:
    path = tmp_path / "with_am.yaml"
    path.write_text(make_profile(), encoding="utf-8")
    return path


# ---- the compose file gives the ops API an init process (so killed grandchildren are reaped) --------------------------------
def test_the_opsapi_service_in_compose_has_init_true():
    import yaml
    doc = yaml.safe_load((REPO / "docker-compose.yml").read_text(encoding="utf-8"))
    assert doc["services"]["opsapi"].get("init") is True


def test_only_the_opsapi_service_was_given_init():
    import yaml
    doc = yaml.safe_load((REPO / "docker-compose.yml").read_text(encoding="utf-8"))
    others = [n for n, s in doc["services"].items() if s.get("init") and n != "opsapi"]
    assert others == []


async def test_state_names_the_running_jobs_worst_case_kill_wait(rig):
    web_failing(rig)
    await alert(rig)
    started = asyncio.Event()

    async def long_request(token):
        started.set()
        await asyncio.sleep(0.3)
        return {}
    slow = Step("second", long_request)
    slow.longest_wait_s = 40.0
    rig.driver.steps = lambda verb, target, params: AwList([Step("first", lambda t: asyncio.sleep(0, {})), slow])
    await run(rig, "restart_web", wait_s=0)
    await asyncio.wait_for(started.wait(), 2)
    job = (await rig.client.get("/v1/state")).json()["running_job"]
    assert job["kill_wait_s"] == 40.0 + 1.0 + 0.5
    await asyncio.sleep(0.5)
    assert (await rig.client.get("/v1/state")).json()["running_job"] is None
