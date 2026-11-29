"""A-T1 (sealed, lane TA): the app view, `clockbot/agent/appview.py`, read from the ops API's `GET /v1/profile`.

## Interface assumptions (the map names the methods and leaves the shapes open; these are the plainest picks)
 1. `await AppView.fetch(ops)` calls `await ops.profile()` (the G1 dict) and returns the view. There is no other
    constructor in these tests. A profile route that cannot be read raises; the view never falls back to a legacy route.
 2. Attributes: `view.sha256` (str), `view.app` (the G1 `app` dict: name, description, hold_s), `view.services` (the G1
    `services` dict, id -> dict), `view.impact_lines` (the G1 `impact`: a list of {reading, op, value} dicts).
 3. `view.offered_keys() -> list[str]`: actions in FILE order, only those a runbook reaches (an alert's own runbook, plus
    every service's generated runbook while `runbook_fallback` is `generated`) and whose `offered` flag is not false; one
    key per action (`<id>`) when it has at most one target, else one per target in target order (`<id>:<target>`).
 4. `view.key_of(action_id, params) -> str` (`params` is {} or {"service": <target>}), `view.parse_key(key) ->
    (action_id, params)`; `parse_key` raises `ValueError` (or a subclass) for an id, a target or a shape the view does not hold.
 5. `view.readable() -> list[str]`: every reading name the profile-mode ops API answers: impact readings first, then the
    declared and built-in readings of each service in file order, no name twice. Built-ins (contract section 5): `up` and
    `latency_s` for a service with a health URL; `running`, `starts_10m`, `oom`, `memory_ratio`, `last_change_at`,
    `clockbot_restarts_1h` for every service that is not external.
 6. `view.liveness_reading(service, resolved) -> str | None`: `resolved` is {service: member}. The member the service's
    driver resolves to now stands in for the service; `<t>.up` when t has a health URL, else `<t>.running`; None when t is
    external without a health URL (no liveness reading exists).
 7. `view.runbook_entries(alert, service, phase=None) -> list[(action_id, phase_tag)]`: the alert's own runbook in listed
    order, else (fallback `generated`) every action that targets the service in `verb_order`, file order inside a verb,
    tags `any`; else []. `phase` `firing` or `resolved` keeps that phase's entries and the `any` ones.
 8. `view.holding_pairs() -> list[(action_id, undo_id)]`: a done action A whose `undo` U is listed as a `resolved`-phase
    entry in some runbook.
 9. `view.check_readings(action_id) -> list[str]`: the readings the action's own `when` and `already` lines read.
10. `await view.current(ops) -> AppView`: reads `ops.state()["profile"]["sha256"]`; the same view when it equals
    `view.sha256`, else a fresh `AppView.fetch(ops)`.
"""
import pytest

from clockbot.agent.opsclient import SourceDown

from .p7kit import ViewOps, act, declared, mini, reading_names, svc, view_dict

SANDBOX_KEYS = ["switch_back", "restart_service:shop-blue", "restart_service:shop-green", "compress_logs:shop-blue",
                "compress_logs:shop-green", "flag_log_level_info", "flag_degraded_on", "flag_degraded_off",
                "flag_recommendations_off"]
P_KEYS = ["restart_alertmanager", "restart_grafana", "restart_victoriametrics", "restart_vmagent", "restart_vmalert"]


async def fetch(view: dict):
    from clockbot.agent.appview import AppView
    return await AppView.fetch(ViewOps(view))


def ids(entries) -> list[str]:
    return [e[0] if isinstance(e, (tuple, list)) else e for e in entries]


@pytest.fixture
async def sandbox():
    return await fetch(view_dict("sandbox"))


@pytest.fixture
async def p():
    return await fetch(view_dict("p"))


# ---- the offered keys ----------------------------------------------------------------------------------------
async def test_the_sandbox_view_offers_exactly_the_nine_keys_in_file_order(sandbox):
    assert sandbox.offered_keys() == SANDBOX_KEYS
    assert sandbox.sha256 == view_dict("sandbox")["sha256"]
    assert sandbox.app["name"] == "shop" and "shop-blue" in sandbox.services


async def test_known_bad_a_watch_action_no_runbook_lists_is_never_offered(sandbox):
    keys = sandbox.offered_keys()
    assert "flag_log_level_debug" not in keys and "flag_recommendations_on" not in keys
    # the same on a small view: a watch action no runbook reaches, with the generated runbooks off
    v = mini({"web": svc()}, {"restart_web": act("restart", ["web"]), "peek": act("run_action", ["web"], mode="watch")},
            runbooks={"WebDown": [["restart_web", "firing"]]}, fallback="none")
    view = await fetch(v)
    assert view.offered_keys() == ["restart_web"]


async def test_known_bad_an_action_with_a_regex_param_is_never_offered():
    v = mini({"web": svc()}, {"restart_web": act("restart", ["web"]),
                             "run_cmd": act("run_action", ["web"], offered=False, when=[
                                 {"reading": "web.up", "op": "==", "value": 0}])})
    view = await fetch(v)
    # the generated runbook of `web` would reach both; the one with no source for its value stays out
    assert view.offered_keys() == ["restart_web"]


async def test_app_p_offers_its_own_five_ids_and_no_sandbox_key(p):
    keys = p.offered_keys()
    assert keys == P_KEYS  # watch mode, reached through the generated runbooks (the plan's Q10: offered as proposals)
    assert not set(keys) & set(SANDBOX_KEYS)
    assert p.app["name"] == "p"


async def test_a_generated_runbook_reaches_an_action_the_alert_runbook_leaves_out():
    v = mini({"web": svc(), "db": svc()}, {"restart_web": act("restart", ["web"]), "restart_db": act("restart", ["db"])},
            runbooks={"DbDown": [["restart_db", "firing"]]})
    view = await fetch(v)
    assert view.offered_keys() == ["restart_web", "restart_db"]   # restart_web is reachable for an alert on `web`


async def test_two_targets_give_one_key_per_target_in_target_order():
    v = mini({"a": svc(), "b": svc(), "c": svc()}, {"restart_x": act("restart", ["c", "a", "b"]), "bounce": act("restart", ["a"])},
            fallback="generated")
    view = await fetch(v)
    assert view.offered_keys() == ["restart_x:c", "restart_x:a", "restart_x:b", "bounce"]


# ---- keys: id, target, round trip -----------------------------------------------------------------------------
async def test_every_offered_key_round_trips_through_parse_key_and_key_of(sandbox, p):
    for view in (sandbox, p):
        for key in view.offered_keys():
            action, params = view.parse_key(key)
            assert view.key_of(action, params) == key
    assert sandbox.parse_key("restart_service:shop-blue") == ("restart_service", {"service": "shop-blue"})
    assert sandbox.parse_key("switch_back") == ("switch_back", {})
    assert sandbox.parse_key("flag_degraded_on") == ("flag_degraded_on", {})
    assert sandbox.key_of("compress_logs", {"service": "shop-green"}) == "compress_logs:shop-green"
    assert sandbox.key_of("switch_back", {}) == "switch_back"


@pytest.mark.parametrize("key", ["restart_service:db", "restart_service:payments", "restart_service", "restart_service:",
                                 "nope", "nope:shop-blue", "", ":shop-blue", "restart_service:shop-blue:shop-green",
                                 "set_flag:log_level=info", "restart_service:Shop-Blue"])
async def test_known_bad_parse_key_refuses_an_id_or_target_the_view_does_not_hold(sandbox, key):
    with pytest.raises(ValueError):
        sandbox.parse_key(key)


async def test_known_bad_the_other_apps_keys_are_refused(sandbox, p):
    with pytest.raises(ValueError):
        sandbox.parse_key("restart_victoriametrics")
    with pytest.raises(ValueError):
        p.parse_key("restart_service:shop-blue")
    with pytest.raises(ValueError):
        p.parse_key("restart_alertmanager:alertmanager")  # one target: its key has no target part


# ---- the profile is fetched from the ops API and re-read when its sha changes ---------------------------------
async def test_a_view_whose_sha_differs_from_the_ops_state_is_fetched_again_never_used():
    from clockbot.agent.appview import AppView
    ops = ViewOps(view_dict("sandbox"))
    view = await AppView.fetch(ops)
    assert ops.profile_calls == 1
    same = await view.current(ops)
    assert same.sha256 == view.sha256 and ops.profile_calls == 1  # nothing changed: no needless fetch
    new = view_dict("sandbox")
    new["sha256"] = "e" * 64
    del new["actions"]["flag_recommendations_off"], new["runbooks"]["ShopMemoryHigh"][0]
    ops.reload(new)
    fresh = await view.current(ops)
    assert ops.profile_calls == 2 and fresh.sha256 == "e" * 64
    assert "flag_recommendations_off" not in fresh.offered_keys()
    assert "flag_recommendations_off" in view.offered_keys()  # the old view is a snapshot, never edited in place


async def test_a_profile_route_that_cannot_be_read_stops_the_fetch_with_no_legacy_fallback():
    from clockbot.agent.appview import AppView
    ops = ViewOps(view_dict("sandbox"))
    ops.down.add("profile")
    with pytest.raises(Exception):
        await AppView.fetch(ops)
    assert ops.legacy_calls == []


# ---- readable readings -----------------------------------------------------------------------------------------
async def test_readable_is_the_set_of_readings_the_ops_api_answers_for_app_p(p):
    names = p.readable()
    assert len(names) == len(set(names))
    assert set(names) == set(reading_names(view_dict("p")))
    assert names[:5] == [f"{s}.up" for s in ("alertmanager", "grafana", "victoriametrics", "vmagent", "vmalert")]  # impact first


async def test_readable_on_the_sandbox_has_declared_readings_and_follows_health_and_external(sandbox):
    names = sandbox.readable()
    assert len(names) == len(set(names))
    assert names[:2] == ["client.success_ratio", "client.checkout_p95_s"]            # impact lines first
    for want in ("shop.error_ratio_5xx", "shop.log_volume_ratio", "payments.probe_1s", "shop-blue.up", "shop-green.latency_s",
                 "shop-blue.memory_ratio", "payments.up", "payments.latency_s"):
        assert want in names, want
    for never in ("payments.running", "payments.memory_ratio", "payments.oom", "shop.up", "shop.latency_s",
                  "client.up", "nope.up", "disk.used_ratio"):
        assert never not in names, never                     # external has no runtime readings; `up` needs a health URL


async def test_known_bad_a_reading_outside_the_view_is_not_readable():
    v = mini({"web": svc(health=False)}, {"restart_web": act("restart", ["web"])})
    view = await fetch(v)
    names = view.readable()
    assert "web.up" not in names and "web.running" in names
    assert not any(n.startswith("ghost.") for n in names)


# ---- impact and liveness -----------------------------------------------------------------------------------------
async def test_impact_lines_are_the_files_lines_and_p_has_five_up_lines(sandbox, p):
    assert sandbox.impact_lines == [{"reading": "client.success_ratio", "op": ">=", "value": 0.99},
                                    {"reading": "client.checkout_p95_s", "op": "<", "value": 1.0}]
    assert [(l["reading"], l["op"], l["value"]) for l in p.impact_lines] == [
        (f"{s}.up", "==", 1) for s in ("alertmanager", "grafana", "victoriametrics", "vmagent", "vmalert")]


async def test_liveness_uses_the_member_the_service_resolves_to_never_the_router(sandbox, p):
    assert sandbox.liveness_reading("shop", {"shop": "shop-green"}) == "shop-green.up"
    assert sandbox.liveness_reading("shop", {"shop": "shop-blue"}) == "shop-blue.up"
    assert sandbox.liveness_reading("shop-blue", {}) == "shop-blue.up"
    assert sandbox.liveness_reading("payments", {}) == "payments.up"
    assert p.liveness_reading("victoriametrics", {}) == "victoriametrics.up"
    view = await fetch(mini({"worker": svc(health=False), "ext": svc(kind="external", health=False)},
                            {"restart_worker": act("restart", ["worker"])}))
    assert view.liveness_reading("worker", {}) == "worker.running"
    assert view.liveness_reading("ext", {}) is None


# ---- runbook entries ---------------------------------------------------------------------------------------------
async def test_the_alert_runbook_in_listed_order_with_its_phases(sandbox):
    got = [tuple(e) for e in sandbox.runbook_entries("ShopLatencyHigh", "shop")]
    assert got == [("flag_degraded_on", "firing"), ("flag_degraded_off", "resolved")]
    assert ids(sandbox.runbook_entries("ShopLatencyHigh", "shop", "firing")) == ["flag_degraded_on"]
    assert ids(sandbox.runbook_entries("ShopLatencyHigh", "shop", "resolved")) == ["flag_degraded_off"]
    assert ids(sandbox.runbook_entries("ShopLogVolumeFull", "shop")) == ["flag_log_level_info", "compress_logs"]
    assert ids(sandbox.runbook_entries("ShopMemoryHigh", "shop")) == ["flag_recommendations_off", "restart_service"]


async def test_known_bad_an_alert_without_a_runbook_gets_nothing_when_fallback_is_none(sandbox):
    assert sandbox.runbook_entries("DiskOnFire", "shop") == []
    assert sandbox.runbook_entries("ShopErrorRateHigh", None) == []     # no service, several services: page only


async def test_a_generated_runbook_is_the_actions_that_target_the_service_in_verb_order(p):
    assert [tuple(e) for e in p.runbook_entries("ServiceDown", "victoriametrics")] == [("restart_victoriametrics", "any")]
    assert ids(p.runbook_entries("ServiceDown", "grafana")) == ["restart_grafana"]
    assert p.runbook_entries("ServiceDown", "ghost") == []
    v = mini({"web": svc()}, {"scale_web": act("scale", ["web"]), "restart_web": act("restart", ["web"]),
                             "flip": act("set_switch", ["web"]), "back": act("rollback", ["web"]),
                             "tidy": act("compress_logs", ["web"]), "cmd": act("run_action", ["web"])})
    view = await fetch(v)
    assert ids(view.runbook_entries("X", "web")) == ["back", "flip", "cmd", "restart_web", "scale_web", "tidy"]


# ---- holding pairs -------------------------------------------------------------------------------------------------
async def test_holding_pairs_on_the_sandbox_are_only_degraded_mode(sandbox, p):
    assert [tuple(x) for x in sandbox.holding_pairs()] == [("flag_degraded_on", "flag_degraded_off")]
    assert p.holding_pairs() == []


async def test_known_bad_an_undo_alone_does_not_make_a_pair():
    v = mini({"web": svc()}, {"on": act("set_switch", ["web"], undo="off", reversible=True),
                             "off": act("set_switch", ["web"], undo="on", reversible=True)},
            runbooks={"A": [["on", "firing"]], "B": [["on", "firing"], ["off", "firing"]]}, fallback="none")
    view = await fetch(v)
    assert view.holding_pairs() == []          # `off` is listed, but only in a firing phase: nothing runs it on resolve
    v["runbooks"]["B"] = [["on", "firing"], ["off", "resolved"]]
    view = await fetch(v)
    assert [tuple(x) for x in view.holding_pairs()] == [("on", "off")]


# ---- the readings an action's checks read --------------------------------------------------------------------------
async def test_check_readings_are_the_when_and_already_readings_of_the_action(sandbox, p):
    assert set(sandbox.check_readings("switch_back")) == {"shop.error_ratio_5xx"}
    assert set(sandbox.check_readings("flag_degraded_on")) == {"shop.flag_degraded_mode_on", "payments.probe_1s"}
    assert set(sandbox.check_readings("flag_degraded_off")) == {"shop.flag_degraded_mode_on", "payments.up_min_1m",
                                                                "payments.probe_1s"}
    assert set(p.check_readings("restart_grafana")) == set()


async def test_the_view_holds_what_the_ops_api_sent_and_nothing_from_the_legacy_routes():
    from clockbot.agent.appview import AppView
    ops = ViewOps(view_dict("p"))
    view = await AppView.fetch(ops)
    view.offered_keys(), view.readable(), view.impact_lines
    assert ops.legacy_calls == [] and [c[0] for c in ops.calls] == ["profile"]
