"""Pages for outside files have their own budget: a busy hour of intake can never get a real incident's page refused."""
from __future__ import annotations

import httpx

from clockbot.agent.opsclient import OpsClient
from clockbot.intake import outbound as ob
from clockbot.opsapi import config

from .test_opsapi import AGENT, env  # noqa: F401  (env is the shared fixture: the ops API on a setup file)


def page_body(n: int, source: str | None = None, incident: str = "inc-real-1") -> dict:
    body = {"incident_id": incident, "kind": "your_turn", "title": "t", "lines": ["a"],
            "idempotency_key": f"page-key-{n:04d}"}
    if source is not None:
        body["source"] = source
    return body


async def send(client, n: int, source: str | None = None, incident: str = "inc-real-1") -> httpx.Response:
    return await client.post("/v1/page", json=page_body(n, source, incident), headers=AGENT)


async def test_known_bad_the_31st_real_page_in_an_hour_is_refused(env):  # noqa: F811
    client = env.client
    for n in range(30):
        assert (await send(client, n)).status_code == 200
    r = await send(client, 30)
    assert r.status_code == 409 and r.json()["reason"] == "budget"


async def test_intake_pages_never_use_up_the_real_budget(env):  # noqa: F811
    client = env.client
    limit = config.BUDGETS["intake_page"][0]
    for n in range(limit):
        assert (await send(client, n, "intake", "inc-intake-1")).status_code == 200
    for n in range(100, 130):
        assert (await send(client, n)).status_code == 200, n  # all 30 real pages still go out
    r = await send(client, 130)
    assert r.status_code == 409 and r.json()["reason"] == "budget"  # and the 31st is refused, as before


async def test_known_bad_intake_has_a_cap_of_its_own(env):  # noqa: F811
    client = env.client
    limit = config.BUDGETS["intake_page"][0]
    for n in range(limit):
        assert (await send(client, n, "intake", "inc-intake-1")).status_code == 200
    r = await send(client, limit, "intake", "inc-intake-1")
    assert r.status_code == 409 and "intake pages" in r.json()["detail"]
    assert (await send(client, 500)).status_code == 200  # a real page right after is not touched


async def test_test_pages_have_a_cap_of_their_own_and_never_touch_the_real_budget(env):  # noqa: F811
    client = env.client
    limit = config.BUDGETS["test_page"][0]
    for n in range(limit):
        assert (await send(client, n, "test", "inc-test-1")).status_code == 200
    r = await send(client, limit, "test", "inc-test-1")
    assert r.status_code == 409 and "test pages" in r.json()["detail"]
    for n in range(100, 130):
        assert (await send(client, n)).status_code == 200, n   # all 30 real pages still go out
    assert (await send(client, 130)).status_code == 409        # and the 31st real is refused, as before
    assert (await send(client, 140, "test", "inc-test-1")).status_code == 409


async def test_real_pages_do_not_use_up_intake_budget_and_the_window_rolls(env):  # noqa: F811
    client, clock = env.client, env.clock
    for n in range(30):
        assert (await send(client, n)).status_code == 200
    assert (await send(client, 40, "intake", "inc-intake-1")).status_code == 200
    clock.t += config.BUDGETS["page"][1] + 1
    assert (await send(client, 41)).status_code == 200  # an hour later the real budget is back


async def test_known_bad_an_unknown_page_source_is_refused(env):  # noqa: F811
    client = env.client
    r = await send(client, 1, "anything")
    assert r.status_code == 422


async def test_a_real_page_is_logged_exactly_as_before(env):  # noqa: F811
    app, client = env.app, env.client
    assert (await send(client, 1)).status_code == 200
    started = [e for e in app.state.log.entries() if e["kind"] == "job_started" and e.get("op") == "page"]
    assert [e["params"] for e in started] == [{"kind": "your_turn"}]


async def test_the_intake_guard_marks_its_pages_and_the_agent_guard_does_not(env):  # noqa: F811
    app = env.app
    sent: list[bytes] = []
    asgi = httpx.ASGITransport(app=app)

    async def spy(req):
        sent.append(req.content)
        return await asgi.handle_async_request(req)
    ops = OpsClient("http://opsapi", "agent-test-key", http=httpx.AsyncClient(transport=httpx.MockTransport(spy)))
    intake = ob.GuardedOps(ops, ob.Taint(), None, page_source="intake")
    agent = ob.GuardedOps(ops, None, None)
    assert (await intake.page("inc-intake-2", "your_turn", "Outside report", ["line"], "intake-key-0001")).status_code == 200
    assert (await agent.page("inc-real-2", "your_turn", "Real page", ["line"], "agent-key-00001")).status_code == 200
    assert b'"source": "intake"' in sent[0] or b'"source":"intake"' in sent[0]
    assert b"source" not in sent[1]
    started = [e["params"] for e in app.state.log.entries() if e["kind"] == "job_started" and e.get("op") == "page"]
    assert started == [{"kind": "your_turn", "source": "intake"}, {"kind": "your_turn"}]
