from clockbot.agent import report as rep

from .c_rig import sandbox_profile, view_of

VIEW = view_of(sandbox_profile())   # the report reads words, readings and holding pairs from the app view
SOURCES = ("alerts", "readings", "oplog", "logs", "runbook")


def ev(seq, type_, ts=1_800_000_000.0, **data):
    return {"seq": seq, "ts": ts + seq, "type": type_, "data": data}


def chk(name, state, detail, source, kind=None):
    return {"name": name, "state": state, "detail": detail, "source": source, "source_kind": kind}


def base(outcome="NO_ACTION", outcomes=(), items=None, extra=()):
    items = items if items is not None else [
        {"source": s, "title": s, "status": "ok", "trust": "TRUSTED"} for s in SOURCES]
    evs = [ev(0, "incident_opened", alerts=[{"alertname": "ShopErrorRateHigh", "service": "shop"}], onset_ts=1_799_999_990.0),
           ev(1, "evidence", items=items, called=[i["source"] for i in items]),
           ev(2, "decision", kind="NO_ACTION", reason="r", outcomes=list(outcomes), impact=None)]
    evs += [ev(3 + i, t, **d) for i, (t, d) in enumerate(extra)]
    evs.append(ev(len(evs), "outcome", outcome=outcome, reason="nothing to fix"))
    return evs


def outcome(op, params, state, checks):
    return {"op": op, "params": params, "state": state, "checks": checks}


def test_strength_two_kinds_confirmed_two_slices_of_one_kind_one_source():
    assert rep.strength([chk("a", "met", "", "readings", "promql"), chk("b", "met", "", "readings", "probe")]) == rep.CONFIRMED
    assert rep.strength([chk("a", "met", "", "readings", "promql"), chk("b", "met", "", "readings", "promql")]) == rep.ONE_SOURCE
    assert rep.strength([chk("a", "met", "", "readings"), chk("b", "met", "", "driver")]) == rep.ONE_SOURCE  # no kind said
    assert rep.strength([chk("runbook_allows", "met", "", "alertmanager+runbooks")]) == rep.UNVERIFIED


def test_ruled_out_names_value_and_source_and_not_checked_never_prints_as_ruled_out():
    r = rep.build("inc-x", base(outcomes=[
        outcome("restart_service", {"service": "shop-blue"}, "not_met",
                [chk("memory_high", "not_met", "shop-blue memory at 41% of its limit, growing 0 KB/s", "readings", "promql")]),
        outcome("switch_back", {}, "not_checked",
                [chk("errors_on_new_version", "not_checked", "5xx share unknown (prometheus down)", "readings")]),
    ]), view=VIEW)
    assert r.ruled_out == ["restart shop-blue: ruled out, shop-blue memory at 41% of its limit, growing 0 KB/s (promql)"]
    words = VIEW.words("switch_back", {})   # whatever the setup file (or the fallback) says for that action
    assert not any(x.startswith(words) for x in r.ruled_out)
    assert any(x.startswith(f"{words}: could not check") for x in r.not_checked)


def test_known_bad_a_source_that_failed_is_listed_and_a_source_never_asked_for_is_not():
    """Only what the bundle read and could not get is "not checked": a source this app has no use for is no gap."""
    items = [{"source": s, "title": s, "status": "ok", "trust": "TRUSTED"} for s in SOURCES if s != "oplog"]
    items.append({"source": "readings", "title": "client.success_ratio", "status": "failed", "error": "connection refused",
                  "trust": "TRUSTED"})
    r = rep.build("inc-x", base(items=items), view=VIEW)
    assert r.not_checked == ["readings client.success_ratio: failed (connection refused)"]


def test_page_shapes():
    clean = rep.build("inc-x", base(outcome="RESOLVED", extra=[("op_result", {"op": "switch_back", "params": {}, "status": "done"})]),
                      view=VIEW)
    assert clean.page_kind is None
    hand = rep.build("inc-x", base(outcome="HANDOVER"), view=VIEW)
    assert hand.page_kind == "your_turn" and hand.page_lines()[1].startswith(rep.NEED_TURN)
    assert hand.page_lines()[-1] == rep.SIGNATURE
    hold = rep.build("inc-x", base(outcome="HOLDING", extra=[("op_result", {"op": "flag_degraded_on", "params": {},
                                                                           "status": "done"})]), view=VIEW)
    assert hold.page_kind == "fyi" and hold.page_lines()[1] == rep.NEED_NOTHING
    assert "flag_degraded_off" in hold.state_now   # the way back is named
    killed = rep.build("inc-x", base(outcome="KILLED"), view=VIEW)
    assert killed.page_kind == "your_turn" and "kill" in killed.page_lines()[0]


def test_times_come_from_the_audit_clock():
    r = rep.build("inc-x", base(outcome="RESOLVED", extra=[
        ("op_result", {"op": "switch_back", "params": {}, "status": "done"}),
        ("verify_result", {"status": "RECOVERED", "reason": "ok", "last": {"reads": []}})]), view=VIEW)
    assert r.times["opened"] == rep.clock_time(1_800_000_000.0)
    assert r.times["alert to recovered"] == "14 s"


def test_a_fix_held_back_by_a_limit_is_never_printed_as_ruled_out():
    r = rep.build("inc-x", base(outcomes=[
        outcome("restart_service", {"service": "shop-blue"}, "gated",
                [chk("memory_high", "met", "memory 91%", "readings", "promql"),
                 chk("budget", "not_met", "2 of 2 restarts of shop-blue in the last 60 min", "ops job log")]),
    ]), view=VIEW)
    assert r.ruled_out == []
    assert r.held_back == ["restart shop-blue: not run; the evidence supports it, but 2 of 2 restarts of "
                           "shop-blue in the last 60 min"]


def test_a_fix_that_ran_later_is_not_also_ruled_out():
    evs = base(outcome="RESOLVED", outcomes=[
        outcome("compress_logs", {"service": "shop-green"}, "not_met",
                [chk("rotated_files_present", "not_met", "0 rotated files", "disk")])],
        extra=[("op_result", {"op": "compress_logs", "params": {"service": "shop-green"}, "status": "done"})])
    assert rep.build("inc-x", evs, view=VIEW).ruled_out == []


def test_a_recovery_read_with_no_data_is_unverified():
    r = rep.build("inc-x", base(outcome="HANDOVER", extra=[("verify_result", {
        "status": "UNKNOWN", "reason": "no data", "last": {"reads": [{"reading": "client.success_ratio", "value": None},
                                                                    {"reading": "shop-blue.up", "value": None}]}})]),
        view=VIEW)
    assert any(f.startswith("[UNVERIFIED] recovery check") for f in r.findings)


def test_a_page_flooded_with_model_rule_outs_and_findings_still_fits_and_keeps_not_checked_model_and_signature():
    hyps = [("hypothesis", {"id": f"R{i}", "text": f"cause {i} is ruled out", "label": "NOT CHECKED", "ruled_out": True,
                            "citations": []}) for i in range(75)]
    hyps += [("hypothesis", {"id": f"H{i}", "text": f"finding {i}", "label": "UNVERIFIED", "ruled_out": False,
                             "citations": [{"eid": "E3", "quote": "x", "found": True, "trust": "UNTRUSTED"}]})
             for i in range(60)]
    calls = [("model_call", {"cost_usd": 0.01, "model_returned": "claude-haiku-5-5", "model_matches": True})]
    r = rep.build("inc-x", base(outcome="HANDOVER", extra=hyps + calls), view=VIEW)
    lines = r.page_lines()
    assert len(lines) <= 80 and lines[-1] == rep.SIGNATURE  # the page client sends 80 lines
    assert "Not checked:" in lines and "Model:" in lines and any(ln.startswith("- model cost") for ln in lines)
    assert sum(1 for ln in lines if ln.startswith("- finding ")) <= 10
    assert any(ln.endswith("more in the report") for ln in lines[lines.index("Not checked:"):])
    assert len(r.findings) == 60 and len(r.not_checked) == 75  # the report itself keeps them all


def test_a_page_that_fits_is_unchanged_by_the_page_limit():
    failed = [{"source": "logs", "title": "shop-blue", "status": "failed", "error": "no answer", "trust": "UNTRUSTED"}]
    r = rep.build("inc-x", base(outcome="HANDOVER", items=failed), view=VIEW)
    assert r.not_checked == ["logs shop-blue: failed (no answer)"]
    assert r.page_lines() == ([f"{r.title}: {r.state_now}", r.need, "Not checked:"]
                              + [f"- {n}" for n in r.not_checked] + [rep.SIGNATURE])
