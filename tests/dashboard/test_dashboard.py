"""The dashboard backend against a fake ops API and agent (httpx.MockTransport)."""
from __future__ import annotations

import json
import re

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
        self.summary_extra: dict = {}
        self.stream_body = b"event: hello\ndata: {}\n\nevent: audit\ndata: {\"kind\": \"op\"}\n\n"

    def handle(self, req: httpx.Request) -> httpx.Response:
        self.calls.append(req)
        path = req.url.path
        if any(path.startswith(p) for p in self.down):
            raise httpx.ConnectError("down", request=req)
        host = req.url.host
        if host == "opsapi":
            if path == "/v1/summary":
                return httpx.Response(200, json={"app": "demo", "at": 1.0, "signals": [], "switches": {}, "resolved": {},
                                                 **self.summary_extra})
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
                     chaos_url="http://localhost:8090", card_url="http://localhost:8091")
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://dash")


async def test_status_gathers_every_source(client, up):
    r = await client.get("/api/status", params={"range_s": 300})
    body = r.json()
    assert r.status_code == 200
    assert body["summary"]["app"] == "demo"
    assert [c.url.params.get("range_s") for c in up.calls if c.url.path == "/v1/summary"] == ["300"]
    assert body["approvals"] == [{"id": "ap-0123abcd", "op": "restart"}]
    assert body["agent"]["mode"] == "RULES" and body["pages"] == [{"severity": "fyi"}]
    assert body["errors"] == {}


async def test_status_names_the_source_that_is_down(client, up):
    up.down = {"/health", "/v1/pages"}
    body = (await client.get("/api/status")).json()
    assert body["errors"] == {"agent": "ConnectError", "pages": "ConnectError"}
    assert body["agent"] is None and body["pages"] == []
    assert body["summary"]["app"] == "demo"  # the rest still shows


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


async def test_config_gives_the_browser_the_card_url_only_when_one_is_set(client, monkeypatch):
    """The grader's verdict card, like the injector: the browser reads it at the URL a compose file sets
    (docker-compose.yml, CARD_PUBLIC_URL); with none set the config says null and the page hides the panel."""
    assert (await client.get("/api/config")).json()["card_url"] == "http://localhost:8091"
    monkeypatch.delenv("CARD_PUBLIC_URL", raising=False)
    bare = create_app(http=httpx.AsyncClient(transport=httpx.MockTransport(Upstream().handle)), ops_url=OPS, agent_url=AGENT)
    assert (await httpx.AsyncClient(transport=httpx.ASGITransport(app=bare), base_url="http://dash").get("/api/config")).json()["card_url"] is None
    monkeypatch.setenv("CARD_PUBLIC_URL", "http://localhost:9191/")
    env = create_app(http=httpx.AsyncClient(transport=httpx.MockTransport(Upstream().handle)), ops_url=OPS, agent_url=AGENT)
    assert (await httpx.AsyncClient(transport=httpx.ASGITransport(app=env), base_url="http://dash").get("/api/config")).json()["card_url"] == "http://localhost:9191"


async def test_dashboard_never_calls_the_card_service(client, up):
    """The card is the grader's voice: the dashboard's server neither reads nor relays it; the browser does."""
    for path in ("/api/config", "/api/status", "/api/incidents", "/api/incidents/inc-20261127-200000-ab12", "/api/stream"):
        await client.get(path)
    await client.post("/api/kill", headers=W)
    assert up.calls and all(c.url.host in ("opsapi", "agent") for c in up.calls)
    assert not any(":8091" in str(c.url) for c in up.calls)


def test_the_independent_check_panel_is_hidden_until_card_url_is_set_and_reads_get_only():
    import re
    from pathlib import Path
    static = Path(__file__).resolve().parents[2] / "clockbot" / "dashboard" / "static"
    html = (static / "index.html").read_text(encoding="utf-8")
    assert re.search(r'<section[^>]*\bid="card"[^>]*\bhidden\b', html), "the card panel must be hidden until card_url is set"
    js = (static / "app.js").read_text(encoding="utf-8")
    # every request to the card service: a GET through getJSON, no cookies; never fetch() or post() to it
    calls = re.findall(r"\b(getJSON|fetch|post)\(`\$\{S\.cardUrl\}[^`]*`([^)]*)\)", js)
    assert len(calls) == 2, calls  # /card and /verdict/<run_id>
    assert all(fn == "getJSON" and "method" not in rest and 'credentials: "omit"' in rest for fn, rest in calls), calls
    assert not re.search(r"\b(fetch|post)\([^;]*cardUrl", js)


def _static(name):
    from pathlib import Path
    return (Path(__file__).resolve().parents[2] / "clockbot" / "dashboard" / "static" / name).read_text(encoding="utf-8")


def test_the_panel_marks_the_parts_clockbot_wrote_and_the_footer_says_which_are_whose():
    """H2: the footer's 'not by Clockbot' is true only for the grader's own reads; the cost and spend-cap parts are
    Clockbot's report, drawn differently and named in the footer. There is no over-budget word."""
    js, css = _static("app.js"), _static("style.css")
    assert 'p.src === "clockbot"' in js and "vp-report" in js and ".vp-report" in css
    foot = next(l for l in js.splitlines() if "vc-foot" in l and "textContent" in l)
    assert "from its own reads, not by Clockbot" in foot and "Clockbot's own report" in foot and "never change the word" in foot
    assert "over_budget" not in js and "over_budget" not in css


def test_when_the_card_service_stops_answering_the_old_armed_line_is_not_kept():
    """L3: 'Unreachable ... none is implied' and 'armed: the stack is clean' must never show together."""
    js = _static("app.js")
    assert re.search(r"const ready = !S\.cardErr &&", js), "the ready line must be dropped while the card service does not answer"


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


async def test_status_relays_only_the_summary_fields_the_page_draws(client, up):
    """LOW-6: a field the ops API adds later (an annotation, a secret, a description) never reaches the browser."""
    up.summary_extra = {"annotations": {"secret": "s3cr3t"}, "description": "owner text", "lockdown": {"locked": False},
                        "errors": {}, "signals": [{"name": "a.up", "label": "A", "value": 1.0, "state": "ok", "unit": "bool",
                                                   "limit": {"op": "==", "value": 1}, "holds": True,
                                                   "query": "up{job=\"x\"}", "note": "hidden"}]}
    body = (await client.get("/api/status")).json()
    assert set(body["summary"]) == {"app", "at", "signals", "switches", "resolved", "errors", "lockdown"}
    assert set(body["summary"]["signals"][0]) == {"name", "label", "value", "state", "unit", "limit", "holds"}
    assert "s3cr3t" not in json.dumps(body)


async def test_status_known_bad_a_summary_that_is_not_an_object_is_relayed_as_it_came(client, up):
    up.down = {"/v1/summary"}
    body = (await client.get("/api/status")).json()
    assert body["summary"] is None and body["errors"]["summary"]


def test_low5_a_closed_row_without_an_outcome_is_not_still_running():
    """An agent whose list row carries only {id, phase: "closed"} (no outcome yet) is not an incident still running."""
    from clockbot.dashboard.app import headline
    quiet = {"signals": []}
    closed = {"id": "inc-20261127-200000-ab12", "phase": "closed"}
    assert headline(quiet, [closed])["quiet"] is True


def test_low5_known_bad_a_row_with_no_outcome_and_an_open_phase_is_still_running():
    from clockbot.dashboard.app import headline
    for phase in ("active", "verifying", None):
        row = {"id": "inc-20261127-200000-ab12", **({"phase": phase} if phase else {})}
        h = headline({"signals": []}, [row])
        assert h["quiet"] is False and "still running" in h["reasons"][0]


async def test_m2_stream_uses_own_client_and_caps_concurrent_streams_at_40():
    import asyncio
    import socket
    import uvicorn

    release = asyncio.Event()

    async def handle_upstream(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            raw = await reader.readuntil(b"\r\n\r\n")
            first_line = raw.split(b"\r\n", 1)[0].decode("ascii", "replace")
            path = first_line.split(" ")[1] if " " in first_line else "/"
            if path == "/v1/stream":
                writer.write(
                    b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nCache-Control: no-cache\r\n\r\n"
                    b"event: hello\ndata: {}\n\n"
                )
                await writer.drain()
                await release.wait()
            elif path == "/v1/incidents":
                body = b'{"mode":"RULES","incidents":[{"id":"inc-20261127-200000-ab12"}]}'
                writer.write(
                    b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                    + f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode("ascii")
                    + body
                )
                await writer.drain()
            else:
                writer.write(b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                await writer.drain()
        except Exception:
            pass
        finally:
            writer.close()

    up_srv = await asyncio.start_server(handle_upstream, "127.0.0.1", 0)
    up_port = up_srv.sockets[0].getsockname()[1]
    base_up = f"http://127.0.0.1:{up_port}"

    app = create_app(ops_url=base_up, agent_url=base_up)
    assert app.state.stream_client is not app.state.client
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    sock.listen(128)
    dash_port = sock.getsockname()[1]

    cfg = uvicorn.Config(app, host="127.0.0.1", port=dash_port, log_level="error")
    server = uvicorn.Server(cfg)
    srv_task = asyncio.create_task(server.serve(sockets=[sock]))
    while not server.started:
        await asyncio.sleep(0.01)

    base = f"http://127.0.0.1:{dash_port}"
    open_ctxs = []
    client = httpx.AsyncClient(limits=httpx.Limits(max_connections=100, max_keepalive_connections=20), timeout=5.0)
    try:
        for _ in range(40):
            ctx = client.stream("GET", f"{base}/api/stream")
            resp = await ctx.__aenter__()
            assert resp.status_code == 200
            it = resp.aiter_text()
            chunk1 = await it.__anext__()
            chunk2 = await it.__anext__()
            assert "retry:" in chunk1 and "event: hello" in chunk2
            open_ctxs.append((ctx, it))

        # 41st stream gets 503 with a plain detail.
        async with client.stream("GET", f"{base}/api/stream") as r41:
            assert r41.status_code == 503
            body41 = json.loads((await r41.aread()).decode("utf-8"))
            assert isinstance(body41.get("detail"), str) and body41["detail"]

        # /api/incidents still answers promptly while 40 streams are open.
        ri = await client.get(f"{base}/api/incidents")
        assert ri.status_code == 200
        assert ri.json()["incidents"][0]["id"] == "inc-20261127-200000-ab12"

        # Closing one stream frees a slot.
        ctx0, it0 = open_ctxs.pop(0)
        await it0.aclose()
        await ctx0.__aexit__(None, None, None)
        for _ in range(20):
            ctx_new = client.stream("GET", f"{base}/api/stream")
            r_new = await ctx_new.__aenter__()
            if r_new.status_code == 200:
                it_new = r_new.aiter_text()
                await it_new.__anext__()
                open_ctxs.append((ctx_new, it_new))
                break
            await ctx_new.__aexit__(None, None, None)
            await asyncio.sleep(0.05)
        else:
            pytest.fail("semaphore slot did not free after closing a stream")
    finally:
        release.set()
        for ctx, it in open_ctxs:
            await it.aclose()
            await ctx.__aexit__(None, None, None)
        await client.aclose()
        server.should_exit = True
        await srv_task
        up_srv.close()
        await up_srv.wait_closed()
