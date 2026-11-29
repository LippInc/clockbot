"""A-T3 (sealed, lane TA): the verifier reads recovery from the view: G8 recovery lines + impact lines + liveness.

## Interface assumptions (the map names the pieces and not the signature; this is the plainest pick)
 1. `await verifier.verify(ops, view, alerts, acted, clock=..., sleep=..., poll_s=..., max_s=..., hold_s=None)` returns
    today's `VerifyResult` (`status` RECOVERED | NOT_RECOVERED | UNKNOWN, `reason`, `started`, `ended`, `held_s`, `hold_s`,
    `polls`). `alerts` are the incident's fixed alerts (dicts with `alertname`), `acted` the service ids the fixes acted on.
 2. The lines checked are, deduplicated: the G8 `recovery` lines of every alert named, the view's impact lines, and for
    each acted service its liveness reading (`view.liveness_reading(service, resolved)`) equal to 1. A line is
    {reading, op, value}.
 3. `resolved` (service -> member) is read from `ops.services()` on EVERY poll, so a switch back that moves the served
    member is followed.
 4. The hold is `view.app["hold_s"]` unless `hold_s=` is given. Readings come from `ops.readings([...])` only.
 5. A reading that is `not_checked`, missing or NaN is NODATA, never a pass. No line at all (no impact lines, no recovery
    line, no liveness reading) is UNKNOWN; liveness alone is not enough to call a fix recovered.
 6. The reason of a NOT_RECOVERED or UNKNOWN result names the reading.
"""
from clockbot.agent import verifier

from .p7kit import FakeClock, ViewOps, act, alert, mini, svc, view_dict


async def view_of(data):
    from clockbot.agent.appview import AppView
    return await AppView.fetch(ViewOps(data))


def healthy_sandbox(ops, member="shop-green"):
    ops.set(**{"client.success_ratio": 1.0, "client.checkout_p95_s": 0.2, f"{member}.up": 1,
               "shop.log_volume_ratio": 0.4, "shop.memory_used_ratio": 0.3})
    ops.resolved["shop"] = member


async def run(ops, view, alerts, acted, **kw):
    kw.setdefault("poll_s", 2.0)
    kw.setdefault("max_s", 120.0)
    return await verifier.verify(ops, view, alerts, acted, clock=ops.clock, sleep=ops.clock.sleep, **kw)


async def test_recovered_after_the_whole_hold_reading_the_served_member_not_the_router():
    view, ops = await view_of(view_dict("sandbox")), ViewOps(view_dict("sandbox"))
    healthy_sandbox(ops)
    v = await run(ops, view, [alert("ShopErrorRateHigh", "shop")], ["shop"])
    assert v.status == verifier.RECOVERED and v.hold_s == 20 and v.held_s >= 20
    assert "shop-green.up" in ops.asked and {"client.success_ratio", "client.checkout_p95_s"} <= set(ops.asked)
    assert "shop.up" not in ops.asked and "shop.running" not in ops.asked
    assert ops.legacy_calls == [] and ops.unknown_asked == []


async def test_known_bad_liveness_on_the_router_that_has_no_health_must_use_the_resolved_member():
    view, ops = await view_of(view_dict("sandbox")), ViewOps(view_dict("sandbox"))
    healthy_sandbox(ops)
    ops.set(**{"shop-green.up": 0})                      # the member that serves customers is down
    v = await run(ops, view, [alert("ShopErrorRateHigh", "shop")], ["shop"], max_s=30)
    assert v.status == verifier.NOT_RECOVERED and "shop-green.up" in v.reason
    assert ops.unknown_asked == []                        # nothing asked of the router's own (undeclared) readings


async def test_the_served_member_is_read_again_every_poll_so_a_switch_back_is_followed():
    view, ops = await view_of(view_dict("sandbox")), ViewOps(view_dict("sandbox"))
    healthy_sandbox(ops, "shop-green")
    t0 = ops.clock()
    ops.resolved["shop"] = lambda t: "shop-green" if t - t0 < 7 else "shop-blue"
    ops.set(**{"shop-green.up": 1, "shop-blue.up": 1})
    v = await run(ops, view, [alert("ShopErrorRateHigh", "shop")], ["shop"])
    assert v.status == verifier.RECOVERED
    assert "shop-green.up" in ops.asked and "shop-blue.up" in ops.asked
    assert ops.asked.index("shop-green.up") < ops.asked.index("shop-blue.up")


async def test_the_recovery_lines_of_the_alert_are_checked_with_impact():
    view = await view_of(view_dict("sandbox"))
    ops = ViewOps(view_dict("sandbox"))
    healthy_sandbox(ops)
    ops.set(**{"shop.log_volume_ratio": 0.9})
    v = await run(ops, view, [alert("ShopLogVolumeFull", "shop")], ["shop"], max_s=30)
    assert v.status == verifier.NOT_RECOVERED and "shop.log_volume_ratio" in v.reason
    ops2 = ViewOps(view_dict("sandbox"))
    healthy_sandbox(ops2)
    ok = await run(ops2, view, [alert("ShopLogVolumeFull", "shop")], ["shop"])
    assert ok.status == verifier.RECOVERED and "shop.log_volume_ratio" in ops2.asked
    assert "shop.memory_used_ratio" not in ops2.asked      # another alert's line is not this alert's


async def test_a_member_acted_on_is_its_own_liveness_and_memory_line_is_the_memory_alerts():
    view, ops = await view_of(view_dict("sandbox")), ViewOps(view_dict("sandbox"))
    healthy_sandbox(ops, "shop-green")
    ops.set(**{"shop-blue.up": 1, "shop.memory_used_ratio": 0.8})
    v = await run(ops, view, [alert("ShopMemoryHigh", "shop")], ["shop-blue"], max_s=30)
    assert v.status == verifier.NOT_RECOVERED and "shop.memory_used_ratio" in v.reason
    assert "shop-blue.up" in ops.asked


async def test_every_fixed_alerts_recovery_lines_count_not_only_the_first():
    view, ops = await view_of(view_dict("sandbox")), ViewOps(view_dict("sandbox"))
    healthy_sandbox(ops)
    ops.set(**{"shop.memory_used_ratio": 0.9})
    alerts = [alert("ShopLogVolumeFull", "shop", fp="a"), alert("ShopMemoryHigh", "shop", fp="b")]
    v = await run(ops, view, alerts, ["shop"], max_s=30)
    assert v.status == verifier.NOT_RECOVERED and "shop.memory_used_ratio" in v.reason


async def test_known_bad_no_impact_and_no_recovery_lines_is_unknown_never_recovered():
    v_ = mini({"web": svc()}, {"restart_web": act("restart", ["web"])}, impact=[], recovery={})
    view, ops = await view_of(v_), ViewOps(v_)
    ops.set(**{"web.up": 1})
    v = await run(ops, view, [alert("WebDown", "web")], ["web"], max_s=30)
    assert v.status == verifier.UNKNOWN
    assert ops.clock() - v.started < 200


async def test_known_bad_a_reading_that_could_not_be_checked_is_not_a_pass():
    view = await view_of(view_dict("sandbox"))
    for gap in ("client.success_ratio", "shop-green.up"):
        ops = ViewOps(view_dict("sandbox"))
        healthy_sandbox(ops)
        ops.set(**{gap: None})
        v = await run(ops, view, [alert("ShopErrorRateHigh", "shop")], ["shop"], max_s=30)
        assert v.status == verifier.UNKNOWN, gap
        assert gap in v.reason or "no data" in v.reason
    ops = ViewOps(view_dict("sandbox"))
    healthy_sandbox(ops)
    ops.set(**{"client.checkout_p95_s": float("nan")})
    assert (await run(ops, view, [alert("ShopErrorRateHigh", "shop")], ["shop"], max_s=30)).status == verifier.UNKNOWN
    ops = ViewOps(view_dict("sandbox"))
    healthy_sandbox(ops)
    ops.down.add("readings")
    assert (await run(ops, view, [alert("ShopErrorRateHigh", "shop")], ["shop"], max_s=30)).status == verifier.UNKNOWN


async def test_a_dip_restarts_the_hold():
    view, ops = await view_of(view_dict("sandbox")), ViewOps(view_dict("sandbox"))
    healthy_sandbox(ops)
    t0 = ops.clock()
    ops.set(**{"client.success_ratio": lambda t: 0.5 if 10 <= t - t0 < 13 else 1.0})
    v = await run(ops, view, [alert("ShopErrorRateHigh", "shop")], ["shop"])
    assert v.status == verifier.RECOVERED and v.ended - t0 >= 13 + 20


async def test_the_hold_is_the_apps_hold_s_and_a_caller_may_override_it():
    data = view_dict("sandbox")
    data["app"]["hold_s"] = 6
    view, ops = await view_of(data), ViewOps(data)
    healthy_sandbox(ops)
    v = await run(ops, view, [alert("ShopErrorRateHigh", "shop")], ["shop"])
    assert v.status == verifier.RECOVERED and v.hold_s == 6 and 6 <= v.held_s < 20
    ops2 = ViewOps(data)
    healthy_sandbox(ops2)
    v2 = await run(ops2, view, [alert("ShopErrorRateHigh", "shop")], ["shop"], hold_s=10)
    assert v2.hold_s == 10 and v2.held_s >= 10


async def test_gives_up_at_the_deadline_with_the_failing_reading_named():
    view, ops = await view_of(view_dict("sandbox")), ViewOps(view_dict("sandbox"))
    healthy_sandbox(ops)
    ops.set(**{"client.success_ratio": 0.5})
    v = await run(ops, view, [alert("ShopErrorRateHigh", "shop")], ["shop"], max_s=30)
    assert v.status == verifier.NOT_RECOVERED and v.ended - v.started < 40 and "client.success_ratio" in v.reason


async def test_app_p_recovers_on_its_own_five_up_lines_with_its_own_hold():
    view, ops = await view_of(view_dict("p")), ViewOps(view_dict("p"))
    for s in ("alertmanager", "grafana", "victoriametrics", "vmagent", "vmalert"):
        ops.set(**{f"{s}.up": 1})
    v = await run(ops, view, [alert("ServiceDown", "victoriametrics")], ["victoriametrics"])
    assert v.status == verifier.RECOVERED and v.hold_s == 30 and v.held_s >= 30
    assert set(ops.asked) == {f"{s}.up" for s in ("alertmanager", "grafana", "victoriametrics", "vmagent", "vmalert")}
    ops2 = ViewOps(view_dict("p"))
    for s in ("alertmanager", "grafana", "victoriametrics", "vmagent", "vmalert"):
        ops2.set(**{f"{s}.up": 0 if s == "vmagent" else 1})
    bad = await run(ops2, view, [alert("ServiceDown", "victoriametrics")], ["victoriametrics"], max_s=30)
    assert bad.status == verifier.NOT_RECOVERED and "vmagent.up" in bad.reason
