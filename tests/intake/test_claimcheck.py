"""B11: a claimed incident is checked against trusted telemetry before anyone is woken. Run on the sandbox as the app:
which readings a service has comes from its app view (tests/intake/sandbox_view.py), not from a table in intake."""
from clockbot.intake import claimcheck as cc

from ..agent.fakeops import FakeClock
from .sandbox_view import ShopOps, sandbox_view

VIEW = sandbox_view()


def healthy_ops():
    ops = ShopOps(FakeClock())
    ops.metrics.update({("client_success_ratio", None): 0.998, ("client_checkout_p95_s", None): 0.21})
    return ops


async def test_a_healthy_shop_reads_healthy_on_every_trusted_source():
    c = await cc.check_service(healthy_ops(), "shop", VIEW)
    assert c.verdict == cc.HEALTHY
    assert {r.source for r in c.readings} == {"promql", "probe", "alerts"}
    assert all(r.state == cc.PASS for r in c.readings)
    # the shop is the app here: its two impact lines, the member it resolves to, and the alerts for it
    assert [r.name for r in c.readings] == ["shop-green.up", "client.success_ratio", "client.checkout_p95_s", "shop alerts"]


async def test_one_failing_reading_makes_it_red_with_value_and_threshold():
    ops = healthy_ops()
    ops.metrics[("client_success_ratio", None)] = 0.41
    c = await cc.check_service(ops, "shop", VIEW)
    assert c.verdict == cc.RED
    bad = [r for r in c.readings if r.state == cc.FAIL]
    assert [(r.name, r.value, r.op, r.threshold) for r in bad] == [("client.success_ratio", 0.41, ">=", 0.99)]


async def test_no_data_or_a_dead_source_is_unknown_never_healthy():
    ops = healthy_ops()
    ops.metrics[("client_success_ratio", None)] = None
    assert (await cc.check_service(ops, "shop", VIEW)).verdict == cc.UNKNOWN
    ops = healthy_ops()
    ops.down.add("metrics")
    c = await cc.check_service(ops, "shop", VIEW)
    assert c.verdict == cc.UNKNOWN and any(r.error for r in c.readings)


async def test_a_firing_alert_for_the_service_counts_as_red_and_one_for_another_does_not():
    ops = healthy_ops()
    ops.live_alerts = {"firing": [{"alertname": "ShopErrorRateHigh", "fingerprint": "f", "service": "shop"}],
                       "recently_resolved": []}
    c = await cc.check_service(ops, "shop", VIEW)
    assert c.verdict == cc.RED and any(r.name == "shop alerts" and r.value == 1 for r in c.readings)
    ops.live_alerts = {"firing": [{"alertname": "ShopErrorRateHigh", "fingerprint": "f", "service": "payments"}],
                       "recently_resolved": []}
    assert (await cc.check_service(ops, "shop", VIEW)).verdict == cc.HEALTHY


async def test_payments_and_clockbot_have_their_own_readings():
    ops = healthy_ops()
    for svc in ("payments", "clockbot"):
        assert (await cc.check_service(ops, svc, VIEW)).verdict == cc.HEALTHY, svc
    ops.probes["payments"] = False
    assert (await cc.check_service(ops, "payments", VIEW)).verdict == cc.RED


async def test_a_service_the_app_does_not_declare_has_no_readings_and_is_unknown():
    ops = healthy_ops()
    c = await cc.check_service(ops, "platform", VIEW)
    assert c.verdict == cc.UNKNOWN and c.readings == []
    assert (await cc.check_service(ops, "shop")).verdict == cc.UNKNOWN   # no app view at all: nothing is known


def test_the_overall_verdict_is_the_worst_one_and_empty_is_unknown():
    key = frozenset({"a", "b"})

    def shop(v, s):  # the shop's two key readings, both in the same state
        return cc.ServiceCheck("shop", [cc.Reading(k, "==", 1, "probe", k, v, s) for k in sorted(key)], key)
    r, h, u = (shop(v, s) for v, s in ((0, cc.FAIL), (1, cc.PASS), (None, cc.NODATA)))
    assert cc.overall([h, u]) == cc.UNKNOWN and cc.overall([h, r, u]) == cc.RED and cc.overall([h]) == cc.HEALTHY
    assert cc.overall([]) == cc.UNKNOWN and cc.ServiceCheck("shop", []).verdict == cc.UNKNOWN
    assert cc.ServiceCheck("shop", [cc.Reading("a", "==", 1, "probe", "a", 1, cc.PASS)]).verdict == cc.UNKNOWN  # no key readings
