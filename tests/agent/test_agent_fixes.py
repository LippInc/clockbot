"""Agent-side fixes from the reviews, each with a test that fails on the code before its fix. Every incident here runs
on the sandbox setup file's view (the profile-mode ops stand-in, the Manager on AppView, the view's keys).

F1: after a restart, the report says what a restart does and does not do, as the sealed R7 rule has it
    (tests/agent/test_reads_right.py on tests/p7-c): the flat note unless the restarted service's own
    `<service>.memory_ratio` rose across the samples taken before the restart; then the leak note with the action's
    own budget from the setup file. A restart that was not the fix is said plainly, never as fixed for good.
F2: the model unavailable and nothing the rules table can fix: one fyi page, at most one per 10 minutes.
F3: the "asked again" flag is cleared once the model answers the re-ask.
F4: a rule-out citing an evidence id that does not exist is dropped.
F5: the mirror re-ask (a hand-over on a customer reading that has since recovered), pinned by tests that each fail
    on a planted change of it.
"""
import copy
import re

from clockbot.agent import brain as br
from clockbot.agent import incident as incmod
from clockbot.agent import report as rep
from clockbot.agent.appview import AppView
from clockbot.agent.audit import read_events
from clockbot.agent.opsclient import OpResult

from .fakemodel import Script, api_error, cite, eid, hyp, message, propose, turn, verdict
from .fakeops import ProfileOps, ViewClock, chk
from .test_brain import bundle, h
from .test_live import (_hand_over_citing, _quiet_rules, alert, finish, healthy, live, manager, read_use, report_of,
                        s1)

SANDBOX = ProfileOps("sandbox").view          # the G1 dict of the sandbox setup file
VIEW = AppView(SANDBOX)
HURT = "client.success_ratio 0.95"           # a customer reading outside its impact line, as the collector prints it


def rules_setup(tmp_path, **limits):
    """The real Manager in RULES mode (no model), on the profile-mode ops stand-in, every impact line holding."""
    clock = ViewClock()
    ops = ProfileOps("sandbox", clock)
    healthy(ops)
    return clock, ops, manager(tmp_path, ops, "RULES", **limits)


# ---- F4: a rule-out citing a made-up id is dropped ------------------------------------------------------------
def test_a_rule_out_citing_a_real_and_a_made_up_id_is_dropped():
    f = br.assess(h(cits=[("E1", "blue=0.001"), ("E99", "x")], ruled_out=True), bundle(), {})
    assert f.label == br.DROPPED


def test_a_rule_out_citing_only_a_made_up_id_is_dropped():
    f = br.assess(h(cits=[("E99", "x")], ruled_out=True), bundle(), {})
    assert f.label == br.DROPPED


def test_a_rule_out_with_a_trusted_quote_that_holds_is_still_ruled_out():
    assert br.assess(h(cits=[("E1", "blue=0.001")], ruled_out=True), bundle(), {}).label == br.RULED_OUT


# ---- F1: after a restart, what a restart does and does not do (the sealed R7 rule) ------------------------------
RESOLVED_WORDS = ("resolved", "no further fix", "fixed for good", "problem is gone")
MEMORY_ALERT = {"alertname": "ShopMemoryHigh", "fingerprint": "fp1", "status": "firing", "service": "shop",
                "labels": {"alertname": "ShopMemoryHigh", "service": "shop", "color": "blue"}}


def ev(seq, type_, **data):
    return {"seq": seq, "ts": 1_800_000_000.0 + seq, "type": type_, "data": data}


def memory_item(svc, ratio, title=None):
    """A runtime item of one service as the collector writes it to the audit: its reading lines ride in `data`."""
    text = f"{svc}.memory_ratio {ratio}"
    return {"id": f"E{abs(hash((svc, ratio, title))) % 997}", "source": "runtime", "title": title or svc, "status": "ok",
            "trust": "TRUSTED", "text": text,
            "data": {"lines": [{"text": text, "kinds": ["runtime"], "reading": f"{svc}.memory_ratio"}]}}


def restart_events(before=(), op="restart_service", params=None, after=(), verified=True):
    """A memory incident as a real run leaves it: the alert with its service, the evidence read before the fix (one
    list of items per evidence event), the decision that found the fix met on its own reading, the fix that ran with
    its words, more evidence after it, the verify result."""
    params = {"service": "shop-blue"} if params is None else params
    evs = [ev(0, "incident_opened", alerts=[MEMORY_ALERT], mode="RULES", onset_ts=1_799_999_990.0)]
    for items in before:
        evs.append(ev(len(evs), "evidence", items=list(items), called=[i["source"] for i in items]))
    reading = f"{params['service']}.memory_high" if op == "restart_service" else "shop.error_ratio_5xx"
    evs.append(ev(len(evs), "decision", kind="ACT", source="rules", impact=None, outcomes=[
        {"alert": "ShopMemoryHigh", "op": op, "params": params, "key": VIEW.key_of(op, params), "state": "met",
         "checks": [chk("runbook_allows", "met", "listed", "setup file"),
                    {**chk("when", "met", f"{reading} met", "readings"), "reading": reading}]}]))
    evs.append(ev(len(evs), "op_result", op=op, params=params, status="done", words=VIEW.words(op, params)))
    for items in after:
        evs.append(ev(len(evs), "evidence", items=list(items), called=[i["source"] for i in items]))
    status = "RECOVERED" if verified else "NOT_RECOVERED"
    evs.append(ev(len(evs), "verify_result", status=status, reason="every recovery line held for 20 s",
                  last={"reads": []}))
    evs.append(ev(len(evs), "outcome", outcome="RESOLVED" if verified else "HANDOVER",
                  reason="every recovery line held for 20 s"))
    return evs


def build(events, view=VIEW):
    return rep.build("inc-x", events, view=view)


RISING = ([memory_item("shop-blue", 0.40)], [memory_item("shop-blue", 0.88)])   # blue's memory climbing before it


def test_a_verified_restart_while_memory_rose_says_a_restart_does_not_fix_a_leak():
    r = build(restart_events(RISING))
    note = r.restart_note
    assert note and note != rep.RESTART_NOTE_FLAT and "does not fix a leak" in note
    assert "shop-blue.memory_ratio" in note and note.endswith("The leak needs an owner.")
    assert "2 per hour (2/h)" in note                             # the action's own budget, from the setup file
    assert not re.search(r"recommendations|per container per hour", note, re.I)   # R7: no prose of one app
    assert not any(w in note.lower() for w in RESOLVED_WORDS)
    # in the top block a reader sees first: right after what Clockbot needs, before the cause and the findings
    md = r.markdown()
    assert md.index(r.need) < md.index(note) < md.index("Cause:") < md.index("## Findings")
    assert r.page_lines()[2] == note and r.page_lines()[1] == r.need
    assert r.as_dict()["restart_note"] == note
    assert r.as_dict()["cause"] == {"fault_class": "memory_leak", "target": "shop"}  # A2: view and service given


def test_the_memory_reading_is_the_one_taken_before_the_restart_never_after():
    assert "does not fix a leak" in build(restart_events(RISING)).restart_note
    # known-bad: the same climb read only after the restart is no reading of the climb before it
    assert build(restart_events(after=RISING)).restart_note == rep.RESTART_NOTE_FLAT
    assert build(restart_events(RISING[:1], after=RISING[1:])).restart_note == rep.RESTART_NOTE_FLAT


def test_a_verified_restart_with_memory_high_but_flat_never_says_leak():
    flat = ([memory_item("shop-blue", 0.88)], [memory_item("shop-blue", 0.89)])
    r = build(restart_events(flat))
    assert r.restart_note == rep.RESTART_NOTE_FLAT and "leak" not in r.restart_note.lower()
    # the other member's climb is not this container's
    other = ([memory_item("shop-green", 0.40)], [memory_item("shop-green", 0.88)])
    assert build(restart_events(other)).restart_note == rep.RESTART_NOTE_FLAT


def test_one_memory_sample_or_none_gets_the_plain_line():
    assert build(restart_events(RISING[:1])).restart_note == rep.RESTART_NOTE_FLAT
    assert build(restart_events()).restart_note == rep.RESTART_NOTE_FLAT


def test_a_fix_that_is_not_a_restart_gets_no_restart_line():
    r = build(restart_events(RISING, op="switch_back", params={}))
    assert r.restart_note == ""
    assert rep.RESTART_NOTE_FLAT not in r.markdown() and "does not fix a leak" not in r.markdown()
    assert not any("does not fix a leak" in ln or ln == rep.RESTART_NOTE_FLAT for ln in r.page_lines())


def test_a_restart_that_did_not_verify_gets_no_restart_line():
    assert build(restart_events(RISING, verified=False)).restart_note == ""


def test_the_leak_note_names_the_actions_own_budget_from_the_setup_file():
    d = copy.deepcopy(SANDBOX)
    d["actions"]["restart_service"]["budget"] = "5/h"
    note = build(restart_events(RISING), view=AppView(d)).restart_note
    assert "5 per hour (5/h)" in note and "2/h" not in note


def _restart_world(ops, memory):
    """ShopMemoryHigh on blue's container: its when line holds (memory_high 1) and the ops API's check is met;
    `memory` is what shop-blue.memory_ratio reads (a number, or a function of the clock). The restart clears it."""
    ops.set(**{"shop-blue.memory_high": 1, "shop-blue.memory_ratio": memory})
    ops.check_rules["restart_service:shop-blue"] = [chk("memory_high", "met", "shop-blue memory at 88% of its limit")]

    def restarted(p):
        ops.set(**{"shop-blue.memory_high": 0, "shop-blue.memory_ratio": 0.2})
    ops.on_run["restart_service:shop-blue"] = restarted
    return [alert("ShopMemoryHigh", color="blue")]


async def test_s3_in_rules_mode_writes_the_line_from_the_collectors_reading(tmp_path):
    # RULES reads memory once before the restart: one sample is no climb, so the plain line, said plainly
    clock, ops, m = rules_setup(tmp_path)
    [iid] = m.on_alerts(_restart_world(ops, 0.88))
    await finish(m)
    r = report_of(tmp_path, iid)
    assert ops.ran() == ["restart_service:shop-blue"] and r["outcome"] == rep.RESOLVED and ops.pages == []
    assert r["restart_note"] == rep.RESTART_NOTE_FLAT
    assert r["restart_note"] in (tmp_path / iid / "report.md").read_text(encoding="utf-8")


async def test_s3_live_a_climb_the_model_read_before_the_restart_gives_the_leak_note(tmp_path):
    # the collector reads 0.40; the model reads the same reading again before it proposes and it is 0.88 by then
    def read(body):
        clock.t += 60
        return [read_use("shop-blue.memory_ratio")]

    def act(body):
        mem = eid(body, "metrics", "shop-blue")
        return [hyp("H1", "Blue's container is at its memory limit.", "ONE SOURCE", [cite(mem, "shop-blue.memory_high 1")]),
                propose("ACT", "restart_service:shop-blue", "Its memory keeps climbing.", ["H1"],
                        [cite(mem, "shop-blue.memory_high 1")])]
    script = Script(brain=[turn(read), turn(act), message(propose("NO_ACTION", reason="Restarted."))],
                    checker=[verdict("yes")])
    clock, ops, m = live(tmp_path, script)
    t0 = clock.t
    [iid] = m.on_alerts(_restart_world(ops, lambda t: 0.40 if t < t0 + 30 else 0.88))
    await finish(m)
    r = report_of(tmp_path, iid)
    assert not script.overrun and ops.ran() == ["restart_service:shop-blue"] and r["outcome"] == rep.RESOLVED
    assert "does not fix a leak" in r["restart_note"] and "shop-blue.memory_ratio" in r["restart_note"]
    assert r["restart_note"] in (tmp_path / iid / "report.md").read_text(encoding="utf-8")


# ---- F2: the model unavailable and nothing the rules table can fix: tell a person ------------------------------
def quiet_world(ops):
    """A fault no rule matches while customers are fine: every fix of the alert's runbook ruled out on evidence."""
    ops.check_rules["switch_back"] = [chk("deploy_in_window", "not_met", "no deploy in the ledger", "platform ledger")]
    ops.check_rules["flag_degraded_on"] = [chk("dependency_failing", "not_met", "payments probe failed 0 of 3", "probe")]


def kinds_of(m, iid, t):
    return [e["data"] for e in read_events(m.incidents[iid].audit.path) if e["type"] == t]


async def one_incident(m, ops, fp):
    [iid] = m.on_alerts([alert("ShopErrorRateHigh", fp=fp)])
    await finish(m)
    return iid


async def test_live_no_action_with_the_model_down_sends_one_fyi_page_in_clockbots_words(tmp_path):
    clock, ops, m = live(tmp_path, Script())  # every model call gets a 500: down after the retry and the fallback
    quiet_world(ops)
    iid = await one_incident(m, ops, "a")
    assert [u["kind"] for u in kinds_of(m, iid, "model_unavailable")] == ["down"]
    r = report_of(tmp_path, iid)
    assert r["outcome"] == rep.NO_ACTION and ops.ran() == []
    [page] = ops.pages
    assert page["kind"] == "fyi"
    need = page["lines"][1]
    assert need.startswith("What I need from you:") and "look at the alert" in need
    assert "could not be reached" in need and "no answer" in need  # the kind, in plain words
    assert "found no fix it can make" in need and rep.QUIET_IMPACT in need   # the view's impact lines, in its words
    assert r["cause"]["fault_class"] == "false_alarm"


async def test_rules_mode_no_action_still_pages_nobody(tmp_path):
    clock, ops, m = rules_setup(tmp_path)
    quiet_world(ops)
    iid = await one_incident(m, ops, "a")
    assert report_of(tmp_path, iid)["outcome"] == rep.NO_ACTION and ops.pages == []


async def test_live_no_action_the_model_answered_still_pages_nobody(tmp_path):
    script = Script(brain=[message(propose("NO_ACTION", reason="A loose alert; customers are fine."))])
    clock, ops, m = live(tmp_path, script)
    quiet_world(ops)
    iid = await one_incident(m, ops, "a")
    assert kinds_of(m, iid, "model_unavailable") == []
    assert report_of(tmp_path, iid)["outcome"] == rep.NO_ACTION and ops.pages == []


async def test_at_most_one_such_page_per_ten_minutes_across_incidents(tmp_path):
    clock, ops, m = live(tmp_path, Script())
    quiet_world(ops)
    first = await one_incident(m, ops, "a")
    clock.t += 300
    second = await one_incident(m, ops, "b")
    assert [p["incident_id"] for p in ops.pages] == [first]
    [held] = kinds_of(m, second, "page_held_back")
    assert held["kind"] == "fyi" and held["already_paged"] == first
    r = report_of(tmp_path, second)
    assert r["page_kind"] is None and r["already_paged"]["incident_id"] == first and r["outcome"] == rep.NO_ACTION
    clock.t += incmod.MODEL_DOWN_PAGE_S
    third = await one_incident(m, ops, "c")
    assert [p["incident_id"] for p in ops.pages] == [first, third] and ops.pages[1]["kind"] == "fyi"


async def test_a_key_problem_still_pages_every_incident_as_before(tmp_path):
    # auth, quota and refusal paged fyi on every close before this change; the 10-minute limit never holds those back
    clock, ops, m = live(tmp_path, Script(brain=[api_error(401, "authentication_error", "invalid x-api-key")] * 2))
    quiet_world(ops)
    first = await one_incident(m, ops, "a")
    clock.t += 60
    second = await one_incident(m, ops, "b")
    assert [(p["incident_id"], p["kind"]) for p in ops.pages] == [(first, "fyi"), (second, "fyi")]
    assert "key refused" in ops.pages[1]["lines"][1]


# ---- F3: the "asked again" flag is cleared once the model answers the re-ask ----------------------------------
def took_over(m, iid):
    return [u["took_over"] for u in kinds_of(m, iid, "model_unavailable")]


def mirror_signals(m, iid):
    return [s for e in kinds_of(m, iid, "escalation") for s in e["signals"] if "a hand-over pages a person" in s]


async def test_a_re_ask_that_gets_no_answer_still_sends_the_first_hand_over(tmp_path):
    script = Script()
    clock, ops, m = live(tmp_path, script)
    _quiet_rules(ops)
    script.brain += [_hand_over_citing(ops, 0.95, HURT)]  # then every call gets a 500
    iid = await one_incident(m, ops, "a")
    assert len(mirror_signals(m, iid)) == 1
    [t] = took_over(m, iid)
    assert t != "RULES" and "first hand-over" in t
    assert report_of(tmp_path, iid)["outcome"] == rep.HANDOVER and [p["kind"] for p in ops.pages] == ["your_turn"]


async def test_a_re_ask_answered_only_with_reads_then_a_failure_still_sends_the_first_hand_over(tmp_path):
    # The model replied, but never answered the re-ask with a proposal: the re-ask itself got no answer (P7).
    script = Script()
    clock, ops, m = live(tmp_path, script)
    _quiet_rules(ops)
    script.brain += [_hand_over_citing(ops, 0.95, HURT), message(read_use("client.success_ratio"))]
    iid = await one_incident(m, ops, "a")
    [t] = took_over(m, iid)
    assert t != "RULES" and report_of(tmp_path, iid)["outcome"] == rep.HANDOVER


def _degraded_met_from_the_second_check(ops):
    """Degraded mode's when lines hold (mode off, payments' 1 s probe failing); the ops API's check is not met the
    first time it is asked and met after that (payments failed meanwhile)."""
    ops.set(**{"shop.flag_degraded_mode_on": 0, "payments.probe_1s": 0})
    calls = iter(range(100))
    met = [chk("dependency_failing", "met", "payments probe failed 3 of 3", "probe")]
    not_met = [chk("dependency_failing", "not_met", "payments probe failed 0 of 3", "probe")]
    ops.check_rules["flag_degraded_on"] = lambda: not_met if next(calls) == 0 else met


async def test_a_re_ask_answered_with_a_fix_sent_back_then_a_failure_goes_to_the_rules_table(tmp_path):
    # P9: the re-ask is answered with a fix (degraded mode, met by then); it is sent back for its basis and the next
    # model call fails. The model was reached, so the rules table takes over and runs the fix its checks meet.
    script = Script()
    clock, ops, m = live(tmp_path, script, holding_max_s=10)
    _quiet_rules(ops)
    _degraded_met_from_the_second_check(ops)
    script.brain += [_hand_over_citing(ops, 0.95, HURT),
                     message(propose("ACT", "flag_degraded_on", "Payments now fails its probe."))]
    iid = await one_incident(m, ops, "a")
    assert len(mirror_signals(m, iid)) == 1
    assert [b["result"] for b in kinds_of(m, iid, "basis_check")] == [rep.BASIS_SENT_BACK]
    assert took_over(m, iid) == ["RULES"]
    assert not any("the model handed over" in str(d.get("reason")) for d in kinds_of(m, iid, "decision"))
    assert ops.ran() == ["flag_degraded_on"]


async def test_a_sibling_that_joins_after_a_second_hand_over_then_a_failure_goes_to_the_rules_table(tmp_path):
    # P8: the re-ask is answered with a second hand-over; while it settles, ShopMemoryHigh joins with a restart met,
    # and the model call on the joined alerts fails. The rules table takes over and runs the restart.
    script = Script()
    clock, ops, m = live(tmp_path, script)
    _quiet_rules(ops)
    ops.check_rules["restart_service:shop-green"] = [chk("memory_high", "met", "shop-green memory at 91% of its limit")]
    ops.set(**{"shop-green.memory_high": 1, "shop-green.memory_ratio": 0.91})
    ops.on_run["restart_service:shop-green"] = lambda p: ops.set(**{"shop-green.memory_high": 0,
                                                                     "shop-green.memory_ratio": 0.2})
    script.brain += [_hand_over_citing(ops, 0.95, HURT),
                     message(propose("HANDOVER", reason="Still a person: something else may be wrong."))]
    state = ops.state

    async def joins_on_first_poll():  # the first poll after the second hand-over (the re-ask's answer)
        if len(script.of("brain")) >= 2 and not any(a["alertname"] == "ShopMemoryHigh"
                                                    for i in m.incidents.values() for a in i.alerts):
            m.on_alerts([alert("ShopMemoryHigh", fp="b", color="green")])
        return await state()
    ops.state = joins_on_first_poll
    iid = await one_incident(m, ops, "a")
    assert [a["alertname"] for a in m.incidents[iid].alerts] == ["ShopErrorRateHigh", "ShopMemoryHigh"]
    assert took_over(m, iid) == ["RULES"]
    assert ops.ran() == ["restart_service:shop-green"]


# ---- F5: the mirror re-ask, pinned so each planted mutant of it fails a test ------------------------------------
async def test_a_bad_reading_reached_only_through_based_on_then_rests_on_is_re_asked(tmp_path):
    # P1 shape: the proposal cites nothing itself; H2 cites nothing and rests on H1, which cites the 0.95 reading.
    script = Script()
    clock, ops, m = live(tmp_path, script)
    _quiet_rules(ops)
    ops.set(**{"client.success_ratio": 0.95})

    def build_turn(body):
        succ = eid(body, "metrics", "client")
        ops.set(**{"client.success_ratio": 1.0})
        return [hyp("H1", "Customer success is below target.", "ONE SOURCE", [cite(succ, HURT)]),
                hyp("H2", "Customers are being hurt.", "INFERRED", [], rests_on=["H1"]),
                propose("HANDOVER", reason="Customers hurt; a person should look.", based_on=["H2"])]
    script.brain += [turn(build_turn), message(propose("NO_ACTION", reason="On the fresh reading customers are fine."))]
    iid = await one_incident(m, ops, "a")
    [sig] = mirror_signals(m, iid)
    assert f"{HURT}) is failing" in sig
    assert report_of(tmp_path, iid)["outcome"] == rep.NO_ACTION and ops.pages == []


async def test_a_cited_checkout_p95_outside_its_line_that_has_recovered_is_re_asked(tmp_path):
    # P4 shape: success stays at 1.0; only the cited p95 (1.4 s) was outside its impact line, and it is 0.2 s now.
    script = Script()
    clock, ops, m = live(tmp_path, script)
    _quiet_rules(ops)
    ops.set(**{"client.checkout_p95_s": 1.4})

    def build_turn(body):
        p95 = eid(body, "metrics", "client")
        ops.set(**{"client.checkout_p95_s": 0.2})
        return [propose("HANDOVER", reason="Checkout is slow; a person should look.",
                        cits=[cite(p95, "client.checkout_p95_s 1.4")])]
    script.brain += [turn(build_turn), message(propose("NO_ACTION", reason="Checkout is fast again."))]
    iid = await one_incident(m, ops, "a")
    [sig] = mirror_signals(m, iid)
    assert "client.checkout_p95_s 1.4) is failing" in sig and "client.checkout_p95_s 0.2 (needs < 1.0)" in sig


async def test_a_quote_that_does_not_match_still_re_asks_on_the_items_own_value(tmp_path):
    # P3 shape: the cited item exists but the quote is not in it; the value comes from the item, never the quote.
    script = Script()
    clock, ops, m = live(tmp_path, script)
    _quiet_rules(ops)
    script.brain += [_hand_over_citing(ops, 0.95, "client.success_ratio 0.5 (a quote that is not in the item)"),
                     message(propose("NO_ACTION", reason="Fine on the fresh reading."))]
    iid = await one_incident(m, ops, "a")
    [sig] = mirror_signals(m, iid)
    assert f"{HURT}) is failing" in sig and "0.5" not in sig


async def test_a_hand_over_while_a_fix_could_not_be_checked_is_not_re_asked(tmp_path):
    # A check that could not run is "not checked", never "ruled out": the table does not rule every fix out.
    script = Script()
    clock, ops, m = live(tmp_path, script)
    _quiet_rules(ops)
    check = ops.check

    async def degraded_check_fails(op, params):
        if op == "flag_degraded_on":
            return OpResult(503, {"detail": "ops API busy"})
        return await check(op, params)
    ops.check = degraded_check_fails
    script.brain += [_hand_over_citing(ops, 0.95, HURT)]
    iid = await one_incident(m, ops, "a")
    table = next(d for d in kinds_of(m, iid, "decision") if d.get("source") == "live")
    assert "not_checked" in [o["state"] for o in table["outcomes"]]
    assert mirror_signals(m, iid) == [] and not script.overrun
    assert report_of(tmp_path, iid)["outcome"] == rep.HANDOVER and [p["kind"] for p in ops.pages] == ["your_turn"]


async def test_a_hand_over_against_a_met_table_fix_whose_escalated_call_fails_goes_to_the_rules_table(tmp_path):
    # The escalation here is not the mirror re-ask, so its failure is not a re-ask that got no answer: the rules
    # table takes over and runs the fix its checks meet.
    script = Script(brain=[message(propose("HANDOVER", reason="Not sure; a person should look."))])
    clock, ops, m = live(tmp_path, script)
    s1(ops)
    iid = await one_incident(m, ops, "a")
    assert len(kinds_of(m, iid, "escalation")) == 1 and mirror_signals(m, iid) == []
    assert took_over(m, iid) == ["RULES"] and ops.ran() == ["switch_back"]
    assert report_of(tmp_path, iid)["outcome"] == rep.RESOLVED


async def test_a_re_ask_answered_with_a_fix_that_ran_then_a_failure_goes_on_to_verify(tmp_path):
    # The re-ask is answered with a fix that runs; the next model call fails. A fix ran, so the verifier decides:
    # never the first hand-over.
    script = Script()
    clock, ops, m = live(tmp_path, script, holding_max_s=10)
    _quiet_rules(ops)
    _degraded_met_from_the_second_check(ops)

    def act(body):
        pay = eid(body, "probe", "payments")
        return [hyp("H1", "Payments fails its 1 s probe.", "ONE SOURCE", [cite(pay, "payments.probe_1s 0")]),
                propose("ACT", "flag_degraded_on", "Payments is down.", ["H1"], [cite(pay, "payments.probe_1s 0")])]
    script.brain += [_hand_over_citing(ops, 0.95, HURT), turn(act)]
    script.checker += [verdict("yes")]
    iid = await one_incident(m, ops, "a")
    assert len(mirror_signals(m, iid)) == 1 and ops.ran() == ["flag_degraded_on"]
    assert took_over(m, iid) == ["RULES"] and kinds_of(m, iid, "verify_result")
