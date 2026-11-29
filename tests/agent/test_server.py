import pytest

from clockbot.agent import server

from .test_incident import VIEW


def test_server_reads_clockbot_mode(monkeypatch, tmp_path):
    monkeypatch.setenv("RUNS_DIR", str(tmp_path))
    monkeypatch.setenv("CLOCKBOT_MODE", "NOOP")
    app = server.create_app(agent_key="k", view=VIEW)
    assert app.state.manager.mode == "NOOP"


def test_server_defaults_to_rules(monkeypatch, tmp_path):
    monkeypatch.setenv("RUNS_DIR", str(tmp_path))
    monkeypatch.delenv("CLOCKBOT_MODE", raising=False)
    assert server.create_app(agent_key="k", view=VIEW).state.manager.mode == "RULES"


def test_server_refuses_a_mode_it_does_not_have(monkeypatch, tmp_path):
    # a LIVE run must never quietly run as RULES under the LIVE label
    monkeypatch.setenv("RUNS_DIR", str(tmp_path))
    monkeypatch.setenv("CLOCKBOT_MODE", "LIVE")
    with pytest.raises(ValueError):
        server.create_app(agent_key="k", view=VIEW)


# ---- the live stream -------------------------------------------------------------------------------
import asyncio
import json

import httpx

from clockbot.agent import incident as incmod

from .test_incident import alert, finish, planted


async def test_a_subscriber_gets_every_audit_event_of_an_incident_in_order(tmp_path):
    clock, ops, m = planted(tmp_path, "RULES")
    sub = m.subscribe()
    [iid] = m.on_alerts([alert("ShopErrorRateHigh")])
    await finish(m)
    got = []
    while not sub.queue.empty():
        got.append(sub.queue.get_nowait())
    assert got and all(g["incident"] == iid for g in got)
    seqs = [g["event"]["seq"] for g in got]
    assert seqs == list(range(len(seqs)))  # from the first event, none missing
    assert got[-1]["event"]["type"] in ("outcome", "anchor_failed", "page") or "outcome" in [g["event"]["type"] for g in got]
    m.unsubscribe(sub)
    m.on_alerts([alert("ShopMemoryHigh", "fp2")])
    await finish(m)
    assert sub.queue.empty()  # gone means gone


async def test_a_reader_that_falls_behind_is_dropped_and_never_stalls_the_incident(tmp_path, monkeypatch):
    monkeypatch.setattr(incmod, "STREAM_QUEUE", 3)
    clock, ops, m = planted(tmp_path, "RULES")
    sub = m.subscribe()
    m.on_alerts([alert("ShopErrorRateHigh")])
    await finish(m)
    assert sub.dropped and sub not in m._subs
    assert ops.ran() == ["switch_back"]  # the incident ran to the end anyway


async def test_the_stream_says_hello_then_tells_a_dropped_reader_to_resync(tmp_path):
    clock, ops, m = planted(tmp_path, "RULES")
    app = server.create_app(manager=m, agent_key="k")
    sub = incmod.Subscriber(asyncio.Queue(), dropped=True)
    m.subscribe = lambda: sub
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://agent") as c:
        r = await c.get("/v1/stream")
    assert r.headers["content-type"].startswith("text/event-stream")
    blocks = [b for b in r.text.split("\n\n") if b.strip()]
    assert blocks[0].startswith("event: hello\ndata: ")
    assert json.loads(blocks[0].split("data: ", 1)[1])["mode"] == "RULES"
    assert blocks[-1].startswith("event: resync")
    assert sub not in m._subs  # unsubscribed when the stream ended


# ---- part 7: the agent starts on the app view, read from the ops API -------------------------------------------
def test_with_no_view_the_start_reads_the_ops_api_and_stops_naming_why_when_it_cannot(monkeypatch, tmp_path):
    monkeypatch.setenv("RUNS_DIR", str(tmp_path))
    monkeypatch.delenv("CLOCKBOT_MODE", raising=False)
    monkeypatch.setenv("OPS_URL", "http://127.0.0.1:9")          # nothing listens there
    monkeypatch.setattr(server, "VIEW_TRIES", 2)
    monkeypatch.setattr(server, "VIEW_WAIT_S", 0.0)
    with pytest.raises(RuntimeError, match=r"/v1/profile.*2 tries"):
        server.create_app(agent_key="k")


def test_a_view_the_agent_cannot_use_stops_the_start_at_once(monkeypatch):
    import httpx

    calls = []

    def handler(request):
        calls.append(request.url.path)
        return httpx.Response(200, json={"sha256": "x"})          # a view with nothing in it
    real = httpx.AsyncClient
    monkeypatch.setattr(server.httpx, "AsyncClient", lambda: real(transport=httpx.MockTransport(handler)))
    with pytest.raises(RuntimeError, match="not usable"):
        server.fetch_view("http://opsapi", "k", tries=5, wait_s=0.0)
    assert calls == ["/v1/profile"]                                 # asked once: asking again gives the same answer


def test_the_start_takes_the_view_the_ops_api_answers(monkeypatch):
    import httpx

    def handler(request):
        assert request.headers["X-Agent-Key"] == "k"
        return httpx.Response(200, json=VIEW.data)
    real = httpx.AsyncClient
    monkeypatch.setattr(server.httpx, "AsyncClient", lambda: real(transport=httpx.MockTransport(handler)))
    assert server.fetch_view("http://opsapi", "k", tries=1).sha256 == VIEW.sha256
