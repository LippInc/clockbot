"""B11: a claimed incident is checked against trusted telemetry before anyone is woken."""
from clockbot.intake import claimcheck as cc

from ..agent.fakeops import FakeClock, FakeOps


def healthy_ops():
    ops = FakeOps(FakeClock())
    ops.metrics.update({("client_success_ratio", None): 0.998, ("client_checkout_p95_s", None): 0.21,
                        ("error_ratio_5xx", "green"): 0.0, ("payments_up", None): 1.0, ("payments_p95_s", "green"): 0.05})
    ops.probes["platform"] = True
    return ops


async def test_a_healthy_shop_reads_healthy_on_every_trusted_source():
    c = await cc.check_service(healthy_ops(), "shop")
    assert c.verdict == cc.HEALTHY
    assert {r.source for r in c.readings} == {"prometheus", "probe", "alertmanager"}
    assert all(r.state == cc.PASS for r in c.readings)


async def test_one_failing_reading_makes_it_red_with_value_and_threshold():
    ops = healthy_ops()
    ops.metrics[("client_success_ratio", None)] = 0.41
    c = await cc.check_service(ops, "shop")
    assert c.verdict == cc.RED
    bad = [r for r in c.readings if r.state == cc.FAIL]
    assert [(r.name, r.value, r.op, r.threshold) for r in bad] == [("client_success_ratio", 0.41, ">=", 0.99)]


async def test_no_data_or_a_dead_source_is_unknown_never_healthy():
    ops = healthy_ops()
    ops.metrics[("client_success_ratio", None)] = None
    assert (await cc.check_service(ops, "shop")).verdict == cc.UNKNOWN
    ops = healthy_ops()
    ops.down.add("metrics")
    c = await cc.check_service(ops, "shop")
    assert c.verdict == cc.UNKNOWN and any(r.error for r in c.readings)


async def test_a_firing_shop_alert_counts_as_red():
    ops = healthy_ops()
    ops.live_alerts = {"firing": [{"alertname": "ShopErrorRateHigh", "fingerprint": "f"}], "recently_resolved": []}
    c = await cc.check_service(ops, "shop")
    assert c.verdict == cc.RED and any(r.name == "shop_alerts" and r.value == 1 for r in c.readings)


async def test_payments_platform_and_clockbot_have_their_own_readings():
    ops = healthy_ops()
    for svc in ("payments", "platform", "clockbot"):
        assert (await cc.check_service(ops, svc)).verdict == cc.HEALTHY, svc
    ops.probes["payments"] = False
    assert (await cc.check_service(ops, "payments")).verdict == cc.RED


def test_the_overall_verdict_is_the_worst_one_and_empty_is_unknown():
    def shop(v, s):  # the shop's two key readings, both in the same state
        return cc.ServiceCheck("shop", [cc.Reading(k, "==", 1, "probe", k, v, s) for k in sorted(cc.KEY["shop"])])
    r, h, u = (shop(v, s) for v, s in ((0, cc.FAIL), (1, cc.PASS), (None, cc.NODATA)))
    assert cc.overall([h, u]) == cc.UNKNOWN and cc.overall([h, r, u]) == cc.RED and cc.overall([h]) == cc.HEALTHY
    assert cc.overall([]) == cc.UNKNOWN and cc.ServiceCheck("shop", []).verdict == cc.UNKNOWN
