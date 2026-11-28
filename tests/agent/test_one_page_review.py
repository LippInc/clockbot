"""The round-1 review's break tests (B1, S1, S2, the kill paths, the wall cap, the late kill push), adopted."""
import asyncio

from clockbot.agent import incident as incmod
from clockbot.agent import report as rep
from clockbot.agent.opsclient import OpResult

from .fakemodel import Script, message, propose
from .fakeops import chk
from .test_live import live
from .test_one_page import alert, arrive, evs, finish, handed_over, of_type, outcomes, setup


# 1. The first incident's your_turn page did not go out (ops API answered 599). A second hand-over on the same
#    service within 10 min must still page: the human has nothing.
async def test_first_page_failed_then_second_hand_over_still_pages(tmp_path):
    clock, ops, m = setup(tmp_path)
    real = ops.page
    sent = []

    async def flaky(incident_id, kind, title, lines, idempotency_key):
        if not sent:
            sent.append("failed")
            return OpResult(599, {"status": "error", "detail": "ConnectError"})
        return await real(incident_id, kind, title, lines, idempotency_key)
    ops.page = flaky
    a = await handed_over(m, "ShopLatencyHigh", "a")
    clock.t += 120
    b = await handed_over(m, "ShopErrorRateHigh", "b")
    held = of_type(evs(tmp_path, b), "page_held_back")
    assert held == [], f"held back behind {a}, whose page failed: no human was ever paged"
    assert [p["incident_id"] for p in ops.pages] == [b]


# 2. A lockdown already latched before the incident opened (a kill earlier, nobody unlocked yet). An unknown
#    alert (no runbook, so no check reports the lockdown) settles, reads the latch and closes KILLED with
#    "kill was pressed during step settle before hand-over": nobody pressed kill during this incident.
async def test_standing_lockdown_unknown_alert_is_not_reported_as_killed(tmp_path):
    clock, ops, m = setup(tmp_path)
    ops.lockdown, ops.lockdown_at = True, clock.t - 300  # latched by a kill five minutes before this incident
    [iid] = m.on_alerts([alert("SomethingNew", "x")])
    await finish(m)
    e = evs(tmp_path, iid)
    assert outcomes(e) == [rep.HANDOVER], (outcomes(e), of_type(e, "killed"))
    assert of_type(e, "killed") == []
    assert "locked" in of_type(e, "outcome")[0]["reason"]
    assert [p["kind"] for p in ops.pages] == ["your_turn"]


# 3. Kill while the re-decision after a joined alert is running (blocked in an ops check): KILLED, one page,
#    nothing after it.
async def test_kill_during_the_redecision_after_a_join(tmp_path):
    clock, ops, m = setup(tmp_path)
    real = ops.check
    blocked, never = asyncio.Event(), asyncio.Event()

    async def check(op, params):
        inc = next(iter(m.incidents.values()))
        if len(inc.alerts) > 1:
            blocked.set()
            await never.wait()
        return await real(op, params)
    ops.check = check
    t0 = clock.t
    [first] = m.on_alerts([alert("ShopLatencyHigh", "a")])
    await arrive(m, clock, t0 + 5, [alert("ShopErrorRateHigh", "b")], first)
    await asyncio.wait_for(blocked.wait(), 5)
    assert await m.kill("judge", clock.t) == [first]
    for _ in range(50):
        await asyncio.sleep(0)
    e = evs(tmp_path, first)
    assert outcomes(e) == [rep.KILLED]
    assert len(of_type(e, "killed")) == 1
    assert [p["kind"] for p in ops.pages] == ["your_turn"]
    assert m.incidents[first].task.done()


# 4. LIVE: kill while the model call after a joined alert runs. KILLED, one page.
async def test_live_kill_during_the_model_call_after_a_join(tmp_path):
    script = Script(brain=[message(propose("HANDOVER", reason="Slow shop, unknown cause.")),
                           message(propose("HANDOVER", reason="Still unknown."))])
    clock, ops, m = live(tmp_path, script)
    ops.metrics[("client_success_ratio", None)] = 0.8
    ops.metrics[("client_checkout_p95_s", None)] = 1.4
    t0 = clock.t
    [first] = m.on_alerts([alert("ShopLatencyHigh", "a")])
    inc = m.incidents[first]
    real = inc.live and inc.live.propose
    # wait for the live run to exist, then wrap its propose so the second call hangs
    for _ in range(20000):
        if inc.live is not None:
            break
        await asyncio.sleep(0)
    run = inc.live
    real = run.propose
    calls, hang = [], asyncio.Event()

    async def propose_(answer=None):
        calls.append(answer)
        if answer and "joined" in answer:
            hang.set()
            await asyncio.Event().wait()
        return await real(answer)
    run.propose = propose_
    await arrive(m, clock, t0 + 5, [alert("ShopErrorRateHigh", "b")], first)
    await asyncio.wait_for(hang.wait(), 5)
    assert await m.kill("judge", clock.t) == [first]
    e = evs(tmp_path, first)
    assert outcomes(e) == [rep.KILLED]
    assert [p["kind"] for p in ops.pages] == ["your_turn"]


# 5. Many siblings, one every 4 s: each join re-decides and settles again. The incident never passes its cap.
async def test_repeated_joins_stay_inside_the_wall_cap(tmp_path):
    clock, ops, m = setup(tmp_path, wall_cap_s=40.0)
    t0 = clock.t
    [first] = m.on_alerts([alert("ShopLatencyHigh", "a")])
    for n in range(12):
        await arrive(m, clock, t0 + 4 * (n + 1), [alert(f"Other{n}", f"o{n}", service="shop")], first)
    await finish(m)
    e = evs(tmp_path, first)
    ends = [ev for ev in e if ev["type"] == "outcome"]
    assert len(ends) == 1
    assert ends[0]["ts"] - t0 <= 40.0 + 1e-6, ends[0]["ts"] - t0
    starts = of_type(e, "handover_settle")
    assert all(s["wait_s"] > 0 for s in starts)
    assert len([p for p in ops.pages if p["incident_id"] == first]) == 1


# 6. Kill push that lands while the latch-path KILLED close is sending its page (push later than the grace):
#    must still be one page.
async def test_late_kill_push_during_latch_close_is_one_page(tmp_path):
    clock, ops, m = setup(tmp_path)
    real = ops.page
    in_page, go = asyncio.Event(), asyncio.Event()

    async def page(incident_id, kind, title, lines, idempotency_key):
        r = await real(incident_id, kind, title, lines, idempotency_key)  # the page landed
        if not in_page.is_set():
            in_page.set()
            await go.wait()                                               # its answer is slow
        return r
    ops.page = page
    t0 = clock.t
    [iid] = m.on_alerts([alert("ShopLatencyHigh", "a")])
    for _ in range(20000):
        if clock.t >= t0 + 3:
            break
        await asyncio.sleep(0)
    ops.lockdown, ops.lockdown_at = True, clock.t
    await asyncio.wait_for(in_page.wait(), 5)
    await m.kill("judge", clock.t)
    go.set()
    await finish(m)
    assert len([p for p in ops.pages if p["incident_id"] == iid]) == 1, ops.pages


# 7. LIVE with a model key problem: the second hand-over is "held back", then report.py turns page_kind None
#    into an fyi page because of the model problem. One fault, a your_turn and an fyi page: the grader counts
#    any page that is not the expected kind as a false page.
async def test_held_back_hand_over_with_a_model_key_problem_sends_no_page(tmp_path):
    from .fakemodel import api_error
    script = Script(brain=[api_error(401, "authentication_error", "invalid x-api-key"),
                           api_error(401, "authentication_error", "invalid x-api-key")])
    clock, ops, m = live(tmp_path, script)
    ops.metrics[("client_success_ratio", None)] = 0.8
    ops.metrics[("client_checkout_p95_s", None)] = 1.4
    a = await handed_over(m, "ShopLatencyHigh", "a")
    clock.t += 120
    b = await handed_over(m, "ShopErrorRateHigh", "b")
    assert of_type(evs(tmp_path, b), "page_held_back")
    assert [(p["incident_id"], p["kind"]) for p in ops.pages] == [(a, "your_turn")], ops.pages
    md = (tmp_path / b / "report.md").read_text(encoding="utf-8")
    assert "Model key problem" in md  # the report still says it; only the page is held back
