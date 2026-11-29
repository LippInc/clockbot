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
