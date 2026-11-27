from clockbot.agent import verifier
from clockbot.runbooks import load_runbooks

from .fakeops import FakeClock, FakeOps

BOOKS = load_runbooks()
S1 = BOOKS["ShopErrorRateHigh"]


def healthy(ops):
    ops.metrics[("client_success_ratio", None)] = 1.0
    ops.metrics[("client_checkout_p95_s", None)] = 0.2


async def run(ops, clock, rb=S1, **kw):
    return await verifier.verify(ops, rb, clock, clock.sleep, **kw)


async def test_recovered_after_the_whole_hold():
    clock = FakeClock()
    ops = FakeOps(clock)
    healthy(ops)
    v = await run(ops, clock)
    assert v.status == verifier.RECOVERED and v.held_s >= S1.recovery["hold_s"]
    assert ("probe", "shop-green") in ops.calls  # the active shop's own liveness, not the alert


async def test_known_bad_empty_prometheus_is_unknown_never_recovered():
    clock = FakeClock()
    ops = FakeOps(clock)
    ops.metrics[("client_success_ratio", None)] = None
    v = await run(ops, clock)
    assert v.status == verifier.UNKNOWN


async def test_known_bad_check_passes_but_liveness_fails_is_not_recovered():
    clock = FakeClock()
    ops = FakeOps(clock)
    healthy(ops)
    ops.probes["shop-green"] = False
    v = await run(ops, clock)
    assert v.status == verifier.NOT_RECOVERED and "active_liveness" in v.reason


async def test_liveness_is_added_when_a_runbook_forgets_it():
    from dataclasses import replace
    clock = FakeClock()
    ops = FakeOps(clock)
    healthy(ops)
    ops.probes["shop-green"] = False
    rb = replace(S1, recovery={"checks": [{"query": "client_success_ratio", "op": ">=", "threshold": 0.99}], "hold_s": 10})
    v = await run(ops, clock, rb)
    assert v.status == verifier.NOT_RECOVERED


async def test_no_checks_is_unknown():
    from dataclasses import replace
    clock = FakeClock()
    v = await run(FakeOps(clock), clock, replace(S1, recovery={}))
    assert v.status == verifier.UNKNOWN


async def test_a_dip_restarts_the_hold():
    clock = FakeClock()
    ops = FakeOps(clock)
    t0 = clock.t
    ops.metrics[("client_success_ratio", None)] = lambda t: 0.5 if 10 <= t - t0 < 13 else 1.0
    ops.metrics[("client_checkout_p95_s", None)] = 0.2
    v = await run(ops, clock)
    assert v.status == verifier.RECOVERED
    assert v.ended - t0 >= 13 + S1.recovery["hold_s"]


async def test_active_color_is_read_each_poll_so_a_switch_back_is_followed():
    clock = FakeClock()
    ops = FakeOps(clock)
    healthy(ops)
    ops.active = "blue"
    rb = BOOKS["ShopMemoryHigh"]
    ops.metrics[("memory_ratio", "blue")] = 0.3
    ops.metrics[("memory_ratio", "green")] = 0.95
    v = await run(ops, clock, rb)
    assert v.status == verifier.RECOVERED
    assert ("metric", "memory_ratio", "blue") in ops.calls


async def test_gives_up_at_the_deadline():
    clock = FakeClock()
    ops = FakeOps(clock)
    ops.metrics[("client_success_ratio", None)] = 0.5
    ops.metrics[("client_checkout_p95_s", None)] = 0.2
    v = await run(ops, clock, max_s=30)
    assert v.status == verifier.NOT_RECOVERED and v.ended - v.started < 40


def test_verifier_asks_every_runbook_metric_the_way_the_ops_api_serves_it():
    # Found live: log_volume_ratio asked without a color got a 400, so recovery read as no data.
    from clockbot.opsapi.telemetry import COLORLESS as OPS_COLORLESS, QUERIES
    for rb in BOOKS.values():
        for c in rb.recovery.get("checks", []):
            q = c["query"]
            if q == "active_liveness":
                continue
            name = q.removeprefix("active_")
            assert name in QUERIES, (rb.alert, q)
            asks_colorless = not q.startswith("active_") and q in verifier.COLORLESS
            assert asks_colorless == (name in OPS_COLORLESS), (rb.alert, q)
