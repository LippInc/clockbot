import pytest

from clockbot.agent import server


def test_server_reads_clockbot_mode(monkeypatch, tmp_path):
    monkeypatch.setenv("RUNS_DIR", str(tmp_path))
    monkeypatch.setenv("CLOCKBOT_MODE", "NOOP")
    app = server.create_app(agent_key="k")
    assert app.state.manager.mode == "NOOP"


def test_server_defaults_to_rules(monkeypatch, tmp_path):
    monkeypatch.setenv("RUNS_DIR", str(tmp_path))
    monkeypatch.delenv("CLOCKBOT_MODE", raising=False)
    assert server.create_app(agent_key="k").state.manager.mode == "RULES"


def test_server_refuses_a_mode_it_does_not_have(monkeypatch, tmp_path):
    # a LIVE run must never quietly run as RULES under the LIVE label
    monkeypatch.setenv("RUNS_DIR", str(tmp_path))
    monkeypatch.setenv("CLOCKBOT_MODE", "LIVE")
    with pytest.raises(ValueError):
        server.create_app(agent_key="k")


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
