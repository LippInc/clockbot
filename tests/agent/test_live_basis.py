"""LIVE: a fix rests on a live finding about its own condition, and a per-color reading says which color is idle.

Synthetic worlds and findings only. The model's fix is sent back once when the findings it rests on rule its own
condition out or hold no evidence from the source that condition rests on; the second time it goes on through the
same checks, and the report says the model did not record the finding. The check never stops a fix."""
import json
import re
from types import SimpleNamespace

import pytest

from clockbot.agent import brain as br
from clockbot.agent import incident as incmod
from clockbot.agent import report as rep
from clockbot.agent import rules
from clockbot.agent.collector import FAILED, OK, TRUSTED, UNTRUSTED, Bundle, collect
from clockbot.agent.model import Caps

from .fakemodel import Script, cite, eid, hyp, message, propose, text, turn, use, verdict
from .fakeops import FakeClock, FakeOps, chk
from .test_live import (BOOKS, LEDGER, alert, events_of, finish, live, of_type, outcomes, report_of, s1, s1_turn)

IDLE = "is from the idle color: no customer traffic, not evidence of health"
DEGRADED = "set_flag:degraded_mode=on"
SENT, KEPT, CARRIED = "sent back", "kept", "carried on"  # the audit's basis_check results, written out
LINE = "the model did not record the finding this fix rests on"


# ---- worlds ------------------------------------------------------------------------------------------------
def payments_world(ops):
    """The shop is slow because payments is: degraded mode on is met. Green serves the traffic; blue is idle."""
    ops.active = "green"
    ops.ledger_entries = list(LEDGER)
    ops.metrics[("payments_p95_s", "green")] = 1.62
    ops.metrics[("payments_p95_s", "blue")] = 0.031
    ops.probes["payments"] = False
    ops.check_rules[DEGRADED] = [chk("flag_differs", "met", "degraded_mode is off", "platform"),
                                 chk("dependency_failing", "met", "payments probe failed 3 of 3", "probe")]
    ops.check_rules["set_flag:degraded_mode=off"] = [chk("dependency_healthy_window", "met", "payments up",
                                                         "prometheus+probe")]
    a = alert("ShopLatencyHigh")
    ops.live_alerts = {"firing": [], "recently_resolved": [{**a, "status": "resolved"}]}
    return [a]


async def run_payments(tmp_path, brain, checker=None, **kw):
    script = Script(brain=brain, checker=checker if checker is not None else [verdict("yes")])
    clock, ops, m = live(tmp_path, script, **kw)
    [iid] = m.on_alerts(payments_world(ops))
    await finish(m)
    return script, ops, iid, events_of(tmp_path, iid)


def deploy_finding(body):
    """A live finding about a deploy: true, but no payments evidence."""
    return hyp("F1", "A deploy reached green shortly before the alert.", "ONE SOURCE",
               [cite(eid(body, "ledger", "ledger"), "deploy by deploy-bot")])


def degraded(based_on, body=None):
    cits = [cite(eid(body, "metrics", "payments_p95_s"), "green=1.62")] if body is not None else []
    return propose("ACT", DEGRADED, "Payments is slow; queue the orders.", based_on, cits)


def errors_of(script):
    """Every tool error the brain was sent, as text."""
    out = []
    for r in script.of("brain"):
        last = r["body"]["messages"][-1]["content"]
        if isinstance(last, list):
            out += [str(b.get("content")) for b in last if b.get("type") == "tool_result" and b.get("is_error")]
    return list(dict.fromkeys(out))


def basis(evs):
    return [(d["op"], d["result"]) for d in of_type(evs, "basis_check")]


def no_action():
    return message(propose("NO_ACTION", reason="Nothing more to fix."))


# ---- 1. idle-color readings ----------------------------------------------------------------------------------
async def test_the_collector_marks_the_idle_colors_value_and_never_the_active_one():
    clock = FakeClock()
    ops = FakeOps(clock)
    payments_world(ops)
    b = await collect(ops, alert("ShopLatencyHigh"), BOOKS["ShopLatencyHigh"], clock())
    t = b.get("metrics", "payments_p95_s").text
    assert t.startswith("payments_p95_s: blue=0.031, green=1.62;")  # the values first and unchanged: quotes still hold
    assert "when read, customer traffic went to green (the active color)" in t
    assert f"blue=0.031 {IDLE}" in t and f"green=1.62 {IDLE}" not in t
    assert "idle" not in b.get("metrics", "client_checkout_p95_s").text  # a reading with no color has no note
    ops.down.add("flags")
    b = await collect(ops, alert("ShopLatencyHigh"), BOOKS["ShopLatencyHigh"], clock())
    t = b.get("metrics", "payments_p95_s").text
    assert "idle" not in t and "which color served customer traffic when read is not known" in t


def _queried(evs):
    return {i["title"]: i["text"] for e in of_type(evs, "evidence") if e.get("from_tool") == "query_metric"
            for i in e["items"]}


async def test_a_metric_the_model_reads_for_the_idle_color_carries_the_note_and_the_active_color_does_not(tmp_path):
    reads = turn(lambda body: [use("query_metric", query="payments_p95_s", color="blue"),
                               use("query_metric", query="payments_p95_s", color="green")])

    def act(body):
        green = re.findall(r"\[(E\d+) TRUSTED metrics payments_p95_s \(green\) \|", json.dumps(body["messages"]))[-1]
        return [hyp("F1", "Payments is slow.", "ONE SOURCE", [cite(green, "green=1.62")]), degraded(["F1"])]
    script, ops, iid, evs = await run_payments(tmp_path, [reads, turn(act), no_action()])
    assert not script.overrun and basis(evs) == [] and ops.ran()[0] == DEGRADED
    got = _queried(evs)
    assert got["payments_p95_s (blue)"] == (f"payments_p95_s: blue=0.031; when read, customer traffic went to green "
                                            f"(the active color); blue=0.031 {IDLE}")
    assert got["payments_p95_s (green)"] == ("payments_p95_s: green=1.62; when read, customer traffic went to green "
                                             "(the active color)")


async def test_a_reading_taken_while_a_color_was_idle_stays_marked_idle_after_the_switch_back(tmp_path):
    """A bad deploy on green while payments is slow for both colors. Before the switch back, blue is idle: its
    checkout latency and error ratio look fine only because it has no customers. After the switch, those readings
    must still say blue was idle when they were read; a fresh read says green is now the idle one."""
    seen_after = []

    def after(body):  # the first turn after the switch back: what the model is shown, then one fresh read
        seen_after.append(json.dumps(body["messages"], ensure_ascii=False))
        return [use("query_metric", query="checkout_p95_s", color="all")]
    script = Script(brain=[s1_turn(), turn(after), message(propose("NO_ACTION", reason="Nothing more."))],
                    checker=[verdict("yes")])
    clock, ops, m = live(tmp_path, script)
    s1(ops)  # green errors after its deploy; blue is the warm previous version
    ops.metrics[("checkout_p95_s", "green")] = 1.9
    ops.metrics[("checkout_p95_s", "blue")] = 0.05
    ops.metrics[("payments_p95_s", "green")] = 1.8
    ops.metrics[("payments_p95_s", "blue")] = 1.8
    ops.metrics[("request_rate", "green")] = 5.0
    ops.metrics[("request_rate", "blue")] = 0.0
    ops.metrics[("memory_ratio", "green")] = 0.2
    ops.metrics[("memory_ratio", "blue")] = 0.2
    [iid] = m.on_alerts([alert("ShopErrorRateHigh")])
    await finish(m)
    assert ops.ran() == ["switch_back"] and not script.overrun
    evs = events_of(tmp_path, iid)
    first = {i["title"]: i["text"] for i in of_type(evs, "evidence")[0]["items"] if i["source"] == "metrics"}
    # every per-color reading of the bundle carries the note, not only the payments ones
    for q in ("error_ratio_5xx", "checkout_p95_s", "request_rate", "payments_p95_s", "memory_ratio"):
        assert "when read, customer traffic went to green (the active color)" in first[q], q
        assert "; blue=" in first[q] and IDLE in first[q] and "green=" not in first[q].split(";", 1)[1], q
    assert first["checkout_p95_s"] == ("checkout_p95_s: blue=0.05, green=1.9; when read, customer traffic went to green "
                                       f"(the active color); blue=0.05 {IDLE}")
    # after the switch the model still sees the earlier reading as it was taken, beside the router's new state
    [shown] = seen_after
    assert "active color blue" in shown
    assert f"checkout_p95_s: blue=0.05, green=1.9; when read, customer traffic went to green (the active color); "            f"blue=0.05 {IDLE}" in shown
    fresh = _queried(evs)["checkout_p95_s (all)"]
    assert "when read, customer traffic went to blue" in fresh and f"green=1.9 {IDLE}" in fresh and "blue=0.05 is" not in fresh


# ---- 2. the basis, in code (the cases themselves are lane TB's sealed tests/agent/test_basis.py) ----------------
def _view():
    from .tb_rig import SANDBOX_YAML, make_view, view_dict
    return make_view(view_dict(SANDBOX_YAML))


def _bundle():
    b = Bundle()
    b.add("readings", "payments", TRUSTED, OK, {"lines": [                                                   # E1
        {"text": "payments.probe_1s 0", "kinds": ["probes"], "reading": "payments.probe_1s"}]}, "payments.probe_1s 0")
    b.add("readings", "shop", TRUSTED, OK, {"lines": [                                                       # E2
        {"text": "shop.error_ratio_5xx 0.41", "kinds": ["metrics"], "reading": "shop.error_ratio_5xx"}]},
        "shop.error_ratio_5xx 0.41")
    b.add("readings", "payments", TRUSTED, OK, {"lines": [                                                   # E3
        {"text": "payments.probe_1s 1", "kinds": ["probes"], "reading": "payments.probe_1s"}]}, "payments.probe_1s 1")
    b.add("runbook", "ShopLatencyHigh", TRUSTED, OK, None, "runbook ShopLatencyHigh: flag_degraded_on")          # E4
    return b


def f(fid, cits=(), ruled_out=False, rests_on=()):
    return {"id": fid, "text": "t", "confidence": 0.5, "label": "ONE SOURCE", "ruled_out": ruled_out,
            "citations": [{"eid": e, "quote": q} for e, q in cits], "rests_on": list(rests_on)}


def _run(tmp_path, findings):
    from clockbot.agent.audit import AuditLog
    b = _bundle()
    run = br.LiveRun(None, b, None, AuditLog(tmp_path / "a.jsonl"), [], view=_view())
    for h in findings:
        run.findings[h["id"]] = br.assess(h, b, run.findings)
    return run


def gap(tmp_path, findings, key="flag_degraded_on", based_on=("F1",)):
    run = _run(tmp_path, findings)
    op, params = run.view.parse_key(key)
    return run.basis_gap(br.Proposal(br.ACT, key, op, params, "r", list(based_on), [], [], [], [], []))


def test_a_rule_out_of_the_fixs_own_reading_is_named_in_plain_words(tmp_path):
    g = gap(tmp_path, [f("F1", [("E1", "payments.probe_1s 0")]), f("F3", [("E3", "payments.probe_1s 1")], ruled_out=True)],
            based_on=["F1", "F3"])
    assert g is not None and not g.no_evidence and g.ruled_cited == ["F3"]
    assert g.message() == (
        "flag_degraded_on rests on its own checks (shop.flag_degraded_mode_on == 0; payments.probe_1s == 0); F3, which is "
        "about one of the readings shop.flag_degraded_mode_on, payments.probe_1s, is ruled out. Take F3 out of "
        "based_on, or revise F3, then propose again.")


def test_the_message_says_plainly_what_is_missing(tmp_path):
    g = gap(tmp_path, [f("F1", [("E2", "shop.error_ratio_5xx 0.41")]), f("F3", [("E3", "payments.probe_1s 1")], ruled_out=True)],
            based_on=["F1", "F3"])
    assert g.message() == (
        "flag_degraded_on rests on its own checks (shop.flag_degraded_mode_on == 0; payments.probe_1s == 0); none of the "
        "findings you cite quotes one of the readings shop.flag_degraded_mode_on, payments.probe_1s from a trusted item, "
        "and F3, which is about one of the readings shop.flag_degraded_mode_on, payments.probe_1s, is ruled out. Record "
        "the finding this fix rests on, citing that reading, or revise F3, then propose again.")
    # a rule-out it does not cite is named too; a live finding it leaves out of based_on is pointed at
    g = gap(tmp_path, [f("F1", [("E2", "shop.error_ratio_5xx 0.41")]), f("F2", [("E1", "payments.probe_1s 0")]),
                       f("F3", [("E3", "payments.probe_1s 1")], ruled_out=True)], based_on=["F1"])
    assert g.ruled_cited == [] and g.ruled_other == ["F3"] and g.elsewhere == ["F2"]
    assert "F2 quotes it but is not in based_on" in g.message()
    assert g.missing() == ("none of the findings it cites quotes one of the readings shop.flag_degraded_mode_on, "
                           "payments.probe_1s; F2 quotes it but is not cited; F3, about one of the readings "
                           "shop.flag_degraded_mode_on, payments.probe_1s, is ruled out")
    one = gap(tmp_path, [f("F1", [("E1", "payments.probe_1s 0")])], key="switch_back")
    assert one.needs == "the reading shop.error_ratio_5xx" and one.name == "switch_back"


def test_a_fix_whose_checks_read_no_reading_has_nothing_to_rest_on_so_no_gap(tmp_path):
    from clockbot.agent.audit import AuditLog
    from .tb_rig import P_YAML, make_view, view_dict
    view = make_view(view_dict(P_YAML))
    run = br.LiveRun(None, Bundle(), None, AuditLog(tmp_path / "p.jsonl"), [], view=view)
    assert run.basis_gap(br.Proposal(br.ACT, "restart_grafana", "restart_grafana", {}, "r", [], [], [], [], [], [])) is None
    assert run.basis_gap(br.Proposal(br.HANDOVER, None, None, {}, "r", [], [], [], [], [], [])) is None


# ---- 2. the send-back, end to end ------------------------------------------------------------------------------
async def test_a_fix_resting_on_a_ruled_out_finding_about_its_condition_is_sent_back_once(tmp_path):
    def first(body):
        pay = eid(body, "metrics", "payments_p95_s")
        return [hyp("F1", "Payments answers quickly.", "ONE SOURCE", [cite(pay, "blue=0.031")], ruled_out=True),
                degraded(["F1"], body)]

    def again(body):
        pay = eid(body, "metrics", "payments_p95_s")
        return [hyp("F1", "Payments is slow for the color that has the customers.", "ONE SOURCE",
                    [cite(pay, "green=1.62")]), degraded(["F1"], body)]
    script, ops, iid, evs = await run_payments(tmp_path, [turn(first), turn(again), no_action()])
    assert not script.overrun
    assert ops.ran() == [DEGRADED, "set_flag:degraded_mode=off"]  # once, after the model recorded what it rests on
    assert basis(evs) == [(DEGRADED, SENT)]
    [err] = errors_of(script)
    assert err == ("Not run yet: set degraded_mode to on. degraded_mode rests on payments being slow or failing; none "
                   "of the findings you cite holds payments evidence, and F1, which is about payments, is ruled out. "
                   "Record the finding this fix rests on, citing that evidence, or revise F1, then propose again.")
    r = report_of(tmp_path, iid)
    assert any("Payments is slow for the color" in x for x in r["findings"])
    assert not any("Payments answers quickly" in x for x in r["ruled_out"])
    assert LINE not in (tmp_path / iid / "report.md").read_text(encoding="utf-8")


async def test_a_fix_whose_findings_hold_no_evidence_of_its_condition_is_sent_back_once(tmp_path):
    def first(body):
        return [deploy_finding(body), degraded(["F1"], body)]

    def probe(body):
        return [use("probe_service", service="payments")]

    def again(body):
        p = eid(body, "probe", "payments")
        return [hyp("F2", "Payments fails its health probe.", "ONE SOURCE", [cite(p, "payments health probe failed")]),
                degraded(["F1", "F2"], body)]
    script, ops, iid, evs = await run_payments(tmp_path, [turn(first), turn(probe), turn(again), no_action()])
    assert not script.overrun
    assert ops.ran() == [DEGRADED, "set_flag:degraded_mode=off"]
    assert basis(evs) == [(DEGRADED, SENT)]
    [err] = errors_of(script)
    assert err == ("Not run yet: set degraded_mode to on. degraded_mode rests on payments being slow or failing; none "
                   "of the findings you cite holds payments evidence. Record the finding this fix rests on, citing "
                   "that evidence, then propose again.")
    assert not any(LINE in x for x in report_of(tmp_path, iid)["page_lines"])


async def test_a_fix_that_rests_on_its_condition_is_untouched_and_the_same_fix_without_it_is_not(tmp_path):
    def good(body):
        pay = eid(body, "metrics", "payments_p95_s")
        return [hyp("F1", "Payments is slow.", "ONE SOURCE", [cite(pay, "green=1.62")]), degraded(["F1"], body)]
    script, ops, iid, evs = await run_payments(tmp_path / "good", [turn(good), no_action()])
    assert not script.overrun and len(script.of("brain")) == 2
    assert basis(evs) == [] and errors_of(script) == [] and ops.ran()[0] == DEGRADED

    def bad(body):  # the same proposal, its finding resting on the runbook alone
        rb = eid(body, "runbook", "ShopLatencyHigh")
        return [hyp("F1", "Payments is slow.", "ONE SOURCE", [cite(rb, "Allowed")]), degraded(["F1"], body)]
    script, ops, iid, evs = await run_payments(tmp_path / "bad", [turn(bad), turn(bad), no_action()])
    assert basis(evs) == [(DEGRADED, SENT), (DEGRADED, CARRIED)]


async def test_the_second_failing_proposal_carries_on_with_the_report_line(tmp_path):
    def same(body):
        return [deploy_finding(body), degraded(["F1"], body)]
    script, ops, iid, evs = await run_payments(tmp_path, [turn(same), turn(same), no_action()])
    assert not script.overrun
    assert ops.ran() == [DEGRADED, "set_flag:degraded_mode=off"] and ops.approvals == {}
    assert basis(evs) == [(DEGRADED, SENT), (DEGRADED, CARRIED)]
    assert len(errors_of(script)) == 1  # sent back once, never twice
    acted = [d for d in of_type(evs, "decision") if d["kind"] == "ACT" and d.get("source") == "live"]
    assert [d["candidate"]["key"] for d in acted] == [DEGRADED]  # the same op path and agreement check as before
    line = ("set degraded_mode to on: the model did not record the finding this fix rests on (none of the findings "
            "it cites holds payments evidence)")
    r = report_of(tmp_path, iid)
    assert f"- {line}" in r["page_lines"]
    assert line in (tmp_path / iid / "report.md").read_text(encoding="utf-8")


@pytest.mark.parametrize("answer", [
    [message(propose("NO_ACTION", reason="Nothing to fix after all."))],
    [message(propose("HANDOVER", reason="I would rather a person looked."))],
    [message(propose("ACT", "switch_back", "Perhaps the deploy instead.", ["F1"]))],  # another fix: not now
    [message(text("Thinking."), stop="end_turn")] * 3,  # no usable answer at all: repair, escalation, stop
], ids=["no_action", "handover", "another_fix", "unusable"])
async def test_an_answer_without_a_fix_never_turns_the_sent_back_fix_into_a_hand_over(tmp_path, answer):
    def first(body):
        return [deploy_finding(body), degraded(["F1"], body)]
    script, ops, iid, evs = await run_payments(tmp_path, [turn(first), *answer, no_action()])
    assert not script.overrun
    assert ops.ran() == [DEGRADED, "set_flag:degraded_mode=off"] and ops.approvals == {}
    assert basis(evs) == [(DEGRADED, SENT), (DEGRADED, KEPT), (DEGRADED, CARRIED)]
    kept = [d for d in of_type(evs, "basis_check") if d["result"] == KEPT]
    assert kept[0]["words"] == "set degraded_mode to on"  # the dashboard's kept row reads words, not the op key
    assert outcomes(evs)[-1] == rep.RESOLVED
    assert any(LINE in x for x in report_of(tmp_path, iid)["page_lines"])
    told = json.dumps(script.of("brain")[-1]["body"]["messages"][-1])  # what the model heard after the fix ran
    assert "went on as you first proposed it" in told and "Done: set degraded_mode to on completed" in told


async def test_with_no_model_step_left_the_fix_is_not_sent_back_and_goes_on(tmp_path):
    def first(body):
        return [deploy_finding(body), degraded(["F1"], body)]
    script, ops, iid, evs = await run_payments(tmp_path, [turn(first)], caps=Caps(max_steps=1))
    assert not script.overrun and errors_of(script) == []
    assert ops.ran() == [DEGRADED, "set_flag:degraded_mode=off"]
    [(op, result)] = basis(evs)
    assert result == CARRIED and "no room to ask again" in of_type(evs, "basis_check")[0]["why"]
    assert any(LINE in x for x in report_of(tmp_path, iid)["page_lines"])


def test_one_send_back_per_op_per_incident_even_for_another_service(tmp_path):
    events = []
    inc = SimpleNamespace(audit=SimpleNamespace(append=lambda t, **d: events.append((t, d))))
    run = _run(tmp_path, [f("F1", [("E4", "flag_degraded_on")])])
    run.room_to_ask_again = lambda: None

    def prop(key):
        op, params = run.view.parse_key(key)
        return br.Proposal(br.ACT, key, op, params, "r", ["F1"], [], [], [], [], [])
    first = incmod.Manager._basis_gate(inc, run, prop("restart_service:shop-green"), "restart_service:shop-green", "w")
    assert first[0] == "again" and isinstance(first[1], br.SentBack) and run.held is not None
    assert incmod.Manager._basis_gate(inc, run, prop("restart_service:shop-blue"), "restart_service:shop-blue", "w") is None
    assert [d["result"] for t, d in events] == [SENT, CARRIED]
    assert events[1][1]["why"] == "it was sent back once already"


async def test_rules_mode_is_unaffected_and_live_runs_the_same_fixes_through_the_send_back(tmp_path):
    clock, ops_r, m_r = live(tmp_path / "rules", Script())
    m_r.mode = "RULES"
    [rid] = m_r.on_alerts(payments_world(ops_r))
    await finish(m_r)

    def same(body):
        return [deploy_finding(body), degraded(["F1"], body)]
    script, ops, iid, evs = await run_payments(tmp_path / "live", [turn(same), turn(same), no_action()])
    r_evs = events_of(tmp_path / "rules", rid)
    assert ops.ran() == ops_r.ran() == [DEGRADED, "set_flag:degraded_mode=off"]
    assert outcomes(evs) == outcomes(r_evs) and [p["kind"] for p in ops.pages] == [p["kind"] for p in ops_r.pages]
    assert basis(r_evs) == [] and basis(evs) == [(DEGRADED, SENT), (DEGRADED, CARRIED)]
    assert not any(LINE in x for x in report_of(tmp_path / "rules", rid)["page_lines"])
