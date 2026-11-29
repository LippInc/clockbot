"""A-T1/A-T3 parity (sealed, lane TA): what the file-driven agent offers, tries and verifies on the sandbox is what the frozen
golden record says the old agent did (M2: read only through `tests.golden.frozen`).

## Interface assumptions
 1. The legacy -> action id map below is TA's (the file's own ids, P10): `set_flag:log_level=info` is `flag_log_level_info`
    and so on. It is a table in this test, not product code. The grader's `harness/opkeys.yaml` (lane H) says the same.
 2. G13: every name of today's QUERY_NAMES has a declared promql reading in the sandbox file whose id, with `.` read as `_`,
    ends with that name (`client.success_ratio` is `client_success_ratio`); two names differ on purpose: `memory_ratio` is a
    built-in reading name of the contract (the declared one is `shop.memory_used_ratio`) and `payments_up` is the built-in
    `payments.up` (the health probe), which a service with a health URL already has.
"""
from pathlib import Path

import pytest

from tests.golden.frozen import frozen_const, frozen_runbook

from .p7kit import ViewOps, alert as mk_alert, view_dict

SANDBOX = Path(__file__).resolve().parents[2] / "sandbox" / "clockbot.yaml"
KEY = {"switch_back": "switch_back",
       "restart_service:shop-blue": "restart_service:shop-blue", "restart_service:shop-green": "restart_service:shop-green",
       "compress_logs:shop-blue": "compress_logs:shop-blue", "compress_logs:shop-green": "compress_logs:shop-green",
       "set_flag:log_level=info": "flag_log_level_info", "set_flag:degraded_mode=on": "flag_degraded_on",
       "set_flag:degraded_mode=off": "flag_degraded_off", "set_flag:recommendations=off": "flag_recommendations_off"}
OPKEY = {("set_flag", "log_level", "info"): "flag_log_level_info", ("set_flag", "degraded_mode", "on"): "flag_degraded_on",
         ("set_flag", "degraded_mode", "off"): "flag_degraded_off", ("set_flag", "recommendations", "off"): "flag_recommendations_off"}
READING = {"client_success_ratio": "client.success_ratio", "client_checkout_p95_s": "client.checkout_p95_s",
           "log_volume_ratio": "shop.log_volume_ratio", "active_memory_ratio": "shop.memory_used_ratio"}
ALERTS = ["PaymentsUnreachable", "ShopErrorRateHigh", "ShopLatencyHigh", "ShopLogVolumeFull", "ShopMemoryHigh"]


def action_id(op: dict) -> str:
    p = op["params"]
    return OPKEY[(op["op"], p["name"], p["value"])] if op["op"] == "set_flag" else op["op"]


def old_order(alert: str) -> list[tuple[str, str]]:
    """The entries the old agent tried for an alert, in its order: the runbook's `ops` as `rules.PRIORITY` reorders them (by
    the legacy key), then the `on_resolve` ones, each with its phase."""
    rb = frozen_runbook(alert)
    prio = frozen_const("clockbot.agent.rules", "PRIORITY").get(alert)

    def legacy(op):
        p = op["params"]
        return f"set_flag:{p['name']}={p['value']}" if op["op"] == "set_flag" else op["op"]
    ops = list(rb["ops"])
    if prio:
        rank = {k: i for i, k in enumerate(prio)}
        ops.sort(key=lambda o: rank.get(legacy(o), len(prio)))
    return [(action_id(o), "firing") for o in ops] + [(action_id(o), "resolved") for o in rb["on_resolve"]]


async def view_of(data):
    from clockbot.agent.appview import AppView
    return await AppView.fetch(ViewOps(data))


def test_the_nine_keys_are_the_old_nine_in_the_old_order_under_their_action_ids():
    from clockbot.profile import load, offered_keys
    old = frozen_const("clockbot.agent.brain", "ACTIONS")
    want = [KEY[k] for k in old]
    assert len(want) == 9
    assert offered_keys(load(SANDBOX)) == want


async def test_the_view_offers_the_old_nine_keys_in_the_old_order():
    old = frozen_const("clockbot.agent.brain", "ACTIONS")
    view = await view_of(view_dict("sandbox"))
    assert view.offered_keys() == [KEY[k] for k in old]


@pytest.mark.parametrize("alert", ALERTS)
async def test_every_alerts_runbook_is_tried_in_the_order_the_old_agent_tried_it(alert):
    view = await view_of(view_dict("sandbox"))
    assert [tuple(e) for e in view.runbook_entries(alert, "shop")] == old_order(alert)


@pytest.mark.parametrize("alert", ALERTS)
def test_the_file_itself_lists_each_runbook_in_the_old_order(alert):
    from clockbot.profile import load
    p = load(SANDBOX)
    assert [tuple(e) for e in p.runbook_entries(alert, "shop")] == old_order(alert)


@pytest.mark.parametrize("alert", ALERTS)
async def test_the_recovery_checks_of_the_old_runbook_are_all_still_checked_with_the_same_hold(alert):
    from clockbot.agent import verifier
    data = view_dict("sandbox")
    view = await view_of(data)
    rb = frozen_runbook(alert)
    lines = {(l["reading"], l["op"], l["value"]) for l in data["recovery"].get(alert, []) + data["impact"]}
    for c in rb["recovery"]["checks"]:
        if c["query"] == "active_liveness":
            continue
        assert (READING[c["query"]], c["op"], c["threshold"]) in lines, (alert, c)
    assert data["app"]["hold_s"] == rb["recovery"]["hold_s"] == 20
    ops = ViewOps(data)       # and the verifier asks for every one of them
    ops.set(**{"client.success_ratio": 1.0, "client.checkout_p95_s": 0.2, "shop.log_volume_ratio": 0.1,
               "shop.memory_used_ratio": 0.1, "shop-green.up": 1})
    ops.resolved["shop"] = "shop-green"
    v = await verifier.verify(ops, view, [mk_alert(alert, "shop")], ["shop"], clock=ops.clock, sleep=ops.clock.sleep,
                              poll_s=2.0, max_s=120.0)
    assert v.status == verifier.RECOVERED and v.hold_s == 20
    for c in rb["recovery"]["checks"]:
        if c["query"] != "active_liveness":
            assert READING[c["query"]] in ops.asked


def test_the_old_slo_constants_are_the_impact_lines():
    data = view_dict("sandbox")
    ok = frozen_const("clockbot.agent.rules", "SLO_SUCCESS_MIN")
    p95 = frozen_const("clockbot.agent.rules", "SLO_CHECKOUT_P95_MAX_S")
    assert [(l["reading"], l["op"], l["value"]) for l in data["impact"]] == [
        ("client.success_ratio", ">=", ok), ("client.checkout_p95_s", "<", p95)]


def test_the_file_declares_a_reading_for_every_query_the_old_agent_could_read():
    from clockbot.profile import load
    p = load(SANDBOX)
    promql = [rid.replace(".", "_") for rid, r in p.readings.items() if r.promql]
    missing = []
    for q in frozen_const("clockbot.agent.brain", "QUERY_NAMES"):
        if q == "memory_ratio":
            ok = "shop.memory_used_ratio" in p.readings
        elif q == "payments_up":
            ok = p.services["payments"].health is not None
        else:
            ok = any(r.endswith(q) for r in promql)
        if not ok:
            missing.append(q)
    assert not missing, f"no declared reading for {missing}"


async def test_the_view_fixture_declares_them_too_and_the_old_probe_services_have_health():
    data = view_dict("sandbox")
    view = await view_of(data)
    names = set(view.readable())
    promql = [rid.replace(".", "_") for rid, r in data["readings"].items() if r["kind"] == "promql"]
    for q in frozen_const("clockbot.agent.brain", "QUERY_NAMES"):
        assert q in ("memory_ratio", "payments_up") or any(r.endswith(q) for r in promql), q
    probe = frozen_const("clockbot.agent.brain", "PROBE_SERVICES")
    assert [s for s in data["services"] if data["services"][s]["health"]] == list(probe)
    assert all(f"{s}.up" in names for s in probe)
    logs = [s for s in data["services"] if data["services"][s]["logs"]]
    assert logs == ["shop-blue", "shop-green"] and set(logs) <= set(frozen_const("clockbot.agent.brain", "LOG_SERVICES"))
