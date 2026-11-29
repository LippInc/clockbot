"""LIVE after a first fix: a fix the rules table would run with every precondition met is not dropped because the
model declines it. Two faults at once (a bad deploy and slow payments), as in deploy-and-slow-payments."""
import json

from clockbot.agent import report as rep

from .fakemodel import Script, message, propose, verdict
from .fakeops import chk
from .test_live import alert, events_of, finish, live, of_type, outcomes, s1, s1_turn

TABLE_SIGNAL = "the rules table's concrete answer is a fix with every precondition met"
DECLINE = "Traffic is on blue now; payments' failing probe is not causing customer errors."


def two_faults(ops, degraded_met=True):
    """switch_back is met first; once it ran, degraded mode on is the table's next met fix (payments is slow): its
    when lines hold (degraded mode off, payments' 1 s probe failing) and the ops API's check says met."""
    s1(ops)
    ops.probes["payments"] = False
    ops.set(**{"shop.flag_degraded_mode_on": 0, "payments.probe_1s": 0 if degraded_met else 1})
    state = "met" if degraded_met else "not_met"
    ops.check_rules["flag_degraded_on"] = [
        chk("flag_differs", "met", "degraded_mode is off", "platform"),
        chk("dependency_failing", state, f"payments probe failed {3 if degraded_met else 0} of 3", "probe")]
    ops.check_rules["flag_degraded_off"] = [chk("dependency_healthy_window", "met", "payments up", "prometheus+probe")]
    return [alert("ShopErrorRateHigh"), alert("ShopLatencyHigh", fp="fp2")]


async def run(tmp_path, brain, checker, degraded_met=True, answer=None):
    script = Script(brain=brain, checker=checker)
    clock, ops, m = live(tmp_path, script)
    alerts = two_faults(ops, degraded_met)
    ops.approval_answer = answer
    [iid] = set(m.on_alerts(alerts))
    await finish(m)
    return script, ops, iid, events_of(tmp_path, iid)


async def test_a_declined_met_table_fix_after_a_first_fix_escalates_and_runs_when_the_model_agrees(tmp_path):
    brain = [s1_turn(),
             message(propose("NO_ACTION", reason=DECLINE)),
             message(propose("ACT", "flag_degraded_on", "Payments is slow; queue the checkouts.")),
             message(propose("ACT", "flag_degraded_on", "Payments is slow; queue the checkouts.")),  # sent back
             message(propose("NO_ACTION", reason="Both fixes are in."))]
    script, ops, iid, evs = await run(tmp_path, brain, [verdict("yes"), verdict("yes")])
    assert not script.overrun and script.brain == []
    assert ops.ran() == ["switch_back", "flag_degraded_on"]
    [esc] = of_type(evs, "escalation")
    assert any(TABLE_SIGNAL in s for s in esc["signals"])
    props = of_type(evs, "proposal")
    assert [p["rules_answer"] for p in props[:3]] == ["switch_back", "flag_degraded_on",
                                                     "flag_degraded_on"]
    assert props[1]["agrees_with_rules"] is False and props[2]["agrees_with_rules"] is True
    assert ops.approvals == {}  # agreement acts: nothing to ask
    assert rep.RESOLVED not in outcomes(evs)  # degraded mode is on: the incident holds, it is not closed resolved


async def test_a_model_that_still_declines_after_the_escalation_gets_the_existing_question(tmp_path):
    brain = [s1_turn(),
             message(propose("NO_ACTION", reason=DECLINE)),
             message(propose("NO_ACTION", reason="Still nothing more to do."))]
    script, ops, iid, evs = await run(tmp_path, brain, [verdict("yes")])
    assert not script.overrun and script.brain == []
    assert ops.ran() == ["switch_back"]  # nothing more runs unasked
    assert len(of_type(evs, "escalation")) == 1
    [a] = ops.approvals.values()
    assert (a["op"], a["params"]) == ("flag_degraded_on", {})
    [req] = of_type(evs, "approval_requested")
    named = json.dumps(req["readings"])
    assert "rules table" in named and "Still nothing more to do." in named
    assert outcomes(evs) == [rep.WAITING, rep.HANDOVER]  # nobody answered: handed over, nothing ran


async def test_an_approved_question_after_a_first_fix_runs_the_table_fix_with_the_approval(tmp_path):
    brain = [s1_turn(),
             message(propose("NO_ACTION", reason=DECLINE)),
             message(propose("HANDOVER", reason="I would rather a human decided."))]
    script, ops, iid, evs = await run(tmp_path, brain, [verdict("yes")], answer="approved")
    assert ops.ran() == ["switch_back", "flag_degraded_on"]
    [aid] = ops.approvals
    assert ops.run_approvals == [None, aid]


async def test_the_one_escalation_is_not_spent_twice_when_it_was_used_before_the_first_fix(tmp_path):
    brain = [message(propose("HANDOVER", reason="I am unsure.")),  # against a met switch_back: escalates
             s1_turn(),
             message(propose("NO_ACTION", reason=DECLINE))]          # after the fix: straight to the question
    script, ops, iid, evs = await run(tmp_path, brain, [verdict("yes")])
    assert not script.overrun and script.brain == []
    assert ops.ran() == ["switch_back"]
    assert len(of_type(evs, "escalation")) == 1
    [a] = ops.approvals.values()
    assert (a["op"], a["params"]) == ("flag_degraded_on", {})


async def test_no_met_table_fix_after_the_first_fix_verifies_as_before(tmp_path):
    brain = [s1_turn(), message(propose("NO_ACTION", reason=DECLINE))]
    script, ops, iid, evs = await run(tmp_path, brain, [verdict("yes")], degraded_met=False)
    assert not script.overrun and script.brain == []
    assert ops.ran() == ["switch_back"]
    assert of_type(evs, "escalation") == [] and ops.approvals == {}
    assert outcomes(evs) == [rep.RESOLVED]
    assert of_type(evs, "proposal")[1]["rules_answer"] == "NO_ACTION"
