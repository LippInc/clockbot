"""Payments app: POST /charge, GET /health, GET /metrics."""

import secrets

from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse
from prometheus_client import (
    CONTENT_TYPE_LATEST,
    CollectorRegistry,
    Counter,
    generate_latest,
)


def create_app() -> FastAPI:
    registry = CollectorRegistry()
    requests_total = Counter(
        "payments_requests_total",
        "Payments requests by route and status.",
        ["route", "status"],
        registry=registry,
    )
    app = FastAPI()

    def charge_error(message: str) -> JSONResponse:
        requests_total.labels(route="/charge", status="400").inc()
        return JSONResponse({"error": message}, status_code=400)

    @app.post("/charge")
    async def charge(request: Request) -> JSONResponse:
        try:
            body = await request.json()
        except Exception:
            body = None
        if not isinstance(body, dict):
            return charge_error("body must be a JSON object")
        amount = body.get("amount")
        order_ref = body.get("order_ref")
        if isinstance(amount, bool) or not isinstance(amount, (int, float)):
            return charge_error("amount must be a number")
        if not amount > 0:
            return charge_error("amount must be greater than 0")
        if not isinstance(order_ref, str):
            return charge_error("order_ref must be a string")
        charge_id = "ch-" + secrets.token_hex(4)
        requests_total.labels(route="/charge", status="200").inc()
        return JSONResponse({"status": "approved", "charge_id": charge_id})

    @app.get("/health")
    async def health() -> JSONResponse:
        requests_total.labels(route="/health", status="200").inc()
        return JSONResponse({"status": "ok"})

    @app.get("/metrics")
    async def metrics() -> Response:
        return Response(generate_latest(registry), media_type=CONTENT_TYPE_LATEST)

    return app
