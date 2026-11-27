"""The demo shop: products, checkout, payments, JSON logs and Prometheus metrics."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import random
import shutil
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from logging.handlers import RotatingFileHandler
from typing import Any, Awaitable, Callable

import httpx
from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse
from prometheus_client import (
    CONTENT_TYPE_LATEST,
    CollectorRegistry,
    Counter,
    Gauge,
    Histogram,
    ProcessCollector,
    generate_latest,
)
from starlette.types import Message, Receive, Scope, Send

FAULT_DEFAULTS: dict[str, Any] = {
    "v2_error_rate": 0.5,
    "leak_kb_per_request": 0,
    "leak_prefill_mb": 0,
    "prefill_deadline": 0,
    "debug_log_bytes": 8192,
    "epoch": "",
    # The orders db pool (fault variant orders-db-pool). Size 0 means no pool is simulated: off.
    "db_pool_size": 0,
    "db_hold_ms": 0,
    "db_pool_timeout_s": 0,
}
FLAG_DEFAULTS = {"log_level": "info", "degraded_mode": "off", "recommendations": "on"}
FLAG_ENUMS = {
    "log_level": {"debug", "info", "warning"},
    "degraded_mode": {"on", "off"},
    "recommendations": {"on", "off"},
}
LEVELS = {"debug": logging.DEBUG, "info": logging.INFO, "warning": logging.WARNING}
BUCKETS = (0.05, 0.1, 0.25, 0.5, 1.0, 2.0, 3.0, 5.0)
PRODUCTS = [
    {"sku": "sku-1", "name": "wall clock", "price": 19.9},
    {"sku": "sku-2", "name": "alarm clock", "price": 9.9},
    {"sku": "sku-3", "name": "grandfather clock", "price": 499.0},
    {"sku": "sku-4", "name": "stopwatch", "price": 29.5},
    {"sku": "sku-5", "name": "hourglass", "price": 14.0},
]
PRODUCT_SKUS = frozenset(p["sku"] for p in PRODUCTS)
V2_ERROR_MSG = "KeyError: 'currency' in pricing.apply_discount"

LEAK: list[bytearray] = []
_PREFILLED = False

_logger_seq = 0


def reset_process_state() -> None:
    """Clear the process wide leak list and prefill mark (used by tests)."""
    global _PREFILLED
    LEAK.clear()
    _PREFILLED = False


@dataclass
class Settings:
    color: str = "blue"
    version: str = "v1"
    payments_url: str = "http://toxiproxy:8666"
    platform_url: str = "http://platform:8081"
    log_dir: str = "/var/log/shop"
    faults_file: str = "/faults/faults.json"

    @classmethod
    def from_env(cls) -> "Settings":
        env = os.environ.get
        return cls(
            color=env("SHOP_COLOR", "blue"),
            version=env("SHOP_VERSION", "v1"),
            payments_url=env("PAYMENTS_URL", "http://toxiproxy:8666"),
            platform_url=env("PLATFORM_URL", "http://platform:8081"),
            log_dir=env("LOG_DIR", "/var/log/shop"),
            faults_file=env("FAULTS_FILE", "/faults/faults.json"),
        )


class JsonFormatter(logging.Formatter):
    def __init__(self, color: str, version: str) -> None:
        super().__init__()
        self.color = color
        self.version = version

    def format(self, record: logging.LogRecord) -> str:
        ts = datetime.fromtimestamp(record.created, tz=timezone.utc).isoformat()
        entry = {
            "ts": ts,
            "level": record.levelname.lower(),
            "color": self.color,
            "version": self.version,
            "request_id": getattr(record, "request_id", ""),
            "msg": record.getMessage(),
            "path": getattr(record, "path", ""),
            "status": getattr(record, "status", 0),
            "duration_ms": getattr(record, "duration_ms", 0),
        }
        for key in ("headers", "body", "debug_dump"):
            if hasattr(record, key):
                entry[key] = getattr(record, key)
        return json.dumps(entry)


def _num(value: Any, default: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def load_faults(path: str) -> dict[str, Any]:
    """Read the faults file; any problem falls back per key to the defaults."""
    faults = dict(FAULT_DEFAULTS)
    try:
        with open(path, "r", encoding="utf-8") as fh:
            raw = json.load(fh)
    except (OSError, ValueError):
        return faults
    if not isinstance(raw, dict):
        return faults
    faults["v2_error_rate"] = _num(raw.get("v2_error_rate"), 0.5)
    faults["leak_kb_per_request"] = _num(raw.get("leak_kb_per_request"), 0)
    faults["leak_prefill_mb"] = _num(raw.get("leak_prefill_mb"), 0)
    faults["prefill_deadline"] = _num(raw.get("prefill_deadline"), 0)
    faults["debug_log_bytes"] = _num(raw.get("debug_log_bytes"), 8192)
    epoch = raw.get("epoch")
    faults["epoch"] = epoch if isinstance(epoch, str) else ""
    faults["db_pool_size"] = max(0, int(_num(raw.get("db_pool_size"), 0)))
    faults["db_hold_ms"] = max(0.0, _num(raw.get("db_hold_ms"), 0))
    faults["db_pool_timeout_s"] = max(0.0, _num(raw.get("db_pool_timeout_s"), 0))
    return faults


def route_label(method: str, path: str) -> str:
    if path == "/checkout" and method == "POST":
        return "/checkout"
    if path in ("/products", "/health/live") and method == "GET":
        return path
    return "other"


def read_rss_bytes() -> int:
    try:
        with open("/proc/self/status", "r", encoding="utf-8") as fh:
            for line in fh:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1]) * 1024
    except (OSError, ValueError, IndexError):
        pass
    return sum(len(chunk) for chunk in LEAK)


def read_memory_limit_bytes() -> int:
    try:
        with open("/sys/fs/cgroup/memory.max", "r", encoding="utf-8") as fh:
            text = fh.read().strip()
        return 0 if text == "max" else int(text)
    except (OSError, ValueError):
        return 0


def read_log_volume(path: str) -> tuple[int, int]:
    statvfs = getattr(os, "statvfs", None)
    try:
        if statvfs is not None:
            st = statvfs(path)
            return (st.f_blocks - st.f_bfree) * st.f_frsize, st.f_blocks * st.f_frsize
        usage = shutil.disk_usage(path)
        return usage.used, usage.total
    except OSError:
        return 0, 0


def parse_order(raw: bytes) -> tuple[str | None, list[dict[str, Any]]]:
    """Validate a checkout body; on failure return the error log message."""
    text = raw.decode("utf-8", errors="replace")
    try:
        body = json.loads(text)
    except ValueError:
        return f"invalid order body {text!r}", []
    items = body.get("items") if isinstance(body, dict) else None
    card = body.get("card") if isinstance(body, dict) else None
    if not isinstance(items, list) or not items or not isinstance(card, str):
        return f"invalid order body {text!r}", []
    for item in items:
        sku = item.get("sku") if isinstance(item, dict) else None
        if not isinstance(sku, str) or sku not in PRODUCT_SKUS:
            return f"invalid sku {sku!r}", []
        qty = item.get("qty") if isinstance(item, dict) else None
        if not isinstance(qty, int) or isinstance(qty, bool) or not 1 <= qty <= 10:
            return f"invalid qty {qty!r}", []
    return None, items


class ShopState:
    """Everything one app instance owns: settings, metrics, caches, logger."""

    def __init__(
        self,
        settings: Settings,
        http: httpx.AsyncClient,
        clock: Callable[[], float],
        rng: random.Random,
        logger: logging.Logger,
        registry: CollectorRegistry,
        sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
    ) -> None:
        self.settings = settings
        self.http = http
        self.clock = clock
        self.rng = rng
        self.sleep = sleep
        self.logger = logger
        self.color = settings.color
        self.version = settings.version
        self.start_time = clock()
        self.flags: dict[str, str] = dict(FLAG_DEFAULTS)
        self.flags_at: float | None = None
        self.faults: dict[str, Any] = dict(FAULT_DEFAULTS)
        self.faults_at: float | None = None
        self.db_pool: asyncio.Semaphore | None = None
        self.db_pool_size = 0
        self._build_metrics(registry)

    def _build_metrics(self, registry: CollectorRegistry) -> None:
        def names(extra: list[str]) -> list[str]:
            return ["color", "version", *extra]

        self.http_requests = Counter(
            "shop_http_requests_total", "Requests by route and status",
            names(["route", "status"]), registry=registry)
        self.http_duration = Histogram(
            "shop_http_request_duration_seconds", "Request duration",
            names(["route"]), buckets=BUCKETS, registry=registry)
        self.payments_duration = Histogram(
            "shop_payments_request_duration_seconds", "Payments charge duration",
            names([]), buckets=BUCKETS, registry=registry)
        self.payments_errors = Counter(
            "shop_payments_errors_total", "Payments failures by kind",
            names(["kind"]), registry=registry)
        self.orders_queued = Counter(
            "shop_orders_queued_total", "Orders queued in degraded mode",
            names([]), registry=registry)
        self.memory_rss = Gauge(
            "shop_memory_rss_bytes", "Resident memory of the process",
            names([]), registry=registry)
        self.memory_limit = Gauge(
            "shop_memory_limit_bytes", "Cgroup memory limit, 0 if unlimited",
            names([]), registry=registry)
        self.volume_used = Gauge(
            "shop_log_volume_used_bytes", "Used bytes on the log volume",
            names([]), registry=registry)
        self.volume_size = Gauge(
            "shop_log_volume_size_bytes", "Size of the log volume",
            names([]), registry=registry)
        self.volume_ratio = Gauge(
            "shop_log_volume_used_ratio", "Used share of the log volume",
            names([]), registry=registry)
        self.flag_gauge = Gauge(
            "shop_flag", "Current flag values", names(["name", "value"]), registry=registry)
        self.info = Gauge(
            "shop_info", "Shop build info", names([]), registry=registry)

    def lab(self, *extra: str) -> tuple[str, ...]:
        return (self.color, self.version, *extra)

    def log(self, level: int, msg: str, request_id: str = "", path: str = "",
            status: int = 0, duration_ms: float = 0, **extra: Any) -> None:
        payload = {"request_id": request_id, "path": path, "status": status,
                   "duration_ms": duration_ms, **extra}
        self.logger.log(level, msg, extra=payload)

    async def get_flags(self) -> dict[str, str]:
        now = self.clock()
        if self.flags_at is not None and now - self.flags_at < 1.0:
            return self.flags
        self.flags_at = now
        try:
            resp = await self.http.get(f"{self.settings.platform_url}/flags")
            resp.raise_for_status()
            raw = resp.json()
        except Exception:
            return self.flags
        if isinstance(raw, dict):
            for key, allowed in FLAG_ENUMS.items():
                if raw.get(key) in allowed:
                    self.flags[key] = raw[key]
        return self.flags

    def orders_db_pool(self, size: int, request_id: str) -> asyncio.Semaphore:
        """The pool for this size; a new size (a config push) builds a new pool and says so once."""
        if self.db_pool is None or size != self.db_pool_size:
            self.db_pool = asyncio.Semaphore(size)
            self.db_pool_size = size
            self.log(logging.WARNING, f"config reload: orders_db.pool_size={size}", request_id, "/checkout")
        return self.db_pool

    def get_faults(self) -> dict[str, Any]:
        now = self.clock()
        if self.faults_at is not None and now - self.faults_at < 1.0:
            return self.faults
        self.faults_at = now
        self.faults = load_faults(self.settings.faults_file)
        return self.faults

    async def finish_request(self, scope: Scope, start: float, status: int,
                             request_id: str, body: bytes) -> None:
        path = scope.get("path", "")
        if path == "/metrics":
            return
        # Use the cached flags so routes like /health/live never call out.
        flags = self.flags
        self.logger.setLevel(LEVELS.get(flags["log_level"], logging.INFO))
        route = route_label(scope.get("method", "GET"), path)
        duration_ms = round((self.clock() - start) * 1000, 3)
        self.http_requests.labels(*self.lab(route, str(status))).inc()
        self.http_duration.labels(*self.lab(route)).observe(duration_ms / 1000)
        if route == "other":
            self.log(logging.WARNING, f"not found: {path}", request_id, path, status, duration_ms)
        else:
            self.log(logging.INFO, "request", request_id, path, status, duration_ms)
        if not self.logger.isEnabledFor(logging.DEBUG):
            return
        faults = self.get_faults()
        headers = {
            key.decode("latin-1"): value.decode("latin-1", errors="replace")
            for key, value in scope.get("headers", [])
        }
        self.log(logging.DEBUG, "request dump", request_id, path, status, duration_ms,
                 headers=headers, body=body.decode("utf-8", errors="replace"),
                 debug_dump="x" * int(faults["debug_log_bytes"]))


class RequestLogger:
    """ASGI middleware: request id, metrics, access and debug logs."""

    def __init__(self, app: Any, state: ShopState) -> None:
        self.app = app
        self.state = state

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        state = self.state
        start = state.clock()
        request_id = f"{state.rng.getrandbits(32):08x}"
        chunks: list[bytes] = []
        status = 500

        async def tee_receive() -> Message:
            message = await receive()
            if message["type"] == "http.request":
                chunks.append(message.get("body", b""))
            return message

        async def wrap_send(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                message = dict(message)
                message["headers"] = list(message["headers"])
                message["headers"].append((b"x-request-id", request_id.encode("ascii")))
            await send(message)

        scope.setdefault("state", {})["request_id"] = request_id
        try:
            await self.app(scope, tee_receive, wrap_send)
        finally:
            await state.finish_request(scope, start, status, request_id, b"".join(chunks))


def maybe_prefill(faults: dict[str, Any], flags: dict[str, str], state: ShopState) -> None:
    global _PREFILLED
    if _PREFILLED:
        return
    mb = int(faults["leak_prefill_mb"])
    if mb <= 0 or flags["recommendations"] != "on" or state.start_time >= faults["prefill_deadline"]:
        return
    for _ in range(mb):
        LEAK.append(bytearray(b"x" * 1024 * 1024))
    _PREFILLED = True


async def write_order(state: ShopState, faults: dict[str, Any], request_id: str) -> str | None:
    """Write the order row before any charge or queueing. Off unless the faults file sets db_pool_size:
    then each checkout holds one of that many connections for db_hold_ms and gives up after waiting
    db_pool_timeout_s for one. Returns the error to log, or None when the write went through."""
    size = int(faults["db_pool_size"])
    if size <= 0:
        return None
    pool = state.orders_db_pool(size, request_id)
    timeout = float(faults["db_pool_timeout_s"])
    try:
        await asyncio.wait_for(pool.acquire(), timeout)
    except asyncio.TimeoutError:
        return (f"orders db: QueuePool limit of size {size} overflow 0 reached, "
                f"connection timed out, timeout {timeout:.2f}")
    try:
        await state.sleep(float(faults["db_hold_ms"]) / 1000)
    finally:
        pool.release()
    return None


def create_app(
    settings: Settings | None = None,
    http: httpx.AsyncClient | None = None,
    clock: Callable[[], float] = time.time,
    rng: random.Random | None = None,
    sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
) -> FastAPI:
    global _logger_seq
    settings = settings or Settings.from_env()
    rng = rng or random.Random()
    registry = CollectorRegistry()
    if os.name != "nt":
        try:
            registry.register(ProcessCollector())
        except Exception:
            pass
    log_dir = os.path.join(settings.log_dir, settings.color)
    os.makedirs(log_dir, exist_ok=True)
    _logger_seq += 1
    logger = logging.getLogger(f"shop.{_logger_seq}")
    logger.setLevel(logging.INFO)
    logger.propagate = False
    formatter = JsonFormatter(settings.color, settings.version)
    file_handler = RotatingFileHandler(
        os.path.join(log_dir, "app.log"), maxBytes=1_000_000, backupCount=200)
    file_handler.setFormatter(formatter)
    stdout_handler = logging.StreamHandler(sys.stdout)
    stdout_handler.setFormatter(formatter)
    stdout_handler.setLevel(logging.INFO)
    logger.addHandler(file_handler)
    logger.addHandler(stdout_handler)

    state = ShopState(settings, http or httpx.AsyncClient(), clock, rng, logger, registry, sleep)
    app = FastAPI()
    app.add_middleware(RequestLogger, state=state)

    @app.get("/products")
    async def products() -> list[dict[str, Any]]:
        return PRODUCTS

    @app.get("/health/live")
    async def health_live() -> dict[str, str]:
        return {"status": "ok", "color": settings.color, "version": settings.version}

    @app.post("/checkout")
    async def checkout(request: Request) -> Response:
        request_id = request.state.request_id
        faults = state.get_faults()
        flags = await state.get_flags()
        maybe_prefill(faults, flags, state)
        error, items = parse_order(await request.body())
        if error is not None:
            state.log(logging.ERROR, error, request_id, "/checkout", 400)
            return JSONResponse({"error": error}, status_code=400)
        order_id = f"ord-{state.rng.getrandbits(32):08x}"
        if settings.version == "v2" and state.rng.random() < faults["v2_error_rate"]:
            state.log(logging.ERROR, V2_ERROR_MSG, request_id, "/checkout", 500)
            return JSONResponse({"error": V2_ERROR_MSG}, status_code=500)
        db_error = await write_order(state, faults, request_id)
        if db_error is not None:
            state.log(logging.ERROR, db_error, request_id, "/checkout", 500)
            return JSONResponse({"error": "orders db unavailable"}, status_code=500)
        if flags["recommendations"] == "on" and faults["leak_kb_per_request"] > 0:
            LEAK.append(bytearray(b"x" * int(faults["leak_kb_per_request"]) * 1024))
        if flags["degraded_mode"] == "on":
            state.orders_queued.labels(*state.lab()).inc()
            state.log(logging.INFO, "order queued", request_id, "/checkout", 202)
            return JSONResponse({"status": "queued", "order_id": order_id}, status_code=202)
        prices = {p["sku"]: p["price"] for p in PRODUCTS}
        amount = sum(prices[item["sku"]] * item["qty"] for item in items)
        charge_start = state.clock()
        try:
            resp = await state.http.post(
                f"{settings.payments_url}/charge",
                json={"amount": amount, "order_ref": order_id},
                timeout=httpx.Timeout(2.0),
            )
        except httpx.TimeoutException:
            state.payments_duration.labels(*state.lab()).observe(state.clock() - charge_start)
            state.payments_errors.labels(*state.lab("timeout")).inc()
            state.log(logging.ERROR, "payments timeout after 2.0s", request_id, "/checkout", 504)
            return JSONResponse({"error": "payments timeout"}, status_code=504)
        except httpx.TransportError as exc:
            state.payments_duration.labels(*state.lab()).observe(state.clock() - charge_start)
            state.payments_errors.labels(*state.lab("unreachable")).inc()
            state.log(logging.ERROR, f"payments unreachable: {exc}", request_id, "/checkout", 502)
            return JSONResponse({"error": "payments unreachable"}, status_code=502)
        state.payments_duration.labels(*state.lab()).observe(state.clock() - charge_start)
        if resp.status_code // 100 != 2:
            state.payments_errors.labels(*state.lab("bad_status")).inc()
            state.log(logging.ERROR, f"payments bad status: {resp.status_code}",
                      request_id, "/checkout", 502)
            return JSONResponse({"error": "payments bad status"}, status_code=502)
        state.log(logging.INFO, "order paid", request_id, "/checkout", 200)
        return {"status": "paid", "order_id": order_id}

    @app.get("/metrics")
    async def scrape() -> Response:
        state.memory_rss.labels(*state.lab()).set(read_rss_bytes())
        state.memory_limit.labels(*state.lab()).set(read_memory_limit_bytes())
        used, size = read_log_volume(settings.log_dir)
        state.volume_used.labels(*state.lab()).set(used)
        state.volume_size.labels(*state.lab()).set(size)
        state.volume_ratio.labels(*state.lab()).set(used / size if size else 0.0)
        flags = await state.get_flags()
        state.flag_gauge.clear()
        for name, value in flags.items():
            state.flag_gauge.labels(*state.lab(name, str(value))).set(1)
        state.info.labels(*state.lab()).set(1)
        return Response(generate_latest(registry), media_type=CONTENT_TYPE_LATEST)

    return app
