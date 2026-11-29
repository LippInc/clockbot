"""p2-core: start-up (W1), the agentview seam, the read routes, the readings poll (z23), the alert routes (p5-common 14).

Part 2's legacy lane removed the built-in table's halves of these tests (legacy mode's start without a readings source,
its missing seam, router and poll, its missing per-source route, and shadow mode with a profile): starting without a
setup file is refused now (test_p2_legacy_gone.py)."""
from __future__ import annotations

import asyncio

import pytest
from fastapi import APIRouter

from clockbot.opsapi import app as opsapp
from clockbot.opsapi import registry as reg
from clockbot.profile import Profile, ProfileError
from tests.opsapi.test_p2_core_kit import (AGENT, AM, AM_SECRET, make, profile_text)  # noqa: F401

RESTART = '  restart_web: {verb: restart, targets: [web], when: [{reading: web.up, op: "==", value: 0}], mode: auto, budget: 5/h}\n'


# ---- W1 ------------------------------------------------------------------------------------------------
def test_w1_profile_mode_without_a_readings_source_refuses_naming_why(make):
    with pytest.raises(ProfileError) as e:
        make(profile_text(RESTART), with_readings=False)
    text = str(e.value)
    assert "no readings source was given" in text and "will not start" in text


# ---- the agentview seam --------------------------------------------------------------------------------
SEAM = ("profile", "registry", "readings", "drivers")


def test_seam_in_profile_mode_names_four_things_of_documented_types(make):
    rig = make(profile_text(RESTART))
    st = rig.app.state
    assert isinstance(st.profile, Profile)
    assert isinstance(st.registry, reg.Registry)
    assert st.readings is rig.src
    assert isinstance(st.drivers, dict) and set(st.drivers) == {"web", "worker", "db"}
    assert all(d is rig.drivers["docker"] for d in st.drivers.values())


async def test_seam_follows_a_reload(make):
    rig = make(profile_text(RESTART))
    before = rig.app.state.profile
    rig.path.write_text(profile_text(RESTART.replace("5/h", "4/h")), encoding="utf-8", newline="\n")
    r = await rig.client.post("/v1/reload", headers={"X-Approval-Token": "approve-test-token"})
    assert r.status_code == 200, r.text
    assert rig.app.state.profile is not before and rig.app.state.profile.sha256 == r.json()["sha256"]
    assert rig.app.state.registry.profile is rig.app.state.profile


# ---- the read routes are the agent-view router's (the built-in table's are gone) -----------------------
STUBBED = ("/v1/services", "/v1/logs/{service}", "/v1/summary", "/v1/probe/{service}")


def _stub_router() -> APIRouter:
    r = APIRouter()
    for path in STUBBED:
        async def handler(path=path):
            return {"stub": path}
        r.add_api_route(path, handler, methods=["GET"])
    return r


async def test_the_agentview_router_answers_the_read_routes(make, monkeypatch):
    monkeypatch.setattr(opsapp, "build_router", lambda agent_key: _stub_router())
    rig = make(profile_text(RESTART))
    for url, path in (("/v1/services", STUBBED[0]), ("/v1/logs/web", STUBBED[1]), ("/v1/summary", STUBBED[2]),
                      ("/v1/probe/web", STUBBED[3])):
        r = await rig.client.get(url, headers=AGENT)
        assert r.status_code == 200 and r.json() == {"stub": path}, (url, r.status_code, r.text[:200])


# ---- z23: the poll runs whatever `rules` says ------------------------------------------------------------
async def test_profile_mode_runs_the_readings_poll_for_the_apps_life(make):
    rig = make(profile_text(RESTART, sources=f"{{id: builtin, kind: builtin, rules: off}}, {AM}"))
    async with rig.app.router.lifespan_context(rig.app):
        for _ in range(50):
            if rig.src.runs:
                break
            await asyncio.sleep(0.02)
        assert rig.src.runs == 1


# ---- alert routes ----------------------------------------------------------------------------------------
async def test_the_per_source_route_takes_that_sources_secret_only(make):
    rig = make(profile_text(RESTART))
    await rig.alert("Down", "web")
    bad = await rig.client.post("/v1/alerts/in/am", json={"alerts": []}, headers={"Authorization": "Bearer nope"})
    assert bad.status_code == 401 and bad.json() == {"refused": "bad_signature"}
    assert (await rig.client.post("/v1/alerts/in/ghost", json={})).status_code == 404
    firing = (await rig.client.get("/v1/alerts", headers=AGENT)).json()["firing"]
    assert [(a["alertname"], a["service"], a["source"], a["fingerprint"]) for a in firing] == [
        ("Down", "web", "am", "am:fp-Down-web")]  # P5-7: the agent reads the book key as its fingerprint
    rows = [e for e in await rig.entries() if e["kind"] == "alert"]
    assert [(e["alertname"], e["service"], e["key"]) for e in rows] == [("Down", "web", "am:fp-Down-web")]


async def test_the_builtin_source_has_no_route(make):
    rig = make(profile_text(RESTART, sources=f"{{id: builtin, kind: builtin}}, {AM}"))
    r = await rig.client.post("/v1/alerts/in/builtin", json={})
    assert r.status_code == 404 and "builtin" in r.json()["detail"]


async def test_the_webhook_is_an_alias_for_the_one_alertmanager_source(make):
    rig = make(profile_text(RESTART))
    body = {"alerts": [{"status": "firing", "fingerprint": "f1", "labels": {"alertname": "Down", "service": "web"},
                        "startsAt": "2027-01-15T08:00:00Z"}]}
    r = await rig.client.post("/v1/alerts/webhook", json=body, headers={"Authorization": f"Bearer {AM_SECRET}"})
    assert r.status_code == 200 and r.json()["changed"] == 1
    legacy_token = await rig.client.post("/v1/alerts/webhook", json=body, headers={"Authorization": "Bearer hook-test-token"})
    assert legacy_token.status_code == 401, "with a file the source's own secret authorises the alias"


@pytest.mark.parametrize("sources,why", [
    ("{id: kuma, kind: uptime_kuma, secret_env: P2C_AM_TOKEN}", "no alertmanager source"),
    (f"{AM}, {{id: am2, kind: alertmanager, secret_env: P2C_AM_TOKEN}}", "2 alertmanager sources"),
])
async def test_the_webhook_with_zero_or_two_alertmanager_sources_is_404_naming_why(make, sources, why):
    rig = make(profile_text(RESTART, sources=sources))
    r = await rig.client.post("/v1/alerts/webhook", json={"alerts": []}, headers={"Authorization": f"Bearer {AM_SECRET}"})
    assert r.status_code == 404 and why in r.json()["detail"] and "/v1/alerts/in/" in r.json()["detail"]


async def test_a_signed_body_seen_twice_is_answered_200_and_changes_nothing(make):
    import hashlib, hmac, json, time
    src = ("{id: hook, kind: generic, secret_env: P2C_AM_TOKEN, auth: hmac, firing_values: [down], "
           "resolved_values: [up], fields: {name: n, status: s, service: svc, fingerprint: f}}")
    rig = make(profile_text(RESTART, sources=f"{AM}, {src}"))
    raw = json.dumps({"n": "Down", "s": "down", "svc": "web", "f": "g1"}).encode()
    ts = str(int(rig.clock.t))
    sig = hmac.new(AM_SECRET.encode(), f"{ts}.".encode() + raw, hashlib.sha256).hexdigest()
    h = {"X-Clockbot-Signature": f"sha256={sig}", "X-Clockbot-Timestamp": ts, "Content-Type": "application/json"}
    first = await rig.client.post("/v1/alerts/in/hook", content=raw, headers=h)
    again = await rig.client.post("/v1/alerts/in/hook", content=raw, headers=h)
    assert first.status_code == 200 and first.json()["changed"] == 1, first.text
    assert again.status_code == 200 and again.json().get("replayed") is True


# ---- F6: the alert book's public, validated resolve_after setter; a reload uses it ---------------------
async def test_f6_reload_sets_each_sources_expiry_through_the_books_validated_setter(make):
    from clockbot.alerts.book import AlertBook
    am = lambda secs: AM.replace("}", f", resolve_after_s: {secs}}}")  # noqa: E731
    rig = make(profile_text(RESTART, sources=am(600)))
    await rig.alert("Down", "web")
    rig.path.write_text(profile_text(RESTART, sources=am(120)), encoding="utf-8", newline="\n")
    r = await rig.client.post("/v1/reload", headers={"X-Approval-Token": "approve-test-token"})
    assert r.status_code == 200, r.text
    assert (await rig.client.get("/v1/alerts", headers=AGENT)).json()["firing"], "the alert stayed in the book"
    rig.clock.t += 200  # past the new 120 s, inside the old 600 s: the alert already in the book follows the file
    assert (await rig.client.get("/v1/alerts", headers=AGENT)).json()["firing"] == []
    book = AlertBook({"am": 600})
    for bad in ({"am": 0}, {"am": -5}, {"am": float("nan")}, {"am": float("inf")}, {"am": True}, {"am": "600"},
                {"": 600}, {7: 600}):
        with pytest.raises(ValueError):
            book.set_resolve_after(bad)
    with pytest.raises(TypeError):
        book.set_resolve_after([("am", 600)])
    assert book._deadline({"alert": type("A", (), {"source": "am"})()}) == 600.0, "a refused value changes nothing"
    book.set_resolve_after({"am": 120})
    assert book._deadline({"alert": type("A", (), {"source": "am"})()}) == 120.0
