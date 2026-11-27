"""Tests for the traffic generator."""

import asyncio
import random
from dataclasses import dataclass, field

import httpx
import pytest
from prometheus_client import CollectorRegistry

from sandbox.traffic.app import (
    BROWSE,
    CARD,
    CHECKOUT,
    make_checkout_body,
    make_fire,
    make_metrics,
    run_route,
)


def counter_value(counter, route: str, outcome: str) -> float:
    return counter.labels(route=route, outcome=outcome)._value.get()


async def test_fire_classifies_and_records_outcomes():
    registry = CollectorRegistry()
    requests, duration = make_metrics(registry)
    fire = make_fire((requests, duration), random.Random(1), 5.0)

    behaviors: list = [
        {"status": 200},
        {"status": 500},
        {"raise": "timeout"},
        {"raise": "conn"},
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        behavior = behaviors.pop(0)
        if "raise" in behavior:
            if behavior["raise"] == "timeout":
                raise httpx.ReadTimeout("too slow", request=request)
            raise httpx.ConnectError("no route", request=request)
        return httpx.Response(behavior["status"])

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport, base_url="http://shop.test") as client:
        assert await fire(client, BROWSE) == "success"
        assert await fire(client, BROWSE) == "error"
        assert await fire(client, CHECKOUT) == "timeout"
        assert await fire(client, CHECKOUT) == "conn_error"

    assert counter_value(requests, BROWSE, "success") == 1.0
    assert counter_value(requests, BROWSE, "error") == 1.0
    assert counter_value(requests, CHECKOUT, "timeout") == 1.0
    assert counter_value(requests, CHECKOUT, "conn_error") == 1.0
    # Both checkout calls recorded a duration; the timeout one sits in the 5 s bucket.
    buckets = duration.labels(route=CHECKOUT).collect()[0].samples
    total = [s.value for s in buckets if s.name == "client_request_duration_seconds_count"]
    assert total and total[0] == 2.0


@dataclass
class FakeClock:
    now: float = 0.0
    stop_at: float = 0.0
    stop_event: asyncio.Event = field(default_factory=asyncio.Event)

    def time(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.now += seconds
        if self.now >= self.stop_at:
            self.stop_event.set()
        await asyncio.sleep(0)


async def test_open_loop_starts_on_schedule_not_on_completion():
    state = FakeClock(stop_at=10.0)
    started: list[float] = []

    async def fire(client, route: str) -> str:
        started.append(state.now)
        await asyncio.sleep(0)
        return "success"

    await run_route(CHECKOUT, 4.0, fire, state.time, state.sleep, state.stop_event)
    # 4 rps over 10 s: starts at t=0, 0.25, ... 9.75 -> 40 (plus or minus 1).
    assert 39 <= len(started) <= 41

    # Known-bad contrast: a closed-loop caller that waits for each request
    # (3 s of fake time each) would start only about 4 in the same horizon.
    closed_state = FakeClock(stop_at=10.0)
    closed = 0

    async def slow_fire(client, route: str) -> str:
        closed_state.now += 3.0
        return "success"

    while not closed_state.stop_event.is_set():
        await slow_fire(None, CHECKOUT)
        closed += 1
        await closed_state.sleep(0)
    assert closed <= 5
    assert len(started) >= 35


async def test_in_flight_cap_drops_new_requests():
    state = FakeClock(stop_at=1e9)
    started: list[str] = []
    dropped: list[str] = []
    never = asyncio.Event()

    async def fire(client, route: str) -> str:
        started.append(route)
        await never.wait()
        return "success"

    def on_drop(route: str) -> None:
        dropped.append(route)
        if len(dropped) >= 3:
            state.stop_event.set()

    registry = CollectorRegistry()
    requests, _ = make_metrics(registry)

    def record_drop(route: str) -> None:
        on_drop(route)
        requests.labels(route=route, outcome="dropped").inc()

    await run_route(
        BROWSE,
        10.0,
        fire,
        state.time,
        state.sleep,
        state.stop_event,
        max_in_flight=5,
        on_drop=record_drop,
    )
    assert len(started) == 5
    assert len(dropped) == 3
    assert counter_value(requests, BROWSE, "dropped") == 3.0


def test_checkout_bodies_are_always_valid():
    rng = random.Random(42)
    for _ in range(200):
        body = make_checkout_body(rng)
        items = body["items"]
        assert 1 <= len(items) <= 3
        for item in items:
            assert item["sku"] in {"sku-1", "sku-2", "sku-3", "sku-4", "sku-5"}
            assert isinstance(item["qty"], int)
            assert 1 <= item["qty"] <= 3
        assert body["card"] == CARD


def test_built_app_serves_metrics_and_health():
    # The app main() runs must expose the routes Prometheus scrapes (a bare app gave 404 in the stack).
    from fastapi.testclient import TestClient
    from sandbox.traffic.app import build_app

    client = TestClient(build_app("http://127.0.0.1:9", 0, 0, 1.0, 10))
    assert client.get("/health").status_code == 200
    r = client.get("/metrics")
    assert r.status_code == 200
