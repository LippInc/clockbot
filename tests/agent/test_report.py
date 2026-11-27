from clockbot.agent import report as rep


def ev(seq, type_, ts=1_800_000_000.0, **data):
    return {"seq": seq, "ts": ts + seq, "type": type_, "data": data}


def chk(name, state, detail, source):
    return {"name": name, "state": state, "detail": detail, "source": source}


def base(outcome="NO_ACTION", outcomes=(), items=None, extra=()):
    items = items if items is not None else [
        {"source": s, "title": s, "status": "ok", "trust": "TRUSTED"} for s in rep.STANDARD_SOURCES]
    evs = [ev(0, "incident_opened", alerts=[{"alertname": "ShopErrorRateHigh"}], onset_ts=1_799_999_990.0),
           ev(1, "evidence", items=items, called=[i["source"] for i in items]),
           ev(2, "decision", kind="NO_ACTION", reason="r", outcomes=list(outcomes), impact=None)]
    evs += [ev(3 + i, t, **d) for i, (t, d) in enumerate(extra)]
    evs.append(ev(len(evs), "outcome", outcome=outcome, reason="nothing to fix"))
    return evs


def outcome(op, params, state, checks):
    return {"op": op, "params": params, "state": state, "checks": checks}


def test_strength_two_kinds_confirmed_two_slices_of_one_kind_one_source():
    assert rep.strength([chk("a", "met", "", "prometheus"), chk("b", "met", "", "probe")]) == rep.CONFIRMED
    assert rep.strength([chk("a", "met", "", "prometheus"), chk("b", "met", "", "prometheus")]) == rep.ONE_SOURCE
    assert rep.strength([chk("runbook_allows", "met", "", "alertmanager+runbooks")]) == rep.UNVERIFIED


def test_ruled_out_names_value_and_source_and_not_checked_never_prints_as_ruled_out():
    r = rep.build("inc-x", base(outcomes=[
        outcome("restart_service", {"service": "shop-blue"}, "not_met",
                [chk("memory_high", "not_met", "shop-blue memory at 41% of its limit, growing 0 KB/s", "prometheus")]),
        outcome("switch_back", {}, "not_checked",
                [chk("errors_on_new_version", "not_checked", "5xx share unknown (prometheus down)", "prometheus")]),
    ]))
    assert r.ruled_out == ["restart shop-blue: ruled out, shop-blue memory at 41% of its limit, growing 0 KB/s (prometheus)"]
    assert not any("switch traffic back" in x for x in r.ruled_out)
    assert any(x.startswith("switch traffic back to the previous version: could not check") for x in r.not_checked)


def test_known_bad_failed_and_never_read_sources_are_listed_under_not_checked():
    items = [{"source": s, "title": s, "status": "ok", "trust": "TRUSTED"} for s in rep.STANDARD_SOURCES if s != "ledger"]
    items.append({"source": "metrics", "title": "client_success_ratio", "status": "failed", "error": "connection refused",
                  "trust": "TRUSTED"})
    r = rep.build("inc-x", base(items=items))
    assert "ledger: never read" in r.not_checked
    assert "metrics client_success_ratio: failed (connection refused)" in r.not_checked


def test_page_shapes():
    clean = rep.build("inc-x", base(outcome="RESOLVED", extra=[("op_result", {"op": "switch_back", "params": {}, "status": "done"})]))
    assert clean.page_kind is None
    hand = rep.build("inc-x", base(outcome="HANDOVER"))
    assert hand.page_kind == "your_turn" and hand.page_lines()[1].startswith(rep.NEED_TURN)
    assert hand.page_lines()[-1] == rep.SIGNATURE
    hold = rep.build("inc-x", base(outcome="HOLDING", extra=[("op_result", {"op": "set_flag", "params": {
        "name": "degraded_mode", "value": "on"}, "status": "done"})]))
    assert hold.page_kind == "fyi" and hold.page_lines()[1] == rep.NEED_NOTHING
    killed = rep.build("inc-x", base(outcome="KILLED"))
    assert killed.page_kind == "your_turn" and "kill" in killed.page_lines()[0]


def test_times_come_from_the_audit_clock():
    r = rep.build("inc-x", base(outcome="RESOLVED", extra=[
        ("op_result", {"op": "switch_back", "params": {}, "status": "done"}),
        ("verify_result", {"status": "RECOVERED", "reason": "ok", "last": {"reads": []}})]))
    assert r.times["opened"] == rep.clock_time(1_800_000_000.0)
    assert r.times["alert to recovered"] == "14 s"


def test_a_fix_held_back_by_a_limit_is_never_printed_as_ruled_out():
    r = rep.build("inc-x", base(outcomes=[
        outcome("restart_service", {"service": "shop-blue"}, "gated",
                [chk("memory_high", "met", "memory 91%", "prometheus"),
                 chk("budget", "not_met", "2 of 2 restart_service on shop-blue in the last 60 min", "ops job log")]),
    ]))
    assert r.ruled_out == []
    assert r.held_back == ["restart shop-blue: not run; the evidence supports it, but 2 of 2 restart_service on "
                           "shop-blue in the last 60 min"]


def test_a_fix_that_ran_later_is_not_also_ruled_out():
    evs = base(outcome="RESOLVED", outcomes=[
        outcome("compress_logs", {"service": "shop-green"}, "not_met",
                [chk("rotated_files_present", "not_met", "0 rotated files", "disk")])],
        extra=[("op_result", {"op": "compress_logs", "params": {"service": "shop-green"}, "status": "done"})])
    assert rep.build("inc-x", evs).ruled_out == []


def test_a_recovery_read_with_no_data_is_unverified():
    r = rep.build("inc-x", base(outcome="HANDOVER", extra=[("verify_result", {
        "status": "UNKNOWN", "reason": "no data", "last": {"reads": [{"query": "client_success_ratio", "value": None},
                                                                    {"query": "active_liveness", "value": None}]}})]))
    assert any(f.startswith("[UNVERIFIED] recovery check") for f in r.findings)


def test_a_page_flooded_with_model_rule_outs_and_findings_still_fits_and_keeps_not_checked_model_and_signature():
    hyps = [("hypothesis", {"id": f"R{i}", "text": f"cause {i} is ruled out", "label": "NOT CHECKED", "ruled_out": True,
                            "citations": []}) for i in range(75)]
    hyps += [("hypothesis", {"id": f"H{i}", "text": f"finding {i}", "label": "UNVERIFIED", "ruled_out": False,
                             "citations": [{"eid": "E3", "quote": "x", "found": True, "trust": "UNTRUSTED"}]})
             for i in range(60)]
    calls = [("model_call", {"cost_usd": 0.01, "model_returned": "claude-haiku-5-5", "model_matches": True})]
    r = rep.build("inc-x", base(outcome="HANDOVER", extra=hyps + calls))
    lines = r.page_lines()
    assert len(lines) <= 80 and lines[-1] == rep.SIGNATURE  # the page client sends 80 lines
    assert "Not checked:" in lines and "Model:" in lines and any(ln.startswith("- model cost") for ln in lines)
    assert sum(1 for ln in lines if ln.startswith("- finding ")) <= 10
    assert any(ln.endswith("more in the report") for ln in lines[lines.index("Not checked:"):])
    assert len(r.findings) == 60 and len(r.not_checked) == 75  # the report itself keeps them all


def test_a_page_that_fits_is_unchanged_by_the_page_limit():
    r = rep.build("inc-x", base(outcome="HANDOVER", items=[]))
    assert r.page_lines() == ([f"{r.title}: {r.state_now}", r.need, "Not checked:"]
                              + [f"- {n}" for n in r.not_checked] + [rep.SIGNATURE])
