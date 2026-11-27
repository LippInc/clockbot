from clockbot.agent import rules
from clockbot.runbooks import load_runbooks

from .fakeops import FakeClock, FakeOps, chk

BOOKS = load_runbooks()


def alert(name, fp="fp1", status="firing", **labels):
    return {"alertname": name, "fingerprint": fp, "status": status, "labels": {"alertname": name, **labels},
            "starts_at": "2027-01-15T08:00:00Z"}


def disk_with(*colors):
    return {"used_ratio": 0.9, "folders": {f"shop-{c}": [{"name": "app.log"}, {"name": "app.log.1"}] for c in colors}
            | {f"shop-{c}": [{"name": "app.log"}] for c in ("blue", "green") if c not in colors}}


def test_error_rate_candidates_in_runbook_order():
    cs = rules.candidates([alert("ShopErrorRateHigh")], BOOKS, "green", None, set())
    assert [c.key for c in cs] == ["switch_back", "set_flag:degraded_mode=on"]


def test_log_volume_sets_log_level_before_compressing_and_only_folders_with_rotated_files():
    cs = rules.candidates([alert("ShopLogVolumeFull")], BOOKS, "green", disk_with("green"), set())
    assert [c.key for c in cs] == ["set_flag:log_level=info", "compress_logs:shop-green"]
    both = rules.candidates([alert("ShopLogVolumeFull")], BOOKS, "blue", disk_with("green", "blue"), set())
    assert [c.key for c in both][1:] == ["compress_logs:shop-blue", "compress_logs:shop-green"]  # active first


def test_memory_restart_targets_the_alerting_color_and_skips_recurrence_after_our_own_restart():
    cs = rules.candidates([alert("ShopMemoryHigh", color="blue")], BOOKS, "green", None, set())
    assert [c.key for c in cs] == ["set_flag:recommendations=off", "restart_service:shop-blue", "restart_service:shop-green"]
    after = rules.candidates([alert("ShopMemoryHigh", color="blue")], BOOKS, "green", None, {"restart_service:shop-blue"})
    assert "set_flag:recommendations=off" not in [c.key for c in after]
    assert "restart_service:shop-blue" not in [c.key for c in after]


def test_resolved_alerts_give_no_candidates_and_storms_do_not_repeat_keys():
    assert rules.candidates([alert("ShopErrorRateHigh", status="resolved")], BOOKS, "green", None, set()) == []
    storm = [alert("ShopErrorRateHigh", "a"), alert("PaymentsUnreachable", "b")]
    keys = [c.key for c in rules.candidates(storm, BOOKS, "green", None, set())]
    assert keys.count("set_flag:degraded_mode=on") == 1


async def test_acts_on_the_first_candidate_the_ops_api_would_run():
    ops = FakeOps(FakeClock())
    ops.check_rules["switch_back"] = [chk("deploy_in_window", "not_met", "no deploy in the ledger", "platform ledger")]
    ops.check_rules["set_flag:degraded_mode=on"] = [chk("dependency_failing", "met", "payments failed 3 of 3", "probe")]
    d = await rules.decide(ops, [alert("ShopErrorRateHigh")], BOOKS, "green", None, set())
    assert d.kind == rules.ACT and d.candidate.key == "set_flag:degraded_mode=on"
    assert [o.state for o in d.outcomes] == ["not_met", "met"]


async def test_no_fix_and_customers_fine_is_nothing_to_fix():
    ops = FakeOps(FakeClock())
    ops.metrics[("client_success_ratio", None)] = 1.0
    ops.metrics[("client_checkout_p95_s", None)] = 0.2
    d = await rules.decide(ops, [alert("ShopErrorRateHigh")], BOOKS, "green", None, set())
    assert d.kind == rules.NO_ACTION and d.impact.state == "none"


async def test_known_bad_no_impact_data_is_never_nothing_to_fix():
    ops = FakeOps(FakeClock())
    ops.metrics[("client_success_ratio", None)] = None
    ops.metrics[("client_checkout_p95_s", None)] = 0.2
    d = await rules.decide(ops, [alert("ShopErrorRateHigh")], BOOKS, "green", None, set())
    assert d.kind == rules.HANDOVER and d.impact.state == "unknown"
    ops.metrics[("client_success_ratio", None)] = float("nan")
    d = await rules.decide(ops, [alert("ShopErrorRateHigh")], BOOKS, "green", None, set())
    assert d.kind == rules.HANDOVER
    ops.down.add("metrics")
    d = await rules.decide(ops, [alert("ShopErrorRateHigh")], BOOKS, "green", None, set())
    assert d.kind == rules.HANDOVER and d.impact.errors


async def test_customers_affected_and_no_fix_is_a_handover():
    ops = FakeOps(FakeClock())
    ops.metrics[("client_success_ratio", None)] = 0.7
    ops.metrics[("client_checkout_p95_s", None)] = 0.2
    d = await rules.decide(ops, [alert("ShopErrorRateHigh")], BOOKS, "green", None, set())
    assert d.kind == rules.HANDOVER


async def test_unknown_alert_and_lockdown_hand_over():
    ops = FakeOps(FakeClock())
    d = await rules.decide(ops, [alert("DiskOnFire")], BOOKS, "green", None, set())
    assert d.kind == rules.HANDOVER and "no runbook" in d.reason
    ops.lockdown = True
    ops.check_rules["switch_back"] = [chk("deploy_in_window", "met")]
    d = await rules.decide(ops, [alert("ShopErrorRateHigh")], BOOKS, "green", None, set())
    assert d.kind == rules.HANDOVER and "locked" in d.reason


async def test_a_check_that_could_not_look_is_not_checked_never_not_met():
    ops = FakeOps(FakeClock())
    ops.check_rules["switch_back"] = [chk("errors_on_new_version", "not_checked", "5xx share unknown (no data)")]
    ops.metrics[("client_success_ratio", None)] = 1.0
    ops.metrics[("client_checkout_p95_s", None)] = 0.1
    d = await rules.decide(ops, [alert("ShopErrorRateHigh")], BOOKS, "green", None, set())
    assert d.outcomes[0].state == rules.NOT_CHECKED


async def test_after_a_fix_no_more_fixes_leaves_it_to_the_verifier():
    ops = FakeOps(FakeClock())
    d = await rules.decide(ops, [alert("ShopErrorRateHigh")], BOOKS, "green", None, {"switch_back"}, acted=True)
    assert d.kind == rules.NO_ACTION and "verifier" in d.reason
    assert not [c for c in ops.calls if c[0] == "metric"]  # impact is the verifier's job then


def test_cause_labels_are_a_closed_set_and_never_guess():
    assert rules.cause_for(["ShopErrorRateHigh"], ["switch_back"], "RESOLVED") == {"fault_class": "bad_deploy", "target": "shop"}
    assert rules.cause_for(["ShopLogVolumeFull"], ["set_flag:log_level=info", "compress_logs:shop-green"], "RESOLVED")["fault_class"] == "disk_fill"
    assert rules.cause_for(["ShopMemoryHigh"], ["restart_service:shop-blue"], "RESOLVED")["fault_class"] == "memory_leak"
    assert rules.cause_for(["PaymentsUnreachable", "ShopErrorRateHigh"], ["set_flag:degraded_mode=on"], "HOLDING") == {
        "fault_class": "dependency_down", "target": "payments"}
    assert rules.cause_for(["ShopLatencyHigh"], ["set_flag:degraded_mode=on"], "HOLDING")["fault_class"] == "dependency_slow"
    assert rules.cause_for(["ShopErrorRateHigh"], [], "NO_ACTION", "none")["fault_class"] == "false_alarm"
    assert rules.cause_for(["ShopErrorRateHigh"], [], "NO_ACTION", "unknown")["fault_class"] == "unknown"
    assert rules.cause_for(["ShopErrorRateHigh"], [], "HANDOVER", "impact")["fault_class"] == "unknown"
    for args in ((["X"], ["switch_back"], "RESOLVED"), (["X"], [], "HANDOVER")):
        assert rules.cause_for(*args)["fault_class"] in rules.FAULT_CLASSES


async def test_a_limit_or_lockdown_is_gated_not_ruled_out():
    ops = FakeOps(FakeClock())
    ops.check_rules["switch_back"] = [chk("deploy_in_window", "met"), chk("budget", "not_met", "2 of 2", "ops job log")]
    ops.metrics[("client_success_ratio", None)] = 0.5
    ops.metrics[("client_checkout_p95_s", None)] = 0.2
    d = await rules.decide(ops, [alert("ShopErrorRateHigh")], BOOKS, "green", None, set())
    assert d.outcomes[0].state == rules.GATED and d.kind == rules.HANDOVER
