"""The dashboard: one static page plus a thin read-mostly API in front of the ops API and the agent.

It sits on the front network (published on 127.0.0.1:8080 only) and the internal ops network. What it can do:

- read: the shop's health (the ops API's no-key summary), the incidents and their audit events (the agent),
  the pages and pending approvals (the ops API), and the agent's live event stream, relayed as it comes;
- press kill: the ops API's kill switch, which needs no key on purpose (stopping is never locked away);
- pass on an approval decision or an unlock, with the approval token the person types into the page. The
  dashboard holds no token itself, so nothing that can reach it (the agent included) can approve.

It never talks to the fault injector: the page's "Break it" buttons call it from the browser, on the host's
localhost, so the injector stays off the ops network. It holds no agent key, so it cannot run an op.
"""
from __future__ import annotations

import asyncio
import os
import re
from pathlib import Path

import httpx
from fastapi import Body, FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from ..killwait import kill_timeout

STATIC = Path(__file__).parent / "static"
INCIDENT_ID = re.compile(r"^inc-[a-z0-9-]{1,60}$")
APPROVAL_ID = re.compile(r"^ap-[0-9a-f]{8}$")
# Every write route needs this header. A plain cross-site form or image cannot send a custom header, and the
# page never allows cross-origin calls, so another site open in the same browser cannot press anything.
WRITE_HEADER = "x-clockbot"


async def kill_wait(client: httpx.AsyncClient, ops: str) -> float:
    """How long the kill answer can take, from the ops API's own `/v1/state` (see clockbot/killwait.py)."""
    try:
        state = (await client.get(f"{ops}/v1/state", timeout=httpx.Timeout(5.0))).json()
    except (httpx.HTTPError, ValueError):
        state = None
    return kill_timeout(state)


def create_app(http: httpx.AsyncClient | None = None, ops_url: str | None = None, agent_url: str | None = None,
               chaos_url: str | None = None) -> FastAPI:
    ops = (ops_url or os.environ.get("OPS_URL", "http://opsapi:7000")).rstrip("/")
    agent = (agent_url or os.environ.get("AGENT_URL", "http://agent:7100")).rstrip("/")
    chaos = (chaos_url or os.environ.get("CHAOS_PUBLIC_URL", "http://localhost:8090")).rstrip("/")
    client = http or httpx.AsyncClient(timeout=httpx.Timeout(5.0))
    app = FastAPI(title="Clockbot dashboard", docs_url=None, redoc_url=None, openapi_url=None)
    app.mount("/static", StaticFiles(directory=STATIC), name="static")

    async def get(url: str, params: dict | None = None) -> tuple[dict | None, str | None]:
        try:
            r = await client.get(url, params=params)
        except httpx.HTTPError as exc:
            return None, f"{type(exc).__name__}"
        if r.status_code != 200:
            return None, f"status {r.status_code}"
        try:
            return r.json(), None
        except ValueError:
            return None, "not json"

    def need_write_header(request: Request) -> None:
        if request.headers.get(WRITE_HEADER) != "1":
            raise HTTPException(403, "write calls come from the dashboard page only")

    async def relay(r: httpx.Response) -> JSONResponse:
        try:
            body = r.json()
        except ValueError:
            body = {"detail": r.text[:300]}
        return JSONResponse(body, status_code=r.status_code)

    @app.get("/")
    async def index():
        return FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-cache"})

    @app.get("/health")
    async def health():
        return {"ok": True}

    @app.get("/api/config")
    async def config():
        return {"chaos_url": chaos}

    @app.get("/api/status")
    async def status(range_s: int = 0):
        (summary, e1), (approvals, e2), (state, e3), (agent_health, e4), (pages, e5) = await asyncio.gather(
            get(f"{ops}/v1/summary", {"range_s": range_s} if range_s else None),
            get(f"{ops}/v1/approvals"), get(f"{ops}/v1/state"), get(f"{agent}/health"),
            get(f"{ops}/v1/pages"))
        errors = {k: v for k, v in (("summary", e1), ("approvals", e2), ("state", e3), ("agent", e4),
                                    ("pages", e5)) if v}
        return {"summary": summary, "approvals": (approvals or {}).get("pending", []), "state": state,
                "agent": agent_health, "pages": (pages or {}).get("pages", []), "errors": errors}

    @app.get("/api/incidents")
    async def incidents():
        body, err = await get(f"{agent}/v1/incidents")
        if err:
            raise HTTPException(503, f"agent: {err}")
        return body

    @app.get("/api/incidents/{iid}")
    async def incident(iid: str):
        if not INCIDENT_ID.match(iid):
            raise HTTPException(404, "unknown incident")
        try:
            r = await client.get(f"{agent}/v1/incidents/{iid}")
        except httpx.HTTPError as exc:
            raise HTTPException(503, f"agent: {type(exc).__name__}")
        return await relay(r)

    @app.get("/api/stream")
    async def stream():
        async def events():
            yield "retry: 2000\n\n"
            try:
                async with client.stream("GET", f"{agent}/v1/stream", timeout=httpx.Timeout(5.0, read=None)) as r:
                    if r.status_code != 200:
                        yield f"event: agent_down\ndata: {{\"reason\": \"status {r.status_code}\"}}\n\n"
                        return
                    async for chunk in r.aiter_bytes():  # decoded: our own headers go out, not the agent's
                        yield chunk
            except httpx.HTTPError as exc:
                yield f"event: agent_down\ndata: {{\"reason\": \"{type(exc).__name__}\"}}\n\n"

        return StreamingResponse(events(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    @app.post("/api/kill")
    async def kill(request: Request):
        need_write_header(request)
        try:
            wait = await kill_wait(client, ops)
            r = await client.post(f"{ops}/v1/kill", json={"by": "dashboard", "reason": "kill button"},
                                  timeout=httpx.Timeout(wait))
        except httpx.HTTPError as exc:
            raise HTTPException(503, f"ops API: {type(exc).__name__}")
        return await relay(r)

    @app.post("/api/approvals/{aid}/decide")
    async def decide(aid: str, request: Request, body: dict = Body(default_factory=dict),
                     x_approval_token: str = Header(default="")):
        need_write_header(request)
        if not APPROVAL_ID.match(aid):
            raise HTTPException(404, "unknown approval")
        if body.get("decision") not in ("approve", "deny"):
            raise HTTPException(400, "decision must be approve or deny")
        try:
            r = await client.post(f"{ops}/v1/approvals/{aid}/decide", json={"decision": body["decision"], "by": "dashboard"},
                                  headers={"X-Approval-Token": x_approval_token})
        except httpx.HTTPError as exc:
            raise HTTPException(503, f"ops API: {type(exc).__name__}")
        return await relay(r)

    @app.post("/api/unlock")
    async def unlock(request: Request, x_approval_token: str = Header(default="")):
        need_write_header(request)
        try:
            r = await client.post(f"{ops}/v1/unlock", json={"by": "dashboard"},
                                  headers={"X-Approval-Token": x_approval_token})
        except httpx.HTTPError as exc:
            raise HTTPException(503, f"ops API: {type(exc).__name__}")
        return await relay(r)

    return app
