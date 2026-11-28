"""The kill clients wait for the ops API's own worst case (clockbot/killwait.py), not a typed number. Written
test-first; each was red on the 30 s clients."""
from __future__ import annotations

import io
import json

import httpx
import pytest

from clockbot import oncall
from clockbot.dashboard.app import create_app
from clockbot.killwait import KILL_CLIENT_FLOOR_S, KILL_CLIENT_MARGIN_S, kill_timeout
from clockbot.opsapi.jobs import KILL_TASK_SLACK_S, KILL_WAIT_SLACK_S, Step, worst_kill_wait_s


def test_the_timeout_is_the_jobs_worst_case_plus_a_margin_and_never_below_the_floor():
    assert kill_timeout({"running_job": {"kill_wait_s": 41.5}}) == 41.5 + KILL_CLIENT_MARGIN_S
    assert kill_timeout({"running_job": {"kill_wait_s": 1.5}}) == KILL_CLIENT_FLOOR_S
    assert kill_timeout({"running_job": None}) == KILL_CLIENT_FLOOR_S


@pytest.mark.parametrize("bad", [None, [], "x", {"running_job": "x"}, {"running_job": {"kill_wait_s": "9"}},
                                 {"running_job": {"kill_wait_s": float("nan")}}, {"running_job": {"kill_wait_s": -3}},
                                 {"running_job": {"kill_wait_s": float("inf")}}, {"running_job": {"kill_wait_s": True}}])
def test_a_state_that_is_not_usable_gives_the_floor(bad):
    assert kill_timeout(bad) == KILL_CLIENT_FLOOR_S


def test_the_ops_apis_worst_case_comes_from_the_steps_it_holds():
    a, b, c = Step("a", None), Step("b", None), Step("c", None)
    b.longest_wait_s = 40.0
    assert worst_kill_wait_s([a, b, c]) == 40.0 + KILL_WAIT_SLACK_S + KILL_TASK_SLACK_S
    assert worst_kill_wait_s([a]) == KILL_WAIT_SLACK_S + KILL_TASK_SLACK_S
    assert worst_kill_wait_s([]) == 0.0


def _ops(state: dict | None, seen: list):
    def handle(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        if req.url.path == "/v1/state":
            return httpx.Response(200, json=state) if state is not None else httpx.Response(500, text="no")
        return httpx.Response(200, json={"locked": True, "cancelled": None})
    return handle


async def test_the_dashboard_waits_longer_than_30_s_for_a_job_with_a_40_s_step():
    seen: list = []
    client = httpx.AsyncClient(transport=httpx.MockTransport(_ops({"running_job": {"kill_wait_s": 41.5}}, seen)))
    app = create_app(http=client, ops_url="http://opsapi:7000", agent_url="http://agent:7100")
    c = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://dash")
    r = await c.post("/api/kill", headers={"x-clockbot": "1"})
    kill = [q for q in seen if q.url.path == "/v1/kill"]
    assert len(kill) == 1, (r.status_code, [q.url.path for q in seen])
    assert kill[0].extensions["timeout"]["read"] == 41.5 + KILL_CLIENT_MARGIN_S


async def test_the_dashboard_still_kills_when_the_state_cannot_be_read():
    seen: list = []
    client = httpx.AsyncClient(transport=httpx.MockTransport(_ops(None, seen)))
    app = create_app(http=client, ops_url="http://opsapi:7000", agent_url="http://agent:7100")
    c = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://dash")
    await c.post("/api/kill", headers={"x-clockbot": "1"})
    kill = [q for q in seen if q.url.path == "/v1/kill"]
    assert len(kill) == 1 and kill[0].extensions["timeout"]["read"] == KILL_CLIENT_FLOOR_S


@pytest.mark.parametrize("state,want", [({"running_job": {"kill_wait_s": 41.5}}, 41.5 + KILL_CLIENT_MARGIN_S),
                                        ({"running_job": None}, KILL_CLIENT_FLOOR_S), (None, KILL_CLIENT_FLOOR_S)])
def test_oncall_kill_waits_for_the_ops_apis_worst_case(tmp_path, monkeypatch, state, want):
    monkeypatch.setenv("RUNS_DIR", str(tmp_path))
    monkeypatch.setenv("OPS_URL", "http://opsapi:7000")
    monkeypatch.setenv("AGENT_URL", "http://agent:7100")
    seen: list = []
    out = io.StringIO()
    code = oncall.main(["kill"], http=httpx.Client(transport=httpx.MockTransport(_ops(state, seen))), out=out,
                       stdin=io.StringIO(""), ask_token=lambda p: "")
    assert code == 0 and "KILLED" in out.getvalue()
    (kill,) = [q for q in seen if q.url.path == "/v1/kill"]
    assert kill.extensions["timeout"]["read"] == want
