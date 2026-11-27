"""Platform service: traffic proxy on 8080, admin app with the deploy ledger on 8081."""

import json
import logging
import os
import re
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response
from prometheus_client import CONTENT_TYPE_LATEST, CollectorRegistry, Counter, Gauge
from prometheus_client import generate_latest

log = logging.getLogger("platform")

DEFAULT_FLAGS = {"log_level": "info", "degraded_mode": "off", "recommendations": "on"}
FLAG_CHOICES = {
    "log_level": {"debug", "info", "warning"},
    "degraded_mode": {"on", "off"},
    "recommendations": {"on", "off"},
}
HOP_BY_HOP = {"host", "content-length", "connection", "keep-alive", "transfer-encoding", "upgrade", "content-encoding"}
ACTOR_RE = re.compile(r"^[a-z0-9:_-]{1,40}$")
PROXY_METHODS = ["GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS"]
STATE_FILE = "platform.json"


def parse_pairs(raw: str) -> dict[str, str]:
    """Parse "clockbot=k1,chaos=k2" or "blue=v1,green=v2" into a name to value dict."""
    out: dict[str, str] = {}
    for part in raw.split(","):
        part = part.strip()
        if part and "=" in part:
            name, value = part.split("=", 1)
            out[name.strip()] = value.strip()
    return out


class Settings:
    def __init__(self, env: dict[str, str] | None = None) -> None:
        env = os.environ if env is None else env
        self.keys: dict[str, str] = {v: k for k, v in parse_pairs(env.get("PLATFORM_KEYS", "")).items()}
        self.colors: dict[str, str] = parse_pairs(env.get("COLORS", "blue=v1,green=v2"))
        self.data_dir = Path(env.get("DATA_DIR", "/data"))
        self.upstream_template = env.get("UPSTREAM_TEMPLATE", "http://shop-{color}:8000")


class ApiError(Exception):
    def __init__(self, status: int, message: str) -> None:
        self.status = status
        self.message = message


def install_error_handler(app: FastAPI) -> None:
    @app.exception_handler(ApiError)
    async def handle_api_error(request: Request, exc: ApiError) -> JSONResponse:
        return JSONResponse({"error": exc.message}, status_code=exc.status)


class State:
    def __init__(self, colors: dict[str, str], clock: Callable[[], float]) -> None:
        self.colors = colors
        self.clock = clock
        self.active_color = "blue"
        self.since = clock()
        self.flags = dict(DEFAULT_FLAGS)
        self.ledger: list[dict[str, Any]] = []
        self.idem: dict[str, dict[str, Any]] = {}

    def load(self, path: Path) -> bool:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                raise ValueError("state file must be a JSON object")
            ledger = data.get("ledger", [])
            idem = data.get("idem", {})
            flags = data.get("flags") or dict(DEFAULT_FLAGS)
            if not isinstance(ledger, list) or not isinstance(idem, dict) or not isinstance(flags, dict):
                raise ValueError("ledger, idem and flags have the wrong types")
        except (ValueError, OSError) as exc:
            log.warning("state file %s unreadable, using defaults: %s", path, exc)
            return False
        self.active_color = str(data.get("active_color") or "blue")
        self.since = data.get("since", self.since)
        self.flags = flags
        self.ledger = ledger
        self.idem = idem
        return True

    def save(self, path: Path) -> None:
        data = {
            "active_color": self.active_color,
            "since": self.since,
            "flags": self.flags,
            "ledger": self.ledger,
            "idem": self.idem,
        }
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(data), encoding="utf-8")
        os.replace(tmp, path)

    def record(self, actor: str, kind: str, **fields: Any) -> dict[str, Any]:
        entry = {
            "id": self.ledger[-1]["id"] + 1 if self.ledger else 1,
            "ts": self.clock(),
            "actor": actor,
            "kind": kind,
            **fields,
        }
        self.ledger.append(entry)
        return entry


async def read_json(request: Request) -> dict[str, Any]:
    try:
        data = await request.json()
    except ValueError:
        raise ApiError(400, "body must be JSON")
    if not isinstance(data, dict):
        raise ApiError(400, "body must be a JSON object")
    return data


def require_key(settings: Settings, request: Request, allowed: set[str]) -> str:
    key = request.headers.get("x-platform-key", "")
    role = settings.keys.get(key)
    if not key or role is None:
        raise ApiError(401, "missing or unknown platform key")
    if role not in allowed:
        raise ApiError(403, "key not allowed for this route")
    return role


def resolve_actor(settings: Settings, request: Request, role: str) -> str:
    if role == "clockbot":
        return "clockbot"
    actor = request.headers.get("x-actor") or "deploy-bot"
    if actor.lower() == "clockbot":
        raise ApiError(400, "actor clockbot is reserved")
    if not ACTOR_RE.match(actor):
        raise ApiError(400, "invalid actor name")
    return actor


def body_digest(body: dict[str, Any]) -> str:
    return json.dumps(body, sort_keys=True)


def idem_lookup(state: State, route: str, key: str | None, body: dict[str, Any]) -> dict[str, Any] | None:
    if key is None:
        return None
    stored = state.idem.get(key)
    if stored is None:
        return None
    if stored["route"] != route or stored["digest"] != body_digest(body):
        raise ApiError(409, "idempotency key already used for a different request")
    return stored


def idem_store(
    state: State, route: str, key: str, body: dict[str, Any], status: int, payload: dict[str, Any]
) -> None:
    state.idem[key] = {"route": route, "digest": body_digest(body), "status": status, "payload": payload}


def create_apps(
    settings: Settings | None = None,
    http: httpx.AsyncClient | None = None,
    clock: Callable[[], float] = time.time,
) -> tuple[FastAPI, FastAPI]:
    settings = settings or Settings()
    state = State(settings.colors, clock)
    state_path = settings.data_dir / STATE_FILE
    state.load(state_path)
    client = http or httpx.AsyncClient(timeout=httpx.Timeout(10.0))

    registry = CollectorRegistry()
    requests_total = Counter(
        "platform_requests_total", "Proxied requests by color and status", ["color", "status"], registry=registry
    )
    active_color = Gauge(
        "platform_active_color", "1 when this color receives traffic", ["color"], registry=registry
    )

    def sync_gauge() -> None:
        for color in state.colors:
            active_color.labels(color=color).set(1 if color == state.active_color else 0)

    sync_gauge()

    proxy_app = FastAPI()
    admin_app = FastAPI()
    install_error_handler(proxy_app)
    install_error_handler(admin_app)

    @proxy_app.api_route("/{path:path}", methods=PROXY_METHODS)
    @proxy_app.api_route("/", methods=PROXY_METHODS)
    async def forward(request: Request, path: str = "") -> Response:
        color = state.active_color
        headers = {k: v for k, v in request.headers.items() if k.lower() not in HOP_BY_HOP}
        body = await request.body()
        base = settings.upstream_template.format(color=color).rstrip("/")
        url = f"{base}/{path}"
        if request.url.query:
            url = f"{url}?{request.url.query}"
        try:
            upstream = await client.request(request.method, url, headers=headers, content=body)
        except httpx.TransportError as exc:
            log.info("upstream %s unavailable: %s", color, exc)
            requests_total.labels(color=color, status="502").inc()
            return JSONResponse({"error": "upstream unavailable"}, status_code=502)
        requests_total.labels(color=color, status=str(upstream.status_code)).inc()
        resp_headers = {k: v for k, v in upstream.headers.items() if k.lower() not in HOP_BY_HOP}
        resp = Response(content=upstream.content, status_code=upstream.status_code, headers=resp_headers)
        resp.headers["x-served-by"] = color
        return resp

    @admin_app.get("/active")
    async def get_active() -> JSONResponse:
        return JSONResponse({
            "color": state.active_color,
            "version": state.colors.get(state.active_color, ""),
            "since": state.since,
        })

    @admin_app.get("/colors")
    async def get_colors() -> JSONResponse:
        return JSONResponse({name: {"version": version} for name, version in state.colors.items()})

    @admin_app.get("/flags")
    async def get_flags() -> JSONResponse:
        return JSONResponse(dict(state.flags))

    @admin_app.get("/ledger")
    async def get_ledger(since: float | None = None) -> JSONResponse:
        entries = [e for e in state.ledger if since is None or e["ts"] >= since]
        return JSONResponse({"entries": entries})

    @admin_app.get("/metrics")
    async def get_metrics() -> Response:
        sync_gauge()
        return Response(content=generate_latest(registry), media_type=CONTENT_TYPE_LATEST)

    @admin_app.post("/deploy")
    async def post_deploy(request: Request) -> JSONResponse:
        role = require_key(settings, request, {"chaos"})
        actor = resolve_actor(settings, request, role)
        body = await read_json(request)
        color = body.get("color")
        if not isinstance(color, str) or color not in state.colors:
            raise ApiError(400, "unknown color")
        if color == state.active_color:
            raise ApiError(409, "color already active")
        from_color = state.active_color
        entry = state.record(
            actor, "deploy",
            from_color=from_color,
            to_color=color,
            from_version=state.colors.get(from_color, ""),
            to_version=state.colors[color],
            reason=body.get("reason", ""),
        )
        state.active_color = color
        state.since = state.clock()
        sync_gauge()
        state.save(state_path)
        return JSONResponse({"status": "deployed", "entry": entry})

    @admin_app.post("/switch-back")
    async def post_switch_back(request: Request) -> JSONResponse:
        role = require_key(settings, request, {"clockbot"})
        body = await read_json(request)
        key = body.get("idempotency_key")
        if not key:
            raise ApiError(400, "idempotency_key required")
        route = "POST /switch-back"
        stored = idem_lookup(state, route, key, body)
        if stored is not None:
            return JSONResponse(stored["payload"], status_code=stored["status"])
        to_color = body.get("to_color")
        if not isinstance(to_color, str) or not to_color:
            raise ApiError(400, "to_color required")
        last_deploy = next((e for e in reversed(state.ledger) if e["kind"] == "deploy"), None)
        if last_deploy is None:
            raise ApiError(409, "no deploy to switch back from")
        if to_color != last_deploy["from_color"]:
            raise ApiError(409, "only the previous color is allowed")
        if to_color == state.active_color:
            raise ApiError(409, "color already active")
        from_color = state.active_color
        entry = state.record(
            resolve_actor(settings, request, role), "switch_back",
            from_color=from_color,
            to_color=to_color,
            from_version=state.colors.get(from_color, ""),
            to_version=state.colors.get(to_color, ""),
            deploy_id=last_deploy["id"],
        )
        state.active_color = to_color
        state.since = state.clock()
        sync_gauge()
        payload = {"status": "switched_back", "entry": entry}
        idem_store(state, route, key, body, 200, payload)
        state.save(state_path)
        return JSONResponse(payload)

    @admin_app.put("/flags/{name}")
    async def put_flag(request: Request, name: str) -> JSONResponse:
        role = require_key(settings, request, {"clockbot", "chaos"})
        actor = resolve_actor(settings, request, role)
        body = await read_json(request)
        key = body.get("idempotency_key")
        if role == "clockbot" and not key:
            raise ApiError(400, "idempotency_key required")
        route = f"PUT /flags/{name}"
        stored = idem_lookup(state, route, key, body)
        if stored is not None:
            return JSONResponse(stored["payload"], status_code=stored["status"])
        value = body.get("value")
        if name not in FLAG_CHOICES:
            raise ApiError(400, "unknown flag")
        if not isinstance(value, str) or value not in FLAG_CHOICES[name]:
            raise ApiError(400, "invalid flag value")
        old = state.flags.get(name)
        state.flags[name] = value
        entry = state.record(actor, "flag", name=name, old=old, new=value, reason=body.get("reason", ""))
        payload = {"status": "flag_set", "entry": entry}
        if key:
            idem_store(state, route, key, body, 200, payload)
        state.save(state_path)
        return JSONResponse(payload)

    @admin_app.post("/reset")
    async def post_reset(request: Request) -> JSONResponse:
        require_key(settings, request, {"chaos"})
        state.active_color = "blue"
        state.since = state.clock()
        state.flags = dict(DEFAULT_FLAGS)
        state.ledger = []
        state.idem = {}
        sync_gauge()
        state.save(state_path)
        return JSONResponse({"status": "reset"})

    return proxy_app, admin_app
