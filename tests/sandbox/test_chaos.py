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


# ---- fault variants ------------------------------------------------------------------------------------
import gzip  # noqa: E402
import hashlib  # noqa: E402

import pytest  # noqa: E402

from sandbox.chaos.inject import load_variants  # noqa: E402

VARIANTS = load_variants(str(Path(inject.__file__).with_name("templates.yaml")))
SIX = ["bad-deploy", "disk-fill", "memory-leak", "payments-down", "false-alarm", "payments-slow"]
DUMP_NAME = "memprofile-7.bin"
# What each of the six injected (params, faults file, outgoing writes, burst targets, files written), hashed.
# Recorded from the code before the variants were added, by the same fingerprint as below.
SIX_BEFORE = {
    "bad-deploy/None": "0d16e046861c4ca5", "bad-deploy/7": "e2ebb3d9082aff40", "bad-deploy/11": "61c71d1c4f0f81c2",
    "disk-fill/None": "cdfc0e29676e20d2", "disk-fill/7": "bb6c6bfc2cddbcc4", "disk-fill/11": "7bad516ce39c26f5",
    "memory-leak/None": "cd26f0fd9f7bff63", "memory-leak/7": "aeb8baf1ac5432de", "memory-leak/11": "3589fa57b983fba7",
    "payments-down/None": "0551f85ac5cb1c96", "payments-down/7": "0551f85ac5cb1c96",
    "payments-down/11": "0551f85ac5cb1c96",
    "false-alarm/None": "0c4e98e50ae865af", "false-alarm/7": "09757ea0675a345d", "false-alarm/11": "0c4e98e50ae865af",
    "payments-slow/None": "15e26d5c930e331a", "payments-slow/7": "986ab97c69f0b6c1",
    "payments-slow/11": "780da3612592cbb7",
}


async def inject_fingerprint(tmp_path: Path, name: str, seed) -> str:
    app, clock, calls, client, st = make_app(tmp_path)
    Path(st.log_dir, "blue").mkdir(parents=True)
    r = await client.post(f"/break/{name}", json={"seed": seed})
    assert r.status_code == 200, r.text
    await pump(app)
    rec = r.json()
    fpath = Path(st.faults_file)
    faults = json.loads(fpath.read_text()) if fpath.exists() else None
    if faults is not None:
        faults.pop("epoch")
        faults["prefill_deadline"] = faults["prefill_deadline"] - NOW if faults["prefill_deadline"] else 0
    out_calls = [(c["method"], c["url"], c["json"], c["headers"].get("x-actor")) for c in calls
                 if c["host"] != "platform" or c["path"] != "/active"]
    burst = sorted({c[1] for c in out_calls if c[0] == "GET"})
    out_calls = [c for c in out_calls if c[0] != "GET"]
    files = sorted((p.name, p.stat().st_size) for p in Path(st.log_dir).rglob("*") if p.is_file())
    data = {"params": rec["params"], "faults": faults, "calls": out_calls, "burst_urls": burst,
            "burst_count_band": len([c for c in calls if c["method"] == "GET" and c["path"] in BURST_PATHS]) // 100,
            "files": files}
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()[:16]


async def test_the_six_templates_inject_exactly_as_before_the_variants(tmp_path, monkeypatch):
    monkeypatch.setattr(inject, "disk_usage", _growing_usage)
    got = {}
    for name in SIX:
        for seed in (None, 7, 11):
            got[f"{name}/{seed}"] = await inject_fingerprint(tmp_path / f"{name}-{seed}", name, seed)
    assert got == SIX_BEFORE


async def test_the_fingerprint_sees_a_changed_injection(tmp_path, monkeypatch):
    # known-bad: one changed default in a template must change its fingerprint
    monkeypatch.setattr(inject, "disk_usage", _growing_usage)
    before = await inject_fingerprint(tmp_path / "a", "bad-deploy", None)
    bent = dict(TEMPLATES["bad-deploy"], inject={**TEMPLATES["bad-deploy"]["inject"],
                                                  "faults": {"v2_error_rate": {"default": 0.6, "seeded": [0.3, 0.7]}}})
    monkeypatch.setattr(inject, "load_templates", lambda path: {**TEMPLATES, "bad-deploy": bent})
    assert await inject_fingerprint(tmp_path / "b", "bad-deploy", None) != before == SIX_BEFORE["bad-deploy/None"]


def test_variants_are_apart_from_the_six():
    assert set(VARIANTS) == {"orders-db-pool", "profiler-dump", "deploy-and-slow-payments"}
    assert not set(VARIANTS) & set(TEMPLATES)
    assert set(TEMPLATES) == set(SIX)


def test_variant_params_seeded_in_range_and_repeatable():
    for name, tpl in VARIANTS.items():
        assert resolve_params(tpl, 7) == resolve_params(tpl, 7), name
        assert resolve_params(tpl, 7) != resolve_params(tpl, 8), name
        assert "seeded" not in json.dumps(resolve_params(tpl, None)), name
    for seed in range(40):
        pool = resolve_params(VARIANTS["orders-db-pool"], seed)["faults"]
        assert 320 <= pool["db_hold_ms"] <= 420 and isinstance(pool["db_hold_ms"], int)
        assert pool["db_pool_size"] == 2 and pool["db_pool_timeout_s"] == 1.5
        dump = resolve_params(VARIANTS["profiler-dump"], seed)["dump_file"]
        assert 0.88 <= dump["fill_ratio"] <= 0.93 and dump["name"] == DUMP_NAME
        combo = resolve_params(VARIANTS["deploy-and-slow-payments"], seed)
        assert 0.3 <= combo["faults"]["v2_error_rate"] <= 0.7
        assert 1300 <= combo["toxiproxy"]["latency_ms"] <= 1800 and combo["toxiproxy"]["jitter_ms"] == 100
    assert resolve_params(VARIANTS["orders-db-pool"], None)["faults"]["db_hold_ms"] == 360
    assert resolve_params(VARIANTS["profiler-dump"], None)["dump_file"]["fill_ratio"] == 0.9


def platform_and_proxy_writes(calls: list) -> list[tuple]:
    return [(c["method"], c["path"]) for c in calls if c["method"] != "GET"]


async def test_orders_db_pool_sets_only_the_pool_faults(tmp_path):
    app, clock, calls, client, st = make_app(tmp_path)
    r = await client.post("/break/orders-db-pool", json={"seed": 11})
    assert r.status_code == 200, r.text
    hold = resolve_params(VARIANTS["orders-db-pool"], 11)["faults"]["db_hold_ms"]
    faults = json.loads(Path(st.faults_file).read_text())
    assert faults == {**CONTRACT_FAULTS, "db_pool_size": 2, "db_hold_ms": hold, "db_pool_timeout_s": 1.5,
                      "epoch": r.json()["epoch"]}
    assert platform_and_proxy_writes(calls) == []  # no flag, no deploy, no toxic
    assert not Path(st.log_dir).exists() or not any(Path(st.log_dir).rglob("*"))


async def test_profiler_dump_fills_the_active_folder_with_an_incompressible_file(tmp_path, monkeypatch):
    monkeypatch.setattr(inject, "disk_usage", _growing_usage)
    app, clock, calls, client, st = make_app(tmp_path)
    r = await client.post("/break/profiler-dump", json={"seed": 5})
    assert r.status_code == 200, r.text
    fill = r.json()["params"]["dump_file"]["fill_ratio"]
    files = [p for p in Path(st.log_dir).rglob("*") if p.is_file()]
    assert files == [Path(st.log_dir, "blue", DUMP_NAME)]  # blue is the active color in the fake platform
    used = _growing_usage(st.log_dir)
    assert fill <= used.used / used.total < fill + inject.DUMP_CHUNK / used.total
    head = files[0].read_bytes()[:1024 * 1024]
    assert len(gzip.compress(head)) > 0.99 * len(head)  # compressing it frees nothing
    assert platform_and_proxy_writes(calls) == []
    assert not Path(st.faults_file).exists()  # no in-app fault knob is touched


async def test_profiler_dump_never_writes_past_its_cap(tmp_path, monkeypatch):
    monkeypatch.setattr(inject, "disk_usage", lambda path: Usage(100, 0, 100))  # a probe stuck at empty
    app, clock, calls, client, st = make_app(tmp_path)
    assert (await client.post("/break/profiler-dump", json={})).status_code == 200
    assert Path(st.log_dir, "blue", DUMP_NAME).stat().st_size == 30 * 1024 * 1024


@pytest.mark.parametrize("bad", ["../x.bin", "app.log", "app.log.3", ".hidden", "a/b.bin", ""])
def test_dump_file_name_must_be_a_plain_new_file(tmp_path, bad):
    rt = inject.Runtime(settings=make_settings(tmp_path), http=None, clock=lambda: NOW, sleep=None)
    with pytest.raises(ValueError):
        inject._dump_target(rt, "blue", bad)


async def test_deploy_and_slow_payments_sets_both_faults(tmp_path):
    app, clock, calls, client, st = make_app(tmp_path)
    r = await client.post("/break/deploy-and-slow-payments", json={"seed": 3})
    assert r.status_code == 200, r.text
    p = resolve_params(VARIANTS["deploy-and-slow-payments"], 3)
    faults = json.loads(Path(st.faults_file).read_text())
    assert faults == {**CONTRACT_FAULTS, "v2_error_rate": p["faults"]["v2_error_rate"], "epoch": r.json()["epoch"]}
    [deploy] = by_url(calls, "POST", "/deploy")
    assert deploy["json"] == {"color": "green", "reason": "release v2: new pricing module"}
    assert deploy["headers"]["x-actor"] == "deploy-bot"
    [toxic] = by_url(calls, "POST", "/proxies/payments/toxics")
    assert toxic["json"]["attributes"] == {"latency": p["toxiproxy"]["latency_ms"], "jitter": 100}
    assert by_url(calls, "POST", "/proxies/payments") == []  # slow, never disabled
    assert [c["path"] for c in calls if c["method"] == "PUT"] == []


def variant_leftovers(st: Settings) -> list[str]:
    """Every variant fault still in the world the chaos service owns (the faults file and the log volume)."""
    left = []
    fpath = Path(st.faults_file)
    faults = json.loads(fpath.read_text()) if fpath.exists() else {}
    for key in ("db_pool_size", "db_hold_ms", "db_pool_timeout_s"):
        if faults.get(key):
            left.append(f"faults file still sets {key}")
    if faults.get("v2_error_rate", CONTRACT_FAULTS["v2_error_rate"]) != CONTRACT_FAULTS["v2_error_rate"]:
        left.append("faults file still sets v2_error_rate")
    left += [f"dump file {p.name} still there" for p in Path(st.log_dir).rglob(DUMP_NAME)]
    return left


def test_the_leftover_check_sees_a_reset_that_left_a_fault(tmp_path):
    # known-bad: a world where the pool knob and the dump file survived must be reported, both of them
    st = make_settings(tmp_path)
    Path(st.faults_file).write_text(json.dumps({**CONTRACT_FAULTS, "db_pool_size": 2}))
    Path(st.log_dir, "blue").mkdir(parents=True)
    Path(st.log_dir, "blue", DUMP_NAME).write_bytes(b"x")
    assert variant_leftovers(st) == ["faults file still sets db_pool_size", f"dump file {DUMP_NAME} still there"]


@pytest.mark.parametrize("restarted", [False, True], ids=["same-process", "chaos-restarted"])
@pytest.mark.parametrize("name", ["orders-db-pool", "profiler-dump", "deploy-and-slow-payments"])
async def test_reset_clears_every_variant_fault(tmp_path, monkeypatch, name, restarted):
    monkeypatch.setattr(inject, "disk_usage", _growing_usage)
    app, clock, calls, client, st = make_app(tmp_path)
    Path(st.log_dir, "blue").mkdir(parents=True)
    assert (await client.post(f"/break/{name}", json={"seed": 9})).status_code == 200
    assert variant_leftovers(st), "the break must leave something for the reset to clear"
    if restarted:
        # the chaos process restarted after the break: it has no run to revert, so the reset alone must clear it
        app, clock, calls, client, st = make_app(tmp_path)
    calls.clear()
    r = await client.post("/reset")
    assert r.status_code == 200 and r.json()["ok"] is True
    assert variant_leftovers(st) == []
    assert json.loads(Path(st.faults_file).read_text()) == {**CONTRACT_FAULTS, "epoch": r.json()["epoch"]}
    # the deploy and the latency toxic live in the platform and toxiproxy: reset resets both
    assert {c["host"] for c in by_url(calls, "POST", "/reset")} == {"platform", "toxiproxy"}


async def test_expiry_and_force_clear_the_dump_and_the_pool(tmp_path, monkeypatch):
    monkeypatch.setattr(inject, "disk_usage", _growing_usage)
    app, clock, calls, client, st = make_app(tmp_path)
    Path(st.log_dir, "blue").mkdir(parents=True)
    first = (await client.post("/break/profiler-dump", json={})).json()
    assert variant_leftovers(st)
    second = await client.post("/break/orders-db-pool", json={"force": True})  # cancels the dump first
    assert second.status_code == 200
    assert variant_leftovers(st) == ["faults file still sets db_pool_size", "faults file still sets db_hold_ms",
                                     "faults file still sets db_pool_timeout_s"]
    assert (await client.get(f"/truth/{first['run_id']}")).json()["state"] == "cancelled"
    clock.advance(601.0)
    assert await pump(app)
    assert variant_leftovers(st) == []
    assert (await client.get(f"/truth/{second.json()['run_id']}")).json()["state"] == "expired"


async def test_scenarios_keep_the_six_and_list_the_variants_apart(tmp_path):
    app, clock, calls, client, st = make_app(tmp_path)
    body = (await client.get("/scenarios")).json()
    assert [s["name"] for s in body["scenarios"]] == list(TEMPLATES)
    assert [s["name"] for s in body["variants"]] == list(VARIANTS)
    page = (await client.get("/")).text
    for tpl in VARIANTS.values():
        assert tpl["title"] in page
    assert page.index("Variants") > max(page.index(t["title"]) for t in TEMPLATES.values())
    assert (await client.post("/break/orders-db-pool")).status_code == 200  # a panel button sends no body
    assert (await client.post("/break/no-such-variant", json={})).status_code == 404
