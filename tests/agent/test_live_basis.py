"""LIVE: a fix rests on a live finding about its own condition, and a member's reading says when no customer traffic
reaches that member.

Synthetic worlds and findings only, on the sandbox setup file's view. The model's fix is sent back once when the
findings it rests on rule its own condition out or quote none of its own readings (its `when` lines) from a trusted
item; the second time it goes on through the same checks, and the report says the model did not record the finding.
The check never stops a fix."""
import json
from types import SimpleNamespace

import pytest

from clockbot.agent import brain as br
from clockbot.agent import incident as incmod
from clockbot.agent import report as rep
from clockbot.agent.appview import AppView
from clockbot.agent.collector import MEMBER_NOTE, OK, TRUSTED, Bundle, collect
from clockbot.agent.model import Caps

from .fakemodel import Script, cite, eid, hyp, message, propose, text, turn, use, verdict
from .fakeops import ProfileOps, ViewClock, chk
from .test_live import alert, events_of, finish, healthy, live, of_type, outcomes, read_use, report_of, s1, s1_turn

IDLE_BLUE = MEMBER_NOTE.format(member="shop-blue", service="shop")    # blue gets no customer traffic now
IDLE_GREEN = MEMBER_NOTE.format(member="shop-green", service="shop")
DEGRADED = "flag_degraded_on"
SENT, KEPT, CARRIED = "sent back", "kept", "carried on"  # the audit's basis_check results, written out
LINE = "the model did not record the finding this fix rests on"
PROBE_DOWN = "payments.probe_1s 0"     # degraded mode's own reading, as the collector prints it
WORDS = "switch shop to flag_degraded_on"                                 # the view's words for the fix
CHECKS = "shop.flag_degraded_mode_on == 0; payments.probe_1s == 0"        # its when lines, in code's words
READINGS = "shop.flag_degraded_mode_on, payments.probe_1s"


# ---- worlds ------------------------------------------------------------------------------------------------
def payments_world(ops):
    """The shop is slow because payments is: degraded mode on is met (its when lines hold: degraded mode off,
    payments' 1 s probe failing). Green serves the traffic; blue is idle."""
    ops.resolved["shop"] = "shop-green"
    ops.set(**{"payments.p95_s": 1.62, "shop.flag_degraded_mode_on": 0, "payments.probe_1s": 0})
    ops.probes["payments"] = False
    ops.check_rules[DEGRADED] = [chk("flag_differs", "met", "degraded_mode is off", "platform"),
                                 chk("dependency_failing", "met", "payments probe failed 3 of 3", "probe")]
    ops.check_rules["flag_degraded_off"] = [chk("dependency_healthy_window", "met", "payments up", "prometheus+probe")]
    a = alert("ShopLatencyHigh")
    ops.live_alerts = {"firing": [], "recently_resolved": [{**a, "status": "resolved"}]}
    return [a]


async def run_payments(tmp_path, brain, checker=None, **kw):
    script = Script(brain=brain, checker=checker if checker is not None else [verdict("yes")])
    clock, ops, m = live(tmp_path, script, **kw)
    [iid] = m.on_alerts(payments_world(ops))
    await finish(m)
    return script, ops, iid, events_of(tmp_path, iid)


def alert_finding(body):
    """A live finding about the alert: true, but none of degraded mode's own readings."""
    return hyp("F1", "The latency alert fired on shop.", "ONE SOURCE",
               [cite(eid(body, "alert", "ShopLatencyHigh"), "ShopLatencyHigh firing")])


def degraded(based_on, body=None):
    cits = [cite(eid(body, "probe", "payments"), PROBE_DOWN)] if body is not None else []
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


def read_id(body, reading):
    """The id of the newest item a read_reading of `reading` added, read from what the model was shown."""
    import re
    ids = re.findall(rf"\[(E\d+) TRUSTED \w+ {re.escape(reading)} \|", json.dumps(body["messages"], ensure_ascii=False))
    assert ids, f"no read of {reading} in the messages"
    return ids[-1]


def no_action():
    return message(propose("NO_ACTION", reason="Nothing more to fix."))


# ---- 1. idle-member readings ---------------------------------------------------------------------------------
async def test_the_collector_marks_the_idle_members_readings_and_never_the_served_ones():
    clock = ViewClock()
    ops = ProfileOps("sandbox", clock)
    healthy(ops)
    view = AppView(ops.view)
    b = await collect(ops, alert("ShopErrorRateHigh"), view, clock())
    blue = [e for e in b.items if e.title == "shop-blue" and e.source in ("metrics", "probe", "runtime")]
    green = [e for e in b.items if e.title == "shop-green" and e.source in ("metrics", "probe", "runtime")]
    assert blue and green
    assert all(e.text.endswith(IDLE_BLUE) for e in blue)                   # the values first: quotes still hold
    assert b.get("probe", "shop-blue").text.startswith("shop-blue.up 1")
    assert not any(IDLE_GREEN in e.text or IDLE_BLUE in e.text for e in green)
    assert not any("serves now" in e.text for e in b.items if e.title in ("client", "shop", "payments"))
    ops.down.add("services")  # which member serves is not known: no reading is marked idle
    b = await collect(ops, alert("ShopErrorRateHigh"), view, clock())
    assert not any("serves now" in e.text for e in b.items)


def _read_items(evs):
    return {i["title"]: i["text"] for e in of_type(evs, "evidence") if e.get("from_tool") == "read_reading"
            for i in e["items"]}


async def test_a_reading_the_model_reads_for_the_idle_member_carries_the_note_and_the_served_one_does_not(tmp_path):
    reads = turn(lambda body: [read_use("shop-blue.memory_high"), read_use("shop-green.memory_high")])

    def act(body):
        return [hyp("F1", "Payments fails its 1 s probe.", "ONE SOURCE", [cite(eid(body, "probe", "payments"), PROBE_DOWN)]),
                degraded(["F1"], body)]
    script = Script(brain=[reads, turn(act), no_action()], checker=[verdict("yes")])
    clock, ops, m = live(tmp_path, script)
    payments_world(ops)
    ops.set(**{"shop-blue.memory_high": 0, "shop-green.memory_high": 0})
    [iid] = m.on_alerts([alert("ShopLatencyHigh")])
    await finish(m)
    evs = events_of(tmp_path, iid)
    assert not script.overrun and basis(evs) == [] and ops.ran()[0] == DEGRADED
    got = _read_items(evs)
    assert got["shop-blue.memory_high"] == f"shop-blue.memory_high 0\n{IDLE_BLUE}"
    assert got["shop-green.memory_high"] == "shop-green.memory_high 0"


async def test_a_reading_taken_while_a_member_was_idle_stays_marked_idle_after_the_switch_back(tmp_path):
    """A bad deploy while green serves: blue's readings look fine only because it has no customers. After the switch,
    those readings must still say blue was idle when they were read; a fresh read says green is now the idle one."""
    seen_after = []

    def after(body):  # the first turn after the switch back: what the model is shown, then two fresh reads
        seen_after.append(json.dumps(body["messages"], ensure_ascii=False))
        return [read_use("shop-green.memory_high"), read_use("shop-blue.memory_high")]
    script = Script(brain=[s1_turn(), turn(after), message(propose("NO_ACTION", reason="Nothing more."))],
                    checker=[verdict("yes")])
    clock, ops, m = live(tmp_path, script)
    s1(ops)  # shop errors on this release; blue is the warm previous one
    ops.set(**{"shop-green.memory_high": 0, "shop-blue.memory_high": 0})
    [iid] = m.on_alerts([alert("ShopErrorRateHigh")])
    await finish(m)
    assert ops.ran() == ["switch_back"] and not script.overrun
    evs = events_of(tmp_path, iid)
    first = {(i["source"], i["title"]): i["text"] for i in of_type(evs, "evidence")[0]["items"]}
    # every reading item of blue in the first bundle carries the note, not only one of them
    for src in ("metrics", "probe", "runtime"):
        assert first[(src, "shop-blue")].endswith(IDLE_BLUE), src
        assert IDLE_BLUE not in first[(src, "shop-green")] and IDLE_GREEN not in first[(src, "shop-green")], src
    # after the switch the model still sees the earlier reading as it was taken, beside the fresh state, where green
    # is now the idle member and blue is not
    [shown] = seen_after
    assert json.dumps(first[("probe", "shop-blue")], ensure_ascii=False)[1:-1] in shown
    after_fix = {(i["source"], i["title"]): i["text"] for e in of_type(evs, "evidence") if e.get("from_tool") == "after the fix"
                 for i in e["items"]}
    for src in ("metrics", "probe", "runtime"):
        assert after_fix[(src, "shop-green (after the fix)")].endswith(IDLE_GREEN), src
        assert "serves now" not in after_fix[(src, "shop-blue (after the fix)")], src
    fresh = _read_items(evs)
    assert fresh["shop-green.memory_high"] == f"shop-green.memory_high 0\n{IDLE_GREEN}"
    assert fresh["shop-blue.memory_high"] == "shop-blue.memory_high 0"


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
        pay = eid(body, "probe", "payments")
        return [hyp("F1", "Payments answers its 1 s probe.", "ONE SOURCE", [cite(pay, PROBE_DOWN)], ruled_out=True),
                degraded(["F1"], body)]

    def again(body):
        pay = eid(body, "probe", "payments")
        return [hyp("F1", "Payments fails its 1 s probe, so checkouts wait on it.", "ONE SOURCE",
                    [cite(pay, PROBE_DOWN)]), degraded(["F1"], body)]
    script, ops, iid, evs = await run_payments(tmp_path, [turn(first), turn(again), no_action()])
    assert not script.overrun
    assert ops.ran() == [DEGRADED, "flag_degraded_off"]  # once, after the model recorded what it rests on
    assert basis(evs) == [(DEGRADED, SENT)]
    [err] = errors_of(script)
    assert err == (f"Not run yet: {WORDS}. {DEGRADED} rests on its own checks ({CHECKS}); none of the findings you cite "
                   f"quotes one of the readings {READINGS} from a trusted item, and F1, which is about one of the "
                   f"readings {READINGS}, is ruled out. Record the finding this fix rests on, citing that reading, or "
                   "revise F1, then propose again.")
    r = report_of(tmp_path, iid)
    assert any("Payments fails its 1 s probe, so checkouts wait" in x for x in r["findings"])
    assert not any("Payments answers its 1 s probe" in x for x in r["ruled_out"])
    assert LINE not in (tmp_path / iid / "report.md").read_text(encoding="utf-8")


async def test_a_fix_whose_findings_hold_no_evidence_of_its_condition_is_sent_back_once(tmp_path):
    def first(body):
        return [alert_finding(body), degraded(["F1"], body)]

    def read(body):
        return [read_use("payments.probe_1s")]

    def again(body):
        p = read_id(body, "payments.probe_1s")
        return [hyp("F2", "Payments fails its 1 s probe.", "ONE SOURCE", [cite(p, PROBE_DOWN)]),
                degraded(["F1", "F2"], body)]
    script, ops, iid, evs = await run_payments(tmp_path, [turn(first), turn(read), turn(again), no_action()])
    assert not script.overrun
    assert ops.ran() == [DEGRADED, "flag_degraded_off"]
    assert basis(evs) == [(DEGRADED, SENT)]
    [err] = errors_of(script)
    assert err == (f"Not run yet: {WORDS}. {DEGRADED} rests on its own checks ({CHECKS}); none of the findings you cite "
                   f"quotes one of the readings {READINGS} from a trusted item. Record the finding this fix rests on, "
                   "citing that reading, then propose again.")
    assert not any(LINE in x for x in report_of(tmp_path, iid)["page_lines"])


async def test_a_fix_that_rests_on_its_condition_is_untouched_and_the_same_fix_without_it_is_not(tmp_path):
    def good(body):
        pay = eid(body, "probe", "payments")
        return [hyp("F1", "Payments is failing.", "ONE SOURCE", [cite(pay, PROBE_DOWN)]), degraded(["F1"], body)]
    script, ops, iid, evs = await run_payments(tmp_path / "good", [turn(good), no_action()])
    assert not script.overrun and len(script.of("brain")) == 2
    assert basis(evs) == [] and errors_of(script) == [] and ops.ran()[0] == DEGRADED

    def bad(body):  # the same proposal, its finding resting on the runbook alone
        rb = eid(body, "runbook", "ShopLatencyHigh")
        return [hyp("F1", "Payments is failing.", "ONE SOURCE", [cite(rb, DEGRADED)]), degraded(["F1"], body)]
    script, ops, iid, evs = await run_payments(tmp_path / "bad", [turn(bad), turn(bad), no_action()])
    assert basis(evs) == [(DEGRADED, SENT), (DEGRADED, CARRIED)]


async def test_the_second_failing_proposal_carries_on_with_the_report_line(tmp_path):
    def same(body):
        return [alert_finding(body), degraded(["F1"], body)]
    script, ops, iid, evs = await run_payments(tmp_path, [turn(same), turn(same), no_action()])
    assert not script.overrun
    assert ops.ran() == [DEGRADED, "flag_degraded_off"] and ops.approvals == {}
    assert basis(evs) == [(DEGRADED, SENT), (DEGRADED, CARRIED)]
    assert len(errors_of(script)) == 1  # sent back once, never twice
    acted = [d for d in of_type(evs, "decision") if d["kind"] == "ACT" and d.get("source") == "live"]
    assert [d["candidate"]["key"] for d in acted] == [DEGRADED]  # the same op path and agreement check as before
    line = (f"{WORDS}: the model did not record the finding this fix rests on (none of the findings it cites quotes "
            f"one of the readings {READINGS})")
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
        return [alert_finding(body), degraded(["F1"], body)]
    script, ops, iid, evs = await run_payments(tmp_path, [turn(first), *answer, no_action()])
    assert not script.overrun
    assert ops.ran() == [DEGRADED, "flag_degraded_off"] and ops.approvals == {}
    assert basis(evs) == [(DEGRADED, SENT), (DEGRADED, KEPT), (DEGRADED, CARRIED)]
    kept = [d for d in of_type(evs, "basis_check") if d["result"] == KEPT]
    assert kept[0]["words"] == WORDS  # the dashboard's kept row reads words, not the op key
    assert outcomes(evs)[-1] == rep.RESOLVED
    assert any(LINE in x for x in report_of(tmp_path, iid)["page_lines"])
    told = json.dumps(script.of("brain")[-1]["body"]["messages"][-1])  # what the model heard after the fix ran
    assert "went on as you first proposed it" in told and f"Done: {WORDS} completed" in told


async def test_with_no_model_step_left_the_fix_is_not_sent_back_and_goes_on(tmp_path):
    def first(body):
        return [alert_finding(body), degraded(["F1"], body)]
    script, ops, iid, evs = await run_payments(tmp_path, [turn(first)], caps=Caps(max_steps=1))
    assert not script.overrun and errors_of(script) == []
    assert ops.ran() == [DEGRADED, "flag_degraded_off"]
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
        return [alert_finding(body), degraded(["F1"], body)]
    script, ops, iid, evs = await run_payments(tmp_path / "live", [turn(same), turn(same), no_action()])
    r_evs = events_of(tmp_path / "rules", rid)
    assert ops.ran() == ops_r.ran() == [DEGRADED, "flag_degraded_off"]
    assert outcomes(evs) == outcomes(r_evs) and [p["kind"] for p in ops.pages] == [p["kind"] for p in ops_r.pages]
    assert basis(r_evs) == [] and basis(evs) == [(DEGRADED, SENT), (DEGRADED, CARRIED)]
    assert not any(LINE in x for x in report_of(tmp_path / "rules", rid)["page_lines"])
