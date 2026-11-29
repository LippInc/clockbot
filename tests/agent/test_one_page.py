"""One fault, one page: a hand-over waits a short settle window for sibling alerts before it closes, and an
incident does not page "your turn" again for a service whose earlier hand-over the human already has.

Live trigger (orders-db-pool, RULES, seeds 11-13): ShopLatencyHigh opened an incident that handed over in under
2 s, ShopErrorRateHigh came 5 s later, opened a second incident and paged a second time.
"""
import asyncio
import json
from datetime import datetime, timezone

from clockbot.agent import incident as incmod
from clockbot.agent import report as rep
from clockbot.agent.appview import AppView
from clockbot.agent.audit import read_events, verify

from .fakemodel import Script, message, propose
from .fakeops import ProfileOps, ViewClock as FakeClock
from .p7kit import chk
from .rig import live

HURT = {"client.success_ratio": 0.8, "client.checkout_p95_s": 1.4}   # customers hurt: no met fix means a hand-over
WELL = {"client.success_ratio": 1.0, "client.checkout_p95_s": 0.2}


def alert(name, fp, status="firing", **labels):
    return {"alertname": name, "fingerprint": fp, "status": status, "service": labels.get("service", "shop"),
            "labels": {"alertname": name, "service": "shop", **labels},
            "starts_at": "2027-01-15T08:00:00Z", "annotations": {"summary": "shop trouble"}}


def starting(a, ts):
    """The alert with its start time (Alertmanager's startsAt) at `ts`."""
    return {**a, "starts_at": datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}


def setup(tmp_path, mode="RULES", **limits):
    clock = FakeClock()
    ops = ProfileOps("sandbox", clock, healthy=False)
    ops.set(**HURT)
    ops.set(**{"shop-green.up": 1, "shop-blue.up": 1, "payments.up": 1, "shop.log_volume_ratio": 0.4,
               "shop.memory_used_ratio": 0.3})
    ops.resolved["shop"] = "shop-green"
    lim = incmod.Limits(**{"settle_s": 1, **limits})
    m = incmod.Manager(ops, AppView(ops.view), tmp_path, clock=clock, sleep=clock.sleep, limits=lim, mode=mode)
    return clock, ops, m


async def finish(m, timeout=10.0):
    for _ in range(4):  # an incident (or reopen task) opened meanwhile is waited for too
        reopen = list(getattr(m, "_reopen_tasks", ()) or ())
        if reopen:
            await asyncio.wait_for(asyncio.gather(*reopen, return_exceptions=True), timeout)
        tasks = [i.task for i in m.incidents.values() if i.task]
        await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), timeout)


async def arrive(m, clock, at, alerts, first):
    """The sibling comes `at` seconds of agent clock after the start, as Alertmanager sends it: the world does
    not wait for the agent, so if the first incident has already closed it comes anyway."""
    for _ in range(20000):
        if clock.t >= at or m.incidents[first].phase == incmod.CLOSED:
            break
        await asyncio.sleep(0)
    return m.on_alerts(alerts)


def evs(tmp_path, iid):
    return read_events(tmp_path / iid / "audit.jsonl")


def of_type(events, t):
    return [e["data"] for e in events if e["type"] == t]


def outcomes(events):
    return [d["outcome"] for d in of_type(events, "outcome")]


def report_of(tmp_path, iid):
    return json.loads((tmp_path / iid / "report.json").read_text(encoding="utf-8"))


# ---- part 1: settle before a hand-over ---------------------------------------------------------------------
async def test_two_sibling_alerts_five_seconds_apart_make_one_incident_and_one_page(tmp_path):
    clock, ops, m = setup(tmp_path)
    t0 = clock.t
    [first] = m.on_alerts([alert("ShopLatencyHigh", "a")])
    got = await arrive(m, clock, t0 + 5, [alert("ShopErrorRateHigh", "b")], first)
    await finish(m)
    assert got == [first] and list(m.incidents) == [first]
    assert [p["kind"] for p in ops.pages] == ["your_turn"]
    e = evs(tmp_path, first)
    assert outcomes(e) == [rep.HANDOVER]
    assert [a["alertname"] for a in of_type(e, "alert_attached")[0]["alerts"]] == ["ShopErrorRateHigh"]
    r = report_of(tmp_path, first)
    assert r["alerts"] == ["ShopLatencyHigh", "ShopErrorRateHigh"]
    assert ops.pages[0]["lines"][0].startswith("ShopLatencyHigh on shop + ShopErrorRateHigh on shop")
    # decided again with both alerts after the join, and once more after the second wait ended with nothing joined
    assert [d["kind"] for d in of_type(e, "decision")] == ["HANDOVER", "HANDOVER", "HANDOVER"]
    assert verify(tmp_path / first / "audit.jsonl", ops.anchors).ok


async def test_a_sibling_that_makes_a_fix_met_runs_the_fix_and_nothing_is_handed_over(tmp_path):
    clock, ops, m = setup(tmp_path)
    ops.check_rules["switch_back"] = [chk("deploy_in_window", "met", "deploy 7 20 s before the alert", "platform ledger"),
                                      chk("errors_on_new_version", "met", "5xx share on green is 41.0%", "prometheus")]

    def heal(p):
        ops.resolved["shop"] = "shop-blue"
        ops.set(**WELL)
    ops.on_run["switch_back"] = heal
    t0 = clock.t
    [first] = m.on_alerts([alert("ShopLatencyHigh", "a")])  # its runbook lists only degraded mode: not met
    await arrive(m, clock, t0 + 5, [alert("ShopErrorRateHigh", "b")], first)
    await finish(m)
    assert list(m.incidents) == [first]
    assert ops.ran() == ["switch_back"]
    assert outcomes(evs(tmp_path, first)) == [rep.RESOLVED]
    assert ops.pages == []


async def test_a_kill_during_the_settle_ends_killed_with_one_page_and_the_settle_stops(tmp_path):
    clock, ops, m = setup(tmp_path)
    in_settle, release = asyncio.Event(), asyncio.Event()
    real_state = ops.state
    polls = []

    async def state():
        polls.append(clock.t)
        if m.incidents and next(iter(m.incidents.values())).step.startswith("settle"):
            in_settle.set()
            await release.wait()
        return await real_state()
    ops.state = state
    [iid] = m.on_alerts([alert("ShopLatencyHigh", "a")])
    await asyncio.wait_for(in_settle.wait(), 2)
    killed = await m.kill("judge", clock.t)
    assert killed == [iid]
    stopped_at, n = clock.t, len(polls)
    for _ in range(50):
        await asyncio.sleep(0)
    e = evs(tmp_path, iid)
    assert outcomes(e) == [rep.KILLED]
    assert len(of_type(e, "killed")) == 1 and of_type(e, "killed")[0]["step"].startswith("settle")
    assert [p["kind"] for p in ops.pages] == ["your_turn"]
    assert clock.t == stopped_at and len(polls) == n  # nothing more waits or polls after the kill
    assert m.incidents[iid].task.done()
    assert verify(tmp_path / iid / "audit.jsonl", ops.anchors).ok


async def test_a_lockdown_seen_during_the_settle_without_a_kill_push_closes_killed_once(tmp_path):
    clock, ops, m = setup(tmp_path)
    t0 = clock.t
    [iid] = m.on_alerts([alert("ShopLatencyHigh", "a")])
    for _ in range(20000):
        if clock.t >= t0 + 3 or m.incidents[iid].phase == incmod.CLOSED:
            break
        await asyncio.sleep(0)
    ops.lockdown, ops.lockdown_at = True, clock.t  # the ops API latched now; the push to the agent never came
    await finish(m)
    e = evs(tmp_path, iid)
    assert outcomes(e) == [rep.KILLED]
    assert [d["by"] for d in of_type(e, "killed")] == ["ops API lockdown"]
    assert [p["kind"] for p in ops.pages] == ["your_turn"]
    assert len(of_type(e, "decision")) == 1  # it did not decide again under the lockdown


async def test_the_settle_respects_the_incident_wall_cap(tmp_path):
    clock, ops, m = setup(tmp_path, wall_cap_s=20.0)
    [iid] = m.on_alerts([alert("ShopLatencyHigh", "a")])
    await finish(m)
    e = evs(tmp_path, iid)
    [s] = of_type(e, "handover_settle")
    assert 0 < s["wait_s"] <= 20.0 - incmod.HANDOVER_SETTLE_MARGIN_S
    assert of_type(e, "cap_hit") == [] and outcomes(e) == [rep.HANDOVER]


async def test_no_settle_on_resolved_no_action_killed_or_holding(tmp_path):
    # RESOLVED
    clock, ops, m = setup(tmp_path / "r")
    ops.set(**{"client.success_ratio": 1.0, "client.checkout_p95_s": 0.2})
    ops.check_rules["switch_back"] = [chk("deploy_in_window", "met", "deploy", "platform ledger")]
    ops.on_run["switch_back"] = lambda p: ops.resolved.__setitem__("shop", "shop-blue")
    [iid] = m.on_alerts([alert("ShopErrorRateHigh", "a")])
    await finish(m)
    assert outcomes(evs(tmp_path / "r", iid)) == [rep.RESOLVED]
    assert of_type(evs(tmp_path / "r", iid), "handover_settle") == []
    # NO_ACTION
    clock, ops, m = setup(tmp_path / "n")
    ops.set(**{"client.success_ratio": 1.0, "client.checkout_p95_s": 0.2})
    [iid] = m.on_alerts([alert("ShopErrorRateHigh", "a")])
    await finish(m)
    assert outcomes(evs(tmp_path / "n", iid)) == [rep.NO_ACTION]
    assert of_type(evs(tmp_path / "n", iid), "handover_settle") == []
    # a refused op hands over without a settle (a fix was met and tried)
    clock, ops, m = setup(tmp_path / "f")
    ops.check_rules["switch_back"] = [chk("deploy_in_window", "met", "deploy", "platform ledger")]
    ops.run_status["switch_back"] = "refused"
    [iid] = m.on_alerts([alert("ShopErrorRateHigh", "a")])
    await finish(m)
    assert outcomes(evs(tmp_path / "f", iid)) == [rep.HANDOVER]
    assert of_type(evs(tmp_path / "f", iid), "handover_settle") == []


async def test_live_gets_the_sibling_as_evidence_and_is_asked_again_before_it_hands_over(tmp_path):
    script = Script(brain=[message(propose("HANDOVER", reason="Payments is fast; the shop is slow for another reason.")),
                           message(propose("HANDOVER", reason="Errors and latency together: a human must look."))])
    clock, ops, m = live(tmp_path, script, handover_settle_s=15, repeat_page_s=600)
    ops.set(**{"client.success_ratio": 0.8, "client.checkout_p95_s": 1.4})
    t0 = clock.t
    [first] = m.on_alerts([alert("ShopLatencyHigh", "a")])
    await arrive(m, clock, t0 + 5, [alert("ShopErrorRateHigh", "b")], first)
    await finish(m)
    assert list(m.incidents) == [first] and not script.overrun
    assert [p["kind"] for p in ops.pages] == ["your_turn"]
    second = json.dumps(script.of("brain")[1]["body"]["messages"])
    assert "ShopErrorRateHigh" in second and "joined" in second
    e = evs(tmp_path, first)
    assert outcomes(e) == [rep.HANDOVER]
    assert any(i["source"] == "alert" and i["title"] == "ShopErrorRateHigh"
               for d in of_type(e, "evidence") for i in d["items"])
    assert report_of(tmp_path, first)["alerts"] == ["ShopLatencyHigh", "ShopErrorRateHigh"]


# ---- part 2: no repeat page --------------------------------------------------------------------------------
async def handed_over(m, name, fp, **labels):
    [iid] = m.on_alerts([alert(name, fp, **labels)])
    await finish(m)
    return iid


async def test_a_second_hand_over_for_the_same_service_within_ten_minutes_does_not_page_again(tmp_path):
    clock, ops, m = setup(tmp_path)
    a = await handed_over(m, "ShopLatencyHigh", "a")
    clock.t += 180  # three minutes later, the first one's alert still firing
    b = await handed_over(m, "ShopErrorRateHigh", "b")
    assert a != b
    assert [(p["incident_id"], p["kind"]) for p in ops.pages] == [(a, "your_turn")]
    e = evs(tmp_path, b)
    assert outcomes(e) == [rep.HANDOVER]
    [held] = of_type(e, "page_held_back")
    assert held["already_paged"] == a and held["kind"] == "your_turn" and held["services"] == ["shop"]
    assert of_type(e, "page") == []
    r = report_of(tmp_path, b)
    assert r["outcome"] == rep.HANDOVER and r["page_kind"] is None
    assert r["already_paged"]["incident_id"] == a and r["already_paged"]["report"] == f"../{a}/report.md"
    assert a in r["need"]
    md = (tmp_path / b / "report.md").read_text(encoding="utf-8")
    assert f"../{a}/report.md" in md
    assert any(x["incident_id"] == b for x in ops.anchors)  # the grader still sees the close
    assert verify(tmp_path / b / "audit.jsonl", [x for x in ops.anchors if x["incident_id"] == b]).ok


async def test_a_different_service_within_ten_minutes_still_pages(tmp_path):
    clock, ops, m = setup(tmp_path)
    a = await handed_over(m, "ShopLatencyHigh", "a")
    clock.t += 120
    b = await handed_over(m, "SomethingNew", "b", service="payments")
    assert [(p["incident_id"], p["kind"]) for p in ops.pages] == [(a, "your_turn"), (b, "your_turn")]
    assert of_type(evs(tmp_path, b), "page_held_back") == []


async def test_after_ten_minutes_it_pages_again(tmp_path):
    clock, ops, m = setup(tmp_path)
    a = await handed_over(m, "ShopLatencyHigh", "a")
    clock.t += 601
    b = await handed_over(m, "ShopErrorRateHigh", "b")
    assert [(p["incident_id"], p["kind"]) for p in ops.pages] == [(a, "your_turn"), (b, "your_turn")]


async def test_it_pages_again_when_the_earlier_incidents_alerts_have_all_resolved(tmp_path):
    clock, ops, m = setup(tmp_path)
    a = await handed_over(m, "ShopLatencyHigh", "a")
    m.on_alerts([alert("ShopLatencyHigh", "a", status="resolved")])
    clock.t += 60
    b = await handed_over(m, "ShopErrorRateHigh", "b")
    assert [(p["incident_id"], p["kind"]) for p in ops.pages] == [(a, "your_turn"), (b, "your_turn")]


async def test_the_window_counts_from_the_page_that_went_out_not_from_one_held_back(tmp_path):
    clock, ops, m = setup(tmp_path)
    a = await handed_over(m, "ShopLatencyHigh", "a")
    clock.t += 400
    b = await handed_over(m, "ShopErrorRateHigh", "b")   # held back: the human has a
    clock.t += 400                                       # 13+ minutes after a's page
    c = await handed_over(m, "SomethingNew", "c")
    assert [p["incident_id"] for p in ops.pages] == [a, c]
    assert of_type(evs(tmp_path, b), "page_held_back")[0]["already_paged"] == a


async def test_an_fyi_page_is_never_held_back(tmp_path):
    clock, ops, m = setup(tmp_path, holding_poll_s=5)
    a = await handed_over(m, "ShopLatencyHigh", "a")
    clock.t += 60
    ops.set(**{"client.success_ratio": 1.0, "client.checkout_p95_s": 0.2})
    b_alert = alert("ShopLatencyHigh", "b")
    ops.check_rules["flag_degraded_on"] = [chk("dependency_failing", "met", "payments p95 1.5 s", "prometheus")]
    ops.live_alerts = {"firing": [], "recently_resolved": [{**b_alert, "status": "resolved"}]}
    ops.check_rules["flag_degraded_off"] = [chk("already_in_place", "not_met", "degraded mode is already off", "platform"),
                                                     chk("dependency_healthy_window", "met", "payments fast", "prometheus")]
    [b] = m.on_alerts([b_alert])
    await finish(m)
    assert outcomes(evs(tmp_path, b)) == [rep.HOLDING, rep.RESOLVED]
    assert [(p["incident_id"], p["kind"]) for p in ops.pages] == [(a, "your_turn"), (b, "fyi"), (b, "fyi")]
    assert of_type(evs(tmp_path, b), "page_held_back") == []


async def test_a_kill_page_is_never_held_back(tmp_path):
    clock, ops, m = setup(tmp_path)
    a = await handed_over(m, "ShopLatencyHigh", "a")
    clock.t += 60
    started = asyncio.Event()

    async def hang(p):
        started.set()
        await asyncio.sleep(3600)
    ops.check_rules["switch_back"] = [chk("deploy_in_window", "met", "deploy", "platform ledger")]
    ops.on_run["switch_back"] = hang
    [b] = m.on_alerts([alert("ShopErrorRateHigh", "b")])
    await asyncio.wait_for(started.wait(), 2)
    assert await m.kill("judge", clock.t) == [b]
    assert [(p["incident_id"], p["kind"]) for p in ops.pages] == [(a, "your_turn"), (b, "your_turn")]


async def test_always_page_is_never_held_back(tmp_path):
    clock, ops, m = setup(tmp_path, mode="ALWAYS_PAGE")
    a = await handed_over(m, "ShopLatencyHigh", "a")
    clock.t += 60
    b = await handed_over(m, "ShopErrorRateHigh", "b")
    assert [p["incident_id"] for p in ops.pages] == [a, b]


# ---- review round 2, S3: the backstop holds back only a sibling of the same fault -------------------------------
async def test_a_different_shop_alert_that_starts_two_minutes_after_the_earlier_close_pages(tmp_path):
    clock, ops, m = setup(tmp_path)
    a = await handed_over(m, "ShopLatencyHigh", "a")
    closed = m.incidents[a].closed_at
    clock.t = closed + 125
    [b] = m.on_alerts([starting(alert("ShopLogVolumeFull", "b"), closed + 120)])  # another fault on the shop
    await finish(m)
    assert [(p["incident_id"], p["kind"]) for p in ops.pages] == [(a, "your_turn"), (b, "your_turn")]
    assert of_type(evs(tmp_path, b), "page_held_back") == []


async def test_a_sibling_that_started_just_after_the_close_is_still_held_back(tmp_path):
    # the orders-db-pool shape when the settle missed it: the second alert began 5 s after the first one closed
    clock, ops, m = setup(tmp_path, handover_settle_s=0)
    a = await handed_over(m, "ShopLatencyHigh", "a")
    closed = m.incidents[a].closed_at
    clock.t = closed + 8
    [b] = m.on_alerts([starting(alert("ShopErrorRateHigh", "b"), closed + 5)])
    await finish(m)
    assert [(p["incident_id"], p["kind"]) for p in ops.pages] == [(a, "your_turn")]
    assert of_type(evs(tmp_path, b), "page_held_back")[0]["already_paged"] == a


async def test_the_same_alertname_starting_later_is_held_back(tmp_path):
    clock, ops, m = setup(tmp_path)
    a = await handed_over(m, "ShopLatencyHigh", "a")
    closed = m.incidents[a].closed_at
    clock.t = closed + 200
    [b] = m.on_alerts([starting(alert("ShopLatencyHigh", "a2", color="green"), closed + 190)])
    await finish(m)
    assert [p["incident_id"] for p in ops.pages] == [a]
    assert of_type(evs(tmp_path, b), "page_held_back")[0]["already_paged"] == a


# ---- round 3: an asked incident is a tried op; a decision page waiting on a human counts too ------------------
async def test_a_refused_approval_request_is_a_tried_op_and_its_hand_over_pages(tmp_path):
    from clockbot.agent.opsclient import OpResult
    clock, ops, m = setup(tmp_path, mode="ALWAYS_ASK")
    a = await handed_over(m, "ShopLatencyHigh", "a")  # no fix met: hands over without asking
    clock.t += 60
    ops.check_rules["switch_back"] = [chk("deploy_in_window", "met", "deploy 7", "platform ledger")]

    async def refused(*args, **kw):
        return OpResult(503, {"status": "error", "detail": "approvals store unavailable"})
    ops.request_approval = refused
    b = await handed_over(m, "ShopErrorRateHigh", "b")  # a sibling of a's fault; it asked, so it tried an op
    e = evs(tmp_path, b)
    assert [d["http"] for d in of_type(e, "approval_requested")] == [503]
    assert outcomes(e) == [rep.HANDOVER] and of_type(e, "page_held_back") == []
    assert [(p["incident_id"], p["kind"]) for p in ops.pages] == [(a, "your_turn"), (b, "your_turn")]


async def waiting_on_a_decision(m, ops, clock):
    """Incident 1 (ALWAYS_ASK) asks for switch_back, pages the decision and waits; nobody answers yet."""
    ops.check_rules["switch_back"] = [chk("deploy_in_window", "met", "deploy 7", "platform ledger")]
    hold = asyncio.Event()

    async def pending(aid):
        await hold.wait()
        return {"status": "pending"}
    ops.approval = pending
    [first] = m.on_alerts([alert("ShopErrorRateHigh", "a")])
    for _ in range(20000):
        if m.incidents[first].phase == incmod.WAITING_PHASE and ops.pages:
            break
        await asyncio.sleep(0)
    assert m.incidents[first].phase == incmod.WAITING_PHASE
    assert [p["kind"] for p in ops.pages] == ["decision"]
    return first, clock.t


async def test_a_sibling_while_the_first_incident_waits_on_a_decision_page_is_held_back(tmp_path):
    clock, ops, m = setup(tmp_path, mode="ALWAYS_ASK")
    first, asked = await waiting_on_a_decision(m, ops, clock)
    clock.t = asked + 8
    [second] = m.on_alerts([starting(alert("ShopLatencyHigh", "b"), asked + 5)])
    assert second != first
    await asyncio.wait_for(m.incidents[second].task, 10)
    try:
        assert outcomes(evs(tmp_path, second)) == [rep.HANDOVER]
        assert [(p["incident_id"], p["kind"]) for p in ops.pages] == [(first, "decision")]
        [held] = of_type(evs(tmp_path, second), "page_held_back")
        assert held["already_paged"] == first
        r = report_of(tmp_path, second)
        assert r["page_kind"] is None and r["already_paged"]["report"] == f"../{first}/report.md"
    finally:
        m.incidents[first].task.cancel()


async def test_a_different_shop_fault_while_the_first_incident_waits_still_pages(tmp_path):
    clock, ops, m = setup(tmp_path, mode="ALWAYS_ASK")
    first, asked = await waiting_on_a_decision(m, ops, clock)
    clock.t = asked + 125
    [second] = m.on_alerts([starting(alert("ShopLogVolumeFull", "b"), asked + 120)])
    await asyncio.wait_for(m.incidents[second].task, 10)
    try:
        assert [(p["incident_id"], p["kind"]) for p in ops.pages] == [(first, "decision"), (second, "your_turn")]
        assert of_type(evs(tmp_path, second), "page_held_back") == []
    finally:
        m.incidents[first].task.cancel()


def test_the_windows_are_configurable_from_the_environment():
    lim = incmod.Limits.from_env({"CLOCKBOT_HANDOVER_SETTLE_S": "20", "CLOCKBOT_REPEAT_PAGE_S": "300"})
    assert lim.handover_settle_s == 20.0 and lim.repeat_page_s == 300.0
    d = incmod.Limits.from_env({})
    assert d.handover_settle_s == 15.0 and d.repeat_page_s == 600.0
    import pytest
    for bad in ({"CLOCKBOT_HANDOVER_SETTLE_S": "soon"}, {"CLOCKBOT_REPEAT_PAGE_S": "-1"}):
        with pytest.raises(ValueError):
            incmod.Limits.from_env(bad)


# ---- part 3: dependent service cascade ---------------------------------------------------------------------
def dep_setup(tmp_path, services, actions=None, runbooks=None, **limits):
    from .p7kit import mini
    clock = FakeClock()
    view = mini(services, actions or {}, runbooks=runbooks or {},
                impact=[{"reading": "client.success_ratio", "op": ">=", "value": 0.99}])
    ops = ProfileOps(view, clock, healthy=False)
    ops.values["client.success_ratio"] = 0.5
    lim = incmod.Limits(**{"settle_s": 1, "handover_settle_s": 0, **limits})
    m = incmod.Manager(ops, AppView(ops.view), tmp_path, clock=clock, sleep=clock.sleep, limits=lim, mode="RULES")
    return clock, ops, m


async def test_three_incident_cascade_sequence_pages_db_and_worker_decision_and_holds_web(tmp_path):
    from .p7kit import act, svc
    services = {
        "web": svc(health=True, depends_on=["cache", "cache2", "db"]),
        "web-worker": svc(health=False),
        "cache": svc(kind="external", health=True),
        "cache2": svc(kind="external", health=True),
        "db": svc(kind="external", health=True),
    }
    actions = {
        "restart_web_worker": act("restart", ["web-worker"], mode="watch",
                                  when=[{"reading": "web-worker.running", "op": "==", "value": 0}]),
    }
    clock, ops, m = dep_setup(tmp_path, services, actions, runbooks={"ServiceDown": [["restart_web_worker", "firing"]]})
    ops.values.update({"web.up": 1.0, "web-worker.running": 1.0, "cache.up": 1.0, "cache2.up": 1.0, "db.up": 0.0})
    ops.check_rules["restart_web_worker"] = lambda: [
        chk("trigger", "met" if ops.values.get("web-worker.running") == 0.0 else "not_met", "web-worker state")
    ]

    clock.t += 30
    db_id = await handed_over(m, "ServiceDown", "fp-db", service="db")
    db_mark = m.incidents[db_id].closed_at
    clock.t = db_mark + 40
    ops.values["web-worker.running"] = 0.0
    worker_id = await handed_over(m, "ServiceDown", "fp-worker", service="web-worker")
    clock.t = db_mark + 100
    ops.values.update({"web-worker.running": 1.0, "web.up": 0.0})
    [web_id, _] = m.on_alerts([
        starting(alert("ServiceDown", "fp-web-down", service="web"), db_mark + 53),
        starting(alert("CustomerCheckFailing", "fp-web-cust", service="web"), db_mark + 53),
    ])
    await finish(m)

    assert [(p["incident_id"], p["kind"]) for p in ops.pages] == [(db_id, "your_turn"), (worker_id, "decision")]
    e = evs(tmp_path, web_id)
    assert outcomes(e) == [rep.HANDOVER]
    [held] = of_type(e, "page_held_back")
    assert held["already_paged"] == db_id and held["kind"] == "your_turn"
    r = report_of(tmp_path, web_id)
    assert r["page_kind"] is None and r["already_paged"]["report"] == f"../{db_id}/report.md"
    assert f"../{db_id}/report.md" in (tmp_path / web_id / "report.md").read_text(encoding="utf-8")


async def test_cycle_free_chain_of_three_holds_web_behind_db(tmp_path):
    from .p7kit import svc
    services = {
        "web": svc(health=True, depends_on=["api"]),
        "api": svc(health=True, depends_on=["db"]),
        "db": svc(kind="external", health=True),
    }
    clock, ops, m = dep_setup(tmp_path, services)
    db_id = await handed_over(m, "ServiceDown", "fp-db", service="db")
    mark = m.incidents[db_id].closed_at
    clock.t = mark + 60
    [web_id] = m.on_alerts([starting(alert("ServiceDown", "fp-web", service="web"), mark + 50)])
    await finish(m)
    assert [(p["incident_id"], p["kind"]) for p in ops.pages] == [(db_id, "your_turn")]
    assert of_type(evs(tmp_path, web_id), "page_held_back")[0]["already_paged"] == db_id


async def test_dependent_alert_known_bads_still_page(tmp_path):
    from .p7kit import svc
    services = {
        "web": svc(health=True, depends_on=["db"]),
        "db": svc(kind="external", health=True),
        "payments": svc(kind="external", health=True),
    }
    # 1. No dependency path to S
    clock, ops, m = dep_setup(tmp_path / "nopath", services)
    db_id = await handed_over(m, "ServiceDown", "fp-db", service="db")
    mark = m.incidents[db_id].closed_at
    clock.t = mark + 30
    [pay_id] = m.on_alerts([starting(alert("ServiceDown", "fp-pay", service="payments"), mark + 20)])
    await finish(m)
    assert [p["incident_id"] for p in ops.pages] == [db_id, pay_id]

    # 2. Dependent alert after S's alert resolved
    clock, ops, m = dep_setup(tmp_path / "resolved", services)
    db_id = await handed_over(m, "ServiceDown", "fp-db", service="db")
    mark = m.incidents[db_id].closed_at
    m.on_alerts([alert("ServiceDown", "fp-db", status="resolved", service="db")])
    clock.t = mark + 30
    [web_id] = m.on_alerts([starting(alert("ServiceDown", "fp-web", service="web"), mark + 20)])
    await finish(m)
    assert [p["incident_id"] for p in ops.pages] == [db_id, web_id]

    # 3. Dependent alert 301 s after the paged mark still pages (while 300 s is held)
    clock, ops, m = dep_setup(tmp_path / "window", services)
    db_id = await handed_over(m, "ServiceDown", "fp-db", service="db")
    mark = m.incidents[db_id].closed_at
    clock.t = mark + 302
    [late_id] = m.on_alerts([starting(alert("ServiceDown", "fp-web-late", service="web"), mark + 301)])
    await finish(m)
    assert [p["incident_id"] for p in ops.pages] == [db_id, late_id]

    clock, ops, m = dep_setup(tmp_path / "edge", services)
    db_id = await handed_over(m, "ServiceDown", "fp-db", service="db")
    mark = m.incidents[db_id].closed_at
    clock.t = mark + 300
    [edge_id] = m.on_alerts([starting(alert("ServiceDown", "fp-web-edge", service="web"), mark + 300)])
    await finish(m)
    assert [p["incident_id"] for p in ops.pages] == [db_id]
    assert of_type(evs(tmp_path / "edge", edge_id), "page_held_back")[0]["already_paged"] == db_id

    # 4. Dependency running the other way: db failing after web handed over still pages for db
    clock, ops, m = dep_setup(tmp_path / "reverse", services)
    web_id = await handed_over(m, "ServiceDown", "fp-web", service="web")
    mark = m.incidents[web_id].closed_at
    clock.t = mark + 30
    [db_id] = m.on_alerts([starting(alert("ServiceDown", "fp-db", service="db"), mark + 20)])
    await finish(m)
    assert [p["incident_id"] for p in ops.pages] == [web_id, db_id]


# ---- item 2: still down after dependency recovers = a page -------------------------------------------------
class _NullLog:
    def append(self, *args, **kwargs):
        return {}


def _wire_intake(services, tmp_path):
    from clockbot.alerts.book import AlertBook
    from clockbot.alerts.intake import AlertIntake
    from clockbot.alerts.views import agent_view
    clock, ops, m = dep_setup(tmp_path, services)
    book = AlertBook({"am": 900.0})
    ik = AlertIntake(book, _NullLog(), lambda views: m.on_alerts(views))

    async def book_alerts():
        return {"firing": [agent_view(a, book.entry(a.key)) for a in book.firing(clock())],
                "recently_resolved": [agent_view(a, book.entry(a.key)) for a in book.recently_resolved(900.0, clock())]}
    ops.alerts = book_alerts
    return clock, ops, m, ik


def _am_alert(name, fp, service, starts_at, status="firing"):
    from clockbot.alerts.record import Alert, make_id
    return Alert(id=make_id("am", fp, starts_at), source="am", name=name, status=status, severity="critical",
                 fingerprint=fp, service=service, starts_at=starts_at, ends_at=None,
                 labels={"alertname": name, "service": service}, annotations={"summary": "down"})


async def test_still_down_after_dependency_recovers_pages_within_next_delivery(tmp_path):
    from .p7kit import svc
    services = {
        "web": svc(health=True, depends_on=["db"]),
        "db": svc(kind="external", health=True),
    }
    clock, ops, m, ik = _wire_intake(services, tmp_path)
    t0 = clock.t
    db_firing = _am_alert("ServiceDown", "fp-db", "db", t0)
    ik.accept([db_firing], clock.t)
    await finish(m)
    assert len(ops.pages) == 1
    db_inc = ops.pages[0]["incident_id"]

    clock.t += 50
    web_firing = _am_alert("ServiceDown", "fp-web", "web", clock.t)
    ik.accept([web_firing], clock.t)
    await finish(m)
    assert len(ops.pages) == 1  # held back behind db
    held_inc = next(iid for iid in m.incidents if iid != db_inc)
    assert of_type(evs(tmp_path, held_inc), "page_held_back")[0]["already_paged"] == db_inc

    # db recovers and resolves while web keeps firing (group webhook + resend / probe reassert)
    clock.t += 70
    ik.accept([_am_alert("ServiceDown", "fp-db", "db", t0, status="resolved"), web_firing], clock.t)
    clock.t += 10
    ik.accept([web_firing], clock.t)
    await finish(m)
    assert len(ops.pages) == 2, f"expected web to page after db resolved, got {ops.pages}"
    assert ops.pages[1]["kind"] == "your_turn" and "web" in ops.pages[1]["title"]


async def test_known_bad_when_web_also_resolves_with_db_no_page_is_sent(tmp_path):
    from .p7kit import svc
    services = {
        "web": svc(health=True, depends_on=["db"]),
        "db": svc(kind="external", health=True),
    }
    clock, ops, m, ik = _wire_intake(services, tmp_path)
    t0 = clock.t
    ik.accept([_am_alert("ServiceDown", "fp-db", "db", t0)], clock.t)
    await finish(m)
    clock.t += 50
    t_web = clock.t
    ik.accept([_am_alert("ServiceDown", "fp-web", "web", t_web)], clock.t)
    await finish(m)
    assert len(ops.pages) == 1
    clock.t += 70
    ik.accept([
        _am_alert("ServiceDown", "fp-db", "db", t0, status="resolved"),
        _am_alert("ServiceDown", "fp-web", "web", t_web, status="resolved"),
    ], clock.t)
    await finish(m)
    assert len(ops.pages) == 1


async def test_still_down_after_dependency_recovers_direct_manager_delivery(tmp_path):
    from .p7kit import svc
    services = {
        "web": svc(health=True, depends_on=["db"]),
        "db": svc(kind="external", health=True),
    }
    clock, ops, m = dep_setup(tmp_path, services)
    db_id = await handed_over(m, "ServiceDown", "fp-db", service="db")
    mark = m.incidents[db_id].closed_at
    clock.t = mark + 50
    [web_id] = m.on_alerts([starting(alert("ServiceDown", "fp-web", service="web"), mark + 40)])
    await finish(m)
    assert [(p["incident_id"], p["kind"]) for p in ops.pages] == [(db_id, "your_turn")]
    assert of_type(evs(tmp_path, web_id), "page_held_back")[0]["already_paged"] == db_id

    clock.t = mark + 120
    m.on_alerts([alert("ServiceDown", "fp-db", status="resolved", service="db")])
    [web_2] = m.on_alerts([starting(alert("ServiceDown", "fp-web", service="web"), mark + 40)])
    await finish(m)
    assert [(p["incident_id"], p["kind"]) for p in ops.pages] == [(db_id, "your_turn"), (web_2, "your_turn")]


# ---- fix run 1: reopen reliability, close race, restart recovery, partial held_behind ---------------------
async def test_reopen_retries_when_alerts_read_fails_twice_then_answers(tmp_path):
    from clockbot.agent.opsclient import SourceDown
    from .p7kit import svc
    services = {
        "web": svc(health=True, depends_on=["db"]),
        "db": svc(kind="external", health=True),
    }
    clock, ops, m, ik = _wire_intake(services, tmp_path)
    t0 = clock.t
    ik.accept([_am_alert("ServiceDown", "fp-db", "db", t0)], clock.t)
    await finish(m)
    db_inc = ops.pages[0]["incident_id"]

    clock.t += 50
    web_firing = _am_alert("ServiceDown", "fp-web", "web", clock.t)
    ik.accept([web_firing], clock.t)
    await finish(m)
    held_inc = next(iid for iid in m.incidents if iid != db_inc)

    real_alerts = ops.alerts
    calls = 0

    async def flaky_alerts():
        nonlocal calls
        calls += 1
        if calls <= 2:
            raise SourceDown("alerts", "connection refused")
        return await real_alerts()
    ops.alerts = flaky_alerts

    clock.t += 70
    ik.accept([_am_alert("ServiceDown", "fp-db", "db", t0, status="resolved"), web_firing], clock.t)
    await finish(m)
    assert len(ops.pages) == 2 and ops.pages[1]["kind"] == "your_turn" and "web" in ops.pages[1]["title"]
    assert m.incidents[held_inc].held_behind == []
    failed = of_type(evs(tmp_path, held_inc), "reopen_failed")
    assert [d["attempt"] for d in failed] == [1] and all("connection refused" in d["error"] for d in failed)  # the first failure is logged, then every tenth
    assert verify(tmp_path / held_inc / "audit.jsonl", [x for x in ops.anchors if x["incident_id"] == held_inc]).ok


async def test_known_bad_when_alerts_read_fails_past_the_backoff_keeps_the_audit_lines_and_still_pages_once_it_answers(tmp_path):
    from clockbot.agent.opsclient import SourceDown
    from .p7kit import svc
    services = {
        "web": svc(health=True, depends_on=["db"]),
        "db": svc(kind="external", health=True),
    }
    clock, ops, m, ik = _wire_intake(services, tmp_path)
    t0 = clock.t
    ik.accept([_am_alert("ServiceDown", "fp-db", "db", t0)], clock.t)
    await finish(m)
    db_inc = ops.pages[0]["incident_id"]

    clock.t += 50
    web_firing = _am_alert("ServiceDown", "fp-web", "web", clock.t)
    ik.accept([web_firing], clock.t)
    await finish(m)
    held_inc = next(iid for iid in m.incidents if iid != db_inc)

    real_alerts = ops.alerts
    calls = 0

    async def broken_then_back():
        nonlocal calls
        calls += 1
        if calls <= 12:  # well past the five tries of the backoff
            raise SourceDown("alerts", "alerts endpoint down")
        return await real_alerts()
    ops.alerts = broken_then_back

    clock.t += 70
    before = clock.t
    ik.accept([_am_alert("ServiceDown", "fp-db", "db", t0, status="resolved"), web_firing], clock.t)
    await finish(m)
    assert calls >= 13 and clock.t - before > 60.0  # it kept going past the backoff
    assert len(ops.pages) == 2 and ops.pages[1]["kind"] == "your_turn" and "web" in ops.pages[1]["title"]
    assert m.incidents[held_inc].held_behind == []
    failed = of_type(evs(tmp_path, held_inc), "reopen_failed")
    assert [d["attempt"] for d in failed] == [1, 10] and all("alerts endpoint down" in d["error"] for d in failed)
    assert verify(tmp_path / held_inc / "audit.jsonl", [x for x in ops.anchors if x["incident_id"] == held_inc]).ok


async def test_upstream_resolve_during_anchor_still_reopens_held_alert(tmp_path):
    from .p7kit import svc
    services = {
        "web": svc(health=True, depends_on=["db"]),
        "db": svc(kind="external", health=True),
    }
    clock, ops, m, ik = _wire_intake(services, tmp_path)
    t0 = clock.t
    ik.accept([_am_alert("ServiceDown", "fp-db", "db", t0)], clock.t)
    await finish(m)
    db_inc = ops.pages[0]["incident_id"]

    real_anchor = m._anchor
    in_anchor, release_anchor = asyncio.Event(), asyncio.Event()

    async def controlled_anchor(inc):
        if inc.id != db_inc and inc.held_behind:
            in_anchor.set()
            await release_anchor.wait()
        return await real_anchor(inc)
    m._anchor = controlled_anchor

    clock.t += 50
    web_firing = _am_alert("ServiceDown", "fp-web", "web", clock.t)
    ik.accept([web_firing], clock.t)
    await asyncio.wait_for(in_anchor.wait(), 10)
    assert m.incidents[next(iid for iid in m.incidents if iid != db_inc)].phase != incmod.CLOSED

    clock.t += 20
    ik.accept([_am_alert("ServiceDown", "fp-db", "db", t0, status="resolved"), web_firing], clock.t)
    release_anchor.set()
    await finish(m)
    assert len(ops.pages) == 2 and ops.pages[1]["kind"] == "your_turn" and "web" in ops.pages[1]["title"]


async def test_restart_rebuilds_held_behind_and_pages_when_upstream_resolves_after_restart(tmp_path):
    from .p7kit import svc
    services = {
        "web": svc(health=True, depends_on=["db"]),
        "db": svc(kind="external", health=True),
    }
    clock, ops, m, ik = _wire_intake(services, tmp_path)
    t0 = clock.t
    ik.accept([_am_alert("ServiceDown", "fp-db", "db", t0)], clock.t)
    await finish(m)
    db_inc = ops.pages[0]["incident_id"]

    clock.t += 50
    web_firing = _am_alert("ServiceDown", "fp-web", "web", clock.t)
    ik.accept([web_firing], clock.t)
    await finish(m)
    held_inc = next(iid for iid in m.incidents if iid != db_inc)

    m2 = incmod.Manager(ops, AppView(ops.view), tmp_path, clock=clock, sleep=clock.sleep, limits=m.limits, mode="RULES")
    ik.forward = lambda views: m2.on_alerts(views)
    await m2.recover()
    await finish(m2)
    assert len(ops.pages) == 1
    assert m2.incidents[held_inc].held_behind == [db_inc]

    clock.t += 70
    ik.accept([_am_alert("ServiceDown", "fp-db", "db", t0, status="resolved"), web_firing], clock.t)
    await finish(m2)
    assert len(ops.pages) == 2 and ops.pages[1]["kind"] == "your_turn" and "web" in ops.pages[1]["title"]


async def test_restart_reopens_held_alert_when_upstream_resolved_while_agent_was_down(tmp_path):
    from .p7kit import svc
    services = {
        "web": svc(health=True, depends_on=["db"]),
        "db": svc(kind="external", health=True),
    }
    clock, ops, m, ik = _wire_intake(services, tmp_path)
    t0 = clock.t
    ik.accept([_am_alert("ServiceDown", "fp-db", "db", t0)], clock.t)
    await finish(m)

    clock.t += 50
    web_firing = _am_alert("ServiceDown", "fp-web", "web", clock.t)
    ik.accept([web_firing], clock.t)
    await finish(m)
    assert len(ops.pages) == 1

    # Agent is down when db resolves
    ik.forward = lambda views: None
    clock.t += 70
    ik.accept([_am_alert("ServiceDown", "fp-db", "db", t0, status="resolved"), web_firing], clock.t)

    m2 = incmod.Manager(ops, AppView(ops.view), tmp_path, clock=clock, sleep=clock.sleep, limits=m.limits, mode="RULES")
    ik.forward = lambda views: m2.on_alerts(views)
    await m2.recover()
    await finish(m2)
    assert len(ops.pages) == 2 and ops.pages[1]["kind"] == "your_turn" and "web" in ops.pages[1]["title"]

    # A second restart must not double-page
    m3 = incmod.Manager(ops, AppView(ops.view), tmp_path, clock=clock, sleep=clock.sleep, limits=m.limits, mode="RULES")
    ik.forward = lambda views: m3.on_alerts(views)
    await m3.recover()
    await finish(m3)
    assert len(ops.pages) == 2


async def test_partial_upstream_resolve_keeps_remaining_upstream_in_held_behind(tmp_path):
    from .p7kit import svc
    services = {
        "web": svc(health=True, depends_on=["db"]),
        "api": svc(health=True, depends_on=["cache"]),
        "db": svc(kind="external", health=True),
        "cache": svc(kind="external", health=True),
    }
    clock, ops, m, ik = _wire_intake(services, tmp_path)
    t0 = clock.t
    db_firing = _am_alert("ServiceDown", "fp-db", "db", t0)
    ik.accept([db_firing], clock.t)
    await finish(m)
    db_inc = ops.pages[0]["incident_id"]

    clock.t += 20
    t_cache = clock.t
    cache_firing = _am_alert("ServiceDown", "fp-cache", "cache", t_cache)
    ik.accept([cache_firing], clock.t)
    await finish(m)
    cache_inc = ops.pages[1]["incident_id"]

    clock.t += 30
    web_firing = _am_alert("ServiceDown", "fp-web", "web", clock.t)
    api_firing = _am_alert("ServiceDown", "fp-api", "api", clock.t)
    ik.accept([web_firing, api_firing], clock.t)
    await finish(m)
    assert len(ops.pages) == 2
    held_inc = next(iid for iid in m.incidents if iid not in (db_inc, cache_inc))
    assert set(m.incidents[held_inc].held_behind) == {db_inc, cache_inc}

    # db resolves first: web pages, api stays held behind cache
    clock.t += 40
    ik.accept([_am_alert("ServiceDown", "fp-db", "db", t0, status="resolved"), cache_firing, web_firing, api_firing], clock.t)
    await finish(m)
    assert len(ops.pages) == 3 and "web" in ops.pages[2]["title"]
    assert m.incidents[held_inc].held_behind == [cache_inc]

    # later cache resolves while api still fires: api must page
    clock.t += 40
    ik.accept([_am_alert("ServiceDown", "fp-cache", "cache", t_cache, status="resolved"), web_firing, api_firing], clock.t)
    await finish(m)
    assert len(ops.pages) == 4 and "api" in ops.pages[3]["title"]
    assert m.incidents[held_inc].held_behind == []
