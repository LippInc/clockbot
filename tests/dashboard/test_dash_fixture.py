"""Checks that tools/dash_fixture.py returns the JSON shapes clockbot/dashboard/app.py reads in all three states."""
from __future__ import annotations

import httpx
import pytest

from clockbot.dashboard.app import create_app
from tools.dash_fixture import STATES, build_fixture_data

OPS = "http://127.0.0.1:8766"
AGENT = "http://127.0.0.1:8767"


def _mock_transport(data: dict) -> httpx.MockTransport:
    def handle(req: httpx.Request) -> httpx.Response:
        path = req.url.path
        host_port = (req.url.host, req.url.port)
        if host_port == ("127.0.0.1", 8766):
            if path in data["ops"]:
                return httpx.Response(200, json=data["ops"][path])
        if host_port == ("127.0.0.1", 8767):
            if path in ("/health", "/v1/incidents"):
                return httpx.Response(200, json=data["agent"][path])
            if path.startswith("/v1/incidents/"):
                iid = path[len("/v1/incidents/"):]
                if iid in data["agent"]["details"]:
                    return httpx.Response(200, json=data["agent"]["details"][iid])
            if path == "/v1/stream":
                return httpx.Response(200, content=b"event: hello\ndata: {\"mode\":\"LIVE\",\"incidents\":[]}\n\n",
                                      headers={"content-type": "text/event-stream"})
        return httpx.Response(404, json={"detail": "no such route"})

    return httpx.MockTransport(handle)


@pytest.mark.parametrize("state", STATES)
async def test_fixture_shapes_match_dashboard_api(state: str):
    data = build_fixture_data(state, now=1795846400.0)
    app = create_app(http=httpx.AsyncClient(transport=_mock_transport(data)), ops_url=OPS, agent_url=AGENT)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://dash") as client:
        cfg = (await client.get("/api/config")).json()
        assert cfg["app"] == "shop"
        assert [r["name"] for r in cfg["readings"]] == [
            "client.success_ratio", "client.checkout_p95_s", "shop-blue.up", "shop-green.up", "payments.up"
        ]

        status = (await client.get("/api/status")).json()
        assert status["errors"] == {}
        assert status["summary"]["app"] == "shop"
        assert len(status["summary"]["signals"]) == 5
        assert status["agent"]["mode"] == "LIVE"
        assert status["state"]["lockdown"] == {"locked": False}
        assert isinstance(status["approvals"], list)
        assert isinstance(status["pages"], list) and len(status["pages"]) == 1
        assert status["headline"]["quiet"] is (state != "incident")

        incidents = (await client.get("/api/incidents")).json()["incidents"]
        assert len(incidents) >= 3
        first = incidents[0]
        detail = (await client.get(f"/api/incidents/{first['id']}")).json()
        assert detail["chain_ok"] is True and len(detail["events"]) > 0
        if state == "incident":
            assert first["outcome"] is None and first["phase"] != "closed"
            hypos = [e for e in detail["events"] if e["type"] == "hypothesis"]
            ruled_out = [e for e in hypos if e["data"].get("label") == "RULED OUT"]
            ops_done = [e for e in detail["events"] if e["type"] == "op_result" and e["data"].get("status") == "done"]
            assert len(hypos) >= 4 and len(ruled_out) >= 3 and len(ops_done) >= 1
        elif state == "resolved":
            assert first["outcome"] == "RESOLVED" and first["phase"] == "closed"
            assert detail["report"] is not None
