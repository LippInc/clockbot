"""Traffic app: open-loop load generation and its metrics endpoint."""

import asyncio
import os
import random
import time
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI, Response
from prometheus_client import (
    CONTENT_TYPE_LATEST,
    CollectorRegistry,
    Counter,
    Histogram,
    generate_latest,
)

BUCKETS = (0.05, 0.1, 0.25, 0.5, 1, 2, 3, 5, 10)
CHECKOUT = "checkout"
BROWSE = "browse"
CARD = "4242-test"


def env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except ValueError:
        return default


def make_metrics(registry: CollectorRegistry) -> tuple[Counter, Histogram]:
    requests = Counter(
        "client_requests_total",
        "Client requests by route and outcome.",
        ["route", "outcome"],
        registry=registry,
    )
    duration = Histogram(
        "client_request_duration_seconds",
        "Client request duration by route.",
        ["route"],
        buckets=BUCKETS,
        registry=registry,
    )
    return requests, duration


def make_checkout_body(rng: random.Random) -> dict:
    items = [
        {"sku": "sku-%d" % rng.randint(1, 5), "qty": rng.randint(1, 3)}
        for _ in range(rng.randint(1, 3))
    ]
    return {"items": items, "card": CARD}


def make_fire(
    metrics: tuple[Counter, Histogram],
    rng: random.Random,
    timeout_value: float,
) -> Callable[[httpx.AsyncClient, str], Awaitable[str]]:
    requests, duration = metrics

    async def fire(client: httpx.AsyncClient, route: str) -> str:
        start = time.monotonic()
        try:
            if route == CHECKOUT:
                response = await client.post("/checkout", json=make_checkout_body(rng))
            else:
                response = await client.get("/products")
        except httpx.TimeoutException:
            duration.labels(route=route).observe(timeout_value)
            requests.labels(route=route, outcome="timeout").inc()
            return "timeout"
        except httpx.TransportError:
            duration.labels(route=route).observe(time.monotonic() - start)
            requests.labels(route=route, outcome="conn_error").inc()
            return "conn_error"
        outcome = "success" if 200 <= response.status_code < 300 else "error"
        duration.labels(route=route).observe(time.monotonic() - start)
        requests.labels(route=route, outcome=outcome).inc()
        return outcome

    return fire


async def run_route(
    route: str,
    rps: float,
    fire: Callable[[httpx.AsyncClient, str], Awaitable[str]],
    clock: Callable[[], float],
    sleep: Callable[[float], Awaitable[None]],
    stop_event: asyncio.Event,
    client: httpx.AsyncClient | None = None,
    max_in_flight: int = 200,
    on_drop: Callable[[str], None] | None = None,
) -> None:
    """Start one request every 1/rps seconds on a fixed schedule.

    The next start time always advances from the previous scheduled time,
    so slow responses never lower the rate.
    """
    if client is None:
        client = httpx.AsyncClient()
    if on_drop is None:
        on_drop = lambda route: None
    interval = 1.0 / rps
    next_start = clock()
    in_flight = 0
    tasks: set[asyncio.Task] = set()

    async def runner() -> None:
        nonlocal in_flight
        try:
            await fire(client, route)
        finally:
            in_flight -= 1

    try:
        while not stop_event.is_set():
            now = clock()
            if now >= next_start:
                if in_flight < max_in_flight:
                    in_flight += 1
                    task = asyncio.get_running_loop().create_task(runner())
                    tasks.add(task)
                    task.add_done_callback(tasks.discard)
                else:
                    on_drop(route)
                next_start += interval
            else:
                await sleep(next_start - now)
    finally:
        for task in tasks:
            task.cancel()


def create_metrics_app(registry: CollectorRegistry, lifespan=None) -> FastAPI:
    app = FastAPI(lifespan=lifespan)

    @app.get("/health")
    async def health() -> dict:
        return {"status": "ok"}

    @app.get("/metrics")
    async def metrics() -> Response:
        return Response(generate_latest(registry), media_type=CONTENT_TYPE_LATEST)

    return app


def build_app(
    target: str,
    checkout_rps: float,
    browse_rps: float,
    client_timeout: float,
    max_in_flight: int,
    registry: CollectorRegistry | None = None,
) -> FastAPI:
    registry = registry or CollectorRegistry()
    metrics = make_metrics(registry)
    rng = random.Random()
    fire = make_fire(metrics, rng, client_timeout)
    requests_counter = metrics[0]

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        stop_event = asyncio.Event()
        tasks = []
        async with httpx.AsyncClient(base_url=target, timeout=client_timeout) as client:
            for route, rps in ((CHECKOUT, checkout_rps), (BROWSE, browse_rps)):
                if rps > 0:
                    tasks.append(
                        asyncio.create_task(
                            run_route(
                                route,
                                rps,
                                fire,
                                time.monotonic,
                                asyncio.sleep,
                                stop_event,
                                client=client,
                                max_in_flight=max_in_flight,
                                on_drop=lambda r: requests_counter.labels(
                                    route=r, outcome="dropped"
                                ).inc(),
                            )
                        )
                    )
            try:
                yield
            finally:
                stop_event.set()
                for task in tasks:
                    task.cancel()

    return create_metrics_app(registry, lifespan=lifespan)


def main() -> None:
    import uvicorn

    target = os.environ.get("TARGET", "http://platform:8080")
    checkout_rps = env_float("CHECKOUT_RPS", 8.0)
    browse_rps = env_float("BROWSE_RPS", 4.0)
    client_timeout = env_float("CLIENT_TIMEOUT", 5.0)
    metrics_port = int(env_float("METRICS_PORT", 9100))
    max_in_flight = int(env_float("MAX_IN_FLIGHT", 200))
    app = build_app(target, checkout_rps, browse_rps, client_timeout, max_in_flight)
    uvicorn.run(app, host="0.0.0.0", port=metrics_port, access_log=False, log_level="warning")


if __name__ == "__main__":
    main()
