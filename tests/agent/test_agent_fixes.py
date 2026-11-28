"""Agent-side fixes from the reviews, each with a test that fails on the code before its fix.

F1: after a restart, the report says what a restart does and does not do.
F2: the model unavailable and nothing the rules table can fix: one fyi page, at most one per 10 minutes.
F3: the "asked again" flag is cleared once the model answers the re-ask.
F4: a rule-out citing an evidence id that does not exist is dropped.
F5: the mirror re-ask (a hand-over on a customer reading that has since recovered), pinned by tests that each fail
    on a planted change of it.
"""
from clockbot.agent import brain as br
from clockbot.agent import incident as incmod
from clockbot.agent import report as rep
from clockbot.agent.audit import read_events
from clockbot.agent.opsclient import OpResult
from clockbot.opsapi import config as opsconfig

from .fakemodel import Script, api_error, cite, eid, hyp, message, propose, turn, use, verdict
from .fakeops import FakeClock, FakeOps, chk
from .test_brain import bundle, h
from .test_live import BOOKS, _hand_over_citing, _quiet_rules, alert, finish, live, report_of, s1


def rules_setup(tmp_path, **limits):
    """The real Manager in RULES mode (no model), on the fake ops API, customers inside the SLO."""
    clock = FakeClock()
    ops = FakeOps(clock)
    ops.metrics[("client_success_ratio", None)] = 1.0
    ops.metrics[("client_checkout_p95_s", None)] = 0.2
    lim = incmod.Limits(**{"settle_s": 1, **limits})
    return clock, ops, incmod.Manager(ops, BOOKS, tmp_path, clock=clock, sleep=clock.sleep, limits=lim)


# ---- F4: a rule-out citing a made-up id is dropped ------------------------------------------------------------
def test_a_rule_out_citing_a_real_and_a_made_up_id_is_dropped():
    f = br.assess(h(cits=[("E1", "blue=0.001"), ("E99", "x")], ruled_out=True), bundle(), {})
    assert f.label == br.DROPPED


def test_a_rule_out_citing_only_a_made_up_id_is_dropped():
    f = br.assess(h(cits=[("E99", "x")], ruled_out=True), bundle(), {})
    assert f.label == br.DROPPED


def test_a_rule_out_with_a_trusted_quote_that_holds_is_still_ruled_out():
    assert br.assess(h(cits=[("E1", "blue=0.001")], ruled_out=True), bundle(), {}).label == br.RULED_OUT


# ---- F1: after a restart, what a restart does and does not do -------------------------------------------------
GROWTH = "memory_growth_bytes_per_s"
RESOLVED_WORDS = ("resolved", "no further fix", "fixed for good", "problem is gone")


def ev(seq, type_, **data):
    return {"seq": seq, "ts": 1_800_000_000.0 + seq, "type": type_, "data": data}


def growth_item(text, title=GROWTH):
    return {"source": "metrics", "title": title, "status": "ok", "trust": "TRUSTED", "text": text}


def restart_events(growth_text, op="restart_service", params=None, after=(), also_done=()):
    """A memory incident: the collector's bundle (with the growth reading), a fix that ran, more evidence read after
    it (`after`), recovery verified."""
    params = {"service": "shop-blue"} if params is None else params
    items = [{"source": s, "title": s, "status": "ok", "trust": "TRUSTED"} for s in rep.STANDARD_SOURCES]
    if growth_text is not None:
        items.append(growth_item(growth_text))
    evs = [ev(0, "incident_opened", alerts=[{"alertname": "ShopMemoryHigh"}], onset_ts=1_799_999_990.0),
           ev(1, "evidence", items=items, called=[i["source"] for i in items]),
           ev(2, "op_result", op=op, params=params, status="done")]
    for extra_op, extra_params in also_done:
        evs.append(ev(len(evs), "op_result", op=extra_op, params=extra_params, status="done"))
    for text in after:
        evs.append(ev(len(evs), "evidence", items=[growth_item(text, f"{GROWTH} (blue)")], called=["metrics"]))
    evs.append(ev(len(evs), "verify_result", status="RECOVERED", reason="every recovery check passed for 20 s",
                  last={"reads": []}))
    evs.append(ev(len(evs), "outcome", outcome="RESOLVED", reason="every recovery check passed for 20 s"))
    return evs


def test_a_verified_restart_while_memory_grew_says_a_restart_does_not_fix_a_leak():
    r = rep.build("inc-x", restart_events("memory_growth_bytes_per_s: blue=1.407e+06, green=3824; when read, "
                                          "customer traffic went to blue (the active color)"))
    note = r.restart_note
    assert note.startswith("A restart frees memory; it does not fix a leak.")
    assert "growing at about 1.4 MB/s before it" in note and note.endswith("The leak needs an owner.")
    assert "recommendations feature off" in note and "within the hour" in note
    assert not any(w in note.lower() for w in RESOLVED_WORDS)
    # in the top block a reader sees first: right after what Clockbot needs, before the cause and the findings
    md = r.markdown()
    assert md.index(r.need) < md.index(note) < md.index("Cause:") < md.index("## Findings")
    assert r.page_lines()[2] == note and r.page_lines()[1] == r.need
    assert r.as_dict()["restart_note"] == note
    assert r.as_dict()["cause"] == {"fault_class": "memory_leak", "target": "shop"}  # the structured cause unchanged


def test_the_growth_reading_is_the_one_taken_before_the_restart_never_after():
    r = rep.build("inc-x", restart_events("memory_growth_bytes_per_s: blue=1.407e+06, green=3824",
                                          after=["memory_growth_bytes_per_s: blue=-3.743e+05"]))
    assert "about 1.4 MB/s" in r.restart_note
    # known-bad: only an after-restart reading of growth is not a reading of growth before it
    r = rep.build("inc-x", restart_events(None, after=["memory_growth_bytes_per_s: blue=1.407e+06"]))
    assert r.restart_note == rep.RESTART_NOTE_FLAT


def test_a_verified_restart_with_memory_high_but_flat_never_says_leak():
    r = rep.build("inc-x", restart_events("memory_growth_bytes_per_s: blue=3824, green=1.6e+06"))
    assert r.restart_note == "A restart frees memory; if memory climbs again, the cause is still there."
    assert "leak" not in r.restart_note.lower()
    # the other color's growth is not this container's
    assert "leak" not in r.restart_note.lower() and "MB/s" not in r.restart_note


def test_growth_unknown_or_the_feature_already_off_gets_the_plain_line():
    assert rep.build("inc-x", restart_events("memory_growth_bytes_per_s: blue=no data, green=no data")
                     ).restart_note == rep.RESTART_NOTE_FLAT
    r = rep.build("inc-x", restart_events("memory_growth_bytes_per_s: blue=1.407e+06",
                                          also_done=[("set_flag", {"name": "recommendations", "value": "off"})]))
    assert r.restart_note == rep.RESTART_NOTE_FLAT


def test_a_fix_that_is_not_a_restart_gets_no_restart_line():
    r = rep.build("inc-x", restart_events("memory_growth_bytes_per_s: blue=1.407e+06", op="switch_back", params={}))
    assert r.restart_note == "" and "A restart frees memory" not in r.markdown()
    assert not any("A restart frees memory" in ln for ln in r.page_lines())


def test_a_restart_that_did_not_verify_gets_no_restart_line():
    evs = [e for e in restart_events("memory_growth_bytes_per_s: blue=1.407e+06") if e["type"] != "verify_result"]
    evs.insert(-1, ev(90, "verify_result", status="NOT_RECOVERED", reason="memory still high", last={"reads": []}))
    assert rep.build("inc-x", evs).restart_note == ""


def test_the_restart_line_uses_the_ops_api_s_own_numbers():
    assert rep.MEMORY_GROWING_BYTES_PER_S == opsconfig.MEMORY_GROWING_BYTES_PER_S
    assert rep.RESTARTS_PER_HOUR == opsconfig.BUDGETS["restart_service"][0]
    assert opsconfig.BUDGETS["restart_service"][1] == 3600


async def test_s3_in_rules_mode_writes_the_line_from_the_collector_s_reading(tmp_path):
    clock, ops, m = rules_setup(tmp_path)
    ops.metrics[("memory_ratio", "green")] = 0.91
    ops.metrics[(GROWTH, "green")] = 1_407_000.0
    ops.metrics[(GROWTH, "blue")] = 3_824.0
    ops.check_rules["restart_service:shop-green"] = [chk("memory_high", "met", "shop-green memory at 91% of its limit")]

    def restarted(p):
        ops.metrics[("memory_ratio", "green")] = 0.2
        ops.metrics[(GROWTH, "green")] = -374_300.0
        ops.check_rules["restart_service:shop-green"] = [chk("memory_high", "not_met", "memory at 20%")]
    ops.on_run["restart_service:shop-green"] = restarted
    [iid] = m.on_alerts([alert("ShopMemoryHigh", color="green")])
    await finish(m)
    r = report_of(tmp_path, iid)
    assert ops.ran() == ["restart_service:shop-green"] and r["outcome"] == rep.RESOLVED
    assert "growing at about 1.4 MB/s before it" in r["restart_note"] and ops.pages == []
    assert r["restart_note"] in (tmp_path / iid / "report.md").read_text(encoding="utf-8")


# ---- F2: the model unavailable and nothing the rules table can fix: tell a person ------------------------------
def quiet_world(ops):
    """A fault no rule matches while customers are fine: every fix of the alert's runbook ruled out on evidence."""
    ops.check_rules["switch_back"] = [chk("deploy_in_window", "not_met", "no deploy in the ledger", "platform ledger")]
    ops.check_rules["set_flag:degraded_mode=on"] = [chk("dependency_failing", "not_met", "payments probe failed 0 of 3",
                                                        "probe")]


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
    assert "found no fix it can make" in need and "customers are inside the SLO" in need
    assert r["cause"] == {"fault_class": "false_alarm", "target": "shop"}  # the structured cause unchanged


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
    script.brain += [_hand_over_citing(ops, 0.95, "all=0.95")]  # then every call gets a 500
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
    script.brain += [_hand_over_citing(ops, 0.95, "all=0.95"),
                     message(use("query_metric", query="client_success_ratio", color="all"))]
    iid = await one_incident(m, ops, "a")
    [t] = took_over(m, iid)
    assert t != "RULES" and report_of(tmp_path, iid)["outcome"] == rep.HANDOVER


async def test_a_re_ask_answered_with_a_fix_sent_back_then_a_failure_goes_to_the_rules_table(tmp_path):
    # P9: the re-ask is answered with a fix (degraded mode, met by then); it is sent back for its basis and the next
    # model call fails. The model was reached, so the rules table takes over and runs the fix its checks meet.
    script = Script()
    clock, ops, m = live(tmp_path, script, holding_max_s=10)
    _quiet_rules(ops)
    calls = iter(range(100))
    met = [chk("dependency_failing", "met", "payments probe failed 3 of 3", "probe")]
    not_met = [chk("dependency_failing", "not_met", "payments probe failed 0 of 3", "probe")]
    ops.check_rules["set_flag:degraded_mode=on"] = lambda: not_met if next(calls) == 0 else met
    script.brain += [_hand_over_citing(ops, 0.95, "all=0.95"),
                     message(propose("ACT", "set_flag:degraded_mode=on", "Payments now fails its probe."))]
    iid = await one_incident(m, ops, "a")
    assert len(mirror_signals(m, iid)) == 1
    assert [b["result"] for b in kinds_of(m, iid, "basis_check")] == [rep.BASIS_SENT_BACK]
    assert took_over(m, iid) == ["RULES"]
    assert not any("the model handed over" in str(d.get("reason")) for d in kinds_of(m, iid, "decision"))
    assert ops.ran() == ["set_flag:degraded_mode=on"]


async def test_a_sibling_that_joins_after_a_second_hand_over_then_a_failure_goes_to_the_rules_table(tmp_path):
    # P8: the re-ask is answered with a second hand-over; while it settles, ShopMemoryHigh joins with a restart met,
    # and the model call on the joined alerts fails. The rules table takes over and runs the restart.
    script = Script()
    clock, ops, m = live(tmp_path, script)
    _quiet_rules(ops)
    ops.check_rules["restart_service:shop-green"] = [chk("memory_high", "met", "shop-green memory at 91% of its limit")]
    ops.metrics[("memory_ratio", "green")] = 0.91
    ops.on_run["restart_service:shop-green"] = lambda p: ops.metrics.update({("memory_ratio", "green"): 0.2})
    script.brain += [_hand_over_citing(ops, 0.95, "all=0.95"),
                     message(propose("HANDOVER", reason="Still a person: something else may be wrong."))]
    state = ops.state

    async def joins_on_first_poll():
        if not any(a["alertname"] == "ShopMemoryHigh" for i in m.incidents.values() for a in i.alerts):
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
    ops.metrics[("client_success_ratio", None)] = 0.95

    def build(body):
        succ = eid(body, "metrics", "client_success_ratio")
        ops.metrics[("client_success_ratio", None)] = 1.0
        return [hyp("H1", "Customer success is below target.", "ONE SOURCE", [cite(succ, "all=0.95")]),
                hyp("H2", "Customers are being hurt.", "INFERRED", [], rests_on=["H1"]),
                propose("HANDOVER", reason="Customers hurt; a person should look.", based_on=["H2"])]
    script.brain += [turn(build), message(propose("NO_ACTION", reason="On the fresh reading customers are fine."))]
    iid = await one_incident(m, ops, "a")
    [sig] = mirror_signals(m, iid)
    assert "client success 0.950" in sig
    assert report_of(tmp_path, iid)["outcome"] == rep.NO_ACTION and ops.pages == []


async def test_a_cited_checkout_p95_outside_the_slo_that_has_recovered_is_re_asked(tmp_path):
    # P4 shape: success stays at 1.0; only the cited p95 (1.4 s) was outside the SLO, and it is 0.2 s now.
    script = Script()
    clock, ops, m = live(tmp_path, script)
    _quiet_rules(ops)
    ops.metrics[("client_checkout_p95_s", None)] = 1.4

    def build(body):
        p95 = eid(body, "metrics", "client_checkout_p95_s")
        ops.metrics[("client_checkout_p95_s", None)] = 0.2
        return [propose("HANDOVER", reason="Checkout is slow; a person should look.", cits=[cite(p95, "all=1.4")])]
    script.brain += [turn(build), message(propose("NO_ACTION", reason="Checkout is fast again."))]
    iid = await one_incident(m, ops, "a")
    [sig] = mirror_signals(m, iid)
    assert "checkout p95 1.40 s" in sig and "checkout p95 0.20 s" in sig


async def test_a_quote_that_does_not_match_still_re_asks_on_the_item_s_own_value(tmp_path):
    # P3 shape: the cited item exists but the quote is not in it; the value comes from the item, never the quote.
    script = Script()
    clock, ops, m = live(tmp_path, script)
    _quiet_rules(ops)
    script.brain += [_hand_over_citing(ops, 0.95, "all=0.5 (a quote that is not in the item)"),
                     message(propose("NO_ACTION", reason="Fine on the fresh reading."))]
    iid = await one_incident(m, ops, "a")
    [sig] = mirror_signals(m, iid)
    assert "client success 0.950" in sig


async def test_a_hand_over_while_a_fix_could_not_be_checked_is_not_re_asked(tmp_path):
    # A check that could not run is "not checked", never "ruled out": the table does not rule every fix out.
    script = Script()
    clock, ops, m = live(tmp_path, script)
    _quiet_rules(ops)
    check = ops.check

    async def degraded_check_fails(op, params):
        if op == "set_flag" and params.get("name") == "degraded_mode":
            return OpResult(503, {"detail": "ops API busy"})
        return await check(op, params)
    ops.check = degraded_check_fails
    script.brain += [_hand_over_citing(ops, 0.95, "all=0.95")]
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
    ops.metrics[("payments_up", None)] = 0
    calls = iter(range(100))
    met = [chk("dependency_failing", "met", "payments probe failed 3 of 3", "probe")]
    not_met = [chk("dependency_failing", "not_met", "payments probe failed 0 of 3", "probe")]
    ops.check_rules["set_flag:degraded_mode=on"] = lambda: not_met if next(calls) == 0 else met

    def act(body):
        up = eid(body, "metrics", "payments_up")
        return [hyp("H1", "Payments is down.", "ONE SOURCE", [cite(up, "all=0")]),
                propose("ACT", "set_flag:degraded_mode=on", "Payments is down.", ["H1"], [cite(up, "all=0")])]
    script.brain += [_hand_over_citing(ops, 0.95, "all=0.95"), turn(act)]
    script.checker += [verdict("yes")]
    iid = await one_incident(m, ops, "a")
    assert len(mirror_signals(m, iid)) == 1 and ops.ran() == ["set_flag:degraded_mode=on"]
    assert took_over(m, iid) == ["RULES"] and kinds_of(m, iid, "verify_result")
