"""Check-live fix run 2: a hand-over that is related to an earlier one (D2-4) and a watch-mode hand-over that is not
paged twice (P-R2). Each is red on the fix-run-1 tip; the known-bad twins say what must not change."""
import json

from clockbot.agent import incident as incmod
from clockbot.agent import report as rep
from clockbot.agent.audit import read_events

from .p7kit import FakeClock, ViewOps, alert as p_alert, chk, view_dict
from .test_one_page import alert, evs, finish, handed_over, of_type, outcomes, report_of, setup


def related_line(tmp_path, iid):
    return next((x for x in report_of(tmp_path, iid)["page_lines"] if x.startswith("Related: ")), None)


# ---- D2-4 ----------------------------------------------------------------------------------------------------
async def test_d2_4_a_hand_over_on_the_same_service_within_thirty_minutes_is_linked(tmp_path):
    clock, ops, m = setup(tmp_path)
    a = await handed_over(m, "ShopLatencyHigh", "a")
    clock.t += 700                       # past the repeat-page window: it pages again, and says what came before
    b = await handed_over(m, "ShopErrorRateHigh", "b")
    assert [(p["incident_id"], p["kind"]) for p in ops.pages] == [(a, "your_turn"), (b, "your_turn")]
    reason = [d["reason"] for d in of_type(evs(tmp_path, a), "outcome")][0]
    line = related_line(tmp_path, b)
    assert line == f"Related: incident {a} handed over 12 min ago for shop: {reason}"
    assert line in ops.pages[1]["lines"]
    md = (tmp_path / b / "report.md").read_text(encoding="utf-8")
    assert f"Related: incident [{a}](../{a}/report.md) handed over 12 min ago for shop: {reason}" in md
    assert report_of(tmp_path, b)["related"]["incident_id"] == a


async def test_d2_4_a_hand_over_on_a_neighbour_the_file_declares_is_linked(tmp_path):
    clock, ops, m = setup(tmp_path)       # the sandbox file: shop depends_on payments
    a = await handed_over(m, "ShopLatencyHigh", "a")
    clock.t += 700
    b = await handed_over(m, "PaymentsUnreachable", "b", service="payments")
    assert related_line(tmp_path, b) and f"incident {a} handed over" in related_line(tmp_path, b)
    assert "for shop:" in related_line(tmp_path, b)


async def test_d2_4_known_bad_an_unrelated_service_is_not_linked(tmp_path):
    clock, ops, m = setup(tmp_path)
    await handed_over(m, "ShopLatencyHigh", "a")
    clock.t += 700
    b = await handed_over(m, "SomethingNew", "b", service="shop-blue")   # neither the same service nor a declared neighbour
    assert related_line(tmp_path, b) is None
    assert report_of(tmp_path, b)["related"] == {}


async def test_d2_4_known_bad_a_hand_over_older_than_thirty_minutes_is_not_linked(tmp_path):
    clock, ops, m = setup(tmp_path)
    await handed_over(m, "ShopLatencyHigh", "a")
    clock.t += 1801
    b = await handed_over(m, "ShopErrorRateHigh", "b")
    assert related_line(tmp_path, b) is None


async def test_d2_4_known_bad_an_earlier_incident_that_did_not_hand_over_is_not_linked(tmp_path):
    clock, ops, m = setup(tmp_path)
    ops.set(**{"client.success_ratio": 1.0, "client.checkout_p95_s": 0.2})
    await handed_over(m, "ShopErrorRateHigh", "a")        # customers fine: nothing to fix, no hand-over
    clock.t += 700
    ops.set(**{"client.success_ratio": 0.8, "client.checkout_p95_s": 1.4})
    b = await handed_over(m, "ShopLatencyHigh", "b")
    assert related_line(tmp_path, b) is None


# ---- P-R2: one hang, one decision page --------------------------------------------------------------------------
async def _watch_app(tmp_path):
    from .test_p7_incident import make
    data = view_dict("p")
    ops = ViewOps(data, FakeClock())
    ops.set(**{f"{s}.up": 1 for s in ("alertmanager", "grafana", "victoriametrics", "vmagent", "vmalert")})
    ops.set(**{"victoriametrics.up": 0})
    ops.check_rules["restart_victoriametrics"] = [chk("trigger", "met", "victoriametrics is down",
                                                      reading="victoriametrics.up")]
    return await make(tmp_path, data, ops, repeat_page_s=600)


async def _run(m, alerts):
    m.on_alerts(alerts)
    for _ in range(3):
        tasks = [i.task for i in m.incidents.values() if i.task]
        import asyncio
        await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), 20)


def _both(tmp_path, m):
    ids = list(m.incidents)
    return ids, [report_of(tmp_path, i) for i in ids]


async def test_p_r2_a_second_alert_on_a_service_already_handed_over_in_watch_mode_is_not_paged_again(tmp_path):
    ops, m = await _watch_app(tmp_path)
    await _run(m, [p_alert("ServiceDown", "victoriametrics", fp="a")])
    ops.clock.t += 40                      # the second alert of the same hang reaches the log after the first closed
    await _run(m, [p_alert("CustomerCheckFailing", "victoriametrics", fp="b")])
    [a, b], [ra, rb] = _both(tmp_path, m)
    assert ra["page_kind"] == "decision"
    assert [(p["incident_id"], p["kind"]) for p in ops.pages] == [(a, "decision")], "one decision page, not two"
    assert rb["page_kind"] is None and rb["already_paged"]["incident_id"] == a
    md = (tmp_path / b / "report.md").read_text(encoding="utf-8")
    assert f"Not paged again: you already have incident [{a}](../{a}/report.md) for victoriametrics." in md
    assert f"Related: incident [{a}]" in md and "handed over" in md
    [held] = of_type(read_events(tmp_path / b / "audit.jsonl"), "page_held_back")
    assert held["kind"] == "decision" and held["already_paged"] == a


async def test_p_r2_known_bad_a_new_alert_after_the_earlier_one_resolved_is_paged_as_usual(tmp_path):
    ops, m = await _watch_app(tmp_path)
    await _run(m, [p_alert("ServiceDown", "victoriametrics", fp="a")])
    m.on_alerts([p_alert("ServiceDown", "victoriametrics", fp="a", status="resolved")])
    ops.clock.t += 40
    await _run(m, [p_alert("CustomerCheckFailing", "victoriametrics", fp="b")])
    ids = list(m.incidents)
    assert [(p["incident_id"], p["kind"]) for p in ops.pages] == [(ids[0], "decision"), (ids[1], "decision")]


async def test_p_r2_known_bad_a_different_service_is_paged_as_usual(tmp_path):
    ops, m = await _watch_app(tmp_path)
    ops.set(**{"grafana.up": 0})
    ops.check_rules["restart_grafana"] = [chk("trigger", "met", "grafana is down", reading="grafana.up")]
    await _run(m, [p_alert("ServiceDown", "victoriametrics", fp="a")])
    ops.clock.t += 40
    await _run(m, [p_alert("ServiceDown", "vmagent", fp="b")])      # vmagent: not victoriametrics itself
    assert len(ops.pages) == 2
