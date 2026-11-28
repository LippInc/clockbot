"""Review-fix tests for the ops API core, part 2 (lane p1-fix): failed-step output, killed steps, a kill that waits
for the step to stop, would_run and the mode, the reader's limits and the legacy alert expiry. Each was shown red
on the code before its fix."""
from __future__ import annotations

import asyncio
import time

import pytest

from clockbot.opsapi.jobs import Step, StepFailed
from clockbot.opsapi.readings import Reader
from tests.opsapi.test_opsapi import AGENT as L_AGENT, env, fire, op_body  # noqa: F401  (env is a fixture)
from tests.opsapi.test_profile_ops import (AGENT, AwList, alert, build, entries, healthy, make_profile, run, states,
                                            start_held_job, web_failing)
from tests.opsapi.test_registry_unit import Clock as UClock, Readings as UReadings


@pytest.fixture
def rig(tmp_path, monkeypatch):
    return build(tmp_path, monkeypatch)


async def _first(token):
    return {"first": True}


def _steps_with(fn):
    return lambda verb, target, params: AwList([Step("first", _first), Step("boom", fn)])


async def _failed_job(rig, fn):
    web_failing(rig)
    await alert(rig)
    rig.driver.steps = _steps_with(fn)
    r = await run(rig, "restart_web", wait_s=2)
    jid = r.json()["job_id"]
    await asyncio.sleep(0.05)
    return (await rig.client.get(f"/v1/jobs/{jid}", headers=AGENT)).json()


async def test_p3b_a_failed_step_keeps_its_output_capped(rig):
    async def fails(token):
        e = StepFailed("exit code 3")
        e.result = {"output": "disk full on /var" + "x" * 9000, "trust": "UNTRUSTED", "exit_code": 3}
        raise e
    j = await _failed_job(rig, fails)
    rec = [s for s in j["steps"] if s.get("step") == "boom"]
    assert len(rec) == 1 and rec[0]["ok"] is False and rec[0]["exit_code"] == 3, j["steps"]
    assert rec[0]["output"].startswith("disk full on /var") and len(rec[0]["output"]) == 4000
    assert rec[0]["trust"] == "UNTRUSTED"
    logged = [e for e in await entries(rig) if e["kind"] == "step_failed"]
    assert len(logged) == 1 and logged[0]["step"] == "boom" and len(logged[0]["detail"]["output"]) == 4000


async def test_a_failed_step_cannot_claim_it_succeeded(rig):
    async def fails(token):
        e = StepFailed("no")
        e.result = {"ok": True, "step": "first"}
        raise e
    j = await _failed_job(rig, fails)
    rec = [s for s in j["steps"] if s.get("step") == "boom"]
    assert len(rec) == 1 and rec[0]["ok"] is False


async def test_a_failed_step_with_no_output_is_still_recorded(rig):
    async def fails(token):
        raise StepFailed("exit code 9")
    j = await _failed_job(rig, fails)
    assert [s for s in j["steps"] if s["step"] == "boom"] == [{"step": "boom", "ok": False}]


# ---- a step that started and was then killed is `killed`, not "never run" ----------------------------------
async def test_p3c_a_step_started_then_killed_is_logged_killed_not_never_run(rig):
    web_failing(rig)
    await alert(rig)
    started = asyncio.Event()

    async def slow(token):
        started.set()
        await asyncio.sleep(30)   # a request on the wire
        return {}

    async def after(token):
        return {}
    rig.driver.steps = lambda verb, target, params: AwList([Step("first", _first), Step("boom", slow),
                                                            Step("after", after)])
    r = await run(rig, "restart_web", wait_s=0)
    jid = r.json()["job_id"]
    await asyncio.wait_for(started.wait(), 2)
    k = await rig.client.post("/v1/kill", json={"by": "t"})
    cancelled = k.json()["cancelled"]
    assert cancelled["killed_steps"] == ["boom"] and cancelled["cancelled_steps"] == ["after"], cancelled
    ents = await entries(rig)
    fin = [e for e in ents if e["kind"] == "job_finished"][-1]
    assert fin["status"] == "cancelled" and fin["cancelled_steps"] == ["after"] and fin["killed_steps"] == ["boom"]
    killed = [e for e in ents if e["kind"] == "step_killed"]
    assert len(killed) == 1 and killed[0]["step"] == "boom" and "started" in killed[0]["detail"]
    j = (await rig.client.get(f"/v1/jobs/{jid}", headers=AGENT)).json()
    rec = [s for s in j["steps"] if s["step"] == "boom"][0]
    assert rec["ok"] is False and rec["killed"] is True


async def test_a_step_that_never_started_is_cancelled_not_killed(rig):
    await start_held_job(rig)          # first ran, hold is running, last has not started
    k = await rig.client.post("/v1/kill", json={"by": "t"})
    c = k.json()["cancelled"]
    assert c["killed_steps"] == ["hold"] and c["cancelled_steps"] == ["last"], c


# ---- a kill is confirmed only when the running step has stopped ------------------------------------------------
class SlowStop(Step):
    """A step that needs `stop_s` after a cancel before it is really gone (a process group being reaped)."""

    def __init__(self, name, stop_s, longest_wait_s):
        self.stop_s = stop_s
        self.longest_wait_s = longest_wait_s
        super().__init__(name, self._go)

    async def _go(self, token):
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            await asyncio.sleep(self.stop_s)
            raise
        return {}


async def _kill_slow(rig, stop_s, longest_wait_s):
    web_failing(rig)
    await alert(rig)
    step = SlowStop("slow", stop_s, longest_wait_s)
    rig.driver.steps = lambda verb, target, params: AwList([step])
    r = await run(rig, "restart_web", wait_s=0)
    assert r.json()["status"] == "running"
    await asyncio.sleep(0.05)
    t0 = time.monotonic()
    k = await rig.client.post("/v1/kill", json={"by": "t"})
    return k.json()["cancelled"], time.monotonic() - t0, rig


async def test_a_step_that_takes_3_5_s_to_stop_does_not_read_killed_at_3_s(rig):
    cancelled, took, _ = await _kill_slow(rig, stop_s=3.5, longest_wait_s=3.6)
    assert took >= 3.4, f"kill answered after {took:.2f} s, before the step had stopped"
    assert cancelled["result"] == "killed" and cancelled["confirmed"] is True
    done = [e for e in await entries(rig) if e["kind"] == "kill_done"][-1]
    assert done["cancelled"]["result"] == "killed"


async def test_a_step_that_outlasts_its_declared_wait_reads_kill_sent_not_confirmed(rig):
    cancelled, took, r = await _kill_slow(rig, stop_s=2.5, longest_wait_s=0.2)
    assert 1.1 <= took < 2.0, f"the bound is longest_wait_s + 1 s, kill took {took:.2f} s"
    assert cancelled["result"] == "kill sent, not confirmed" and cancelled["confirmed"] is False
    done = [e for e in await entries(r) if e["kind"] == "kill_done"][-1]
    assert done["cancelled"]["result"] == "kill sent, not confirmed"
    assert "killed" != done["cancelled"]["result"]
    await asyncio.sleep(1.6)      # the step does stop in the end; nothing is left running
    assert r.app.state.runner.busy is False


async def test_a_quick_step_reads_killed_at_once(rig):
    cancelled, took, _ = await _kill_slow(rig, stop_s=0.0, longest_wait_s=2.0)
    assert took < 1.0 and cancelled["result"] == "killed"


# ---- would_run and the mode ------------------------------------------------------------------------------------
async def test_would_run_in_watch_is_false_even_when_every_check_is_met(tmp_path, monkeypatch):
    r = build(tmp_path, monkeypatch, text=make_profile(restart_web_mode="watch"))
    web_failing(r)
    await alert(r)
    c = (await r.client.post("/v1/check/restart_web", json={}, headers=AGENT)).json()
    assert all(x["state"] == "met" for x in c["checks"]), c["checks"]
    assert c["mode"] == "watch" and c["would_run"] is False


async def test_would_run_in_ask_and_auto_follows_the_evidence_and_ask_says_it_needs_an_approval(rig):
    web_failing(rig)
    await alert(rig)
    auto = (await rig.client.post("/v1/check/restart_web", json={}, headers=AGENT)).json()
    ask = (await rig.client.post("/v1/check/restart_any", json={"params": {"service": "web"}}, headers=AGENT)).json()
    assert auto["would_run"] is True and auto["mode"] == "auto" and "needs_approval" not in auto
    assert ask["would_run"] is True and ask["mode"] == "ask" and ask["needs_approval"] is True
    healthy(rig)
    assert (await rig.client.post("/v1/check/restart_web", json={}, headers=AGENT)).json()["would_run"] is False


# ---- the reader ----------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("bad", [float("inf"), float("-inf"), float("nan")])
async def test_the_reader_refuses_values_that_are_not_finite(bad):
    clock = UClock()
    src = UReadings(clock)
    src.values["x"] = bad
    r = await Reader(src, clock).get("x")
    assert not r.usable and "not checked" in r.why


async def test_the_reader_refuses_a_value_older_than_its_max_age_and_a_time_that_is_not_a_number():
    from clockbot.opsapi.readings import MAX_READING_AGE_S, Value
    clock = UClock()
    now = clock()

    class Src:
        def __init__(self, at):
            self.at = at

        def read(self, name):
            return Value(1, "ok", "t", self.at)
    assert MAX_READING_AGE_S == 60
    assert (await Reader(Src(now - MAX_READING_AGE_S), clock).get("x")).usable, "exactly at its max age still counts"
    for at in (now - MAX_READING_AGE_S - 1, float("nan"), float("inf")):
        r = await Reader(Src(at), clock).get("x")
        assert not r.usable and "not checked" in r.why, (at, r.why)
    assert "old" in (await Reader(Src(now - 500), clock).get("x")).why


async def test_a_stale_value_never_proves_a_trigger(rig):
    web_failing(rig)
    await alert(rig)
    old = rig.readings.read

    def stale(name, *a, **kw):
        v = old(name)
        v.at = rig.clock() - 3600
        return v
    rig.readings.read = stale
    r = await run(rig, "restart_web")
    assert r.status_code == 409 and r.json()["reason"] == "precondition_not_met"
    assert states(r)["trigger"] == "not_met" and rig.driver.steps_calls == []


# ---- a firing alert nobody resolves expires, in both modes -----------------------------------------------------------
async def test_a_firing_alert_that_nobody_resolves_expires_in_legacy_mode(env):  # noqa: F811
    from clockbot.alerts.book import DEFAULT_RESOLVE_AFTER_S
    app, client, world, clock, s = env
    world.metric("memory_ratio", "blue", 0.9)
    await fire(client, "ShopMemoryHigh")
    clock.t += DEFAULT_RESOLVE_AFTER_S - 1
    assert len((await client.get("/v1/alerts", headers=L_AGENT)).json()["firing"]) == 1
    clock.t += 2
    assert (await client.get("/v1/alerts", headers=L_AGENT)).json()["firing"] == []
    r = await client.post("/v1/ops/restart_service", json=op_body({"service": "shop-blue"}, key="idem-key-ex01"),
                          headers=L_AGENT)
    assert r.status_code == 409 and world.restarts == []
    await fire(client, "ShopMemoryHigh")           # the sender fires again: a fresh deadline
    assert len((await client.get("/v1/alerts", headers=L_AGENT)).json()["firing"]) == 1


async def test_a_firing_alert_that_nobody_resolves_expires_in_profile_mode_too(rig):
    web_failing(rig)
    await alert(rig)
    rig.clock.t += 901
    r = await run(rig, "restart_web")
    assert r.status_code == 409 and states(r)["runbook_allows"] == "not_met", r.text


async def test_a_driver_state_without_the_acting_key_still_reads_idle(rig):
    web_failing(rig)
    await alert(rig)
    r = await run(rig, "restart_web")        # the fake driver's state() never carries `acting`
    assert r.status_code == 200
    assert [c for c in r.json()["checks"] if c["name"] == "platform_idle"][0]["state"] == "met"
