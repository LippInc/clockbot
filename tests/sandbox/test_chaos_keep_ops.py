"""The chaos reset's keep_ops option (the unattended shift, harness/shift.py): every step but the ops API's reset.
Plain /reset is unchanged."""
from __future__ import annotations

from tests.sandbox.test_chaos import by_url, make_app

ALL_STEPS = ["cancel_run", "faults_default", "platform_reset", "toxiproxy_reset", "clear_logs", "restart_shops",
             "opsapi_reset", "wait_healthy"]


def outgoing(calls: list) -> list[tuple[str, str]]:
    return [(c["method"], c["url"].split("?")[0]) for c in calls]


async def test_plain_reset_still_calls_every_step(tmp_path):
    app, clock, calls, client, st = make_app(tmp_path)
    r = await client.post("/reset")
    body = r.json()
    assert r.status_code == 200 and body["ok"] is True
    assert [s["step"] for s in body["steps"]] == ALL_STEPS
    assert all(s["ok"] and not s.get("skipped") for s in body["steps"])
    assert len(by_url(calls, "POST", "/harness/reset")) == 1
    assert "kept_ops" not in body


async def test_keep_ops_skips_only_the_ops_api_step(tmp_path):
    _, _, plain_calls, plain_client, _ = make_app(tmp_path / "plain")
    assert (await plain_client.post("/reset")).status_code == 200
    app, clock, calls, client, st = make_app(tmp_path / "keep")
    r = await client.post("/reset", params={"keep_ops": "1"})
    body = r.json()
    assert r.status_code == 200 and body["ok"] is True and body["kept_ops"] is True
    assert [s["step"] for s in body["steps"]] == ALL_STEPS
    ops = next(s for s in body["steps"] if s["step"] == "opsapi_reset")
    assert ops["skipped"] is True
    assert all(s["ok"] and not s.get("skipped") for s in body["steps"] if s["step"] != "opsapi_reset")
    assert by_url(calls, "POST", "/harness/reset") == []
    # every other call is the same as a plain reset's, in the same order
    assert outgoing(calls) == [c for c in outgoing(plain_calls) if c != ("POST", "http://opsapi:7000/harness/reset")]


async def test_keep_ops_zero_is_a_plain_reset(tmp_path):
    app, clock, calls, client, st = make_app(tmp_path)
    r = await client.post("/reset", params={"keep_ops": "0"})
    assert r.status_code == 200 and "kept_ops" not in r.json()
    assert len(by_url(calls, "POST", "/harness/reset")) == 1


async def test_keep_ops_without_the_harness_key_is_refused_as_today(tmp_path):
    app, clock, calls, client, st = make_app(tmp_path, harness_key=None)
    r = await client.post("/reset", params={"keep_ops": "1"})
    assert r.status_code == 500 and r.json()["error"] == "HARNESS_KEY not set"
    assert calls == []


async def test_an_unknown_keep_ops_value_is_refused_before_anything_runs(tmp_path):
    app, clock, calls, client, st = make_app(tmp_path)
    r = await client.post("/reset", params={"keep_ops": "yes"})
    assert r.status_code == 400
    assert calls == []


async def test_keep_ops_with_a_failing_step_still_never_resets_the_ops_api(tmp_path):
    app, clock, calls, client, st = make_app(tmp_path, flags={"alerts_stuck": True})
    r = await client.post("/reset", params={"keep_ops": "1"})
    body = r.json()
    assert r.status_code == 503 and body["failed_step"] == "wait_healthy" and body["kept_ops"] is True
    assert by_url(calls, "POST", "/harness/reset") == []
