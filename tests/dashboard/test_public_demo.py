"""Public demo mode in the dashboard: PUBLIC_DEMO=1 flag, 403s on writes, and page banner/control hiding."""
from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from clockbot.dashboard.app import create_app

from .test_dashboard import AGENT, OPS, Upstream, W

STATIC = Path(__file__).resolve().parents[2] / "clockbot" / "dashboard" / "static"


def _client(up: Upstream, **kw):
    app = create_app(http=httpx.AsyncClient(transport=httpx.MockTransport(up.handle)), ops_url=OPS, agent_url=AGENT, **kw)
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://dash")


async def test_public_demo_unset_leaves_config_and_writes_unchanged(monkeypatch):
    monkeypatch.delenv("PUBLIC_DEMO", raising=False)
    up = Upstream()
    c = _client(up)
    cfg = (await c.get("/api/config")).json()
    assert "public_demo" not in cfg
    assert (await c.post("/api/kill", headers=W)).status_code == 200
    assert (await c.post("/api/approvals/ap-0123abcd/decide", json={"decision": "approve"},
                          headers={**W, "x-approval-token": "right"})).status_code == 200
    assert (await c.post("/api/unlock", headers={**W, "x-approval-token": "right"})).status_code == 200
    assert len(up.calls) > 0


async def test_public_demo_env_sets_flag_and_blocks_all_three_writes(monkeypatch):
    monkeypatch.setenv("PUBLIC_DEMO", "1")
    up = Upstream()
    c = _client(up)
    cfg = (await c.get("/api/config")).json()
    assert cfg["public_demo"] is True
    up.calls.clear()

    for route, kw in (
        ("/api/kill", {"headers": W}),
        ("/api/approvals/ap-0123abcd/decide", {"json": {"decision": "approve"}, "headers": {**W, "x-approval-token": "right"}}),
        ("/api/unlock", {"headers": {**W, "x-approval-token": "right"}}),
    ):
        r = await c.post(route, **kw)
        assert r.status_code == 403
        body = r.json()
        assert isinstance(body.get("detail"), str) and body["detail"]
    assert up.calls == []  # none of the blocked writes reached opsapi or agent


async def test_public_demo_reads_still_work(monkeypatch):
    monkeypatch.setenv("PUBLIC_DEMO", "1")
    up = Upstream()
    c = _client(up)
    assert (await c.get("/health")).status_code == 200
    assert (await c.get("/api/status")).status_code == 200
    assert (await c.get("/api/incidents")).status_code == 200
    assert (await c.get("/api/stream")).status_code == 200


def test_public_demo_static_banner_and_control_hiding():
    js = (STATIC / "app.js").read_text(encoding="utf-8")
    css = (STATIC / "style.css").read_text(encoding="utf-8")
    want = "Public demo: press Break it and watch Clockbot work. The kill switch and approvals are off here; the video shows them."
    assert want in js
    assert ".killbox" in js and ".lock-form" in js and ".ap-token" in js
    assert ".public-banner" in css and "body.is-public" in css
