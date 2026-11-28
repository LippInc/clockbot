"""An alert that arrives while an incident verifies its fix joins that incident.

Live shape (payments-down, RULES, on a plain Linux server): the dependency alert opened incident A, degraded mode
went on, A moved to VERIFYING, and six seconds later the error-rate alert (a consequence: its window still held the
errors from before the flag) fired. Only an ACTIVE incident took alerts, so it opened incident B, which found no fix
met while customers were still hurt, waited the settle window and paged "your turn", while A verified and closed.
"""
import asyncio
import json

from clockbot.agent import incident as incmod
from clockbot.agent import report as rep
from clockbot.agent.audit import read_events
from clockbot.runbooks import load_runbooks

from .fakeops import FakeClock, FakeOps, chk

BOOKS = load_runbooks()


def alert(name, fp, status="firing", **labels):
    return {"alertname": name, "fingerprint": fp, "status": status,
            "labels": {"alertname": name, "service": "shop", **labels},
            "starts_at": "2027-01-15T08:00:00Z", "annotations": {"summary": "shop trouble"}}


def setup(tmp_path, **limits):
    clock = FakeClock()
    ops = FakeOps(clock)
    ops.metrics[("client_success_ratio", None)] = 1.0
    ops.metrics[("client_checkout_p95_s", None)] = 0.2
    lim = incmod.Limits(**{"settle_s": 1, **limits})
    m = incmod.Manager(ops, BOOKS, tmp_path, clock=clock, sleep=clock.sleep, limits=lim)
    return clock, ops, m


async def drain(m, timeout=10.0):
    """Wait for every incident task, including one opened while waiting."""
    for _ in range(4):
        tasks = [i.task for i in m.incidents.values() if i.task]
        await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), timeout)


def evs(m, iid):
    return read_events(m.incidents[iid].audit.path)


def of_type(e, t):
    return [x["data"] for x in e if x["type"] == t]


def outcomes(e):
    return [x["data"]["outcome"] for x in e if x["type"] == "outcome"]


def your_turn(ops):
    return [p for p in ops.pages if p["kind"] == "your_turn"]


async def until(pred, n=400):
    for _ in range(n):
        await asyncio.sleep(0)
        if pred():
            return
    raise AssertionError("never got there")


def switch_world(tmp_path, **limits):
    """A: ShopErrorRateHigh, fixed by a switch back, then verified."""
    clock, ops, m = setup(tmp_path, **limits)
    ops.check_rules["switch_back"] = [chk("deploy_in_window", "met", "deploy", "platform ledger")]
    return clock, ops, m


async def verifying(m, iid):
    await until(lambda: m.incidents[iid].phase == incmod.VERIFYING)
    assert m.incidents[iid].phase == incmod.VERIFYING


# ---- the join -----------------------------------------------------------------------------------------------
async def test_an_alert_that_arrives_while_a_fix_is_verified_joins_that_incident(tmp_path):
    clock, ops, m = switch_world(tmp_path)
    [a] = m.on_alerts([alert("ShopErrorRateHigh", "a")])
    await verifying(m, a)
    assert m.on_alerts([alert("ShopMemoryHigh", "b", color="green")]) == [a]
    assert list(m.incidents) == [a]  # no second incident
    attached = of_type(evs(m, a), "alert_attached")
    assert len(attached) == 1 and attached[0]["phase"] == "verifying"
    assert [x["alertname"] for x in attached[0]["alerts"]] == ["ShopMemoryHigh"]
    assert [x["alertname"] for x in m.incidents[a].verify_joined] == ["ShopMemoryHigh"]
    await drain(m)


async def test_an_alert_that_joins_an_active_incident_is_not_marked_as_verifying(tmp_path):
    clock, ops, m = setup(tmp_path)
    gate = asyncio.Event()

    async def slow(p):
        await gate.wait()
    ops.check_rules["switch_back"] = [chk("deploy_in_window", "met", "deploy", "platform ledger")]
    ops.on_run["switch_back"] = slow
    [a] = m.on_alerts([alert("ShopErrorRateHigh", "a")])
    await until(lambda: m.incidents[a].step == "op:switch_back")
    m.on_alerts([alert("ShopMemoryHigh", "b")])
    assert "phase" not in of_type(evs(m, a), "alert_attached")[0] and m.incidents[a].verify_joined == []
    gate.set()
    await drain(m)


# ---- verified: the joined alert is resolved, or still firing --------------------------------------------------
async def test_a_joined_alert_that_resolved_meanwhile_is_not_passed_on(tmp_path):
    clock, ops, m = switch_world(tmp_path)
    [a] = m.on_alerts([alert("ShopErrorRateHigh", "a")])
    await verifying(m, a)
    m.on_alerts([alert("ShopMemoryHigh", "b")])
    m.on_alerts([alert("ShopMemoryHigh", "b", status="resolved")])
    await drain(m)
    assert list(m.incidents) == [a]  # still one incident, no new one
    e = evs(m, a)
    assert outcomes(e) == [rep.RESOLVED] and of_type(e, "alert_passed_on") == []
    assert ops.pages == []  # no "your turn", no page at all
    assert len(of_type(e, "resolved_alert")) == 1


async def test_a_joined_alert_still_firing_when_the_fix_verifies_is_passed_on_to_a_new_incident(tmp_path):
    clock, ops, m = switch_world(tmp_path)
    [a] = m.on_alerts([alert("ShopErrorRateHigh", "a")])
    await verifying(m, a)
    m.on_alerts([alert("ShopMemoryHigh", "b", color="green")])
    await drain(m)
    assert len(m.incidents) == 2
    [b] = [i for i in m.incidents if i != a]
    ea = evs(m, a)
    assert outcomes(ea) == [rep.RESOLVED]
    [passed] = of_type(ea, "alert_passed_on")
    assert passed["incident"] == b and passed["alertname"] == "ShopMemoryHigh" and passed["fingerprint"] == "b"
    eb = evs(m, b)
    assert [x["alertname"] for x in of_type(eb, "incident_opened")[0]["alerts"]] == ["ShopMemoryHigh"]
    assert outcomes(eb)  # B ran to its own close: the alert was not swallowed
    # the report of A says it in plain words
    md = (tmp_path / a / "report.md").read_text()
    assert "ShopMemoryHigh joined while the fix was being checked" in md
    assert f"ShopMemoryHigh passed on to incident {b}: still firing after this one closed" in md


async def test_two_alerts_passed_on_share_one_new_incident(tmp_path):
    clock, ops, m = switch_world(tmp_path)
    [a] = m.on_alerts([alert("ShopErrorRateHigh", "a")])
    await verifying(m, a)
    m.on_alerts([alert("ShopMemoryHigh", "b", color="green")])
    m.on_alerts([alert("ShopLatencyHigh", "c")])
    await drain(m)
    assert len(m.incidents) == 2
    passed = of_type(evs(m, a), "alert_passed_on")
    assert [p["alertname"] for p in passed] == ["ShopMemoryHigh", "ShopLatencyHigh"]
    assert len({p["incident"] for p in passed}) == 1


async def test_a_joined_alert_that_fires_again_after_the_pass_on_belongs_to_the_new_incident(tmp_path):
    clock, ops, m = switch_world(tmp_path)
    [a] = m.on_alerts([alert("ShopErrorRateHigh", "a")])
    await verifying(m, a)
    m.on_alerts([alert("ShopMemoryHigh", "b", color="green")])
    await drain(m)
    [b] = [i for i in m.incidents if i != a]
    assert "b" not in m.incidents[a].fingerprints() and "b" in m.incidents[b].fingerprints()


# ---- not verified: one hand-over carries every alert -----------------------------------------------------------
async def test_a_fix_that_does_not_verify_hands_over_once_with_every_alert(tmp_path):
    clock, ops, m = switch_world(tmp_path, verify_max_s=30)
    ops.metrics[("client_success_ratio", None)] = 0.6
    [a] = m.on_alerts([alert("ShopErrorRateHigh", "a")])
    await verifying(m, a)
    m.on_alerts([alert("ShopMemoryHigh", "b", color="green")])
    await drain(m)
    assert list(m.incidents) == [a]
    e = evs(m, a)
    assert outcomes(e) == [rep.HANDOVER] and of_type(e, "alert_passed_on") == []
    assert len(ops.pages) == 1 and ops.pages[0]["kind"] == "your_turn"
    report = json.loads((tmp_path / a / "report.json").read_text())
    assert report["alerts"] == ["ShopErrorRateHigh", "ShopMemoryHigh"]
    assert "ShopMemoryHigh joined while the fix was being checked" in (tmp_path / a / "report.md").read_text()


# ---- not for a holding incident ---------------------------------------------------------------------------------
async def test_an_alert_that_arrives_while_an_incident_holds_opens_its_own_incident(tmp_path):
    clock, ops, m = setup(tmp_path)
    ops.check_rules["set_flag:degraded_mode=on"] = [chk("dependency_failing", "met", "payments probe failed", "probe")]
    [a] = m.on_alerts([alert("PaymentsUnreachable", "p", service="payments")])
    await until(lambda: m.incidents[a].phase == incmod.HOLDING_PHASE)
    [b] = m.on_alerts([alert("ShopMemoryHigh", "b", color="green")])
    assert b != a and len(m.incidents) == 2
    assert of_type(evs(m, a), "alert_attached") == [] and of_type(evs(m, b), "incident_opened")
    m.incidents[a].task.cancel()
    await drain(m)


# ---- the payments-down shape, end to end on the fakes ---------------------------------------------------------
def payments_world(tmp_path, join_at=6.0, resolve_at=55.0, recover_at=45.0):
    """PaymentsUnreachable -> degraded mode on; customers stay hurt until `recover_at` s after the flag; the error-rate alert
    fires `join_at` s after the flag (during A's verify) and clears `resolve_at` s after it (None = never)."""
    clock, ops, m = setup(tmp_path, holding_poll_s=5)
    pay = alert("PaymentsUnreachable", "p", service="payments")
    st = {"t_flag": None, "joined": False, "cleared": False}

    def flag_check():
        if ops.flag_values["degraded_mode"] == "on":  # as the ops API: nothing left to change
            return [chk("flag_differs", "not_met", "degraded_mode is already on", "platform")]
        return [chk("flag_differs", "met", "degraded_mode is off", "platform"),
                chk("dependency_failing", "met", "payments probe failed 3 of 3", "probe")]

    def flag_on(_p):
        ops.flag_values["degraded_mode"] = "on"
        st["t_flag"] = clock.t
    ops.check_rules["set_flag:degraded_mode=on"] = flag_check
    ops.on_run["set_flag:degraded_mode=on"] = flag_on
    ops.live_alerts = {"firing": [pay], "recently_resolved": []}

    def back():
        if clock.t - (st["t_flag"] or clock.t) > 60:
            ops.live_alerts = {"firing": [], "recently_resolved": [{**pay, "status": "resolved"}]}
            return [chk("dependency_healthy_window", "met", "payments up for the last minute", "prometheus+probe")]
        return [chk("dependency_healthy_window", "not_met", "payments down", "prometheus+probe")]
    ops.check_rules["set_flag:degraded_mode=off"] = back

    def success(t):
        if st["t_flag"] is None:
            return 0.55
        if not st["joined"] and t - st["t_flag"] >= join_at:
            st["joined"] = True
            m.on_alerts([alert("ShopErrorRateHigh", "e")])
        if resolve_at is not None and not st["cleared"] and t - st["t_flag"] >= resolve_at:
            st["cleared"] = True
            m.on_alerts([alert("ShopErrorRateHigh", "e", status="resolved")])
        return 0.55 if t - st["t_flag"] < recover_at else 1.0
    ops.metrics[("client_success_ratio", None)] = success

    async def drive():  # the dependency's alert flips inside back(); poll it while holding
        for _ in range(400):
            await asyncio.sleep(0)
            back()
    return clock, ops, m, pay, drive


async def test_payments_down_with_the_error_rate_alert_during_verify_is_one_incident_and_no_your_turn_page(tmp_path):
    clock, ops, m, pay, drive = payments_world(tmp_path)
    [a] = m.on_alerts([pay])
    await asyncio.gather(drain(m), drive())
    assert your_turn(ops) == []  # no needless "your turn" page
    assert list(m.incidents) == [a]  # no second incident
    e = evs(m, a)
    assert [x["alertname"] for x in of_type(e, "alert_attached")[0]["alerts"]] == ["ShopErrorRateHigh"]
    assert of_type(e, "alert_attached")[0]["phase"] == "verifying"
    assert outcomes(e) == [rep.HOLDING, rep.RESOLVED]
    assert {p["incident_id"] for p in ops.pages} == {a}
    assert ops.ran() == ["set_flag:degraded_mode=on", "set_flag:degraded_mode=off"]


async def test_payments_down_with_the_error_rate_alert_still_firing_when_verified_passes_it_on(tmp_path):
    clock, ops, m, pay, drive = payments_world(tmp_path, resolve_at=None)
    [a] = m.on_alerts([pay])
    await asyncio.gather(drain(m), drive())
    assert len(m.incidents) == 2
    [b] = [i for i in m.incidents if i != a]
    [passed] = of_type(evs(m, a), "alert_passed_on")
    assert passed["incident"] == b and passed["alertname"] == "ShopErrorRateHigh"
    assert outcomes(evs(m, a))[0] == rep.HOLDING and outcomes(evs(m, b))


async def test_a_joined_alert_that_resolved_and_fires_again_while_a_holds_gets_its_own_incident(tmp_path):
    """A joined alert that resolved during the verify must leave A: if it stays in A's alerts, the same alert firing
    again during A's hold (up to 1800 s) is taken as a refire of A, A closes RESOLVED and nobody handles the new fault.
    Catches: the resolved branch of _pass_on_joined keeping the alert (review MED-1, probe P1)."""
    clock, ops, m, pay, drive = payments_world(tmp_path)
    [a] = m.on_alerts([pay])
    await until(lambda: m.incidents[a].phase == incmod.HOLDING_PHASE, n=5000)
    await asyncio.sleep(0)
    m.on_alerts([alert("ShopErrorRateHigh", "e")])
    await asyncio.gather(drain(m), drive())
    handled = [i for i in m.incidents if i != a
               and any(y["alertname"] == "ShopErrorRateHigh"
                       for x in of_type(evs(m, i), "incident_opened") for y in x["alerts"])]
    assert handled, "the refired alert was swallowed by the holding incident instead of opening its own"
