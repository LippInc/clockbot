"""Tests for the platform service: proxy, deploy ledger, flags, idempotency, persistence."""

import json

import httpx
from fastapi.testclient import TestClient

from sandbox.platform.app import DEFAULT_FLAGS, Settings, create_apps

CLOCKBOT_KEY = "ck-test-key-123"
CHAOS_KEY = "ch-test-key-456"
KEYS_ENV = f"clockbot={CLOCKBOT_KEY},chaos={CHAOS_KEY}"


class FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.value = start

    def __call__(self) -> float:
        self.value += 1.0
        return self.value


def chaos(actor: str | None = None) -> dict[str, str]:
    headers = {"X-Platform-Key": CHAOS_KEY}
    if actor:
        headers["X-Actor"] = actor
    return headers


def clockbot() -> dict[str, str]:
    return {"X-Platform-Key": CLOCKBOT_KEY}


def record_upstream(seen: list[httpx.Request], fail_paths: tuple[str, ...] = ()):
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path in fail_paths:
            raise httpx.ConnectError("connection refused", request=request)
        return httpx.Response(200, json={
            "upstream": request.url.host,
            "path": request.url.path,
            "query": request.url.query.decode(),
            "body": request.content.decode("utf-8"),
            "headers": {k: v for k, v in request.headers.items()},
        })

    return handler


def make_apps(tmp_path, keys: bool = True, fail_paths: tuple[str, ...] = ()):
    seen: list[httpx.Request] = []
    clock = FakeClock()
    env = {"DATA_DIR": str(tmp_path), "UPSTREAM_TEMPLATE": "http://shop-{color}:8000"}
    if keys:
        env["PLATFORM_KEYS"] = KEYS_ENV
    http = httpx.AsyncClient(transport=httpx.MockTransport(record_upstream(seen, fail_paths)))
    settings = Settings(env=env)
    proxy, admin = create_apps(settings=settings, http=http, clock=clock)
    return proxy, admin, seen, clock


def test_defaults(tmp_path):
    proxy, admin, seen, clock = make_apps(tmp_path)
    client = TestClient(admin)
    body = client.get("/active").json()
    assert body["color"] == "blue"
    assert body["version"] == "v1"
    assert body["since"] == 1001.0
    assert client.get("/flags").json() == DEFAULT_FLAGS
    assert client.get("/ledger").json() == {"entries": []}
    assert client.get("/colors").json() == {"blue": {"version": "v1"}, "green": {"version": "v2"}}


def test_deploy_then_switch_back(tmp_path):
    proxy, admin, seen, clock = make_apps(tmp_path)
    a, p = TestClient(admin), TestClient(proxy)

    r = a.post("/deploy", json={"color": "green", "reason": "v2 rollout"}, headers=chaos())
    assert r.status_code == 200
    entries = a.get("/ledger").json()["entries"]
    assert len(entries) == 1
    entry = entries[0]
    assert entry["id"] == 1
    assert entry["kind"] == "deploy"
    assert entry["actor"] == "deploy-bot"
    assert entry["from_color"] == "blue" and entry["to_color"] == "green"
    assert entry["from_version"] == "v1" and entry["to_version"] == "v2"
    assert entry["reason"] == "v2 rollout"

    r = p.get("/products")
    assert r.status_code == 200
    assert r.headers["x-served-by"] == "green"
    assert r.json()["upstream"] == "shop-green"

    r = a.post("/switch-back", json={"to_color": "blue", "idempotency_key": "sb-1"}, headers=clockbot())
    assert r.status_code == 200
    entries = a.get("/ledger").json()["entries"]
    assert entries[1]["id"] == 2
    assert entries[1]["kind"] == "switch_back"
    assert entries[1]["from_color"] == "green" and entries[1]["to_color"] == "blue"
    assert entries[1]["deploy_id"] == 1

    r = p.get("/products")
    assert r.headers["x-served-by"] == "blue"
    assert r.json()["upstream"] == "shop-blue"


def test_switch_back_known_bads(tmp_path):
    proxy, admin, seen, clock = make_apps(tmp_path)
    a = TestClient(admin)

    def ledger_count() -> int:
        return len(a.get("/ledger").json()["entries"])

    body = {"to_color": "blue", "idempotency_key": "k"}
    r = a.post("/switch-back", json=body, headers=clockbot())
    assert r.status_code == 409
    assert "no deploy" in r.json()["error"]
    assert ledger_count() == 0

    assert a.post("/deploy", json={"color": "green"}, headers=chaos()).status_code == 200
    r = a.post("/switch-back", json={"to_color": "green", "idempotency_key": "k"}, headers=clockbot())
    assert r.status_code == 409
    assert r.json()["error"] == "only the previous color is allowed"
    assert ledger_count() == 1

    assert a.post(
        "/switch-back", json={"to_color": "blue", "idempotency_key": "k2"}, headers=clockbot()
    ).status_code == 200
    r = a.post("/switch-back", json={"to_color": "blue", "idempotency_key": "k3"}, headers=clockbot())
    assert r.status_code == 409
    assert ledger_count() == 2

    assert a.post(
        "/switch-back", json={"to_color": "blue", "idempotency_key": "k4"}, headers=chaos()
    ).status_code == 403
    assert a.post(
        "/switch-back", json={"to_color": "blue", "idempotency_key": "k5"}
    ).status_code == 401
    assert a.post(
        "/switch-back", json={"to_color": "blue", "idempotency_key": "k6"}, headers=clockbot()
        | {"X-Platform-Key": "wrong-key"}
    ).status_code == 401
    assert a.post("/switch-back", json={"to_color": "blue"}, headers=clockbot()).status_code == 400
    assert ledger_count() == 2


def test_deploy_known_bads(tmp_path):
    proxy, admin, seen, clock = make_apps(tmp_path)
    a = TestClient(admin)
    r = a.post("/deploy", json={"color": "green"}, headers=clockbot())
    assert r.status_code == 403
    r = a.post("/deploy", json={"color": "red"}, headers=chaos())
    assert r.status_code == 400
    r = a.post("/deploy", json={"color": "blue"}, headers=chaos())
    assert r.status_code == 409
    assert a.get("/ledger").json()["entries"] == []


def test_idempotency(tmp_path):
    proxy, admin, seen, clock = make_apps(tmp_path)
    a = TestClient(admin)
    assert a.post("/deploy", json={"color": "green"}, headers=chaos()).status_code == 200
    payload = {"to_color": "blue", "idempotency_key": "same"}
    r1 = a.post("/switch-back", json=payload, headers=clockbot())
    assert r1.status_code == 200
    r2 = a.post("/switch-back", json=payload, headers=clockbot())
    assert r2.status_code == r1.status_code
    assert r2.json() == r1.json()
    entries = a.get("/ledger").json()["entries"]
    assert len(entries) == 2
    assert sum(1 for e in entries if e["kind"] == "switch_back") == 1
    r3 = a.post(
        "/switch-back", json={"to_color": "green", "idempotency_key": "same"}, headers=clockbot()
    )
    assert r3.status_code == 409
    assert len(a.get("/ledger").json()["entries"]) == 2


def test_actor_rules(tmp_path):
    proxy, admin, seen, clock = make_apps(tmp_path)
    a = TestClient(admin)

    assert a.post(
        "/deploy", json={"color": "green", "reason": "x"}, headers=chaos(actor="dev:sam")
    ).status_code == 200
    assert a.get("/ledger").json()["entries"][0]["actor"] == "dev:sam"

    r = a.post("/deploy", json={"color": "blue"}, headers=chaos(actor="Clockbot"))
    assert r.status_code == 400

    r = a.put(
        "/flags/degraded_mode",
        json={"value": "on", "idempotency_key": "a1", "reason": "inc"},
        headers=clockbot() | {"X-Actor": "dev:sam"},
    )
    assert r.status_code == 200
    assert a.get("/ledger").json()["entries"][-1]["actor"] == "clockbot"

    r = a.post("/deploy", json={"color": "blue"}, headers=chaos(actor="bad actor"))
    assert r.status_code == 400


def test_flags(tmp_path):
    proxy, admin, seen, clock = make_apps(tmp_path)
    a = TestClient(admin)

    r = a.put(
        "/flags/degraded_mode",
        json={"value": "on", "idempotency_key": "f1", "reason": "incident"},
        headers=clockbot(),
    )
    assert r.status_code == 200
    entry = a.get("/ledger").json()["entries"][-1]
    assert entry["kind"] == "flag"
    assert entry["name"] == "degraded_mode"
    assert entry["old"] == "off" and entry["new"] == "on"

    r = a.put("/flags/log_level", json={"value": "verbose", "idempotency_key": "f2"}, headers=clockbot())
    assert r.status_code == 400
    r = a.put("/flags/nope", json={"value": "on", "idempotency_key": "f3"}, headers=clockbot())
    assert r.status_code == 400
    r = a.put("/flags/recommendations", json={"value": "off"}, headers=clockbot())
    assert r.status_code == 400

    r = a.put("/flags/recommendations", json={"value": "off"}, headers=chaos())
    assert r.status_code == 200
    assert a.get("/flags").json()["recommendations"] == "off"

    r = a.put("/flags/degraded_mode", json={"value": "on"}, headers=chaos())
    assert r.status_code == 200
    entry = a.get("/ledger").json()["entries"][-1]
    assert entry["old"] == "on" and entry["new"] == "on"


def test_no_keys_env(tmp_path):
    proxy, admin, seen, clock = make_apps(tmp_path, keys=False)
    a = TestClient(admin)
    assert a.post("/deploy", json={"color": "green"}, headers={"X-Platform-Key": "x"}).status_code == 401
    assert a.post(
        "/switch-back", json={"to_color": "blue", "idempotency_key": "k"}, headers=clockbot()
    ).status_code == 401
    assert a.put(
        "/flags/degraded_mode", json={"value": "on", "idempotency_key": "k"}, headers=chaos()
    ).status_code == 401
    assert a.post("/reset", headers=chaos()).status_code == 401
    assert a.get("/ledger").json()["entries"] == []


def test_persistence(tmp_path):
    proxy, admin, seen, clock = make_apps(tmp_path)
    a = TestClient(admin)
    a.post("/deploy", json={"color": "green", "reason": "r"}, headers=chaos(actor="dev:sam"))
    a.put("/flags/log_level", json={"value": "debug", "idempotency_key": "p1"}, headers=clockbot())
    entries_before = a.get("/ledger").json()["entries"]

    proxy2, admin2, seen2, clock2 = make_apps(tmp_path)
    a2 = TestClient(admin2)
    assert a2.get("/active").json()["color"] == "green"
    assert a2.get("/flags").json()["log_level"] == "debug"
    assert a2.get("/ledger").json()["entries"] == entries_before

    (tmp_path / "platform.json").write_text("{not json at all", encoding="utf-8")
    proxy3, admin3, seen3, clock3 = make_apps(tmp_path)
    a3 = TestClient(admin3)
    assert a3.get("/active").json()["color"] == "blue"
    assert a3.get("/flags").json() == DEFAULT_FLAGS
    assert a3.get("/ledger").json()["entries"] == []


def test_reset(tmp_path):
    proxy, admin, seen, clock = make_apps(tmp_path)
    a, p = TestClient(admin), TestClient(proxy)
    a.post("/deploy", json={"color": "green", "reason": "r"}, headers=chaos())
    a.put("/flags/degraded_mode", json={"value": "on", "idempotency_key": "x"}, headers=clockbot())
    a.post("/switch-back", json={"to_color": "blue", "idempotency_key": "rk"}, headers=clockbot())

    assert a.post("/reset", headers=clockbot()).status_code == 403
    assert a.post("/reset", headers=chaos()).status_code == 200
    assert a.get("/active").json()["color"] == "blue"
    assert a.get("/flags").json() == DEFAULT_FLAGS
    assert a.get("/ledger").json()["entries"] == []

    # the idempotency store is empty too: the reused key is a fresh no-deploy refusal, not a replay
    r = a.post("/switch-back", json={"to_color": "blue", "idempotency_key": "rk"}, headers=clockbot())
    assert r.status_code == 409
    assert "no deploy" in r.json()["error"]


def test_ledger_since_filter(tmp_path):
    proxy, admin, seen, clock = make_apps(tmp_path)
    a = TestClient(admin)
    a.post("/deploy", json={"color": "green", "reason": "r"}, headers=chaos())
    a.post("/switch-back", json={"to_color": "blue", "idempotency_key": "k"}, headers=clockbot())
    a.put("/flags/log_level", json={"value": "debug", "idempotency_key": "k2"}, headers=clockbot())
    entries = a.get("/ledger").json()["entries"]
    assert [e["id"] for e in entries] == [1, 2, 3]

    since = entries[1]["ts"]
    assert [e["id"] for e in a.get(f"/ledger?since={since}").json()["entries"]] == [2, 3]
    assert a.get(f"/ledger?since={since + 1000}").json()["entries"] == []
    assert len(a.get("/ledger").json()["entries"]) == 3


def test_proxy_upstream_down(tmp_path):
    proxy, admin, seen, clock = make_apps(tmp_path, fail_paths=("/checkout",))
    p, a = TestClient(proxy), TestClient(admin)
    r = p.post("/checkout?x=1", json={"items": [], "card": "4111"})
    assert r.status_code == 502
    assert r.json() == {"error": "upstream unavailable"}
    metrics = a.get("/metrics").text
    assert 'platform_requests_total{color="blue",status="502"} 1.0' in metrics


def test_proxy_forwards_request(tmp_path):
    proxy, admin, seen, clock = make_apps(tmp_path)
    p = TestClient(proxy)
    r = p.post(
        "/checkout?x=1&y=2",
        json={"items": [{"sku": "SKU-1", "qty": 2}], "card": "4111"},
        headers={"connection": "downgrade", "upgrade": "h2c", "x-custom": "yes"},
    )
    assert r.status_code == 200
    assert r.headers["x-served-by"] == "blue"
    sent = seen[-1]
    assert sent.url.path == "/checkout"
    assert sent.url.query.decode() == "x=1&y=2"
    assert json.loads(sent.content.decode())["items"][0]["sku"] == "SKU-1"
    # the original host and connection never reach the upstream; httpx adds its own
    assert sent.headers["host"] == "shop-blue:8000"
    assert sent.headers["connection"] != "downgrade"
    forwarded = {k.lower() for k in sent.headers}
    for banned in ("keep-alive", "transfer-encoding", "upgrade"):
        assert banned not in forwarded
    assert sent.headers["x-custom"] == "yes"


def test_metrics_active_color(tmp_path):
    proxy, admin, seen, clock = make_apps(tmp_path)
    a = TestClient(admin)
    assert 'platform_active_color{color="blue"} 1.0' in a.get("/metrics").text
    a.post("/deploy", json={"color": "green", "reason": "r"}, headers=chaos())
    metrics = a.get("/metrics").text
    assert 'platform_active_color{color="green"} 1.0' in metrics
    assert 'platform_active_color{color="blue"} 0.0' in metrics


def test_non_string_inputs_are_400(tmp_path):
    proxy, admin, seen, clock = make_apps(tmp_path)
    a = TestClient(admin, raise_server_exceptions=False)
    assert a.post("/deploy", json={"color": []}, headers=chaos()).status_code == 400
    assert a.put("/flags/log_level", json={"value": ["debug"], "idempotency_key": "n1"},
                 headers=clockbot()).status_code == 400
    assert a.post("/deploy", json={"color": "green"}, headers=chaos()).status_code == 200
    assert a.post("/switch-back", json={"to_color": {"c": 1}, "idempotency_key": "n2"},
                  headers=clockbot()).status_code == 400
