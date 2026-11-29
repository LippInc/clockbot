"""MED-1: a request from the owner's app network reaches the ops API's /health and alert intake only.

The ops API learns its own address on Clockbot's ops network from CLOCKBOT_OPS_TRUSTED_ALIAS (an alias that exists on
that network only) and the subnet from its connected route. A request is from the ops network when it was accepted on
that address and the peer is in that subnet. Everything else gets /health, /v1/alerts/in/<id>, /v1/alerts/webhook,
and a 403 that says why for any other route.
"""
from __future__ import annotations

import json

import httpx
import pytest

from clockbot.opsapi import config, origin
from clockbot.opsapi.app import create_app
from tests.opsapi.test_profile_ops import FakeDriver, FakeReadings

OPS_IP, OPS_NET = "172.30.4.3", "172.30.4.0/24"      # the ops API on Clockbot's ops network
APP_IP, APP_PEER = "172.21.0.5", "172.21.0.9"        # the ops API on the owner's app network, and an app container
# /proc/net/route as the ops API's container shows it: the two connected networks, no default route (opsnet is
# internal; the app network's default route is listed too)
ROUTES = ("Iface\tDestination\tGateway \tFlags\tRefCnt\tUse\tMetric\tMask\t\tMTU\tWindow\tIRTT\n"
          "eth1\t00000000\t010015AC\t0003\t0\t0\t0\t00000000\t0\t0\t0\n"
          "eth0\t00041EAC\t00000000\t0001\t0\t0\t0\t00FFFFFF\t0\t0\t0\n"
          "eth1\t000015AC\t00000000\t0001\t0\t0\t0\t0000FFFF\t0\t0\t0\n")
HOOK_TOKEN = "hook-test-token"
AM_BODY = {"version": "4", "status": "firing", "alerts": [{
    "status": "firing", "fingerprint": "f0001", "labels": {"alertname": "ServiceDown", "service": "web"},
    "annotations": {}, "startsAt": "2026-01-01T00:00:00Z", "endsAt": "0001-01-01T00:00:00Z"}]}
CLOSED = [("GET", "/v1/state"), ("GET", "/v1/summary"), ("GET", "/v1/oplog"), ("GET", "/v1/pages"),
          ("GET", "/v1/approvals"), ("GET", "/v1/audit/anchors/inc-1"), ("POST", "/v1/lockdown"),
          ("POST", "/v1/kill"), ("GET", "/v1/services"), ("POST", "/v1/reload"), ("POST", "/harness/reset"),
          ("GET", "/openapi.json"), ("GET", "/health/"), ("GET", "/v1/alerts/in/a/../../oplog"),
          ("GET", "/v1/alerts")]


# The ops API runs on a setup file (part 2's legacy lane): one Docker service and the alertmanager source the webhook
# route stands for, on the bearer HOOK_TOKEN.
SETUP = """version: 1
app: {name: notes}
services:
  web: {platform: {kind: docker, project: p, service: web}, health: "http://web:8000/healthz", stateless: true}
actions:
  restart_web: {verb: restart, targets: [web], mode: watch}
alerts:
  sources: [{id: am, kind: alertmanager, secret_env: ORIGIN_AM_TOKEN, service_label: service}]
"""


def on_a_file(tmp_path, monkeypatch) -> dict:
    """Point CLOCKBOT_PROFILE at SETUP; the create_app arguments a file needs (a driver table, a readings source)."""
    path = tmp_path / "setup" / "clockbot.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(SETUP, encoding="utf-8")
    monkeypatch.setenv("CLOCKBOT_PROFILE", str(path))
    monkeypatch.setenv("ORIGIN_AM_TOKEN", HOOK_TOKEN)
    readings = FakeReadings(lambda: 1_800_000_000.0)
    return {"drivers": {"docker": FakeDriver(readings)}, "readings": readings}


def resolve_ok(name):
    assert name == "opsapi-ops"
    return [origin.ipaddress.IPv4Address(OPS_IP)]


def guarded(tmp_path, monkeypatch, alias="opsapi-ops"):
    kw = on_a_file(tmp_path, monkeypatch)
    monkeypatch.setenv(origin.ENV, alias)
    monkeypatch.setattr(origin, "_resolve_v4", resolve_ok)
    monkeypatch.setattr(origin, "_read_routes", lambda: ROUTES)
    monkeypatch.setattr(origin, "_is_local", lambda ip: True, raising=False)   # OPS_IP is this container's here
    s = config.Settings(data_dir=tmp_path / "data", agent_key="agent-test-key", approval_token="approve-test-token",
                        harness_key="h")
    return create_app(s, http=httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(503))), **kw)


def client(app, local, peer):
    """A client whose request the ops API accepted on `local` from `peer` (ASGI scope server and client)."""
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=(peer, 40000)),
                             base_url=f"http://{local}:7000")


async def test_from_the_app_network_only_health_and_alert_intake_answer(tmp_path, monkeypatch):
    app = guarded(tmp_path, monkeypatch)
    async with client(app, APP_IP, APP_PEER) as c:
        assert (await c.get("/health")).json() == {"ok": True}
        for method, path in CLOSED:
            r = await c.request(method, path, json={"by": "dashboard", "reason": "from the app network"})
            assert r.status_code == 403, (method, path, r.status_code, r.text)
            assert r.json() == {"detail": "this route answers only on Clockbot's own network"}
        no_bearer = await c.post("/v1/alerts/webhook", json=AM_BODY)
        assert no_bearer.status_code == 401                       # the intake route keeps its own token
        ok = await c.post("/v1/alerts/webhook", json=AM_BODY, headers={"Authorization": f"Bearer {HOOK_TOKEN}"})
        assert ok.status_code == 200 and ok.json()["received"] == 1
        per_source = await c.post("/v1/alerts/in/am", json=AM_BODY)
        assert per_source.status_code == 401 and per_source.json() == {"refused": "bad_signature"}  # reached the route
    # the lockdown that was refused did not happen
    async with client(app, OPS_IP, "172.30.4.7") as c:
        assert (await c.get("/v1/state")).json()["lockdown"]["locked"] is False


async def test_on_the_ops_network_nothing_changes(tmp_path, monkeypatch):
    app = guarded(tmp_path, monkeypatch)
    async with client(app, OPS_IP, "172.30.4.7") as c:      # the dashboard, on opsnet, with no key
        assert (await c.get("/v1/summary")).status_code == 200
        assert (await c.get("/v1/oplog")).status_code == 200
        assert (await c.get("/v1/services")).status_code == 401     # keyed routes keep their key
        r = await c.post("/v1/lockdown", json={"by": "dashboard", "reason": "test"})
        assert r.status_code == 200 and r.json()["locked"] is True
        r = await c.post("/v1/unlock", json={"by": "dashboard"}, headers={"X-Approval-Token": "approve-test-token"})
        assert r.status_code == 200 and r.json()["locked"] is False
    async with client(app, "127.0.0.1", "127.0.0.1") as c:   # inside the ops API's own container
        assert (await c.get("/v1/oplog")).status_code == 200


async def test_the_ops_address_reached_from_outside_the_ops_subnet_is_refused(tmp_path, monkeypatch):
    """Linux accepts a packet for any own address on any interface: an app container that routes the ops-network
    address through the ops API's app interface arrives on OPS_IP with its app-network source."""
    app = guarded(tmp_path, monkeypatch)
    async with client(app, OPS_IP, APP_PEER) as c:
        assert (await c.get("/v1/oplog")).status_code == 403
        assert (await c.post("/v1/lockdown", json={})).status_code == 403
        assert (await c.get("/health")).status_code == 200
    async with client(app, APP_IP, "172.30.4.7") as c:        # an ops-subnet source on the app address
        assert (await c.get("/v1/oplog")).status_code == 403


async def test_off_when_the_setting_is_not_given(tmp_path, monkeypatch):
    app = guarded(tmp_path, monkeypatch, alias="")
    async with client(app, APP_IP, APP_PEER) as c:
        assert (await c.get("/v1/oplog")).status_code == 200


def test_a_name_that_does_not_resolve_stops_the_start_naming_the_setting(tmp_path, monkeypatch):
    def nx(name):
        raise OSError(-2, "Name or service not known")
    monkeypatch.setattr(origin, "_resolve_v4", nx)
    with pytest.raises(SystemExit) as e:
        origin.trusted_networks(["opsapi-opz"], resolve=nx, routes=lambda: ROUTES, sleep=lambda s: None)
    assert "CLOCKBOT_OPS_TRUSTED_ALIAS=opsapi-opz" in str(e.value) and "does not resolve" in str(e.value)
    with pytest.raises(SystemExit) as e:                      # resolves, but not to an address of this container
        origin.trusted_networks(["web"], resolve=lambda n: [origin.ipaddress.IPv4Address("10.9.9.9")],
                                routes=lambda: ROUTES, sleep=lambda s: None)
    assert "CLOCKBOT_OPS_TRUSTED_ALIAS=web" in str(e.value)
    monkeypatch.setenv(origin.ENV, "opsapi-opz")
    monkeypatch.setattr(origin.time, "sleep", lambda s: None)
    kw = on_a_file(tmp_path, monkeypatch)
    s = config.Settings(data_dir=tmp_path / "data", agent_key="agent-test-key", approval_token="a", harness_key="h")
    with pytest.raises(SystemExit) as e:
        create_app(s, **kw)
    assert "CLOCKBOT_OPS_TRUSTED_ALIAS=opsapi-opz" in str(e.value)


def test_connected_networks_reads_proc_net_route():
    assert [str(n) for n in origin.connected_networks(ROUTES)] == ["172.30.4.0/24", "172.21.0.0/16"]
    got = origin.trusted_networks(["opsapi-ops"], resolve=resolve_ok, routes=lambda: ROUTES, local=lambda ip: True)
    assert [(str(i), str(n)) for i, n in got] == [(OPS_IP, OPS_NET)]


def test_open_routes_are_exactly_health_and_alert_intake():
    assert origin.open_to_all("/health") and origin.open_to_all("/v1/alerts/webhook")
    assert origin.open_to_all("/v1/alerts/in/am")
    for p in ("/v1/alerts/in/", "/v1/alerts/in/a/b", "/v1/alerts", "/healthz", "/", "", "/v1/alerts/webhook/x"):
        assert not origin.open_to_all(p), p


async def test_a_websocket_from_the_app_network_is_closed():
    sent = []

    async def app(scope, receive, send):
        raise AssertionError("reached the app")

    async def send(m):
        sent.append(m)
    g = origin.OriginGuard(app, [(origin.ipaddress.IPv4Address(OPS_IP), origin.ipaddress.IPv4Network(OPS_NET))])
    await g({"type": "websocket", "path": "/health", "server": (APP_IP, 7000), "client": (APP_PEER, 1)}, None, send)
    assert sent and sent[0]["type"] == "websocket.close"
    sent.clear()
    await g({"type": "http", "path": "/v1/state", "server": None, "client": None}, None, send)
    assert sent[0]["status"] == 403 and json.loads(sent[1]["body"])["detail"].startswith("this route answers only")


# LOW-A (I-docker re-review): Docker's DNS answers the alias with whichever container holds that name on the network
# asked, so an app-side container named or aliased opsapi-ops would take the trust. That fails closed, but the agent and
# the dashboard get 403 on every keyed route while /health stays green. Only an address this container can bind to is
# its own; anything else stops the start, naming the clash.
NET_TEST1 = "eth2\t000200C0\t00000000\t0001\t0\t0\t0\t00FFFFFF\t0\t0\t0\n"   # 192.0.2.0/24 (TEST-NET-1)


def test_a_name_held_by_another_container_stops_the_start_naming_the_clash():
    # 192.0.2.77 sits in a connected route here, but TEST-NET-1 is never this host's address: the real bind check says no
    with pytest.raises(SystemExit) as e:
        origin.trusted_networks(["opsapi-ops"], resolve=lambda n: [origin.ipaddress.IPv4Address("192.0.2.77")],
                                routes=lambda: ROUTES + NET_TEST1, sleep=lambda s: None)
    msg = str(e.value)
    assert "CLOCKBOT_OPS_TRUSTED_ALIAS=opsapi-ops" in msg and "192.0.2.77" in msg and "another container" in msg


def test_one_foreign_address_among_the_answers_also_stops_the_start():
    both = [origin.ipaddress.IPv4Address(OPS_IP), origin.ipaddress.IPv4Address(APP_PEER)]
    with pytest.raises(SystemExit) as e:
        origin.trusted_networks(["opsapi-ops"], resolve=lambda n: both, routes=lambda: ROUTES, sleep=lambda s: None,
                                local=lambda ip: str(ip) == OPS_IP)
    assert APP_PEER in str(e.value) and "another container" in str(e.value)


def test_an_address_this_container_holds_is_kept():
    out = origin.trusted_networks(["opsapi-ops"], resolve=resolve_ok, routes=lambda: ROUTES, sleep=lambda s: None,
                                  local=lambda ip: str(ip) == OPS_IP)
    assert out == [(origin.ipaddress.IPv4Address(OPS_IP), origin.ipaddress.IPv4Network(OPS_NET))]


def test_is_local_is_true_only_for_an_address_this_host_holds():
    assert origin._is_local(origin.ipaddress.IPv4Address("127.0.0.1"))
    assert not origin._is_local(origin.ipaddress.IPv4Address("192.0.2.77"))
