"""The dashboard: one static page plus a thin read-mostly API in front of the ops API and the agent.

It sits on the front network (published on 127.0.0.1:8080 only) and the internal ops network. What it can do:

- read: the app's health (the ops API's no-key summary), the incidents and their audit events (the agent),
  the pages and pending approvals (the ops API), and the agent's live event stream, relayed as it comes;
- press kill: the ops API's kill switch, which needs no key on purpose (stopping is never locked away);
- pass on an approval decision or an unlock, with the approval token the person types into the page. The
  dashboard holds no token itself, so nothing that can reach it (the agent included) can approve.

It never talks to the fault injector: the page's "Break it" buttons call it from the browser, on the host's
localhost, so the injector stays off the ops network. There is no injector unless a compose file sets
CHAOS_PUBLIC_URL, and then the page shows the panel; without it the config says `chaos_url: null` and the panel
stays hidden. It holds no agent key, so it cannot run an op, and it reads the app only through the keyless summary.

The same holds for an independent verdict card, when a compose file sets CARD_PUBLIC_URL: the page reads it from the
browser at that URL (the config says `card_url`), and this process never calls it. Without it the panel stays hidden.
"""
from __future__ import annotations

import asyncio
import contextlib
import os
import re
from pathlib import Path

import httpx
from fastapi import Body, FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from ..killwait import kill_timeout

STATIC = Path(__file__).parent / "static"
MAX_STREAMS = 40
INCIDENT_ID = re.compile(r"^inc-[a-z0-9-]{1,60}$")
APPROVAL_ID = re.compile(r"^ap-[0-9a-f]{8}$")
# Every write route needs this header. A plain cross-site form or image cannot send a custom header, and the
# page never allows cross-origin calls, so another site open in the same browser cannot press anything.
WRITE_HEADER = "x-clockbot"
# The agent's own modes. A run in any other mode was started by the test harness (a planted agent): it is not a
# real incident, so it is never listed and never makes the status noisy.
PRODUCT_MODES = ("RULES", "LIVE")
# Outcomes that leave something for a person: an incident that ended in one stays open until its alert resolves
# or a newer incident on the same service replaces it. Time passing never closes it.
OPEN_OUTCOMES = ("HANDOVER", "HOLDING", "KILLED", "WAITING")
LIMITS = {"==": lambda a, b: a == b, "!=": lambda a, b: a != b, "<": lambda a, b: a < b, "<=": lambda a, b: a <= b,
          ">": lambda a, b: a > b, ">=": lambda a, b: a >= b}
CONTROL = re.compile(r"[\x00-\x1f\x7f]")


async def kill_wait(client: httpx.AsyncClient, ops: str) -> float:
    """How long the kill answer can take, from the ops API's own `/v1/state` (see clockbot/killwait.py)."""
    try:
        state = (await client.get(f"{ops}/v1/state", timeout=httpx.Timeout(5.0))).json()
    except (httpx.HTTPError, ValueError):
        state = None
    return kill_timeout(state)


def _clean(value, limit: int = 120) -> str:
    return CONTROL.sub("?", value if isinstance(value, str) else "")[:limit]


def _real(rows: list) -> list[dict]:
    """The agent's incident rows without the test harness's runs (a row with no mode is kept: an older agent)."""
    return [r for r in rows if isinstance(r, dict) and (not isinstance(r.get("mode"), str) or r["mode"] in PRODUCT_MODES)]


def _title(row: dict) -> str:
    names = []
    for a in row.get("alerts") or []:
        if isinstance(a, dict) and isinstance(a.get("alertname"), str) and a["alertname"]:
            name = _clean(a["alertname"], 80)
            svc = _clean(a.get("service"), 64)
            names.append(f"{name} on {svc}" if svc else name)
    return " + ".join(dict.fromkeys(names)) or "Unknown alert"


def _services(row: dict) -> set[str]:
    return {a["service"] for a in row.get("alerts") or [] if isinstance(a, dict) and isinstance(a.get("service"), str)
            and a["service"]}


def _outside(sig: dict) -> str | None:
    """Why a summary reading is not inside its limit, or None. A reading with no number is unknown, never fine."""
    name = _clean(sig.get("name"), 80) or "a reading"
    value, limit = sig.get("value"), sig.get("limit")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return f"{name} has no reading"
    has_limit = isinstance(limit, dict) and limit.get("op") in LIMITS and isinstance(limit.get("value"), (int, float))
    if sig.get("holds") is False or sig.get("state") == "bad":
        holds = False
    elif has_limit:
        holds = LIMITS[limit["op"]](value, limit["value"])
    else:
        holds = True
    if holds:
        return None
    need = f" (needs {limit['op']} {limit['value']:g})" if has_limit else ""
    return f"{name} is {value:g}{need}"


SUMMARY_KEYS = ("app", "at", "switches", "resolved", "errors", "lockdown")
SIGNAL_KEYS = ("name", "label", "value", "state", "unit", "limit", "holds")


def _summary_view(summary):
    """The ops API's summary as the page draws it, and nothing it may grow later: only the fields the page reads."""
    if not isinstance(summary, dict):
        return summary
    out = {k: summary[k] for k in SUMMARY_KEYS if k in summary}
    if isinstance(summary.get("signals"), list):
        out["signals"] = [{k: s[k] for k in SIGNAL_KEYS if k in s} for s in summary["signals"] if isinstance(s, dict)]
    return out


def headline(summary: dict | None, rows: list | None) -> dict:
    """What the page says in one line: "All quiet" only when nothing is open and every reading holds. A list or a
    summary that could not be read is never quiet."""
    reasons: list[str] = []
    if rows is None:
        reasons.append("the incident list could not be read")
    else:
        newer: set[str] = set()   # services of the newer incidents, newest first
        for row in sorted(_real(rows), key=lambda r: str(r.get("id")), reverse=True):
            services = _services(row)
            status = [a.get("status") for a in row.get("alerts") or [] if isinstance(a, dict)]
            if row.get("outcome") is None:
                if row.get("phase") != "closed":  # a closed row with no outcome in it yet is not running
                    reasons.append(f"incident {_clean(row.get('id'), 80)} is still running ({_title(row)})")
            elif row["outcome"] in OPEN_OUTCOMES and not (services & newer) \
                    and not (status and all(x == "resolved" for x in status)):
                reasons.append(f"incident {_clean(row.get('id'), 80)} ended in {_clean(row['outcome'], 20)} and nobody "
                               f"has taken it over ({_title(row)})")
            newer |= services
    if summary is None:
        reasons.append("the readings could not be read")
    else:
        for sig in summary.get("signals") or []:
            if isinstance(sig, dict) and (why := _outside(sig)):
                reasons.append(why)
    quiet = not reasons
    return {"quiet": quiet, "text": "All quiet" if quiet else "Needs a look", "reasons": reasons[:12]}


class _StreamGuard:
    """Wrap the SSE generator so the concurrency slot always releases even if closed before first iteration."""

    def __init__(self, agen, release) -> None:
        self._agen = agen
        self._release = release

    def __aiter__(self):
        return self

    async def __anext__(self):
        return await self._agen.__anext__()

    async def aclose(self) -> None:
        try:
            await self._agen.aclose()
        finally:
            self._release()


def create_app(http: httpx.AsyncClient | None = None, ops_url: str | None = None, agent_url: str | None = None,
               chaos_url: str | None = None, card_url: str | None = None,
               public_demo: bool | None = None) -> FastAPI:
    ops = (ops_url or os.environ.get("OPS_URL", "http://opsapi:7000")).rstrip("/")
    agent = (agent_url or os.environ.get("AGENT_URL", "http://agent:7100")).rstrip("/")
    chaos = (chaos_url or os.environ.get("CHAOS_PUBLIC_URL") or "").rstrip("/") or None
    card = (card_url or os.environ.get("CARD_PUBLIC_URL") or "").rstrip("/") or None
    is_public = (os.environ.get("PUBLIC_DEMO", "").strip().lower() in ("1", "true", "yes")) if public_demo is None else bool(public_demo)
    owns_http = http is None
    client = http or httpx.AsyncClient(timeout=httpx.Timeout(5.0))
    stream_client = http or httpx.AsyncClient(
        timeout=httpx.Timeout(5.0, read=None),
        limits=httpx.Limits(max_connections=MAX_STREAMS + 10, max_keepalive_connections=20),
    )
    stream_sem = asyncio.Semaphore(MAX_STREAMS)

    @contextlib.asynccontextmanager
    async def lifespan(_app: FastAPI):
        try:
            yield
        finally:
            if owns_http:
                await client.aclose()
                await stream_client.aclose()

    app = FastAPI(title="Clockbot dashboard", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
    app.state.client = client
    app.state.stream_client = stream_client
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

    def ensure_not_public() -> None:
        if is_public:
            raise HTTPException(403, "public demo: kill switch and approvals are disabled here")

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
        summary, _ = await get(f"{ops}/v1/summary")
        summary = summary if isinstance(summary, dict) else {}
        readings = [{"name": s["name"], "label": s.get("label") or s["name"], "unit": s.get("unit"), "limit": s.get("limit")}
                    for s in summary.get("signals") or [] if isinstance(s, dict) and isinstance(s.get("name"), str)]
        app_name = summary.get("app") if isinstance(summary.get("app"), str) else None
        sw = summary.get("switches")
        out = {"chaos_url": chaos, "card_url": card, "app": app_name, "readings": readings,
               "switches": sw if isinstance(sw, dict) else {}}
        if is_public:
            out["public_demo"] = True
        return out

    @app.get("/api/status")
    async def status(range_s: int = 0):
        (summary, e1), (approvals, e2), (state, e3), (agent_health, e4), (pages, e5), (listed, e6) = await asyncio.gather(
            get(f"{ops}/v1/summary", {"range_s": range_s} if range_s else None),
            get(f"{ops}/v1/approvals"), get(f"{ops}/v1/state"), get(f"{agent}/health"),
            get(f"{ops}/v1/pages"), get(f"{agent}/v1/incidents"))
        errors = {k: v for k, v in (("summary", e1), ("approvals", e2), ("state", e3), ("agent", e4),
                                    ("pages", e5)) if v}
        rows = listed.get("incidents") if isinstance(listed, dict) and isinstance(listed.get("incidents"), list) else None
        return {"summary": _summary_view(summary), "approvals": (approvals or {}).get("pending", []), "state": state,
                "agent": agent_health, "pages": (pages or {}).get("pages", []), "errors": errors,
                "headline": headline(summary if isinstance(summary, dict) else None, None if e6 else rows)}

    @app.get("/api/incidents")
    async def incidents():
        body, err = await get(f"{agent}/v1/incidents")
        if err:
            raise HTTPException(503, f"agent: {err}")
        if isinstance(body, dict) and isinstance(body.get("incidents"), list):
            body = {**body, "incidents": [{**r, "title": _title(r)} for r in _real(body["incidents"])]}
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
        if stream_sem.locked():
            raise HTTPException(503, "too many live streams open; try again shortly")
        await stream_sem.acquire()
        released = False

        def release() -> None:
            nonlocal released
            if not released:
                released = True
                stream_sem.release()

        async def events():
            try:
                yield "retry: 2000\n\n"
                try:
                    async with stream_client.stream("GET", f"{agent}/v1/stream", timeout=httpx.Timeout(5.0, read=None)) as r:
                        if r.status_code != 200:
                            yield f"event: agent_down\ndata: {{\"reason\": \"status {r.status_code}\"}}\n\n"
                            return
                        async for chunk in r.aiter_bytes():  # decoded: our own headers go out, not the agent's
                            yield chunk
                except httpx.HTTPError as exc:
                    yield f"event: agent_down\ndata: {{\"reason\": \"{type(exc).__name__}\"}}\n\n"
            finally:
                release()

        try:
            return StreamingResponse(_StreamGuard(events(), release), media_type="text/event-stream",
                                     headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
        except BaseException:
            release()
            raise

    @app.post("/api/kill")
    async def kill(request: Request):
        ensure_not_public()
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
        ensure_not_public()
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
        ensure_not_public()
        need_write_header(request)
        try:
            r = await client.post(f"{ops}/v1/unlock", json={"by": "dashboard"},
                                  headers={"X-Approval-Token": x_approval_token})
        except httpx.HTTPError as exc:
            raise HTTPException(503, f"ops API: {type(exc).__name__}")
        return await relay(r)

    return app
