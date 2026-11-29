"""After the sibling-alert wait with nothing joined, the state is read again and decided once more.

Before: a no-fix hand-over waited `handover_settle_s` (15 s) for siblings and then went out on the decision taken
BEFORE the wait, even if the alert had resolved and every impact line held again meanwhile. Now the rules table reads
the state once more: "nothing to fix" closes with no page; anything else hands over (a fix that became met is NOT run:
this can only turn a hand-over into a close with no page).
"""
import asyncio

from clockbot.agent import incident as incmod
from clockbot.agent import report as rep
from clockbot.agent.appview import AppView
from clockbot.agent.audit import read_events

from .fakemodel import Script, message, propose
from .fakeops import ProfileOps, ViewClock as FakeClock
from .p7kit import chk
from .rig import live

HURT = {"client.success_ratio": 0.8, "client.checkout_p95_s": 1.4}
WELL = {"client.success_ratio": 1.0, "client.checkout_p95_s": 0.2}


def alert(name, fp, status="firing"):
    return {"alertname": name, "fingerprint": fp, "status": status, "service": "shop",
            "labels": {"alertname": name, "service": "shop"},
            "starts_at": "2027-01-15T08:00:00Z", "annotations": {"summary": "shop trouble"}}


def setup(tmp_path, mode="RULES", **limits):
    clock = FakeClock()
    ops = ProfileOps("sandbox", clock, healthy=False)
    ops.set(**HURT)
    ops.set(**{"shop-green.up": 1, "shop-blue.up": 1, "payments.up": 1, "shop.log_volume_ratio": 0.4,
               "shop.memory_used_ratio": 0.3})
    ops.resolved["shop"] = "shop-green"
    lim = incmod.Limits(**{"settle_s": 1, "repeat_page_s": 0, **limits})
    m = incmod.Manager(ops, AppView(ops.view), tmp_path, clock=clock, sleep=clock.sleep, limits=lim, mode=mode)
    return clock, ops, m


async def finish(m, timeout=10.0):
    tasks = [i.task for i in m.incidents.values() if i.task]
    await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), timeout)


async def at(clock, t, iid, m):
    """Let the agent run until its clock reaches `t` (inside its wait) or the incident closes."""
    for _ in range(20000):
        if clock.t >= t or m.incidents[iid].phase == incmod.CLOSED:
            return
        await asyncio.sleep(0)


def evs(tmp_path, iid):
    return read_events(tmp_path / iid / "audit.jsonl")


def of_type(events, t):
    return [e["data"] for e in events if e["type"] == t]


def outcomes(events):
    return [(d["outcome"], d["reason"]) for d in of_type(events, "outcome")]


async def test_an_alert_that_resolves_with_impact_back_inside_its_limit_during_the_wait_closes_with_no_page(tmp_path):
    clock, ops, m = setup(tmp_path, handover_settle_s=15)
    t0 = clock.t
    [iid] = m.on_alerts([alert("ShopLatencyHigh", "a")])
    await at(clock, t0 + 5, iid, m)
    assert m.incidents[iid].phase == incmod.ACTIVE           # it is inside the wait
    ops.set(**WELL)
    m.on_alerts([alert("ShopLatencyHigh", "a", status="resolved")])
    await finish(m)
    e = evs(tmp_path, iid)
    [(outcome, reason)] = outcomes(e)
    assert outcome == rep.NO_ACTION and "every impact line holds" in reason
    assert ops.pages == [] and ops.ran() == []
    assert [d["kind"] for d in of_type(e, "decision")] == ["HANDOVER", "NO_ACTION"]   # decided once more, once
    assert of_type(e, "decision")[1]["source"] == "after_wait"


async def test_impact_still_broken_after_the_wait_hands_over_in_todays_words(tmp_path):
    clock, ops, m = setup(tmp_path, handover_settle_s=15)
    t0 = clock.t
    [iid] = m.on_alerts([alert("ShopLatencyHigh", "a")])
    await at(clock, t0 + 5, iid, m)
    await finish(m)
    e = evs(tmp_path, iid)
    [(outcome, reason)] = outcomes(e)
    assert outcome == rep.HANDOVER
    assert reason.startswith("no fix is met while customers are affected (")
    assert [p["kind"] for p in ops.pages] == ["your_turn"]
    assert [d["kind"] for d in of_type(e, "decision")] == ["HANDOVER", "HANDOVER"]


async def test_a_fix_that_becomes_met_during_the_wait_is_not_run_and_the_incident_hands_over(tmp_path):
    clock, ops, m = setup(tmp_path, handover_settle_s=15)
    t0 = clock.t
    [iid] = m.on_alerts([alert("ShopLatencyHigh", "a")])
    await at(clock, t0 + 5, iid, m)
    ops.check_rules["flag_degraded_on"] = [chk("dependency_failing", "met", "payments probe failed 3 of 3", "probe")]
    await finish(m)
    e = evs(tmp_path, iid)
    [(outcome, reason)] = outcomes(e)
    assert outcome == rep.HANDOVER and "flag_degraded_on" in reason and "a person decides" in reason
    assert ops.ran() == []                                    # B never adds an action
    assert [d["kind"] for d in of_type(e, "decision")] == ["HANDOVER", "ACT"]
    assert [p["kind"] for p in ops.pages] == ["your_turn"]


async def test_live_a_model_nothing_to_fix_over_hurt_customers_closes_with_no_page_when_they_are_fine_after_the_wait(tmp_path):
    # the model says nothing to fix while customers read hurt: it is asked again, hands over, waits for siblings; during
    # the wait customers recover, and the rules table now closes it as nothing to fix
    script = Script(brain=[message(propose("NO_ACTION", reason="Looks fine.")),
                           message(propose("NO_ACTION", reason="Still fine."))])
    clock, ops, m = live(tmp_path, script, handover_settle_s=15)
    ops.set(**HURT)
    t0 = clock.t
    [iid] = m.on_alerts([alert("ShopLatencyHigh", "a")])
    await at(clock, t0 + 5, iid, m)
    assert m.incidents[iid].phase == incmod.ACTIVE
    ops.set(**WELL)
    await finish(m)
    e = evs(tmp_path, iid)
    [(outcome, reason)] = outcomes(e)
    assert outcome == rep.NO_ACTION and ops.pages == [] and ops.ran() == []
    assert of_type(e, "decision")[-1]["source"] == "after_wait"
    assert not script.overrun


async def test_live_that_hand_over_stands_when_customers_are_still_hurt_after_the_wait(tmp_path):
    script = Script(brain=[message(propose("NO_ACTION", reason="Looks fine.")),
                           message(propose("NO_ACTION", reason="Still fine."))])
    clock, ops, m = live(tmp_path, script, handover_settle_s=15)
    ops.set(**HURT)
    [iid] = m.on_alerts([alert("ShopLatencyHigh", "a")])
    await finish(m)
    [(outcome, reason)] = outcomes(evs(tmp_path, iid))
    assert outcome == rep.HANDOVER and "customer impact is impact" in reason
    assert [p["kind"] for p in ops.pages] == ["your_turn"]


async def test_live_a_model_hand_over_for_its_own_reason_goes_out_untouched_even_if_the_table_now_reads_quiet(tmp_path):
    # what the table cannot see (the model's own reading) is never closed by the table's second look
    script = Script(brain=[message(propose("HANDOVER", reason="Latency is high and I cannot tell why."))])
    clock, ops, m = live(tmp_path, script, handover_settle_s=15)
    ops.set(**HURT)
    t0 = clock.t
    [iid] = m.on_alerts([alert("ShopLatencyHigh", "a")])
    await at(clock, t0 + 5, iid, m)
    ops.set(**WELL)
    m.on_alerts([alert("ShopLatencyHigh", "a", status="resolved")])
    await finish(m)
    [(outcome, reason)] = outcomes(evs(tmp_path, iid))
    assert outcome == rep.HANDOVER and "Latency is high and I cannot tell why." in reason
    assert [p["kind"] for p in ops.pages] == ["your_turn"]
