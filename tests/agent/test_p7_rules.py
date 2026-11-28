"""A-T2 (sealed, lane TA): the rules table reads its candidates from the app view, never from sandbox constants.

## Interface assumptions (the map gives `rules.decide(ops, alerts, view, resolved, done, acted)`; the rest is the plainest pick)
 1. `rules.candidates(alerts, view, resolved, done) -> list[Candidate]`, `rules.decide(ops, alerts, view, resolved, done,
    acted=False) -> Decision`. `resolved` is {service: member} (what `Bundle.resolved` holds); `done` is the set of keys
    this incident already ran or tried; `view` is an `AppView` built by `AppView.fetch`.
 2. `Candidate.op` is the ACTION ID, `Candidate.params` is {} or {"service": <target>}, `Candidate.key` is the view's key
    (`<id>` or `<id>:<target>`), `Candidate.alert` the alert's name. The ops API is asked `check(candidate.op,
    candidate.params)`: by action id, no `set_flag`, no colour.
 3. An alert's service is its top-level `service`, else `labels.service`.
 4. Within one alert, candidates follow the alert's runbook (or the generated runbook in verb order); inside one action the
    target the service's driver serves now comes first (`resolved[service]` is the member), the others follow in the
    action's target order. Every target is a candidate: the ops API's own checks decide whether a target is worth it.
 5. A candidate whose action's `when` lines read `<service>.clockbot_restarts_1h` is skipped once this incident itself
    restarted a target of that service (`done` holds a key of a `restart` action on that service or one of its members).
 6. No runbook entry for (alert, service): `decide` hands over with a reason holding "no action is bound to <alert>".
 7. Impact: every impact line of the view read through `ops.readings(...)`; all hold = state `none`; any line missing,
    `not_checked`, NaN, or no impact lines at all = `unknown`; else `impact`. Never the legacy `metric` route.
"""
import pytest

from clockbot.agent import rules

from .p7kit import ViewOps, FakeClock, act, alert, chk, mini, svc, view_dict

IMPACT_READINGS = ["client.success_ratio", "client.checkout_p95_s"]


async def view_of(name_or_dict):
    from clockbot.agent.appview import AppView
    data = view_dict(name_or_dict) if isinstance(name_or_dict, str) else name_or_dict
    return await AppView.fetch(ViewOps(data))


def keys(cands) -> list[str]:
    return [c.key for c in cands]


# ---- candidates ----------------------------------------------------------------------------------------------------
async def test_error_rate_candidates_in_runbook_order():
    view = await view_of("sandbox")
    cs = rules.candidates([alert("ShopErrorRateHigh", "shop")], view, {"shop": "shop-green"}, set())
    assert keys(cs) == ["switch_back", "flag_degraded_on"]
    assert [(c.op, c.params, c.alert) for c in cs] == [("switch_back", {}, "ShopErrorRateHigh"),
                                                       ("flag_degraded_on", {}, "ShopErrorRateHigh")]


async def test_the_served_member_comes_first_and_every_target_is_a_candidate():
    view = await view_of("sandbox")
    a = [alert("ShopLogVolumeFull", "shop")]
    assert keys(rules.candidates(a, view, {"shop": "shop-green"}, set())) == [
        "flag_log_level_info", "compress_logs:shop-green", "compress_logs:shop-blue"]
    assert keys(rules.candidates(a, view, {"shop": "shop-blue"}, set())) == [
        "flag_log_level_info", "compress_logs:shop-blue", "compress_logs:shop-green"]
    cs = rules.candidates(a, view, {"shop": "shop-blue"}, set())
    assert [(c.op, c.params) for c in cs][1] == ("compress_logs", {"service": "shop-blue"})
    # with no member known the file's target order stands
    assert keys(rules.candidates(a, view, {}, set()))[1:] == ["compress_logs:shop-blue", "compress_logs:shop-green"]


async def test_known_bad_the_served_member_is_first_for_a_restart_too():
    view = await view_of("sandbox")
    cs = rules.candidates([alert("ShopMemoryHigh", "shop")], view, {"shop": "shop-green"}, set())
    assert keys(cs) == ["flag_recommendations_off", "restart_service:shop-green", "restart_service:shop-blue"]


async def test_known_bad_the_restarts_one_hour_skip_applies_after_this_incidents_own_restart():
    view = await view_of("sandbox")
    a = [alert("ShopMemoryHigh", "shop")]
    after = rules.candidates(a, view, {"shop": "shop-green"}, {"restart_service:shop-green"})
    # a restart this incident made itself is no recurrence: the switch that reads `shop.clockbot_restarts_1h` is skipped,
    # the restart it already ran is not repeated, the other member stays a candidate
    assert keys(after) == ["restart_service:shop-blue"]
    before = rules.candidates(a, view, {"shop": "shop-green"}, set())
    assert "flag_recommendations_off" in keys(before)


async def test_known_bad_a_resolved_phase_entry_is_not_offered_for_a_firing_alert():
    view = await view_of("sandbox")
    cs = rules.candidates([alert("ShopLatencyHigh", "shop")], view, {"shop": "shop-green"}, set())
    assert keys(cs) == ["flag_degraded_on"]                    # flag_degraded_off is a `resolved` entry
    cs = rules.candidates([alert("PaymentsUnreachable", "payments")], view, {"shop": "shop-green"}, set())
    assert keys(cs) == ["flag_degraded_on"]
    gone = rules.candidates([alert("ShopLatencyHigh", "shop", status="resolved")], view, {}, set())
    assert "flag_degraded_on" not in keys(gone)                # a resolved alert releases no firing-phase fix


async def test_a_storm_gives_each_key_once_and_a_done_key_is_never_repeated():
    view = await view_of("sandbox")
    storm = [alert("ShopErrorRateHigh", "shop", fp="a"), alert("PaymentsUnreachable", "payments", fp="b")]
    ks = keys(rules.candidates(storm, view, {"shop": "shop-green"}, set()))
    assert ks == ["switch_back", "flag_degraded_on"]
    assert keys(rules.candidates(storm, view, {}, {"switch_back"})) == ["flag_degraded_on"]


async def test_known_bad_a_generated_runbook_follows_verb_order_not_file_order():
    v = mini({"web": svc()}, {"scale_web": act("scale", ["web"]), "restart_web": act("restart", ["web"]),
                             "flip": act("set_switch", ["web"]), "back": act("rollback", ["web"]),
                             "tidy": act("compress_logs", ["web"]), "cmd": act("run_action", ["web"])})
    view = await view_of(v)
    cs = rules.candidates([alert("Anything", "web")], view, {}, set())
    assert keys(cs) == ["back", "flip", "cmd", "restart_web", "scale_web", "tidy"]
    assert keys(cs).index("back") < keys(cs).index("restart_web")


async def test_app_p_gets_its_own_generated_candidate_and_no_sandbox_key():
    view = await view_of("p")
    cs = rules.candidates([alert("ServiceDown", "victoriametrics")], view, {}, set())
    assert [(c.op, c.params, c.key) for c in cs] == [("restart_victoriametrics", {}, "restart_victoriametrics")]
    assert keys(rules.candidates([alert("ServiceDown", "grafana")], view, {}, set())) == ["restart_grafana"]
    assert keys(rules.candidates([alert("ServiceDown", None)], view, {}, set())) == []   # no service: page only


async def test_the_service_may_sit_only_in_the_labels():
    view = await view_of("p")
    a = alert("ServiceDown", "vmagent")
    del a["service"]
    assert keys(rules.candidates([a], view, {}, set())) == ["restart_vmagent"]


async def test_known_bad_fallback_none_with_no_runbook_gives_no_candidate_and_a_handover():
    view = await view_of("sandbox")      # runbook_fallback: none
    assert keys(rules.candidates([alert("DiskOnFire", "shop")], view, {}, set())) == []
    ops = ViewOps(view_dict("sandbox"))
    d = await rules.decide(ops, [alert("DiskOnFire", "shop")], view, {}, set())
    assert d.kind == rules.HANDOVER and "no action is bound to DiskOnFire" in d.reason
    assert ops.calls == [] or all(c[0] != "check" for c in ops.calls)


# ---- decide ----------------------------------------------------------------------------------------------------------
def sandbox_ops() -> ViewOps:
    ops = ViewOps(view_dict("sandbox"), FakeClock())
    ops.set(**{"client.success_ratio": 1.0, "client.checkout_p95_s": 0.2})
    return ops


async def test_acts_on_the_first_candidate_the_ops_api_would_run_asking_by_action_id():
    view, ops = await view_of("sandbox"), sandbox_ops()
    ops.check_rules["switch_back"] = [chk("deploy_in_window", "not_met", "no deploy since the alert")]
    ops.check_rules["flag_degraded_on"] = [chk("dependency_failing", "met", "payments failed 3 of 3")]
    d = await rules.decide(ops, [alert("ShopErrorRateHigh", "shop")], view, {"shop": "shop-green"}, set())
    assert d.kind == rules.ACT and d.candidate.key == "flag_degraded_on" and d.candidate.op == "flag_degraded_on"
    assert [o.state for o in d.outcomes] == ["not_met", "met"]
    assert [c[1] for c in ops.calls if c[0] == "check"] == ["switch_back", "flag_degraded_on"]
    assert ops.legacy_calls == []


async def test_no_fix_and_every_impact_line_holding_is_nothing_to_fix():
    view, ops = await view_of("sandbox"), sandbox_ops()
    d = await rules.decide(ops, [alert("ShopErrorRateHigh", "shop")], view, {"shop": "shop-green"}, set())
    assert d.kind == rules.NO_ACTION and d.impact.state == "none"
    assert set(ops.asked) == set(IMPACT_READINGS) and ops.legacy_calls == []


async def test_known_bad_no_impact_data_is_never_nothing_to_fix():
    view = await view_of("sandbox")
    for bad in (None, float("nan")):
        ops = sandbox_ops()
        ops.set(**{"client.success_ratio": bad})
        d = await rules.decide(ops, [alert("ShopErrorRateHigh", "shop")], view, {}, set())
        assert d.kind == rules.HANDOVER and d.impact.state == "unknown", bad
    ops = sandbox_ops()
    ops.down.add("readings")
    d = await rules.decide(ops, [alert("ShopErrorRateHigh", "shop")], view, {}, set())
    assert d.kind == rules.HANDOVER and d.impact.state == "unknown" and d.impact.errors


async def test_known_bad_an_app_with_no_impact_lines_can_never_show_customers_are_fine():
    v = view_dict("sandbox")
    v["impact"] = []
    view, ops = await view_of(v), ViewOps(v)
    d = await rules.decide(ops, [alert("ShopErrorRateHigh", "shop")], view, {}, set())
    assert d.kind == rules.HANDOVER and d.impact.state == "unknown"


async def test_a_failing_impact_line_is_a_handover_with_impact():
    view, ops = await view_of("sandbox"), sandbox_ops()
    ops.set(**{"client.checkout_p95_s": 1.4})
    d = await rules.decide(ops, [alert("ShopErrorRateHigh", "shop")], view, {}, set())
    assert d.kind == rules.HANDOVER and d.impact.state == "impact"


async def test_the_impact_lines_are_the_views_own_on_app_p():
    view = await view_of("p")
    ops = ViewOps(view_dict("p"))
    for s in ("alertmanager", "grafana", "victoriametrics", "vmagent", "vmalert"):
        ops.set(**{f"{s}.up": 1})
    d = await rules.decide(ops, [alert("ServiceDown", "grafana")], view, {}, set())
    assert d.kind == rules.NO_ACTION and d.impact.state == "none"
    assert set(ops.asked) == {f"{s}.up" for s in ("alertmanager", "grafana", "victoriametrics", "vmagent", "vmalert")}
    ops2 = ViewOps(view_dict("p"))
    for s in ("alertmanager", "grafana", "victoriametrics", "vmagent", "vmalert"):
        ops2.set(**{f"{s}.up": 0 if s == "grafana" else 1})
    d2 = await rules.decide(ops2, [alert("ServiceDown", "grafana")], view, {}, set())
    assert d2.kind == rules.HANDOVER and d2.impact.state == "impact"


async def test_a_watch_action_that_would_fix_it_is_a_handover_that_names_it_and_runs_nothing():
    view, ops = await view_of("p"), ViewOps(view_dict("p"))
    ops.check_rules["restart_grafana"] = [chk("trigger", "met", "grafana is down")]
    for s in ("alertmanager", "victoriametrics", "vmagent", "vmalert"):
        ops.set(**{f"{s}.up": 1})
    ops.set(**{"grafana.up": 0})
    d = await rules.decide(ops, [alert("ServiceDown", "grafana")], view, {}, set())
    assert d.kind == rules.HANDOVER and d.outcomes[0].candidate.key == "restart_grafana"
    assert d.outcomes[0].would_run is False and d.outcomes[0].state == rules.GATED   # evidence met, the mode holds it back


async def test_lockdown_hands_over_and_a_check_that_could_not_look_is_not_checked():
    view, ops = await view_of("sandbox"), sandbox_ops()
    ops.check_rules["switch_back"] = [chk("errors_on_new_version", "not_checked", "5xx share unknown (no data)")]
    d = await rules.decide(ops, [alert("ShopErrorRateHigh", "shop")], view, {}, set())
    assert d.outcomes[0].state == rules.NOT_CHECKED
    ops.lockdown = True
    ops.check_rules["switch_back"] = [chk("deploy_in_window", "met")]
    d = await rules.decide(ops, [alert("ShopErrorRateHigh", "shop")], view, {}, set())
    assert d.kind == rules.HANDOVER and "locked" in d.reason


async def test_a_limit_is_gated_not_ruled_out():
    view, ops = await view_of("sandbox"), sandbox_ops()
    ops.set(**{"client.success_ratio": 0.5})
    ops.check_rules["switch_back"] = [chk("deploy_in_window", "met"), chk("budget", "not_met", "2 of 2")]
    d = await rules.decide(ops, [alert("ShopErrorRateHigh", "shop")], view, {}, set())
    assert d.outcomes[0].state == rules.GATED and d.kind == rules.HANDOVER


async def test_after_a_fix_no_more_fixes_leaves_it_to_the_verifier_and_reads_no_impact():
    view, ops = await view_of("sandbox"), sandbox_ops()
    d = await rules.decide(ops, [alert("ShopErrorRateHigh", "shop")], view, {}, {"switch_back", "flag_degraded_on"},
                           acted=True)
    assert d.kind == rules.NO_ACTION and "verifier" in d.reason
    assert ops.asked == []
