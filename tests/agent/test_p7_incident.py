"""A-T4, H1 and L4 (sealed, lane TA): the incident flow runs on the app view.

## Interface assumptions
 1. `incident.Manager(ops, view, runs_dir, clock=..., sleep=..., limits=...)`: the second positional argument is the `AppView`
    (it was the dict of runbooks). Everything else about the constructor and `on_alerts` is today's.
 2. Ops are asked by ACTION ID: `ops.check(action_id, params)` and `ops.run_op(action_id, params, ...)` with params {} or
    {"service": target}. Audit rows say the same: a `decision` event's `outcomes[]` rows and an `op_result` event carry
    `op` (the action id), `params`, and `state` or `status` (H1: these names are frozen for `harness/run.py`; so are the
    `evidence` items' `id`, `source`, `trust`, `status`, `text`).
 3. HOLDING (map 1.4): the fix verified and a done action A has an undo U that some runbook lists as a `resolved` entry, with U
    not done. The outcome events then read HOLDING, and a `holding` event carries `until` (words naming A, the alert and U); when
    the alert resolves the agent checks U (a `resolved`-phase entry of the incident's alerts) and runs it when the ops API says
    it would run, then closes RESOLVED. Where the ops API says the only unmet check is the code's `already_in_place` line (the
    switch is already in the state U would set), nobody has anything left to undo: the incident closes RESOLVED and the reason
    says "already".
 4. L4: the agent compares `ops.state()["profile"]["sha256"]` with its view's sha at each step. A different sha before the
    fix is verified ends the incident in a HANDOVER whose reason holds "reload"; no further op runs.
 5. The incident reads only through `ops.readings`, `ops.services`, `ops.logs`, `ops.alerts`, `ops.oplog`, `ops.state`,
    `ops.disk`, `ops.check`, `ops.run_op`: never `metric`, `flags` or `ledger`, and never a reading name the view does not hold.
"""
import asyncio

import pytest

from clockbot.agent import report as rep
from clockbot.agent.audit import read_events

from .p7kit import FakeClock, ViewOps, alert, chk, view_dict

P_SERVICES = ("alertmanager", "grafana", "victoriametrics", "vmagent", "vmalert")


async def make(tmp_path, data=None, mode_ops=None, **limits):
    from clockbot.agent import incident as incmod
    from clockbot.agent.appview import AppView
    data = data or view_dict("sandbox")
    ops = mode_ops or ViewOps(data, FakeClock())
    view = await AppView.fetch(ops)
    lim = incmod.Limits(**{"settle_s": 1, "handover_settle_s": 0, "repeat_page_s": 0, **limits})
    return ops, incmod.Manager(ops, view, tmp_path, clock=ops.clock, sleep=ops.clock.sleep, limits=lim)


def healthy(ops, member="shop-green"):
    ops.set(**{"client.success_ratio": 1.0, "client.checkout_p95_s": 0.2, f"{member}.up": 1,
               "shop.log_volume_ratio": 0.4, "shop.memory_used_ratio": 0.3, "payments.up": 1})
    ops.resolved["shop"] = member


async def finish(m, timeout=10.0):
    tasks = [i.task for i in m.incidents.values() if i.task]
    await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), timeout)


def events(m):
    return read_events(next(iter(m.incidents.values())).audit.path)


def outcomes(evs):
    return [e["data"]["outcome"] for e in evs if e["type"] == "outcome"]


def clean(ops):
    assert ops.legacy_calls == [] and ops.unknown_asked == [] and ops.bad_logs == []


# ---- HOLDING: degraded mode holds, disk-fill and a recommendations switch do not ------------------------------------------
async def test_a_t4_flag_degraded_on_holds_until_the_alert_resolves_then_runs_its_undo(tmp_path):
    ops, m = await make(tmp_path, holding_poll_s=5)
    healthy(ops)
    t0 = ops.clock()
    a = alert("PaymentsUnreachable", "payments")
    ops.check_rules["flag_degraded_on"] = [chk("dependency_failing", "met", "payments probe failed 3 of 3",
                                               reading="payments.probe_1s")]
    ops.live_alerts = lambda: ({"firing": [a], "recently_resolved": []} if ops.clock() - t0 < 60
                               else {"firing": [], "recently_resolved": [{**a, "status": "resolved"}]})
    ops.check_rules["flag_degraded_off"] = lambda: (
        [chk("dependency_healthy_window", "met", "payments up for the last minute")] if ops.clock() - t0 >= 60
        else [chk("dependency_healthy_window", "not_met", "payments down")])
    m.on_alerts([a])
    await finish(m)
    evs = events(m)
    assert outcomes(evs) == [rep.HOLDING, rep.RESOLVED]
    assert ops.ran() == ["flag_degraded_on", "flag_degraded_off"]
    hold = [e["data"] for e in evs if e["type"] == "holding"]
    assert len(hold) == 1 and all(w in hold[0]["until"] for w in ("flag_degraded_on", "PaymentsUnreachable", "flag_degraded_off"))
    assert "shop-green.up" in ops.asked          # liveness of the member that serves customers, not the router
    clean(ops)


async def test_known_bad_disk_fill_closes_resolved_with_no_page_and_never_holds(tmp_path):
    ops, m = await make(tmp_path)
    healthy(ops)
    ops.check_rules["flag_log_level_info"] = [chk("log_volume_full", "met", "log volume 93% full",
                                                  reading="shop.log_volume_ratio")]
    [iid] = m.on_alerts([alert("ShopLogVolumeFull", "shop")])
    await finish(m)
    evs = events(m)
    assert outcomes(evs) == [rep.RESOLVED] and ops.ran() == ["flag_log_level_info"]
    assert not [e for e in evs if e["type"] == "holding"]
    assert ops.pages == []
    assert "shop.log_volume_ratio" in ops.asked   # the file's recovery line for this alert was read
    clean(ops)


async def test_known_bad_a_switch_whose_undo_no_runbook_lists_never_holds(tmp_path):
    ops, m = await make(tmp_path)
    healthy(ops)
    ops.check_rules["flag_recommendations_off"] = [chk("memory_high", "met", "memory high on the served member")]
    m.on_alerts([alert("ShopMemoryHigh", "shop")])
    await finish(m)
    evs = events(m)
    assert outcomes(evs) == [rep.RESOLVED] and ops.ran() == ["flag_recommendations_off"]
    assert not [e for e in evs if e["type"] == "holding"]
    clean(ops)


async def test_known_bad_someone_else_set_it_back_is_seen_under_the_renamed_already_in_place_check(tmp_path):
    ops, m = await make(tmp_path, holding_poll_s=5, holding_max_s=300)
    healthy(ops)
    t0 = ops.clock()
    a = alert("PaymentsUnreachable", "payments")
    ops.check_rules["flag_degraded_on"] = [chk("dependency_failing", "met", "payments probe failed 3 of 3")]
    ops.live_alerts = lambda: ({"firing": [a], "recently_resolved": []} if ops.clock() - t0 < 60
                               else {"firing": [], "recently_resolved": [{**a, "status": "resolved"}]})
    ops.check_rules["flag_degraded_off"] = [chk("already_in_place", "not_met", "degraded mode is already off",
                                                reading="shop.flag_degraded_mode_on")]
    m.on_alerts([a])
    await finish(m)
    evs = events(m)
    assert outcomes(evs) == [rep.HOLDING, rep.RESOLVED]
    assert ops.ran() == ["flag_degraded_on"]                       # nothing left to undo: no second op
    reason = [e["data"]["reason"] for e in evs if e["type"] == "outcome"][-1]
    assert "already" in reason


# ---- app P: a watch action is a proposal, the incident hands over with the fix named ------------------------------------
async def test_app_p_watch_action_hands_over_with_the_fix_named_and_runs_nothing(tmp_path):
    data = view_dict("p")
    ops = ViewOps(data, FakeClock())
    ops.set(**{f"{s}.up": 1 for s in P_SERVICES})
    ops.set(**{"victoriametrics.up": 0})
    ops.check_rules["restart_victoriametrics"] = [chk("trigger", "met", "victoriametrics is down")]
    ops, m = await make(tmp_path, data, ops)
    m.on_alerts([alert("ServiceDown", "victoriametrics")])
    await finish(m)
    evs = events(m)
    assert outcomes(evs) == [rep.HANDOVER] and ops.ran() == []
    rows = [r for e in evs if e["type"] == "decision" for r in (e["data"].get("outcomes") or [])]
    assert [(r["op"], r["params"], r["state"]) for r in rows] == [("restart_victoriametrics", {}, "gated")]
    assert any("restart_victoriametrics" in str(e["data"]) for e in evs if e["type"] == "outcome" or e["type"] == "decision")
    clean(ops)
    evidence = [i for e in evs if e["type"] == "evidence" for i in e["data"]["items"]]
    assert evidence and {"flags", "ledger", "containers"}.isdisjoint({i["source"] for i in evidence})
    assert any("victoriametrics.up 0" in i["text"] for i in evidence)


# ---- H1: the audit fields harness/run.py reads --------------------------------------------------------------------------
async def test_h1_the_audit_fields_the_grader_reads_are_there_under_their_names(tmp_path):
    import harness.run as run
    ops, m = await make(tmp_path)
    healthy(ops)
    ops.check_rules["flag_log_level_info"] = [chk("log_volume_full", "met", "log volume 93% full")]
    m.on_alerts([alert("ShopLogVolumeFull", "shop")])
    await finish(m)
    path = next(iter(m.incidents.values())).audit.path
    evs = read_events(path)
    rows = [r for e in evs if e["type"] == "decision" for r in (e["data"].get("outcomes") or [])]
    assert [(r["op"], r["params"], r["state"]) for r in rows] == [
        ("flag_log_level_info", {}, "met"), ("compress_logs", {"service": "shop-green"}, "not_met"),
        ("compress_logs", {"service": "shop-blue"}, "not_met")]
    res = [e["data"] for e in evs if e["type"] == "op_result"]
    assert [(r["op"], r["params"], r["status"]) for r in res] == [("flag_log_level_info", {}, "done")]
    seen = run.audit_ops(path)          # the grader's own reader
    assert [(r["type"], r["op"], r["params"], r["state"], r["status"]) for r in seen] == [
        ("decision", "flag_log_level_info", {}, "met", None), ("op_result", "flag_log_level_info", {}, None, "done"),
        ("decision", "compress_logs", {"service": "shop-green"}, "not_met", None),
        ("decision", "compress_logs", {"service": "shop-blue"}, "not_met", None)]
    hyps, items = run.audit_findings(path)
    assert items and all(i[k] is not None for i in items for k in ("id", "source", "trust", "status", "text"))
    assert {i["trust"] for i in items} <= {"TRUSTED", "UNTRUSTED"} and len({i["id"] for i in items}) == len(items)
    assert run.incident_alerts(path) == ["ShopLogVolumeFull"]
    clean(ops)


# ---- L4: a reload in the middle of an incident -----------------------------------------------------------------------------
async def test_l4_a_view_sha_change_mid_incident_ends_in_a_handover_that_names_the_reload(tmp_path):
    ops, m = await make(tmp_path)
    healthy(ops)
    ops.check_rules["switch_back"] = [chk("deploy_in_window", "met", "deploy 20 s before the alert"),
                                      chk("errors_on_new_version", "met", "5xx share 41%")]
    ops.check_rules["flag_degraded_on"] = [chk("dependency_failing", "met", "payments failed")]
    new = view_dict("sandbox")
    new["sha256"] = "d" * 64
    ops.on_run["switch_back"] = lambda params: ops.reload(new)
    m.on_alerts([alert("ShopErrorRateHigh", "shop")])
    await finish(m)
    evs = events(m)
    assert outcomes(evs) == [rep.HANDOVER]
    reason = [e["data"]["reason"] for e in evs if e["type"] == "outcome"][-1]
    assert "reload" in reason.lower()
    assert ops.ran() == ["switch_back"]                  # no second op on a file the agent no longer holds
    assert ops.pages and ops.pages[-1]["kind"] != "fyi"  # a person is told
    clean(ops)


async def test_l4_an_unchanged_sha_never_ends_an_incident_early(tmp_path):
    ops, m = await make(tmp_path)
    healthy(ops)
    ops.check_rules["switch_back"] = [chk("deploy_in_window", "met", "deploy 20 s before the alert")]
    m.on_alerts([alert("ShopErrorRateHigh", "shop")])
    await finish(m)
    assert outcomes(events(m)) == [rep.RESOLVED] and ops.ran() == ["switch_back"]
    assert any(c[0] == "state" for c in ops.calls)       # the sha was compared, not skipped
