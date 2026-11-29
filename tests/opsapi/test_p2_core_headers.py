"""Fix run 1, F4: a declared http action sends its declared headers (`headers` with `{idempotency_key}` filled like
the body, `headers_env` from the environment), and no header value reaches a log line, an audit row or a job record.
(The step result names no header either: the runner's own rule in tests/actions, which is stricter than names-only.)"""
from __future__ import annotations

import logging

import httpx
import pytest

from clockbot.actions.run import ActionRunner
from clockbot.drivers.base import DriverRefused
from clockbot.opsapi import registry as reg
from tests.opsapi.test_p2_core_kit import make, profile_text, settle_jobs  # noqa: F401  (make is a fixture)

HDR_VAR = "P2C_HDR_VAL"
HDR_VALUE = "hv-p2core-header-value-0000000001"
KEY = "idem-f4-header-0001"
HOLD = ('  hold: {verb: set_switch, targets: [web], http: {method: PUT, url: "http://web:8000/hold", '
        f'body: {{on: true}}, headers: {{Idempotency-Key: "{{idempotency_key}}"}}, headers_env: {{X-Hold-Auth: {HDR_VAR}}}}}, '
        'undo: release, reversible: true, when: [{reading: db.up, op: "==", value: 0}], mode: auto}\n'
        '  release: {verb: set_switch, targets: [web], http: {method: PUT, url: "http://web:8000/release", '
        'body: {on: false}}, when: [{reading: db.up, op: "==", value: 1}], mode: watch}\n')


def _rig(make):
    sent: list[httpx.Request] = []

    def handler(req: httpx.Request):
        sent.append(req)
        # a server that echoes what it got: the stored output must still hold no header value
        return httpx.Response(200, json={"ok": True, "echo": dict(req.headers)})
    runner = ActionRunner(http=httpx.AsyncClient(transport=httpx.MockTransport(handler), trust_env=False))
    rig = make(profile_text(HOLD), actions=runner, env_extra={HDR_VAR: HDR_VALUE})
    rig.up("web", "worker", "db")
    rig.src.set("db.up", 0)
    return rig, sent


async def test_f4_the_declared_headers_reach_the_request_with_the_key_filled(make):
    rig, sent = _rig(make)
    await rig.alert("DbDown", "web")
    r = await rig.run("hold", key=KEY)
    assert r.status_code == 200 and r.json()["status"] == "done", r.text
    assert len(sent) == 1
    assert sent[0].headers.get("Idempotency-Key") == KEY, "the `{idempotency_key}` header carries the request's key"
    assert sent[0].headers.get("X-Hold-Auth") == HDR_VALUE, "the headers_env header carries its variable's value"
    assert "{idempotency_key}" not in str(sent[0].headers), "the raw token is never sent"


async def test_f4_no_header_value_is_in_any_log_line_the_run_writes(make, caplog):
    caplog.set_level(logging.DEBUG)
    rig, sent = _rig(make)
    await rig.alert("DbDown", "web")
    r = await rig.run("hold", key=KEY)
    assert r.status_code == 200 and r.json()["status"] == "done", r.text
    await settle_jobs(rig)
    # both headers were really sent, and the server echoed them back into the output the runner stores
    assert len(sent) == 1 and sent[0].headers.get("Idempotency-Key") == KEY and sent[0].headers.get("X-Hold-Auth")
    entries = await rig.entries()
    done = [e for e in entries if e["kind"] == "step_done" and e["op"] == "hold"]
    assert len(done) == 1 and "<redacted>" in str(done[0]["detail"]), done
    # the run's key is logged once as the request's own key (job_started); as a header value it is logged nowhere
    started = [e for e in entries if e["kind"] == "job_started" and e["op"] == "hold"]
    assert len(started) == 1 and started[0]["idempotency_key"] == KEY
    rows = [{k: v for k, v in e.items() if not (e["kind"] == "job_started" and k == "idempotency_key")} for e in entries]
    assert all(HDR_VALUE not in str(row) and KEY not in str(row) for row in rows), "a header value is in an oplog row"
    files = [p for root in (rig.settings.data_dir, rig.settings.log_root) if root.exists()
             for p in root.rglob("*") if p.is_file()]
    assert files, "the run wrote no file at all: nothing was checked"
    for p in files:
        assert HDR_VALUE not in p.read_text(encoding="utf-8", errors="replace"), f"the header value is in {p}"
    assert HDR_VALUE not in caplog.text and KEY not in caplog.text, "a header value is in a log record"
    job = (await rig.client.get(f"/v1/jobs/{r.json()['job_id']}", headers={"X-Agent-Key": "agent-test-key"})).json()
    assert HDR_VALUE not in str(job), "the header value is in the job record"


def test_f4_a_run_with_no_key_never_sends_the_raw_token_in_a_header(make):
    rig, _ = _rig(make)
    entry = rig.app.state.registry.get("hold")
    with pytest.raises(DriverRefused):
        reg._with_key(entry, None)
    filled = reg._with_key(entry, KEY)
    assert filled.http.headers == {"Idempotency-Key": KEY}
    assert entry.action.http.headers == {"Idempotency-Key": "{idempotency_key}"}, "the profile itself is not changed"


def test_f4_the_runner_itself_refuses_a_header_still_holding_the_raw_token(make):
    rig, _ = _rig(make)
    from clockbot.actions.render import ActionRefused
    from clockbot.actions.run import ActionTarget
    entry = rig.app.state.registry.get("hold")
    with pytest.raises(ActionRefused):
        ActionRunner().steps("set_switch", ActionTarget("hold", entry.action), {})
    assert ActionRunner().steps("set_switch", ActionTarget("hold", reg._with_key(entry, KEY)), {})
