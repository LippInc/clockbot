"""Chaos service tests: a fake clock, a recording MockTransport, temp dirs."""
from __future__ import annotations

import asyncio
import json
import socket
from collections import namedtuple
from pathlib import Path

import httpx

from sandbox.chaos import inject
from sandbox.chaos.app import create_app
from sandbox.chaos.inject import CONTRACT_FAULTS, Settings, load_templates, resolve_params

NOW = 1_764_000_000.0
TEMPLATES = load_templates(str(Path(inject.__file__).with_name("templates.yaml")))
Usage = namedtuple("usage", "total used free")
BURST_PATHS = TEMPLATES["false-alarm"]["inject"]["scanner_burst"]["paths"]


class FakeClock:
    def __init__(self, start: float = NOW) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, delta: float) -> None:
        self.now += delta

    async def sleep(self, delta: float) -> None:
        self.now += delta
        await asyncio.sleep(0)


def make_settings(tmp_path: Path, **overrides) -> Settings:
    values = dict(
        platform_url="http://platform:8081",
        platform_key="k-chaos",
        toxiproxy_url="http://toxiproxy:8474",
        docker_url="http://docker:2375",
        opsapi_url="http://opsapi:7000",
        harness_key="k-harness",
        alertmanager_url="http://alertmanager:9093",
        shop_target="http://platform:8080",
        faults_file=str(tmp_path / "faults.json"),
        truth_dir=str(tmp_path / "truth"),
        log_dir=str(tmp_path / "logs"),
        templates=str(Path(inject.__file__).with_name("templates.yaml")),
        fault_ttl_s=600.0,
        cors_origins="http://localhost:8080,http://127.0.0.1:8080",
    )
    values.update(overrides)
    return Settings(**values)


def make_app(tmp_path: Path, flags: dict | None = None, **setting_overrides):
    calls: list = []
    st = make_settings(tmp_path, **setting_overrides)
    clock = FakeClock()
    outgoing = httpx.AsyncClient(transport=make_transport(calls, flags or {}))
    app = create_app(settings=st, http=outgoing, clock=clock, sleep=clock.sleep)
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")
    return app, clock, calls, client, st


def make_transport(calls: list, flags: dict) -> httpx.MockTransport:
    def safe_json(request: httpx.Request):
        try:
            return json.loads(request.content)
        except Exception:
            return None

    async def handler(request: httpx.Request) -> httpx.Response:
        calls.append({
            "method": request.method,
            "url": str(request.url),
            "path": request.url.path,
            "host": request.url.host,
            "headers": dict(request.headers),
            "json": safe_json(request),
            "params": dict(request.url.params),
        })
        host, path = request.url.host, request.url.path
        if host == "platform":
            if path == "/deploy":
                return httpx.Response(500, json={"error": "boom"}) if flags.get("deploy_fail") \
                    else httpx.Response(200, json={"ok": True})
            if path.startswith("/flags/"):
                return httpx.Response(200, json={"ok": True})
            if path == "/active":
                return httpx.Response(200, json={"color": "blue", "version": "v1", "since": 1.0})
            if path == "/reset":
                return httpx.Response(200, json={"ok": True})
        elif host == "toxiproxy":
            if path == "/proxies/payments" or path == "/reset":
                return httpx.Response(200, json={"ok": True})
            if path.endswith("/toxics"):
                return httpx.Response(200, json={"ok": True})
            if path.endswith("/toxics/chaos_latency"):
                return httpx.Response(404, json={"error": "gone"}) if flags.get("toxic_gone") \
                    else httpx.Response(204)
        elif host == "docker":
            if path == "/containers/json":
                filters = json.loads(request.url.params.get("filters", "{}"))
                svc = [v.split("=", 1)[1] for v in filters.get("label", [])
                       if v.startswith("com.docker.compose.service=")]
                name = svc[0] if svc else "unknown"
                return httpx.Response(200, json=[{"Id": f"cid-{name}", "Names": [f"/{name}"]}])
            if path.startswith("/containers/") and path.endswith("/json"):
                return httpx.Response(200, json={
                    "Id": "selfid",
                    "Config": {"Labels": {"com.docker.compose.project": "clockdemo"}},
                })
            if "/restart" in path:
                return httpx.Response(200, json={"ok": True})
        elif host == "opsapi" and path == "/harness/reset":
            return httpx.Response(500, json={"error": "boom"}) if flags.get("opsapi_fail") \
                else httpx.Response(200, json={"ok": True})
        elif host == "alertmanager" and path == "/api/v2/alerts":
            alerts = [{"labels": {"alertname": "ShopLogVolumeFull"}}] if flags.get("alerts_stuck") else []
            return httpx.Response(200, json=alerts)
        elif host in ("shop-blue", "shop-green") and path == "/health/live":
            return httpx.Response(200, json={"status": "ok"})
        return httpx.Response(404, json={"error": f"unmatched {host}{path}"})

    return httpx.MockTransport(handler)


async def pump(app, cap: int = 30_000) -> bool:
    """Yield to the loop until the app's background tasks are done."""
    for _ in range(cap):
        if all(t.done() for t in list(app.state.tasks)):
            return True
        await asyncio.sleep(0)
    return False


def by_url(calls: list, method: str, path: str) -> list[dict]:
    return [c for c in calls if c["method"] == method and c["path"] == path]


# 1. resolve_params
def test_resolve_params_defaults_and_seed():
    seeded = [n for n, t in TEMPLATES.items() if "seeded" in json.dumps(t["inject"])]
    assert set(seeded) == {"bad-deploy", "disk-fill", "memory-leak", "payments-slow", "false-alarm"}
    for name, tpl in TEMPLATES.items():
        no_seed = resolve_params(tpl, None)
        assert set(no_seed) == set(tpl["inject"])
        assert "default" not in json.dumps(no_seed) and "seeded" not in json.dumps(no_seed)
        assert resolve_params(tpl, 7) == resolve_params(tpl, 7), name
    for name in seeded:
        assert resolve_params(TEMPLATES[name], 8) != resolve_params(TEMPLATES[name], 7), name
    rate7 = resolve_params(TEMPLATES["bad-deploy"], 7)["faults"]["v2_error_rate"]
    assert 0.3 <= rate7 <= 0.7
    slow = resolve_params(TEMPLATES["payments-slow"], 3)["toxiproxy"]
    assert 1300 <= slow["latency_ms"] <= 1800 and isinstance(slow["latency_ms"], int)
    assert slow["jitter_ms"] == 100
    leak = resolve_params(TEMPLATES["memory-leak"], None)
    assert leak["faults"] == {"leak_kb_per_request": 40, "leak_prefill_mb": 130}
    assert leak["prefill_window_s"] == 5


# 2. bad-deploy
async def test_bad_deploy(tmp_path):
    app, clock, calls, client, st = make_app(tmp_path)
    r = await client.post("/break/bad-deploy", json={})
    assert r.status_code == 200
    rec = r.json()
    assert rec["state"] == "active" and rec["seed"] is None
    assert rec["template"] == "bad-deploy" and "expect" not in rec  # the truth lives with the grader
    assert rec["expires_at"] == rec["injected_at"] + 600.0
    deploys = by_url(calls, "POST", "/deploy")
    assert len(deploys) == 1
    d = deploys[0]
    assert d["url"] == "http://platform:8081/deploy"
    assert d["headers"]["x-platform-key"] == "k-chaos"
    assert d["headers"]["x-actor"] == "deploy-bot"
    assert d["json"] == {"color": "green", "reason": "release v2: new pricing module"}
    faults = json.loads(Path(st.faults_file).read_text())
    assert faults["v2_error_rate"] == 0.5 and faults["epoch"] == rec["epoch"]
    got = await client.get(f"/truth/{rec['run_id']}")
    assert got.status_code == 200 and got.json()["template"] == "bad-deploy"


# 3. disk-fill
def _growing_usage(path: str) -> Usage:
    used = sum(p.stat().st_size for p in Path(path).rglob("*") if p.is_file())
    return Usage(4_000_000, used, 4_000_000 - used)


async def test_disk_fill(tmp_path, monkeypatch):
    app, clock, calls, client, st = make_app(tmp_path)
    blue = Path(st.log_dir, "blue")
    blue.mkdir(parents=True)
    (blue / "app.log.1").write_bytes(b"junk")
    monkeypatch.setattr(inject, "disk_usage", _growing_usage)
    r = await client.post("/break/disk-fill", json={})
    assert r.status_code == 200
    puts = [c for c in calls if c["method"] == "PUT" and c["path"].startswith("/flags/")]
    assert len(puts) == 1 and puts[0]["path"] == "/flags/log_level"
    assert puts[0]["headers"]["x-actor"] == "dev:sam" and puts[0]["json"]["value"] == "debug"
    faults = json.loads(Path(st.faults_file).read_text())
    assert faults["debug_log_bytes"] == 4096
    assert (blue / "app.log.1").read_bytes() == b"junk"  # existing names are skipped
    rotated = sorted(p for p in blue.glob("app.log.[0-9]*") if p.stat().st_size == 1_000_000)
    assert len(rotated) == 4  # 1 MB each against a 4 MB fake volume, stop at ratio 0.78
    for f in rotated:
        for line in f.read_bytes().splitlines():
            rec = json.loads(line)
            assert rec["level"] == "DEBUG" and len(rec["debug_dump"]) > 0


async def test_disk_fill_stuck_ratio_stops_at_64(tmp_path, monkeypatch):
    app, clock, calls, client, st = make_app(tmp_path)
    Path(st.log_dir, "blue").mkdir(parents=True)
    monkeypatch.setattr(inject, "disk_usage", lambda path: Usage(100, 0, 100))
    r = await client.post("/break/disk-fill", json={})
    assert r.status_code == 200
    rotated = list(Path(st.log_dir, "blue").glob("app.log.[0-9]*"))
    assert len(rotated) == inject.MAX_PREFILL_FILES


# 4. memory-leak
async def test_memory_leak(tmp_path):
    app, clock, calls, client, st = make_app(tmp_path)
    r = await client.post("/break/memory-leak", json={})
    assert r.status_code == 200
    faults = json.loads(Path(st.faults_file).read_text())
    assert faults["leak_kb_per_request"] == 40 and faults["leak_prefill_mb"] == 130
    assert faults["prefill_deadline"] == NOW + 5.0
    assert faults["epoch"] == r.json()["epoch"]


# 5. payments-down and payments-slow
async def test_payments_down_and_slow(tmp_path):
    app, clock, calls, client, st = make_app(tmp_path)
    r = await client.post("/break/payments-down", json={})
    assert r.status_code == 200
    off = by_url(calls, "POST", "/proxies/payments")
    assert len(off) == 1 and off[0]["json"] == {"enabled": False}

    app2, clock2, calls2, client2, st2 = make_app(tmp_path / "slow")
    r2 = await client2.post("/break/payments-slow", json={"seed": 5})
    assert r2.status_code == 200
    lat = r2.json()["params"]["toxiproxy"]["latency_ms"]
    assert 1300 <= lat <= 1800
    toxics = by_url(calls2, "POST", "/proxies/payments/toxics")
    assert len(toxics) == 1
    assert toxics[0]["json"]["name"] == "chaos_latency"
    assert toxics[0]["json"]["attributes"]["latency"] == lat
    assert toxics[0]["json"]["attributes"]["jitter"] == 100


# 6. false-alarm burst
async def test_false_alarm_burst(tmp_path):
    app, clock, calls, client, st = make_app(tmp_path)
    r = await client.post("/break/false-alarm", json={})
    assert r.status_code == 200
    assert await pump(app)

    def burst_count() -> int:
        return len([c for c in calls if c["method"] == "GET" and c["path"] in BURST_PATHS])

    count = burst_count()
    assert 475 <= count <= 525  # rps 20 x duration 25, within 5 percent
    for _ in range(50):
        await asyncio.sleep(0)
    assert burst_count() == count  # the burst stopped


# 7. second break: 409, then force reverts the first
async def test_second_break_conflict_and_force(tmp_path):
    app, clock, calls, client, st = make_app(tmp_path)
    r1 = await client.post("/break/payments-slow", json={})
    first = r1.json()
    r409 = await client.post("/break/bad-deploy", json={})
    assert r409.status_code == 409 and r409.json()["active_run"] == first["run_id"]
    calls.clear()
    r2 = await client.post("/break/bad-deploy", json={"force": True})
    assert r2.status_code == 200
    urls = [(c["method"], c["url"]) for c in calls]
    re_enable = urls.index(("POST", "http://toxiproxy:8474/proxies/payments"))
    delete = urls.index(("DELETE", "http://toxiproxy:8474/proxies/payments/toxics/chaos_latency"))
    deploy = urls.index(("POST", "http://platform:8081/deploy"))
    assert re_enable < deploy and delete < deploy
    assert calls[re_enable]["json"] == {"enabled": True}
    runs = (await client.get("/runs")).json()["runs"]
    states = {r["run_id"]: r["state"] for r in runs}
    assert states[first["run_id"]] == "cancelled" and states[r2.json()["run_id"]] == "active"
    assert (await client.get("/status")).json()["active_run"] == r2.json()["run_id"]


# 8. failing step reverts what was applied
async def test_failing_step_reverts(tmp_path):
    app, clock, calls, client, st = make_app(tmp_path, flags={"deploy_fail": True})
    r = await client.post("/break/bad-deploy", json={})
    assert r.status_code == 502 and r.json()["failed_step"] == "deploy"
    faults = json.loads(Path(st.faults_file).read_text())
    status = (await client.get("/status")).json()
    assert faults == {**CONTRACT_FAULTS, "epoch": status["epoch"]}
    assert list(Path(st.truth_dir).glob("r-*.json")) == []
    assert status["active_run"] is None


# 9. expiry
async def test_expiry_runs_reverts(tmp_path):
    app, clock, calls, client, st = make_app(tmp_path)
    r = await client.post("/break/payments-down", json={})
    rec = r.json()
    assert rec["state"] == "active" and rec["expires_at"] == NOW + 600.0
    clock.advance(601.0)
    assert await pump(app)
    enabled = [c for c in calls if c["method"] == "POST" and c["path"] == "/proxies/payments"
               and c["json"] == {"enabled": True}]
    assert enabled, "expiry must re-enable the proxy"
    got = await client.get(f"/truth/{rec['run_id']}")
    assert got.json()["state"] == "expired"
    assert (await client.get("/status")).json()["active_run"] is None


# 10. reset
async def test_reset_full_order(tmp_path):
    app, clock, calls, client, st = make_app(tmp_path)
    logs = Path(st.log_dir)
    (logs / "blue").mkdir(parents=True)
    (logs / "green").mkdir()
    (logs / "blue" / "app.log").write_bytes(b"content")
    (logs / "blue" / "app.log.5").write_bytes(b"old")
    (logs / "green" / "app.log.3").write_bytes(b"old")
    first = (await client.post("/break/payments-down", json={})).json()
    calls.clear()
    r = await client.post("/reset")
    assert r.status_code == 200 and r.json()["ok"] is True
    body = r.json()
    assert body["epoch"] != first["epoch"]
    ops_idx = next(i for i, c in enumerate(calls) if c["path"] == "/harness/reset")
    seq = [(c["method"], c["url"].split("?")[0]) for c in calls[:ops_idx + 1]]
    assert seq == [
        ("POST", "http://toxiproxy:8474/proxies/payments"),   # cancel_run revert
        ("POST", "http://platform:8081/reset"),
        ("POST", "http://toxiproxy:8474/reset"),
        ("GET", f"http://docker:2375/containers/{socket.gethostname()}/json"),
        ("GET", "http://docker:2375/containers/json"),
        ("POST", "http://docker:2375/containers/cid-shop-blue/restart"),
        ("GET", "http://docker:2375/containers/json"),
        ("POST", "http://docker:2375/containers/cid-shop-green/restart"),
        ("POST", "http://opsapi:7000/harness/reset"),
    ]
    restarts = [c for c in calls if "/restart" in c["path"]]
    assert all(c["params"].get("t") == "2" for c in restarts)
    filters = [json.loads(c["params"]["filters"]) for c in calls if c["path"] == "/containers/json"]
    assert filters[0]["label"] == ["com.docker.compose.service=shop-blue",
                                   "com.docker.compose.project=clockdemo"]
    ops = by_url(calls, "POST", "/harness/reset")[0]
    assert ops["headers"]["x-harness-key"] == "k-harness"
    plat = [c for c in calls if c["url"] == "http://platform:8081/reset"][0]
    assert plat["headers"].get("x-platform-key") == "k-chaos"  # the platform refuses a keyless reset
    assert ops["json"]["epoch"] == body["epoch"]
    assert not (logs / "blue" / "app.log.5").exists()
    assert not (logs / "green" / "app.log.3").exists()
    assert (logs / "blue" / "app.log").read_bytes() == b""
    faults = json.loads(Path(st.faults_file).read_text())
    assert faults == {**CONTRACT_FAULTS, "epoch": body["epoch"]}
    cancelled = (await client.get(f"/truth/{first['run_id']}")).json()
    assert cancelled["state"] == "cancelled"
    health_hosts = {c["host"] for c in calls if c["path"] == "/health/live"}
    assert health_hosts == {"shop-blue", "shop-green"}
    assert by_url(calls, "GET", "/api/v2/alerts")


async def test_reset_opsapi_fail_is_503(tmp_path):
    app, clock, calls, client, st = make_app(tmp_path, flags={"opsapi_fail": True})
    r = await client.post("/reset")
    assert r.status_code == 503
    body = r.json()
    assert body["ok"] is False and body["failed_step"] == "opsapi_reset"
    assert [s["step"] for s in body["steps"]] == [
        "cancel_run", "faults_default", "platform_reset", "toxiproxy_reset",
        "clear_logs", "restart_shops", "opsapi_reset"]
    assert not any(c["host"] in ("shop-blue", "shop-green", "alertmanager") for c in calls)


async def test_reset_alerts_stuck_times_out(tmp_path):
    app, clock, calls, client, st = make_app(tmp_path, flags={"alerts_stuck": True})
    before = clock.now
    r = await client.post("/reset")
    assert r.status_code == 503
    body = r.json()
    assert body["ok"] is False and body["failed_step"] == "wait_healthy"
    assert clock.now - before >= 60.0
    health = [c for c in calls if c["path"] == "/health/live"]
    assert len(health) >= 61  # polled until the deadline


# 11. missing keys
async def test_missing_platform_key(tmp_path):
    app, clock, calls, client, st = make_app(tmp_path, platform_key=None)
    r = await client.post("/break/bad-deploy", json={})
    assert r.status_code == 500 and r.json()["error"] == "PLATFORM_KEY not set"
    assert calls == []
    assert not Path(st.faults_file).exists()


async def test_missing_harness_key(tmp_path):
    app, clock, calls, client, st = make_app(tmp_path, harness_key=None)
    r = await client.post("/reset")
    assert r.status_code == 500 and r.json()["error"] == "HARNESS_KEY not set"
    assert calls == []
    assert (await client.get("/status")).json()["active_run"] is None


# 12. path traversal on /truth
async def test_truth_refuses_traversal(tmp_path):
    app, clock, calls, client, st = make_app(tmp_path)
    (tmp_path / "secret.json").write_text('{"marker": "outside"}', encoding="utf-8")
    real = (await client.post("/break/bad-deploy", json={})).json()["run_id"]
    for bad in ["/truth/..%2fsecret", "/truth/..\\secret", "/truth/r-20251127T000000Z-XXXX",
                "/truth/r-short", "/truth/..%2e%2fsecret"]:
        r = await client.get(bad)
        assert r.status_code in (400, 404), bad
        assert "outside" not in r.text
    ok = await client.get(f"/truth/{real}")
    assert ok.status_code == 200


# 13. CORS
async def test_cors(tmp_path):
    app, clock, calls, client, st = make_app(tmp_path)
    good = await client.options("/scenarios", headers={
        "Origin": "http://localhost:8080", "Access-Control-Request-Method": "POST"})
    assert good.headers.get("access-control-allow-origin") == "http://localhost:8080"
    evil = await client.options("/scenarios", headers={
        "Origin": "http://evil.example", "Access-Control-Request-Method": "POST"})
    assert "access-control-allow-origin" not in evil.headers


# 14. panel
async def test_panel_lists_all_templates(tmp_path):
    app, clock, calls, client, st = make_app(tmp_path)
    r = await client.get("/")
    assert r.status_code == 200
    for name, tpl in TEMPLATES.items():
        assert tpl["title"] in r.text, name
    assert "/break/" in r.text and "/reset" in r.text
    scen = (await client.get("/scenarios")).json()["scenarios"]
    assert {s["name"] for s in scen} == set(TEMPLATES)


async def test_break_with_no_body_works(tmp_path):
    # The panel's buttons send a POST with no body at all.
    app, clock, calls, client, st = make_app(tmp_path)
    r = await client.post("/break/false-alarm")
    assert r.status_code == 200, r.text
