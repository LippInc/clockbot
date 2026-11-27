"""Tests for the payments service."""

from fastapi.testclient import TestClient

from sandbox.payments.app import create_app


def client() -> TestClient:
    return TestClient(create_app())


def test_valid_charge_is_approved_and_counted():
    with client() as c:
        resp = c.post("/charge", json={"amount": 12.5, "order_ref": "ord-1"})
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "approved"
        assert body["charge_id"].startswith("ch-")
        assert len(body["charge_id"]) == len("ch-") + 8
        text = c.get("/metrics").text
        line = 'payments_requests_total{route="/charge",status="200"}'
        assert line in text
        after = float(text.split(line, 1)[1].split()[0])
        assert after == 1.0


def test_bad_charge_bodies_are_rejected():
    bad_bodies = [
        {"amount": 0, "order_ref": "ord-1"},
        {"amount": -1.0, "order_ref": "ord-1"},
        {"order_ref": "ord-1"},
        {"amount": 5.0, "order_ref": 42},
        {"amount": 5.0, "order_ref": None},
        "not an object",
    ]
    with client() as c:
        for body in bad_bodies:
            if isinstance(body, str):
                resp = c.post("/charge", content=body, headers={"content-type": "application/json"})
            else:
                resp = c.post("/charge", json=body)
            assert resp.status_code == 400, body
            assert "error" in resp.json(), body


def test_health_is_ok():
    with client() as c:
        resp = c.get("/health")
        assert resp.status_code == 200
        assert resp.json() == {"status": "ok"}
