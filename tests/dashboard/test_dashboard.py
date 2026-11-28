"""The dashboard backend against a fake ops API and agent (httpx.MockTransport)."""
from __future__ import annotations

import json

import httpx
import pytest

from clockbot.dashboard.app import create_app

OPS = "http://opsapi:7000"
AGENT = "http://agent:7100"
W = {"x-clockbot": "1"}


class Upstream:
    """Records every call the dashboard makes; answers like the real ops API and agent."""

    def __init__(self):
        self.calls: list[httpx.Request] = []
        self.down: set[str] = set()  # path prefixes that raise a connect error
        self.stream_body = b"event: hello\ndata: {}\n\nevent: audit\ndata: {\"kind\": \"op\"}\n\n"

    def handle(self, req: httpx.Request) -> httpx.Response:
        self.calls.append(req)
        path = req.url.path
        if any(path.startswith(p) for p in self.down):
            raise httpx.ConnectError("down", request=req)
        host = req.url.host
        if host == "opsapi":
            if path == "/v1/summary":
                return httpx.Response(200, json={"healthy": True, "range_s": req.url.params.get("range_s")})
            if path == "/v1/approvals":
                return httpx.Response(200, json={"pending": [{"id": "ap-0123abcd", "op": "restart"}]})
            if path == "/v1/state":
                return httpx.Response(200, json={"killed": False, "locked": False})
            if path == "/v1/pages":
                return httpx.Response(200, json={"pages": [{"severity": "fyi"}]})
            if path == "/v1/kill":
                return httpx.Response(200, json={"killed": True})
            if path == "/v1/unlock" or path.endswith("/decide"):
                if req.headers.get("x-approval-token") != "right":
                    return httpx.Response(401, json={"detail": "bad token"})
                return httpx.Response(200, json={"ok": True})
        if host == "agent":
            if path == "/health":
                return httpx.Response(200, json={"ok": True, "mode": "RULES"})
            if path == "/v1/incidents":
                return httpx.Response(200, json={"mode": "RULES", "incidents": [{"id": "inc-20261127-200000-ab12"}]})
            if path.startswith("/v1/incidents/"):
                if path.endswith("inc-20261127-200000-ab12"):
                    return httpx.Response(200, json={"id": "inc-20261127-200000-ab12", "events": []})
                return httpx.Response(404, json={"detail": "unknown incident"})
            if path == "/v1/stream":
                return httpx.Response(200, content=self.stream_body, headers={"content-type": "text/event-stream"})
        return httpx.Response(404, json={"detail": "no such route"})


@pytest.fixture
def up():
    return Upstream()


@pytest.fixture
def client(up):
    app = create_app(http=httpx.AsyncClient(transport=httpx.MockTransport(up.handle)), ops_url=OPS, agent_url=AGENT,
                     chaos_url="http://localhost:8090")
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://dash")


async def test_status_gathers_every_source(client, up):
    r = await client.get("/api/status", params={"range_s": 300})
    body = r.json()
    assert r.status_code == 200
    assert body["summary"]["healthy"] is True and body["summary"]["range_s"] == "300"
    assert body["approvals"] == [{"id": "ap-0123abcd", "op": "restart"}]
    assert body["agent"]["mode"] == "RULES" and body["pages"] == [{"severity": "fyi"}]
    assert body["errors"] == {}


async def test_status_names_the_source_that_is_down(client, up):
    up.down = {"/health", "/v1/pages"}
    body = (await client.get("/api/status")).json()
    assert body["errors"] == {"agent": "ConnectError", "pages": "ConnectError"}
    assert body["agent"] is None and body["pages"] == []
    assert body["summary"]["healthy"] is True  # the rest still shows


async def test_config_gives_the_browser_the_injector_url_only_when_one_is_set(client, monkeypatch):
    """Plan Q7: no injector unless a compose file sets one (the sandbox's does: docker-compose.yml, CHAOS_PUBLIC_URL)."""
    assert (await client.get("/api/config")).json()["chaos_url"] == "http://localhost:8090"
    monkeypatch.delenv("CHAOS_PUBLIC_URL", raising=False)
    bare = create_app(http=httpx.AsyncClient(transport=httpx.MockTransport(Upstream().handle)), ops_url=OPS, agent_url=AGENT)
    assert (await httpx.AsyncClient(transport=httpx.ASGITransport(app=bare), base_url="http://dash").get("/api/config")).json()["chaos_url"] is None
    monkeypatch.setenv("CHAOS_PUBLIC_URL", "http://localhost:9999/")
    env = create_app(http=httpx.AsyncClient(transport=httpx.MockTransport(Upstream().handle)), ops_url=OPS, agent_url=AGENT)
    assert (await httpx.AsyncClient(transport=httpx.ASGITransport(app=env), base_url="http://dash").get("/api/config")).json()["chaos_url"] == "http://localhost:9999"


async def test_dashboard_never_calls_the_injector(client, up):
    await client.get("/api/status")
    await client.get("/api/incidents")
    await client.post("/api/kill", headers=W)
    assert all(c.url.host in ("opsapi", "agent") for c in up.calls)


async def test_incident_list_and_one_incident(client):
    assert (await client.get("/api/incidents")).json()["incidents"][0]["id"] == "inc-20261127-200000-ab12"
    assert (await client.get("/api/incidents/inc-20261127-200000-ab12")).status_code == 200
    assert (await client.get("/api/incidents/inc-20261127-999999-ffff")).status_code == 404


@pytest.mark.parametrize("iid", ["..%2F..%2Fetc", "inc-..", "INC-1", "x", "inc-a_b", "inc-" + "a" * 61])
async def test_bad_incident_ids_never_reach_the_agent(client, up, iid):
    r = await client.get(f"/api/incidents/{iid}")
    assert r.status_code == 404
    assert not any(c.url.path.startswith("/v1/incidents/") for c in up.calls)


async def test_incidents_503_when_agent_down(client, up):
    up.down = {"/v1/incidents"}
    assert (await client.get("/api/incidents")).status_code == 503


@pytest.mark.parametrize("route", ["/api/kill", "/api/unlock", "/api/approvals/ap-0123abcd/decide"])
@pytest.mark.parametrize("headers", [{}, {"x-clockbot": "0"}, {"x-clockbot": "yes"}])
async def test_every_write_needs_the_page_header(client, up, route, headers):
    r = await client.post(route, json={"decision": "approve"}, headers={**headers, "x-approval-token": "right"})
    assert r.status_code == 403
    assert up.calls == []  # refused before anything went upstream


async def test_kill_needs_no_token_and_sends_no_key(client, up):
    r = await client.post("/api/kill", headers=W)
    assert r.status_code == 200 and r.json() == {"killed": True}
    (call,) = [c for c in up.calls if c.url.path == "/v1/kill"]   # (it asked /v1/state first for how long to wait)
    assert call.url.path == "/v1/kill" and json.loads(call.content)["by"] == "dashboard"
    assert "x-agent-key" not in call.headers and "x-approval-token" not in call.headers


async def test_kill_503_when_ops_down(client, up):
    up.down = {"/v1/kill"}
    assert (await client.post("/api/kill", headers=W)).status_code == 503


async def test_decide_passes_the_typed_token_through(client, up):
    r = await client.post("/api/approvals/ap-0123abcd/decide", json={"decision": "approve"},
                          headers={**W, "x-approval-token": "right"})
    assert r.status_code == 200
    (call,) = up.calls
    assert call.headers["x-approval-token"] == "right"
    assert json.loads(call.content) == {"decision": "approve", "by": "dashboard"}


async def test_decide_wrong_token_is_relayed_as_refused(client, up):
    r = await client.post("/api/approvals/ap-0123abcd/decide", json={"decision": "deny"},
                          headers={**W, "x-approval-token": "wrong"})
    assert r.status_code == 401


async def test_decide_without_a_token_sends_an_empty_one(client, up):
    """The dashboard holds no token of its own: with none typed, the ops API sees an empty one and refuses."""
    r = await client.post("/api/approvals/ap-0123abcd/decide", json={"decision": "approve"}, headers=W)
    assert r.status_code == 401
    assert up.calls[0].headers["x-approval-token"] == ""


@pytest.mark.parametrize("aid", ["ap-xyz", "ap-0123abcd0", "AP-0123ABCD", "x"])
async def test_decide_bad_approval_id_is_404(client, up, aid):
    r = await client.post(f"/api/approvals/{aid}/decide", json={"decision": "approve"},
                          headers={**W, "x-approval-token": "right"})
    assert r.status_code == 404 and up.calls == []


@pytest.mark.parametrize("body", [{}, {"decision": "yes"}, {"decision": "APPROVE"}, {"decision": None}])
async def test_decide_needs_approve_or_deny(client, up, body):
    r = await client.post("/api/approvals/ap-0123abcd/decide", json=body, headers={**W, "x-approval-token": "right"})
    assert r.status_code == 400 and up.calls == []


async def test_unlock_passes_the_token(client, up):
    assert (await client.post("/api/unlock", headers={**W, "x-approval-token": "right"})).status_code == 200
    assert (await client.post("/api/unlock", headers={**W, "x-approval-token": "wrong"})).status_code == 401


async def test_stream_relays_the_agent_events(client, up):
    r = await client.get("/api/stream")
    assert r.headers["content-type"].startswith("text/event-stream")
    assert r.text.startswith("retry: 2000\n\n")
    assert "event: hello" in r.text and "event: audit" in r.text


async def test_stream_says_agent_down(client, up):
    up.down = {"/v1/stream"}
    r = await client.get("/api/stream")
    assert "event: agent_down" in r.text and "ConnectError" in r.text


async def test_health(client):
    assert (await client.get("/health")).json() == {"ok": True}
