"""LIVE: a model that declines the fix the rules table would run no longer turns it into a question.

The table's fix has every precondition met (the ops API's own checks). RULES mode would run it, so LIVE runs it too and
records the model's reading under one line: "The model read it differently: {its reason}". The questions that stay:
a model fix whose only support is untrusted text (`test_live.py::test_a_fix_the_ops_api_backs_with_no_trusted_
evidence_becomes_a_question_and_never_runs_unasked`), a model fix that differs from the table's when the checker also
says no (`test_live.py::test_a_disagreement_the_checker_rejects_twice_becomes_a_question_naming_both_readings`), and an
`ask`-mode action (below).
"""
from clockbot.agent import report as rep

from .fakemodel import Script, message, propose
from .fakeops import chk
from .test_live import alert, events_of, finish, live, memory_world, of_type, outcomes, report_of

DISSENT = "The model read it differently: Memory looks normal to me."


def memory_met(ops):
    memory_world(ops, [chk("memory_high", "met", "shop-green memory at 82% of its limit, growing 4 KB/s", "prometheus")])
    ops.set(**{"shop.memory_used_ratio": 0.3})


async def test_a_model_hand_over_against_a_met_restart_runs_the_restart_verifies_and_reports_the_dissent(tmp_path):
    script = Script(brain=[message(propose("HANDOVER", reason="Memory looks normal to me.")),
                           message(propose("HANDOVER", reason="Memory looks normal to me.")),
                           message(propose("NO_ACTION", reason="The restart is done."))])
    clock, ops, m = live(tmp_path, script)
    memory_met(ops)
    [iid] = m.on_alerts([alert("ShopMemoryHigh", color="green")])
    await finish(m)
    evs = events_of(tmp_path, iid)
    assert ops.ran() == ["restart_service:shop-green"] and ops.approvals == {} and not script.overrun
    assert len(of_type(evs, "escalation")) == 1                    # the re-ask before this branch is kept
    assert [v["status"] for v in of_type(evs, "verify_result")] == ["RECOVERED"]    # verify decided
    assert outcomes(evs) == [rep.RESOLVED] and ops.pages == []
    r = report_of(tmp_path, iid)
    assert DISSENT in r["other_readings"]
    assert DISSENT in (tmp_path / iid / "report.md").read_text(encoding="utf-8")
    act = [d for d in of_type(evs, "decision") if d["kind"] == "ACT"]
    assert act[0]["other_readings"] == [DISSENT] and act[0]["candidate"]["key"] == "restart_service:shop-green"


async def test_a_model_no_action_against_a_met_restart_runs_it_too(tmp_path):
    script = Script(brain=[message(propose("NO_ACTION", reason="Memory looks normal to me.")),
                           message(propose("NO_ACTION", reason="Memory looks normal to me.")),
                           message(propose("NO_ACTION", reason="The restart is done."))])
    clock, ops, m = live(tmp_path, script)
    memory_met(ops)
    [iid] = m.on_alerts([alert("ShopMemoryHigh", color="green")])
    await finish(m)
    assert ops.ran() == ["restart_service:shop-green"] and ops.approvals == {}
    assert DISSENT in report_of(tmp_path, iid)["other_readings"]


async def test_an_ask_mode_fix_the_model_declined_is_still_a_question(tmp_path):
    script = Script(brain=[message(propose("HANDOVER", reason="Memory looks normal to me.")),
                           message(propose("HANDOVER", reason="Memory looks normal to me."))])
    clock, ops, m = live(tmp_path, script)
    memory_met(ops)
    real = ops.check

    async def ask_mode(op, params):
        r = await real(op, params)
        if op == "restart_service":
            r.body["needs_approval"] = True  # the ops API answers this for an `ask` action
        return r
    ops.check = ask_mode
    [iid] = m.on_alerts([alert("ShopMemoryHigh", color="green")])
    await finish(m)
    assert ops.ran() == []
    [a] = ops.approvals.values()
    assert a["op"] == "restart_service" and outcomes(events_of(tmp_path, iid)) == [rep.WAITING, rep.HANDOVER]
