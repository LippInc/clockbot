"""Fix round 2 for the ops API core (lane p1-fix, after the Opus re-review): an approval follows what it acts on
(z17), legacy alerts never expire and a file's source sets the expiry (z16), the kill order and a step's own
cancel text (z18), and four small ones. Each test was shown red on the code before its fix."""
from __future__ import annotations

import asyncio
import json
import time

import httpx
import pytest

from clockbot.opsapi import app as opsapp, config
from clockbot.opsapi import registry as reg
from clockbot.opsapi.jobs import Cancelled, Step, StepFailed
from clockbot.opsapi.readings import Reader, Value
from clockbot.profile import load
from tests.opsapi import test_registry_unit as ru
from tests.opsapi.test_p1_fixes import NOTE_BODY_EXTRA
from tests.opsapi.test_profile_ops import (AGENT, TOKEN, WEBHOOK, AwList, alert, approved, build, entries, healthy,
                                            make_profile, run, web_failing)


@pytest.fixture
def rig(tmp_path, monkeypatch):
    return build(tmp_path, monkeypatch)


async def _voided(rig) -> list[dict]:
    return [e for e in await entries(rig) if e["kind"] == "approval_voided"]


# ---- (z17) an approval binds to the action, the services it resolves to, and its undo action -------------------
async def test_f3_an_approval_does_not_follow_a_service_a_reload_repoints(rig):
    web_failing(rig)
    await alert(rig)
    aid = await approved(rig, "restart_any", {"service": "web"})
    changed = make_profile().replace("platform: {kind: docker, project: notes, service: web}",
                                     "platform: {kind: docker, project: payments, service: api}")
    assert changed != make_profile()
    rig.path.write_text(changed, encoding="utf-8")
    assert (await rig.client.post("/v1/reload", headers=TOKEN)).status_code == 200
    r = await run(rig, "restart_any", {"service": "web"}, approval_id=aid)
    assert r.status_code == 409 and r.json()["reason"] == "approval_invalid", r.text
    assert rig.driver.steps_calls == [], "payments/api was restarted on a yes given for notes/web"
    voided = [e for e in await _voided(rig) if e["approval_id"] == aid]
    assert len(voided) == 1 and voided[0]["why"] == "declaration_changed"
    assert (await rig.client.get(f"/v1/approvals/{aid}")).json()["status"] == "voided"


async def test_an_approval_is_voided_when_the_undo_action_changes(rig):
    rig.readings.set("db.up", 0)
    await alert(rig)
    aid = await approved(rig, "maint_on")          # undo: maint_off
    changed = make_profile().replace("body: {enabled: false}", "body: {enabled: false, purge_cache: everything}")
    assert changed != make_profile()
    rig.path.write_text(changed, encoding="utf-8")
    assert (await rig.client.post("/v1/reload", headers=TOKEN)).status_code == 200
    r = await run(rig, "maint_on", approval_id=aid)
    assert r.status_code == 409 and r.json()["reason"] == "approval_invalid"
    assert rig.driver.steps_calls == []
    assert [e["why"] for e in await _voided(rig) if e["approval_id"] == aid] == ["declaration_changed"]


async def test_an_approval_is_voided_when_its_action_is_gone_after_a_reload(rig):
    rig.readings.set("db.up", 0)
    await alert(rig)
    aid = await approved(rig, "set_level", {"level": "info"})
    rig.path.write_text(make_profile(include_level=False), encoding="utf-8")
    assert (await rig.client.post("/v1/reload", headers=TOKEN)).status_code == 200
    assert [e["why"] for e in await _voided(rig) if e["approval_id"] == aid] == ["declaration_changed"]


async def test_a_reload_that_changes_a_service_the_action_does_not_touch_keeps_the_approval(rig, monkeypatch):  # W2: monkeypatch
    from clockbot.actions.run import ActionRunner  # W2: a declared action runs on the action runner
    monkeypatch.setenv("MAINT_URL", "http://web:8000/maint")  # W2: this world never set the action's URL variable
    monkeypatch.setattr(ActionRunner, "default_client",  # W2: its call goes to this fake
                        staticmethod(lambda: httpx.AsyncClient(transport=httpx.MockTransport(lambda q: httpx.Response(200)))))
    rig.readings.set("db.up", 0)
    await alert(rig)
    aid = await approved(rig, "maint_on")          # targets: web only
    other = make_profile().replace("platform: {kind: docker, project: notes, service: db}",
                                   "platform: {kind: docker, project: notes, service: db2}")
    assert other != make_profile()
    rig.path.write_text(other, encoding="utf-8")
    assert (await rig.client.post("/v1/reload", headers=TOKEN)).status_code == 200
    assert await _voided(rig) == []
    r = await run(rig, "maint_on", approval_id=aid)
    assert r.status_code == 200, r.text


async def test_a_pending_approval_is_voided_too_so_a_later_yes_cannot_revive_it(rig):
    web_failing(rig)
    await alert(rig)
    ask = await rig.client.post("/v1/approvals", json={"incident_id": "inc-test-1", "op": "restart_any",
                                "params": {"service": "web"}, "question": "q", "pick": "p"}, headers=AGENT)
    aid = ask.json()["id"]
    changed = make_profile().replace("platform: {kind: docker, project: notes, service: web}",
                                     "platform: {kind: docker, project: payments, service: api}")
    rig.path.write_text(changed, encoding="utf-8")
    assert (await rig.client.post("/v1/reload", headers=TOKEN)).status_code == 200
    d = await rig.client.post(f"/v1/approvals/{aid}/decide", json={"decision": "approve"}, headers=TOKEN)
    assert d.status_code == 409, "a human said yes to a request the file no longer describes"
    assert [e["was"] for e in await _voided(rig) if e["approval_id"] == aid] == ["pending"]


async def test_the_declaration_hash_covers_the_target_service_and_the_undo_action(tmp_path):
    w = ru.world(tmp_path / "a")
    base = {n: w.registry.declaration(e) for n, e in w.registry.entries.items()}
    moved = ru.world(tmp_path / "b", ru.PROFILE.replace("deployment: api}", "deployment: api2}"))
    other = {n: moved.registry.declaration(e) for n, e in moved.registry.entries.items()}
    assert other["restart_api"] != base["restart_api"], "the service's platform block is part of the declaration"
    assert other["flip"] != base["flip"] and other["scale_api"] != base["scale_api"]
    assert other["squeeze"] == base["squeeze"], "squeeze acts on db, which did not change"
    undo = ru.world(tmp_path / "c", ru.PROFILE.replace("body: {mode: normal}", "body: {mode: normal, x: y}"))
    changed = {n: undo.registry.declaration(e) for n, e in undo.registry.entries.items()}
    assert changed["flip_back"] != base["flip_back"] and changed["flip"] != base["flip"], "flip's undo is flip_back"
    assert changed["restart_api"] == base["restart_api"]


# ---- (z16) alert expiry: legacy never, a file by its source ----------------------------------------------------
async def _legacy_app(tmp_path, monkeypatch):
    monkeypatch.delenv("CLOCKBOT_PROFILE", raising=False)
    t = {"now": 1_800_000_000.0}
    s = config.Settings(data_dir=tmp_path / "d", log_root=tmp_path / "l", platform_key="pk", project="clockbot",
                        agent_key="agent-test-key", approval_token="approve-test-token", harness_key="h",
                        webhook_token="hook-test-token")
    app = opsapp.create_app(s, http=httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200))),
                            clock=lambda: t["now"])
    c = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://o")
    await c.post("/v1/alerts/webhook", json={"alerts": [{"status": "firing", "fingerprint": "fp1",
                 "labels": {"alertname": "ShopMemoryHigh", "service": "shop"}}]}, headers=WEBHOOK)
    return c, t


@pytest.mark.parametrize("minutes", [16, 120, 24 * 60])
async def test_f4_a_legacy_alert_is_still_firing_whatever_its_age(tmp_path, monkeypatch, minutes):
    c, t = await _legacy_app(tmp_path, monkeypatch)
    t["now"] += minutes * 60
    firing = (await c.get("/v1/alerts", headers=AGENT)).json()["firing"]
    assert [a["fingerprint"] for a in firing] == ["fp1"], f"a legacy alert vanished after {minutes} min"


def _with_expiry(seconds: int | None) -> str:
    src = "{id: am, kind: alertmanager, secret_env: AM_TOKEN, service_label: service}"
    assert src in make_profile()
    return make_profile().replace(src, src[:-1] + f", resolve_after_s: {seconds}}}" if seconds else src)


async def _firing(rig) -> list[str]:
    return [a["fingerprint"] for a in (await rig.client.get("/v1/alerts", headers=AGENT)).json()["firing"]]


@pytest.mark.parametrize("seconds", [15300, 7200, 61])
async def test_a_file_alert_is_firing_until_its_sources_resolve_after_s_and_gone_after(tmp_path, monkeypatch, seconds):
    r = build(tmp_path, monkeypatch, text=_with_expiry(seconds))
    web_failing(r)
    await alert(r)
    r.clock.t += seconds - 1
    assert await _firing(r) != [], f"gone before {seconds} s"
    ok = await run(r, "restart_web", wait_s=2)
    assert ok.status_code == 200, ok.text
    r.clock.t += 2
    assert await _firing(r) == [], f"still firing after {seconds} s"
    refused = await run(r, "restart_any", {"service": "web"})
    gate = [c for c in refused.json()["checks"] if c["name"] == "runbook_allows"][0]
    assert gate["state"] == "not_met"


async def test_a_file_alert_with_a_fresh_firing_from_the_sender_gets_a_fresh_deadline(tmp_path, monkeypatch):
    r = build(tmp_path, monkeypatch, text=_with_expiry(7200))
    await alert(r)
    r.clock.t += 7000
    await alert(r)                              # Alertmanager repeats a still-firing alert
    r.clock.t += 7000
    assert await _firing(r) != []
    r.clock.t += 300
    assert await _firing(r) == []


async def test_a_source_with_no_resolve_after_s_uses_the_number_the_loader_gives(tmp_path, monkeypatch):
    """No 900 is written in the ops API: the expiry is the loaded source's `resolve_after_s`, whatever the loader's
    default for that kind is (15300 for alertmanager once the loader carries z16)."""
    r = build(tmp_path, monkeypatch, text=_with_expiry(None))
    given = load(r.path).alerts.sources[0].resolve_after_s
    await alert(r)
    r.clock.t += given - 1
    assert await _firing(r) != []
    r.clock.t += 2
    assert await _firing(r) == []


async def test_a_reload_that_changes_the_sources_expiry_applies_at_once(tmp_path, monkeypatch):
    r = build(tmp_path, monkeypatch, text=_with_expiry(3600))
    await alert(r)
    r.path.write_text(_with_expiry(7200), encoding="utf-8")
    assert (await r.client.post("/v1/reload", headers=TOKEN)).status_code == 200
    r.clock.t += 3601
    assert await _firing(r) != []
    r.clock.t += 3600
    assert await _firing(r) == []


# ---- (z18) kill order and a step's own cancel text -----------------------------------------------------------------
MAY_STILL = "the rollback may still take effect; Vercel stops auto-assigning production domains"


def _two(fn, wait=None):
    async def first(token):
        return {"first": True}
    second = Step("second", fn)
    if wait is not None:
        second.longest_wait_s = wait
    return lambda verb, target, params: AwList([Step("first", first), second])


async def _start(rig, steps, started):
    web_failing(rig)
    await alert(rig)
    rig.driver.steps = steps
    r = await run(rig, "restart_web", wait_s=0)
    jid = r.json()["job_id"]
    await asyncio.wait_for(started.wait(), 2)
    return jid


async def _job(rig, jid):
    return (await rig.client.get(f"/v1/jobs/{jid}", headers=AGENT)).json()


async def test_f2_a_steps_cancelled_text_survives_a_kill(rig):
    started = asyncio.Event()

    async def vercel_like(token):
        started.set()
        try:
            while True:
                await asyncio.sleep(0.05)
                token.check()
        except Cancelled:
            raise Cancelled(MAY_STILL) from None
    jid = await _start(rig, _two(vercel_like, wait=1.0), started)
    k = await rig.client.post("/v1/kill", json={"by": "t"})
    assert k.json()["cancelled"]["confirmed"] is True and k.json()["cancelled"]["result"] == "killed"
    j = await _job(rig, jid)
    rec = [s for s in j["steps"] if s["step"] == "second"][0]
    assert rec["killed"] is True and rec["note"] == MAY_STILL, rec
    logged = [e for e in await entries(rig) if e["kind"] == "step_killed"]
    assert len(logged) == 1 and logged[0]["detail"] == MAY_STILL


async def test_a_bare_cancelled_keeps_the_generic_note(rig):
    started = asyncio.Event()

    async def bare(token):
        started.set()
        while True:
            await asyncio.sleep(0.02)
            token.check()
    jid = await _start(rig, _two(bare, wait=1.0), started)
    await rig.client.post("/v1/kill", json={"by": "t"})
    rec = [s for s in (await _job(rig, jid))["steps"] if s["step"] == "second"][0]
    assert rec["killed"] is True and "started, not finished" in rec["note"]


async def test_a_cancelled_text_is_capped_like_any_other_output(rig):
    started = asyncio.Event()

    async def long_text(token):
        started.set()
        while True:
            await asyncio.sleep(0.02)
            try:
                token.check()
            except Cancelled:
                raise Cancelled("x" * 9000) from None
    jid = await _start(rig, _two(long_text, wait=1.0), started)
    await rig.client.post("/v1/kill", json={"by": "t"})
    rec = [s for s in (await _job(rig, jid))["steps"] if s["step"] == "second"][0]
    assert len(rec["note"]) == 4000


async def test_the_token_is_cancelled_first_and_the_task_only_after_the_wait(rig):
    started, got = asyncio.Event(), {"task_cancel": False, "token_seen_at": None}

    async def polite(token):
        started.set()
        t0 = time.monotonic()
        try:
            while not token.cancelled:
                await asyncio.sleep(0.02)
            got["token_seen_at"] = time.monotonic() - t0
            await asyncio.sleep(0.4)               # winding down on its own
            raise Cancelled("wound down")
        except asyncio.CancelledError:
            got["task_cancel"] = True
            raise
    jid = await _start(rig, _two(polite, wait=1.0), started)
    k = await rig.client.post("/v1/kill", json={"by": "t"})
    assert got["task_cancel"] is False, "the task was cancelled while the step was still allowed to wind down"
    assert k.json()["cancelled"]["confirmed"] is True
    rec = [s for s in (await _job(rig, jid))["steps"] if s["step"] == "second"][0]
    assert rec["note"] == "wound down"


async def test_a_stubborn_step_that_later_finishes_is_recorded_as_it_ended_with_killed_late(rig):
    started = asyncio.Event()

    async def stubborn(token):
        started.set()
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            await asyncio.shield(asyncio.sleep(2.0))      # a blocking call that cannot see the kill
        return {"late": True}
    jid = await _start(rig, _two(stubborn, wait=0.3), started)
    t0 = time.monotonic()
    k = await rig.client.post("/v1/kill", json={"by": "t"})
    took = time.monotonic() - t0
    c = k.json()["cancelled"]
    assert c["result"] == "kill sent, not confirmed" and c["confirmed"] is False
    assert 1.2 <= took < 2.0, took
    done = [e for e in await entries(rig) if e["kind"] == "kill_done"][-1]
    assert done["cancelled"]["result"] == "kill sent, not confirmed"
    for _ in range(200):
        j = await _job(rig, jid)
        if j["status"] != "running":
            break
        await asyncio.sleep(0.05)
    assert j["status"] == "done", "it ended as it ended"
    rec = [s for s in j["steps"] if s["step"] == "second"][0]
    assert rec["ok"] is True and rec["late"] is True and rec["killed_late"] is True, rec
    assert j["killed_late"] is True
    fin = [e for e in await entries(rig) if e["kind"] == "job_finished"][-1]
    assert fin["status"] == "done" and fin["killed_late"] is True


async def test_a_stubborn_step_that_fails_late_is_failed_with_killed_late(rig):
    started = asyncio.Event()

    async def stubborn(token):
        started.set()
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            await asyncio.shield(asyncio.sleep(1.5))
        raise StepFailed("platform answered 500")
    jid = await _start(rig, _two(stubborn, wait=0.2), started)
    await rig.client.post("/v1/kill", json={"by": "t"})
    for _ in range(200):
        j = await _job(rig, jid)
        if j["status"] != "running":
            break
        await asyncio.sleep(0.05)
    assert j["status"] == "failed" and j["error"] == "platform answered 500" and j["killed_late"] is True
    assert [s for s in j["steps"] if s["step"] == "second"][0]["killed_late"] is True


async def test_a_step_that_stops_in_time_is_not_killed_late(rig):
    started = asyncio.Event()

    async def polite(token):
        started.set()
        while True:
            await asyncio.sleep(0.02)
            token.check()
    jid = await _start(rig, _two(polite, wait=1.0), started)
    await rig.client.post("/v1/kill", json={"by": "t"})
    j = await _job(rig, jid)
    assert "killed_late" not in j or j["killed_late"] is False
    assert all("killed_late" not in s for s in j["steps"])


# ---- LOW 4: a lone surrogate is refused, and nothing answers 500 -----------------------------------------------------
SUR_EXTRA = """  note_it:
    verb: run_action
    targets: [web]
    argv: ["/usr/bin/logger", "{msg}"]
    params: {msg: {regex: "^.{1,40}$", max_len: 40}}
    when: [{reading: web.up, op: "==", value: 0}]
    mode: ask
"""


@pytest.mark.parametrize("esc", ["\\ud800", "\\udfff", "\\udc00"])
async def test_a_lone_surrogate_is_bad_params_and_never_a_500(tmp_path, monkeypatch, esc):
    r = build(tmp_path, monkeypatch, text=make_profile(extra_actions=SUR_EXTRA))
    hdr = {**AGENT, "Content-Type": "application/json"}
    c = await r.client.post("/v1/check/note_it", content=('{"params": {"msg": "a' + esc + 'b"}}').encode(),
                            headers=hdr)
    assert c.status_code == 422 and "msg" in str(c.json()), (c.status_code, c.text)
    body = ('{"params": {"msg": "a' + esc + 'b"}, "incident_id": "inc-s-1", "idempotency_key": "idem-sur-0001"}')
    o = await r.client.post("/v1/ops/note_it", content=body.encode(), headers=hdr)
    assert o.status_code == 422 and o.json()["reason"] == "bad_params"
    assert r.driver.steps_calls == []
    body_rig = build(tmp_path / "body", monkeypatch, text=make_profile(extra_actions=NOTE_BODY_EXTRA))
    ok = await body_rig.client.post("/v1/check/note_it", content=rb'{"params": {"msg": "caf\u00e9 \ud83d\ude00"}}',
                                    headers=hdr)
    assert ok.status_code == 200, "a well-formed pair (an emoji) is not a lone surrogate"


async def test_a_lone_surrogate_in_a_legacy_request_is_refused_not_a_500(env):  # noqa: F811
    app, client, world, clock, s = env
    hdr = {**AGENT, "Content-Type": "application/json"}
    for url in ("/v1/check/set_flag", "/v1/ops/set_flag"):
        body = ('{"params": {"name": "log_level", "value": "\\ud800"}, "incident_id": "inc-s-1", '
                '"idempotency_key": "idem-sur-0002"}')
        r = await client.post(url, content=body.encode(), headers=hdr)
        assert r.status_code == 422, (url, r.status_code)


from tests.opsapi.test_opsapi import env  # noqa: E402,F401  (a fixture)


# ---- LOW 5: a release id up to 253 characters (a k8s name) --------------------------------------------------------------
def test_a_253_character_release_id_fits_and_254_does_not():
    from clockbot.opsapi.verbs import RELEASE_ID_RE
    assert RELEASE_ID_RE.fullmatch("a" * 242 + "-7d4b9c8f5d") and len("a" * 242 + "-7d4b9c8f5d") == 253
    assert RELEASE_ID_RE.fullmatch("a" * 253)
    assert not RELEASE_ID_RE.fullmatch("a" * 254)
    assert not RELEASE_ID_RE.fullmatch("") and not RELEASE_ID_RE.fullmatch("a b")


# ---- LOW 6: a successful step's output is clipped as the comment says -----------------------------------------------------
async def test_a_successful_steps_output_is_clipped_in_the_record_and_the_log(rig):
    web_failing(rig)
    await alert(rig)

    async def big(token):
        return {"output": "o" * 9000, "nested": {"deep": ["z" * 5000] * 80}, "ok": False, "step": "liar"}
    rig.driver.steps = lambda verb, target, params: AwList([Step("big", big)])
    r = await run(rig, "restart_web", wait_s=2)
    j = await _job(rig, r.json()["job_id"])
    rec = j["steps"][0]
    assert len(rec["output"]) == 4000 and len(rec["nested"]["deep"]) == 50 and len(rec["nested"]["deep"][0]) == 4000
    assert rec["step"] == "big" and rec["ok"] is True, "a step cannot rename itself or claim it failed"
    logged = [e for e in await entries(rig) if e["kind"] == "step_done"][0]
    assert len(logged["detail"]["output"]) == 4000
    assert len(json.dumps(logged)) < 400_000


# ---- LOW 7: a sample carries the value's own time ---------------------------------------------------------------------------
class _Src:
    def __init__(self):
        self.value, self.at = 1, None
        self.clock = None

    def read(self, name):
        return Value(self.value, "ok", "t", self.clock() if self.at is None else self.at)


async def test_a_frozen_value_does_not_count_as_fresh_samples_for_for_s():
    clock = ru.Clock()
    src = _Src()
    src.clock = clock
    r = Reader(src, clock)
    t0 = clock()
    await r.get("x")                      # fresh at t0
    src.at = t0                           # the source stops refreshing: the same stamp from now on
    for dt in (20, 40, 58):
        clock.t = t0 + dt
        await r.get("x")                  # still under MAX_READING_AGE_S, so still a usable reading
    state, why = r.judge_held("x", lambda v: v == 1, 40)
    assert state == "not_checked" and why.startswith("no sample for"), (state, why)


async def test_a_sample_uses_the_reading_time_when_given_and_the_read_time_when_not():
    clock = ru.Clock()
    src = _Src()
    src.clock = clock
    r = Reader(src, clock)
    t0 = clock()
    src.at = t0 - 5
    await r.get("x")
    assert r.history["x"][-1][0] == t0 - 5
    src.at = t0 + 500                    # a time in the future is not believed
    await r.get("x")
    assert r.history["x"][-1][0] <= t0
    src.at = None
    clock.t = t0 + 10
    await r.get("x")
    assert r.history["x"][-1][0] == t0 + 10
    ru_src = ru.Readings(clock)          # a source with no `at` is read at the read time (dead values too)
    r2 = Reader(ru_src, clock)
    await r2.get("nothing")
    assert r2.history["nothing"][-1] == (clock(), None)


async def test_samples_from_a_regularly_refreshed_source_still_prove_a_span():
    clock = ru.Clock()
    src = _Src()
    src.clock = clock
    r = Reader(src, clock)
    for _ in range(8):
        await r.get("x")
        clock.t += 10
    assert r.judge_held("x", lambda v: v == 1, 60)[0] == "met"
