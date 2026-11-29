"""p2-core on `sandbox/clockbot.yaml` itself (the file arm of the parity gate), in-process, with fake drivers and a
readings source built to map 4.7: G1 members and dependants, R1, modes (p2-map section 7 risks 1, 2, 13, 16, 17).
The A1 alias (the sandbox's bridge to the built-in table's op names) is gone with that table (part 2's legacy lane):
its fix keys are its action ids, and an `alias` line is refused (test_p2_legacy_gone.py)."""
from __future__ import annotations

import json

import httpx
import pytest

from clockbot.actions.run import ActionRunner
from clockbot.opsapi import app as opsapp
from clockbot.opsapi import config
from tests.opsapi.test_p2_core_kit import AGENT, REPO, Clock, Drv, Src47, named

SANDBOX = REPO / "sandbox" / "clockbot.yaml"
# The four flag fixes that once answered the built-in table's `set_flag` through an alias (part 7 dropped the lines).
FLAG_FIXES = ("flag_log_level_info", "flag_degraded_on", "flag_degraded_off", "flag_recommendations_off")
AM_BEARER = "sandbox-am-token-0001"
OP_KEYS = ("switch_back", "restart_service", "compress_logs", "flag_log_level_info", "flag_degraded_on",
           "flag_degraded_off", "flag_recommendations_off")


class SRig:
    def __init__(self, app, client, src, drivers, clock, sent):
        self.app, self.client, self.src, self.drivers, self.clock, self.sent = app, client, src, drivers, clock, sent

    async def alert(self, name, service, status="firing"):
        body = {"alerts": [{"status": status, "fingerprint": f"fp-{name}", "labels": {"alertname": name, "service": service},
                            "startsAt": "2027-01-15T08:00:00Z"}]}
        r = await self.client.post("/v1/alerts/webhook", json=body, headers={"Authorization": f"Bearer {AM_BEARER}"})
        assert r.status_code == 200, r.text

    async def check(self, op, params=None):
        return await self.client.post(f"/v1/check/{op}", json={"params": params or {}}, headers=AGENT)


@pytest.fixture
def srig(tmp_path, monkeypatch):
    return make_rig(tmp_path, monkeypatch, SANDBOX)


def make_rig(tmp_path, monkeypatch, profile):
    monkeypatch.setenv("CLOCKBOT_PROFILE", str(profile))
    monkeypatch.setenv("ALERT_WEBHOOK_TOKEN", AM_BEARER)
    monkeypatch.setenv("PLATFORM_KEY", "platform-key-for-tests")
    clock = Clock()
    src = Src47(clock)
    drivers = {"demo": Drv(), "docker": Drv()}
    sent = []

    def handler(req):
        sent.append((req.method, str(req.url), json.loads(req.content or b"null"), req.headers.get("X-Platform-Key")))
        return httpx.Response(200, json={})
    runner = ActionRunner(http=httpx.AsyncClient(transport=httpx.MockTransport(handler), trust_env=False))
    s = config.Settings(data_dir=tmp_path / "data", agent_key="agent-test-key", approval_token="approve-test-token",
                        harness_key="h")
    app = opsapp.create_app(s, http=httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200))),
                            clock=clock, drivers=drivers, readings=src, actions=runner)
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://opsapi")
    return SRig(app, client, src, drivers, clock, sent)


def test_every_graded_op_key_is_auto_in_the_sandbox_file(srig):
    table = srig.app.state.profile.mode_table()
    assert {k: table[k] for k in OP_KEYS} == dict.fromkeys(OP_KEYS, "auto")


async def test_the_real_file_has_no_alias_and_its_flag_fixes_answer_by_action_id(srig):
    assert (await srig.check("set_flag", {"name": "degraded_mode", "value": "on"})).status_code == 404
    for aid in FLAG_FIXES:
        r = await srig.check(aid)
        assert r.status_code == 200 and r.json()["op"] == aid and "action" not in r.json(), aid


async def test_g1_payments_unreachable_releases_degraded_mode_on_the_shop_that_depends_on_it(srig):
    await srig.alert("PaymentsUnreachable", "payments")
    res = (await srig.check("flag_degraded_on")).json()
    assert named(res, "runbook_allows")["state"] == "met"


async def test_g1_shop_memory_high_releases_a_restart_of_a_colour_member(srig):
    await srig.alert("ShopMemoryHigh", "shop")
    for colour in ("shop-blue", "shop-green"):
        res = (await srig.check("restart_service", {"service": colour})).json()
        assert named(res, "runbook_allows")["state"] == "met", colour


async def test_r1_a_resolved_error_rate_alert_does_not_release_switch_back(srig):
    await srig.alert("ShopErrorRateHigh", "shop", status="resolved")
    res = (await srig.check("switch_back")).json()
    assert named(res, "runbook_allows")["state"] == "not_met"


async def test_a_run_logs_the_action_id_and_sets_the_flag_on_the_platform(srig):
    await srig.alert("PaymentsUnreachable", "payments")
    srig.src.set("shop.flag_degraded_mode_on", 0)
    srig.src.set("payments.probe_1s", 0)
    res = (await srig.check("flag_degraded_on")).json()
    assert named(res, "already_in_place")["state"] == "met", res["checks"]
    assert res["would_run"] is True, [(c["name"], c["state"]) for c in res["checks"]]
    r = await srig.client.post("/v1/ops/flag_degraded_on", headers=AGENT, json={
        "params": {}, "incident_id": "inc-a1", "idempotency_key": "idem-a1-0001"})
    assert r.status_code == 200 and r.json()["status"] == "done", r.text
    started = [e for e in (await srig.client.get("/v1/oplog")).json()["entries"] if e["kind"] == "job_started"][-1]
    assert (started["op"], started.get("action"), started["params"]) == ("flag_degraded_on", None, {})  # no alias
    assert srig.sent == [("PUT", "http://platform:8081/flags/degraded_mode",
                          {"value": "on", "idempotency_key": "idem-a1-0001"}, "platform-key-for-tests")]


async def test_already_in_place_blocks_a_switch_that_is_already_set(srig):
    await srig.alert("PaymentsUnreachable", "payments")
    srig.src.set("shop.flag_degraded_mode_on", 1)
    srig.src.set("payments.probe_1s", 0)
    res = (await srig.check("flag_degraded_on")).json()
    assert named(res, "already_in_place")["state"] == "not_met" and res["would_run"] is False


def test_w3_both_drivers_are_bound_to_the_sandbox_file(srig):
    assert srig.drivers["demo"].bound and srig.drivers["docker"].bound
    assert set(srig.drivers["demo"].bound[-1].services) == {"shop", "shop-blue", "shop-green", "payments"}
