"""The agent's own small HTTP service, on the internal ops network only.

- POST /intake/alerts: the ops API forwards the Alertmanager alerts whose state changed.
- POST /control/kill: the ops API pushes a kill here after it has locked itself. Answered at once; the
  incidents are cancelled and closed in the background, so a slow close never delays the ops API.
- POST /control/reset: the evaluation harness, through the ops API, between runs.
- GET /v1/incidents, /v1/incidents/{id}: what the dashboard and the CLI read.
- GET /v1/stream: every audit event as it is written (server-sent events), for the dashboard's live view.

Every write route needs the agent key (only the ops API holds it besides the agent).
"""
from __future__ import annotations

import asyncio
import hmac
import json
import os
from pathlib import Path

from fastapi import Body, Depends, FastAPI, Header, HTTPException
from fastapi.responses import StreamingResponse

from ..intake.service import install as install_intake
from ..runbooks import load_runbooks
from .audit import read_events, verify
from .incident import LIVE, Limits, Manager, resolve_mode
from .model import Caps, ModelGateway
from .opsclient import OpsClient


STREAM_PING_S = 15.0


def _sse(event: str, data: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(data, separators=(',', ':'))}\n\n"


def _same(a: str, b: str) -> bool:
    return bool(b) and hmac.compare_digest(a.encode(), b.encode())


def create_app(manager: Manager | None = None, agent_key: str | None = None) -> FastAPI:
    key = agent_key if agent_key is not None else os.environ.get("AGENT_KEY", "")
    if manager is None:
        runs = Path(os.environ.get("RUNS_DIR", "/data/runs"))
        ops = OpsClient(os.environ.get("OPS_URL", "http://opsapi:7000"), key)
        books = load_runbooks(os.environ.get("RUNBOOK_DIR") or None)
        api_key = os.environ.get("ANTHROPIC_API_KEY", "")
        mode = resolve_mode(os.environ)  # an unknown mode stops the start, never falls back
        caps = Caps.from_env(os.environ)  # a cap typed wrong stops the start
        model = ModelGateway.from_key(api_key, runs, caps=caps) if mode == LIVE and api_key else None
        manager = Manager(ops, books, runs, limits=Limits.from_env(os.environ), secrets=tuple(v for v in (key, api_key) if v),
                          mode=mode, model=model)  # LIVE without a key stops the start too
    app = FastAPI(title="Clockbot agent", docs_url=None, redoc_url=None, openapi_url=None)
    app.state.manager = manager
    # The outbound guard goes on the ops client; the intake folder is watched when INTAKE_DIR is set.
    app.state.intake = intake = install_intake(manager, os.environ.get("INTAKE_DIR") or None)
    background: set[asyncio.Task] = set()

    def spawn(coro) -> None:
        t = asyncio.get_running_loop().create_task(coro)
        background.add(t)
        t.add_done_callback(background.discard)

    def agent_key(x_agent_key: str = Header(default="")) -> None:
        if not _same(x_agent_key, key):
            raise HTTPException(401, "agent key required")

    @app.on_event("startup")
    async def startup() -> None:
        spawn(manager.recover())
        if intake.watching:
            spawn(intake.run())

    @app.get("/health")
    async def health():
        return {"ok": True, "mode": manager.mode}

    @app.post("/intake/alerts", dependencies=[Depends(agent_key)])
    async def intake_alerts(body: dict = Body(default_factory=dict)):
        alerts = body.get("alerts")
        if not isinstance(alerts, list):
            raise HTTPException(400, "alerts must be a list")
        return {"incidents": manager.on_alerts(alerts[:50])}

    @app.post("/control/kill", dependencies=[Depends(agent_key)])
    async def control_kill(body: dict = Body(default_factory=dict)):
        by = str(body.get("by") or "kill switch")[:40]
        at = body.get("at") if isinstance(body.get("at"), (int, float)) else None
        spawn(manager.kill(by, at))
        return {"ok": True}

    @app.post("/control/reset", dependencies=[Depends(agent_key)])
    async def control_reset(body: dict = Body(default_factory=dict)):
        epoch = str(body.get("epoch") or "")[:64]
        stopped = await manager.reset(epoch)
        return {"ok": True, "epoch": epoch, "stopped": stopped}

    @app.get("/v1/stream")
    async def stream():
        sub = manager.subscribe()

        async def events():
            try:
                yield _sse("hello", {"mode": manager.mode,
                                     "incidents": [i.summary() for i in manager.incidents.values()]})
                while True:
                    if sub.dropped:  # it fell behind; the client reconnects and re-reads the incidents
                        yield _sse("resync", {"reason": "the reader fell behind"})
                        return
                    try:
                        item = await asyncio.wait_for(sub.queue.get(), STREAM_PING_S)
                    except asyncio.TimeoutError:
                        yield ": ping\n\n"
                        continue
                    yield _sse("audit", item)
            finally:
                manager.unsubscribe(sub)

        return StreamingResponse(events(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    @app.get("/v1/incidents")
    async def incidents():
        live = {i.id: i.summary() for i in manager.incidents.values()}
        rows = []
        if manager.runs_dir.exists():
            for folder in sorted(manager.runs_dir.glob("inc-*"), reverse=True)[:100]:
                rows.append(live.get(folder.name) or {"id": folder.name, "phase": "closed"})
        return {"mode": manager.mode, "incidents": rows}

    @app.get("/v1/incidents/{iid}")
    async def incident(iid: str):
        if not iid.startswith("inc-") or "/" in iid or "\\" in iid or ".." in iid:
            raise HTTPException(404, "unknown incident")
        folder = manager.runs_dir / iid
        path = folder / "audit.jsonl"
        if not path.exists():
            raise HTTPException(404, "unknown incident")
        report = folder / "report.json"
        chain = verify(path)
        events = chain.events  # the lines up to the first bad one; a broken chain is shown, never a 500
        return {"id": iid, "chain_ok": chain.ok, "chain_reason": chain.reason, "events": events,
                "report": json.loads(report.read_text(encoding="utf-8")) if report.exists() else None}

    return app
