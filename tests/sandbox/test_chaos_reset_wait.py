"""The chaos reset waits for the ops API and the agent right after the stack starts.

On 2026-11-28 a mini-shift started 25 s after `docker compose up`: the ops API answered 503 "agent did not confirm
the reset" (the agent was still starting) and all five faults went VOID; the next run, 15 s later, reset fine.
The reset now asks again, once a second, while the ops API is unreachable or says the agent has not confirmed,
for up to RESET_WAIT_S, and then fails loudly with the last answer. Any other error still fails at once."""
from __future__ import annotations

from sandbox.chaos.app import RESET_WAIT_S
from tests.sandbox.test_chaos import by_url, make_app


async def test_a_reset_while_the_agent_starts_asks_again_until_it_confirms(tmp_path):
    app, clock, calls, client, st = make_app(tmp_path, flags={"opsapi_starting": 3})
    r = await client.post("/reset")
    body = r.json()
    assert r.status_code == 200 and body["ok"] is True, body
    assert len(by_url(calls, "POST", "/harness/reset")) == 4
    step = next(s for s in body["steps"] if s["step"] == "opsapi_reset")
    assert step["ok"] is True


async def test_a_reset_while_the_ops_api_is_not_up_yet_asks_again(tmp_path):
    app, clock, calls, client, st = make_app(tmp_path, flags={"opsapi_down": 2, "opsapi_starting": 1})
    r = await client.post("/reset")
    assert r.status_code == 200 and r.json()["ok"] is True, r.json()
    assert len(by_url(calls, "POST", "/harness/reset")) == 4


async def test_an_agent_that_never_confirms_fails_the_reset_after_the_wait(tmp_path):
    # Known-bad: the old code failed at the first 503; a wait without a deadline would never answer.
    app, clock, calls, client, st = make_app(tmp_path, flags={"opsapi_starting": 10_000})
    start = clock()
    r = await client.post("/reset")
    body = r.json()
    assert r.status_code == 503 and body["ok"] is False
    assert body["failed_step"] == "opsapi_reset"
    assert "agent did not confirm the reset" in body["error"]
    assert RESET_WAIT_S <= clock() - start <= RESET_WAIT_S + 2
    assert len(by_url(calls, "POST", "/harness/reset")) <= RESET_WAIT_S + 2


async def test_any_other_ops_api_error_still_fails_at_once(tmp_path):
    app, clock, calls, client, st = make_app(tmp_path, flags={"opsapi_fail": True})
    r = await client.post("/reset")
    assert r.status_code == 503 and r.json()["failed_step"] == "opsapi_reset"
    assert len(by_url(calls, "POST", "/harness/reset")) == 1
