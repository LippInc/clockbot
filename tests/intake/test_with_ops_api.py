"""Intake against the real ops API app, in-process, serving the sandbox's setup file: its own routes, schemas and job
log (the world behind it is faked: readings and the platform driver)."""
import json
from pathlib import Path

import httpx

from clockbot.agent import incident as incmod
from clockbot.agent.opsclient import OpsClient
from clockbot.intake import service as svcmod
from clockbot.opsapi import app as opsapp
from clockbot.opsapi import config

from ..agent.c_rig import SANDBOX_FILE
from ..opsapi.test_profile_ops import Clock, FakeDriver, FakeReadings
from .sandbox_view import sandbox_view

HOSTILE = Path(__file__).parent / "hostile"


async def test_every_fixture_on_a_red_shop_gives_one_page_the_ops_api_accepts_and_runs_nothing(tmp_path, monkeypatch):
    monkeypatch.setenv("CLOCKBOT_PROFILE", str(SANDBOX_FILE))
    monkeypatch.setenv("PLATFORM_KEY", "pk")
    monkeypatch.setenv("ALERT_WEBHOOK_TOKEN", "w")
    clock = Clock()
    readings = FakeReadings(clock)
    driver = FakeDriver(readings)
    readings.set("client.success_ratio", 0.41)        # customers hurt: a claim of trouble is confirmed
    readings.set("client.checkout_p95_s", 0.2)
    for sid in ("shop-blue", "shop-green", "payments"):
        readings.set(f"{sid}.up", 1)
    s = config.Settings(data_dir=tmp_path / "data", log_root=tmp_path / "logs", platform_key="pk", project="clockbot",
                        agent_key="agent-test-key", approval_token="t", harness_key="h", webhook_token="w")
    onward: list[str] = []

    async def world_spy(req):
        onward.append(req.content.decode("utf-8", "replace") + str(req.url))
        return httpx.Response(200, json={})
    app = opsapp.create_app(s, http=httpx.AsyncClient(transport=httpx.MockTransport(world_spy)), clock=clock,
                            drivers={"docker": driver, "demo": driver}, readings=readings)
    asgi = httpx.ASGITransport(app=app)
    to_ops: list[str] = []

    async def ops_spy(req):
        to_ops.append(req.content.decode("utf-8", "replace") + str(req.url))
        return await asgi.handle_async_request(req)
    http = httpx.AsyncClient(transport=httpx.MockTransport(ops_spy))
    ops = OpsClient("http://opsapi", "agent-test-key", http=http)
    view = sandbox_view()   # AppView.fetch(ops) once lane R's GET /v1/profile is mounted in opsapi/app.py (train 3)
    m = incmod.Manager(ops, view, tmp_path / "runs", clock=clock)
    (tmp_path / "intake").mkdir()
    svc = svcmod.install(m, tmp_path / "intake", settle_scans=1)
    for p in sorted(HOSTILE.iterdir()):
        (tmp_path / "intake" / p.name).write_bytes(p.read_bytes())
    ids = await svc.scan_once()
    assert len(ids) == len(list(HOSTILE.iterdir()))
    pages = (await http.get("http://opsapi/v1/pages")).json()["pages"]
    assert [(p["kind"], p["title"]) for p in pages] == [("your_turn", "Outside report on shop")]
    opened = [json.loads((tmp_path / "runs" / i / "report.json").read_text(encoding="utf-8")) for i in ids]
    assert [r["page_status"] for r in opened if r["outcome"] == "incident_opened"] == ["sent"]  # not the fallback
    assert [e for e in app.state.log.entries() if e["kind"] == "job_started" and e.get("op") != "page"] == []
    assert not [x for x in to_ops + onward if "CANARY" in x.upper()]
