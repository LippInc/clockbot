"""Lane A's own verifier tests on the app view (part 7), beside the sealed `test_p7_verifier.py`.

The legacy tests here read the shop's runbook metrics by colour; the sealed tests hold recovery on the view now. What
stays here: the audit shapes lane C reads (`verify_result.last.reads[]` and `start_state`), numbers that are not
numbers, a line this agent cannot compare, and a services route that does not answer.
"""
import math

from clockbot.agent import verifier
from clockbot.agent.appview import AppView

from .fakeops import ProfileOps, ViewClock
from .p7kit import alert


def sandbox(member="shop-green"):
    ops = ProfileOps("sandbox", ViewClock())  # every impact line holding
    ops.resolved["shop"] = member
    ops.set(**{f"{member}.up": 1, "shop.log_volume_ratio": 0.4, "shop.memory_used_ratio": 0.3, "payments.up": 1})
    return ops, AppView(ops.view)


async def run(ops, view, alerts, acted, **kw):
    kw.setdefault("poll_s", 2.0)
    kw.setdefault("max_s", 30.0)
    return await verifier.verify(ops, view, alerts, acted, clock=ops.clock, sleep=ops.clock.sleep, **kw)


async def test_the_last_poll_names_each_read_with_its_query_and_kind():
    ops, view = sandbox()
    r = await run(ops, view, [alert("ShopLogVolumeFull", "shop")], ["shop"])
    assert r.status == verifier.RECOVERED
    reads = r.as_dict()["last"]["reads"]
    for x in reads:
        assert set(x) >= {"reading", "query", "op", "threshold", "value", "state", "kind"} and x["query"] == x["reading"]
    by = {x["reading"]: x for x in reads}
    assert by["shop.log_volume_ratio"]["kind"] == "promql" and by["shop-green.up"]["kind"] == "probe"
    assert r.as_dict()["last"]["resolved"] == {"shop": "shop-green"}


async def test_known_bad_nan_and_infinity_are_no_data_never_a_pass():
    for bad in (math.nan, math.inf, True):
        ops, view = sandbox()
        ops.set(**{"shop.log_volume_ratio": bad})
        r = await run(ops, view, [alert("ShopLogVolumeFull", "shop")], ["shop"])
        assert r.status == verifier.UNKNOWN and "shop.log_volume_ratio" in r.reason, bad


async def test_known_bad_a_line_this_agent_cannot_compare_is_unknown_never_a_pass():
    ops, view = sandbox()
    data = dict(view.data)
    data["recovery"] = {**view.recovery, "ShopLogVolumeFull": [{"reading": "shop.log_volume_ratio", "op": "~",
                                                                 "value": 0.7}]}
    r = await run(ops, AppView(data), [alert("ShopLogVolumeFull", "shop")], [])
    assert r.status == verifier.UNKNOWN
    [line] = [x for x in r.last.reads if x.reading == "shop.log_volume_ratio"]
    assert line.state == verifier.NODATA and "cannot compare" in line.error


async def test_not_equal_is_a_line_the_verifier_reads():
    ops, view = sandbox()
    data = dict(view.data)
    data["recovery"] = {"ShopLogVolumeFull": [{"reading": "shop.log_volume_ratio", "op": "!=", "value": 1}]}
    assert (await run(ops, AppView(data), [alert("ShopLogVolumeFull", "shop")], [])).status == verifier.RECOVERED
    ops.set(**{"shop.log_volume_ratio": 1})
    assert (await run(ops, AppView(data), [alert("ShopLogVolumeFull", "shop")], [])).status == verifier.NOT_RECOVERED


async def test_known_bad_a_services_route_that_does_not_answer_leaves_the_members_liveness_unknown():
    ops, view = sandbox()
    ops.down.add("services")
    r = await run(ops, view, [alert("ShopLogVolumeFull", "shop")], ["shop"])
    assert r.status == verifier.UNKNOWN
    [gap] = [x for x in r.last.reads if x.reading == "shop (served member)"]
    assert gap.state == verifier.NODATA and "did not answer" in gap.error


async def test_start_state_is_the_shape_the_report_and_oncall_read_and_never_a_colour():
    ops, view = sandbox()
    s = await verifier.snapshot(ops, view, alert("ShopLogVolumeFull", "shop"), ops.clock)
    assert set(s) == {"state", "service", "resolved", "at", "reads"} and "active_color" not in s
    assert s["state"] == verifier.PASS and s["service"] == "shop" and s["resolved"] == {"shop": "shop-green"}
    assert {"shop.log_volume_ratio", "client.success_ratio", "shop-green.up"} <= {x["reading"] for x in s["reads"]}
    # an alert on a service the view does not hold reads the impact lines and no liveness
    s = await verifier.snapshot(ops, view, alert("Other", "nowhere"), ops.clock)
    assert {x["reading"] for x in s["reads"]} == {ln["reading"] for ln in view.impact_lines}


# ---- fix run 1 (review L1): an old answer is no answer -----------------------------------------------------------------
class AgedOps(ProfileOps):
    """Every answer of a reading in `ages` is that many seconds old when it is read."""

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.ages: dict[str, float] = {}

    def _wire(self, name):
        w = super()._wire(name)
        if name in self.ages:
            w["at"] = self.clock() - self.ages[name]
        return w


def aged(age_s, member="shop-green"):
    ops = AgedOps("sandbox", ViewClock())
    ops.resolved["shop"] = member
    ops.set(**{f"{member}.up": 1, "shop.log_volume_ratio": 0.4, "shop.memory_used_ratio": 0.3, "payments.up": 1})
    ops.ages["client.success_ratio"] = age_s
    return ops, AppView(ops.view)


async def test_l1_a_reading_older_than_the_freshness_limit_is_stale_never_recovery():
    ops, view = aged(7200)
    r = await run(ops, view, [alert("ShopLogVolumeFull", "shop")], ["shop"])
    assert r.status == verifier.UNKNOWN and "client.success_ratio" in r.reason and "stale" in r.reason
    [x] = [x for x in r.last.reads if x.reading == "client.success_ratio"]
    assert x.state == verifier.NODATA and x.value is None


async def test_l1_the_limit_is_twice_the_poll_or_sixty_seconds_whichever_is_longer():
    ops, view = aged(59)  # poll 2 s: the limit is the 60 s floor
    assert (await run(ops, view, [alert("ShopLogVolumeFull", "shop")], ["shop"])).status == verifier.RECOVERED
    ops, view = aged(61)
    assert (await run(ops, view, [alert("ShopLogVolumeFull", "shop")], ["shop"])).status == verifier.UNKNOWN
    ops, view = aged(90)  # poll 50 s: the limit is 100 s
    assert (await run(ops, view, [alert("ShopLogVolumeFull", "shop")], ["shop"], poll_s=50.0,
                      max_s=120.0)).status == verifier.RECOVERED
    ops, view = aged(101)
    assert (await run(ops, view, [alert("ShopLogVolumeFull", "shop")], ["shop"], poll_s=50.0,
                      max_s=120.0)).status == verifier.UNKNOWN
