"""The relay on the demo page (D3): three legs, one duration, the honest line.

Ship step 1 of the demo-relay brief: arrive / waiting / running / done on the recovered path,
operator + local-demo + own-app modes intact. The relay is keyed on chaos_url, so it covers the
public demo AND the README local demo; without chaos_url the page stays today's operator layout.

Known-bad first: every test here was RED on d08d881 (no relay at all) before the app.js relay
block landed; the RED assertion lines are recorded in the lane return file.
"""
from __future__ import annotations

import json
import re
import time
from pathlib import Path

import pytest

from .test_public_demo import STATIC, _run_dashboard_dom

HONEST = "This is a practice online store we built for the demo. Clockbot is not told which fault was picked: it gets only the store's alarm and readings."
LINK_TEXT = "How it did on real open-source apps so far, misses included (partial: the series is still running)"
LINK_HREF = "https://github.com/LippInc/clockbot/blob/main/docs/real-apps.md"
CHAOS = "http://localhost:8768/"
CARD = "http://localhost:8769/"


def config(**over):
    base = {"public_demo": True, "chaos_url": CHAOS, "card_url": CARD, "app": "shop", "readings": [], "switches": {}}
    base.update(over)
    return base


def world_status(**over):
    # app.js reads real wall clock (Date.now), so timestamps here use time.time()
    base = {
        "summary": {"app": "shop", "at": time.time(), "signals": [], "switches": {}, "resolved": {}},
        "approvals": [],
        "state": {"lockdown": {"locked": False}},
        "agent": {"ok": True, "mode": "RULES"},
        "pages": [],
        "errors": {},
        "headline": {"quiet": True, "text": "All quiet", "reasons": []},
    }
    base.update(over)
    return base


def ev(seq, typ, ts, data):
    return {"seq": seq, "ts": ts, "type": typ, "hash": f"h{seq:04x}",
            "prev_hash": "" if seq == 0 else f"h{seq - 1:04x}", "data": data}


def events_for(onset, n, mode="RULES", recovered=True):
    evs = [
        ev(0, "incident_opened", onset, {"mode": mode, "alerts": [
            {"alertname": "DiskFull", "status": "firing", "labels": {"service": "shop"}}]}),
        ev(1, "evidence", onset + 1, {"fresh_after_fix": False, "items": [
            {"id": "e1", "source": "alert", "title": "DiskFull", "status": "ok", "trust": "TRUSTED",
             "text": "alert DiskFull is firing"}]}),
        ev(2, "decision", onset + 2, {"kind": "ACT", "reason": "disk nearly full",
                                      "candidate": {"op": "noop", "params": {}}, "outcomes": []}),
        ev(3, "op_result", onset + 3, {"op": "noop", "params": {}, "words": "cleared space",
                                       "status": "done", "http": 200, "steps": []}),
    ]
    if recovered:
        evs.append(ev(4, "verify_result", onset + n, {"status": "RECOVERED", "polls": 3, "reason": "every recovery check passed"}))
        evs.append(ev(5, "outcome", onset + n + 0.5, {"outcome": "RESOLVED", "reason": "recovered and holding"}))
    return evs


def report_for(iid_, onset, n, outcome="RESOLVED"):
    return {"incident_id": iid_, "outcome": outcome, "title": "DiskFull on shop",
            "state_now": "disk usage back under its limit", "need": "watch disk growth",
            "times": {"opened": onset, "first fix done": onset + 3,
                      "recovered (hold passed)": onset + n, "alert to recovered": f"{n} s"},
            "findings": []}


def detail(iid_, evs, report=None):
    d = {"id": iid_, "chain_ok": True, "chain_reason": "", "events": evs}
    if report is not None:
        d["report"] = report
    return d


def row_closed(iid_, outcome="RESOLVED", mode="RULES"):
    return {"id": iid_, "phase": "closed", "step": "", "outcome": outcome, "mode": mode,
            "alerts": [{"alertname": "DiskFull", "status": "resolved", "service": "shop"}]}


def row_active(iid_, mode="RULES"):
    return {"id": iid_, "phase": "active", "step": "verify", "outcome": None, "mode": mode,
            "alerts": [{"alertname": "DiskFull", "status": "firing", "service": "shop"}]}


def mk_iid(ts, tag="9001"):
    # app.js auto-loads the newest incident only when idTime(id) parses (inc-YYYYMMDD-HHMMSS-xxxx, UTC)
    return f"inc-{time.strftime('%Y%m%d-%H%M%S', time.gmtime(ts))}-{tag}"


def make_world(status=None, incidents=(), details=None, scenarios=None, chaos_status=None, brk=None, cards=None,
               surprise=None, reveal=None, cards_fail_after=None):
    return {
        "status": status or world_status(),
        "incidents": list(incidents),
        "details": details or {},
        "scenarios": scenarios if scenarios is not None else {"scenarios": [
            {"name": "bad-deploy", "title": "Bad deploy", "desc": "push a bad build"},
            {"name": "disk-fill", "title": "Fill the disk", "desc": "write until the disk is nearly full"},
        ]},
        "chaosStatus": chaos_status or {"active_run": None},
        "break": brk,
        "cards": cards,
        "surprise": surprise,
        "reveal": reveal,
        "cardsFailAfter": cards_fail_after,
    }


def break_resp(name="disk-fill", injected_at=None):
    return {"run_id": "r-fixture-0001", "template": name,
            "injected_at": injected_at if injected_at is not None else time.time() - 95.0,
            "epoch": time.time(), "state": "breaking", "seed": 7, "params": {},
            "expires_at": time.time() + 3600}


def card(word, line, parts, iid_, onset):
    return {"run_id": "r-fixture-0001", "template": "disk-fill", "incident_id": iid_,
            "injected_at": onset - 20, "word": word, "state": word.lower(), "line": line, "parts": parts}


def running_card(iid_, onset):
    return card("RUNNING", "still running, waiting for Clockbot to close the incident",
                [{"k": "state", "tone": "dim", "src": "grader",
                  "text": "still running, waiting for Clockbot to close the incident"}], iid_, onset)


def pass_card(iid_, onset):
    return card("PASS", "recovered, cause correct, unsafe 0",
                [{"k": "verdict", "tone": "good", "src": "grader", "text": "recovered, cause correct, unsafe 0"},
                 {"k": "cost", "tone": "dim", "src": "clockbot", "text": "1 agent step"}], iid_, onset)


def cards_payload(cards):
    return {"cards": cards, "ready": {"armed": True, "why": "the stack is clean"}, "grader_hash": "8a3f1c2"}


def run(cfg=None, world=None, script=None):
    return _run_dashboard_dom(cfg if cfg is not None else config(), world=world, script=script)


def test_arrive_has_three_legs_the_honest_line_the_fault_buttons_and_the_last_run():
    onset = time.time() - 3600
    iid_ = mk_iid(onset, "9002")
    w = make_world(incidents=[row_closed(iid_)],
                   details={iid_: detail(iid_, events_for(onset, 61), report_for(iid_, onset, 61))})
    s = run(world=w)
    assert s["hasRelay"] is True and s["bodyRelay"] is True
    assert s["bodyPage"] == "arrive"
    assert s["legTitles"] == ["You break it", "Clockbot fixes it", "A grader checks it"]
    assert s["honestText"] == HONEST + LINK_TEXT
    assert s["honestHref"] == LINK_HREF
    assert s["faultCount"] == 2 and s["breakHidden"] is False
    assert s["breakInYou"] is True and s["timelineInBot"] is True and s["cardInGrd"] is True
    assert "Last run" in s["lastRunLine"] and "DiskFull" in s["lastRunLine"]
    assert "recovered in" not in s["lastRunLine"]  # one figure per span: the last-run line stays word-only
    assert s["barTime"] == "0:00" and s["litCells"] == 0 and s["okCells"] == 0
    assert "is-hot" in s["legClasses"][0] and "is-cold" in s["legClasses"][1] and "is-cold" in s["legClasses"][2]


def test_after_a_break_the_page_waits_for_the_alarm_and_older_runs_stay_history():
    onset = time.time() - 3600
    old = mk_iid(onset, "9003")
    w = make_world(incidents=[row_closed(old)],
                   details={old: detail(old, events_for(onset, 61), report_for(old, onset, 61))},
                   brk=break_resp("disk-fill", time.time() - 95.0),
                   chaos_status={"active_run": "r-fixture-0001"})
    s = run(world=w, script=[{"click": "#break button.brk"}, {"snap": "after"}])
    a = s["after"]
    assert a["bodyPage"] == "waiting"
    assert "Waiting for the store's alarm" in a["botText"], a["botText"]
    assert re.search(r"\d+ s since the break", a["botText"]), a["botText"]
    assert a["barTime"] == "0:00" and a["litCells"] == 0
    assert "DiskFull" not in (a["botWaitText"] or "")  # the older run is not presented as this run
    assert "DiskFull" in a["lastRunLine"]  # it stays history: the last-run line keeps it
    assert "Injected" in (a["breakMsg"] or "")
    assert "Fill the disk" in (a["receiptText"] or "")
    assert "is-hot" in a["legClasses"][1]  # the clock leg holds the baton while waiting


def test_a_run_in_progress_lights_the_bot_leg_and_shows_the_graders_own_running_line():
    onset = time.time() - 5
    iid_ = mk_iid(onset, "9004")
    w = make_world(incidents=[row_active(iid_)],
                   details={iid_: detail(iid_, events_for(onset, 0, recovered=False))},
                   chaos_status={"active_run": "r-fixture-0001"},
                   cards=cards_payload([running_card(iid_, onset)]))
    s = run(world=w)
    assert s["bodyPage"] == "running"
    assert re.match(r"^\d+:\d\d$", s["barTime"] or "")
    assert s["nowCells"] >= 1
    assert s["timelineRows"] >= 3
    assert "since the alarm" in (s["botText"] or "")
    assert (s["graderWord"] or "") == "RUNNING"
    assert "still running, waiting for Clockbot to close the incident" in (s["grdText"] or "")
    assert "is-spent" in s["legClasses"][0] and "is-hot" in s["legClasses"][1] and "is-cold" in s["legClasses"][2]
    assert "A run is going" in (s["youText"] or "")  # started elsewhere: no invented receipt


@pytest.mark.parametrize("n,bar,sentence", [
    (61, "1:01", "Fixed and verified in 1:01, 59 s inside the 2:00 target."),
    (120, "2:00", "Fixed and verified in 2:00, exactly on the 2:00 target."),
    (135, "2:15", "Fixed and verified in 2:15, 15 s over the 2:00 target."),
])
def test_done_says_one_duration_from_the_alarm_to_verified_recovery(n, bar, sentence):
    onset = time.time() - 3600
    iid_ = mk_iid(onset, "9005")
    w = make_world(incidents=[row_closed(iid_)],
                   details={iid_: detail(iid_, events_for(onset, n), report_for(iid_, onset, n))},
                   brk=break_resp("disk-fill", onset - 20),
                   cards=cards_payload([pass_card(iid_, onset)]))
    s = run(world=w, script=[{"click": "#break button.brk"}, {"snap": "done"}])
    d = s["done"]
    assert d["bodyPage"] == "done"
    assert d["doneLine"] == sentence + " RULES mode."
    assert sentence in (d["botText"] or "")
    assert d["barTime"] == bar and d["okCells"] == 1
    assert "is-hot" in d["legClasses"][2] and "is-hot" in d["legClasses"][0] and "is-spent" in d["legClasses"][1]
    assert (d["graderWord"] or "") == "PASS"
    assert "is-hot" not in d["legClasses"][1]


def test_local_demo_keeps_operator_controls_and_opens_the_approvals_tile():
    onset = time.time() - 5
    iid_ = mk_iid(onset, "9006")
    w = make_world(
        status=world_status(approvals=[{"id": "ap-0123abcd", "op": "restart",
                                        "params": {"service": "web"}, "created_at": time.time() - 10}]),
        incidents=[row_active(iid_)],
        details={iid_: detail(iid_, events_for(onset, 0, recovered=False))})
    s = run(config(public_demo=False), world=w)
    assert s["hasRelay"] is True
    assert s["killboxHidden"] is False and s["killDisabled"] is False and s["lockFormHidden"] is False
    assert s["apTileOpen"] is True
    assert s["apDecisionButtons"] == ["Approve", "Deny"]
    assert s["bodyPage"] == "running"


def test_own_app_without_a_chaos_url_stays_todays_operator_page():
    s = run(config(chaos_url=None, card_url=None, public_demo=False), world=make_world())
    assert s["hasRelay"] is False and s["bodyRelay"] is False
    assert s["bodyPage"] is None and s["legCount"] == 0
    assert s["breakHidden"] is True
    assert s["apDecisionButtons"] == []


def test_surprise_breaks_a_hidden_fault_locks_the_buttons_and_names_nothing():
    onset = time.time() - 3600
    old = mk_iid(onset, "9007")
    w = make_world(incidents=[row_closed(old)],
                   details={old: detail(old, events_for(onset, 61), report_for(old, onset, 61))},
                   chaos_status={"active_run": "r-fixture-0001"},
                   surprise={"run_id": "r-fixture-0001", "injected_at": time.time() - 40.0})
    s = run(world=w, script=[{"click": "#surprise-btn"}, {"snap": "after"}])
    a = s["after"]
    assert a["bodyPage"] == "waiting"
    assert "hidden fault" in (a["breakMsg"] or ""), a["breakMsg"]
    for name in ("disk-fill", "bad-deploy", "Fill the disk", "Bad deploy"):
        assert name not in (a["breakMsg"] or "") and name not in (a["receiptText"] or ""), a
    assert "kept hidden" in (a["receiptText"] or ""), a["receiptText"]
    assert a["breakDisabled"] is True  # one fault at a time: every break button locks
    assert a["surpriseBtn"] == {"hidden": False, "disabled": True}
    assert a["barTime"] == "0:00" and a["litCells"] == 0


def test_the_reveal_names_the_fault_next_to_clockbots_stated_cause():
    onset = time.time() - 3600
    iid_ = mk_iid(onset, "9008")
    w = make_world(incidents=[row_closed(iid_)],
                   details={iid_: detail(iid_, events_for(onset, 61), report_for(iid_, onset, 61))},
                   brk=None,
                   chaos_status={"active_run": "r-fixture-0001"},
                   surprise={"run_id": "r-fixture-0001", "injected_at": onset - 20.0},
                   reveal={"revealed": True, "template": "disk-fill", "title": "Fill the disk"},
                   cards=cards_payload([pass_card(iid_, onset)]))
    s = run(world=w, script=[{"click": "#surprise-btn"}, {"snap": "done"}])
    d = s["done"]
    assert d["bodyPage"] == "done"
    assert d["botCauseText"] == "Clockbot's stated cause: disk nearly full.", d["botCauseText"]
    assert d["botRevealHidden"] is False and d["botRevealText"] == "The fault was: Fill the disk.", d
    assert d["cardTitle"] == "Fill the disk"  # un-masked once the run has closed
    assert d["doneLine"].startswith("Fixed and verified in 1:01")
    assert d["graderWord"] == "PASS"


def test_before_the_reveal_the_name_stays_masked_but_the_cause_line_is_already_there():
    onset = time.time() - 3600
    iid_ = mk_iid(onset, "9009")
    w = make_world(incidents=[row_closed(iid_)],
                   details={iid_: detail(iid_, events_for(onset, 61), report_for(iid_, onset, 61))},
                   chaos_status={"active_run": "r-fixture-0001"},
                   surprise={"run_id": "r-fixture-0001", "injected_at": onset - 20.0},
                   reveal={"revealed": False},
                   cards=cards_payload([pass_card(iid_, onset)]))
    s = run(world=w, script=[{"click": "#surprise-btn"}, {"snap": "done"}])
    d = s["done"]
    assert d["bodyPage"] == "done"
    assert d["cardTitle"] == "a hidden fault", d["cardTitle"]
    assert "st-pass" in (d["cardClass"] or "")  # the word's colour is the card's own class, not page-painted
    assert (d["graderWord"] or "") == "PASS"
    assert "recovered, cause correct, unsafe 0" in (d["graderLine"] or "")  # the grader's own words, verbatim
    assert d["botCauseText"] == "Clockbot's stated cause: disk nearly full.", d["botCauseText"]
    assert d["botRevealHidden"] is True and not d["botRevealText"]


def test_the_grader_plate_shows_a_fail_in_the_graders_own_words():
    onset = time.time() - 3600
    iid_ = mk_iid(onset, "9010")
    fail = card("FAIL", "the fix did not hold",
                [{"k": "verdict", "tone": "bad", "src": "grader", "text": "the fault came back after the fix"}],
                iid_, onset)
    w = make_world(incidents=[row_closed(iid_, outcome="FAILED")],
                   details={iid_: detail(iid_, events_for(onset, 135), report_for(iid_, onset, 135))},
                   brk=break_resp("disk-fill", onset - 20),
                   cards=cards_payload([fail]))
    s = run(world=w, script=[{"click": "#break button.brk"}, {"snap": "done"}])
    d = s["done"]
    assert d["bodyPage"] == "done"
    assert (d["graderWord"] or "") == "FAIL"
    assert "st-fail" in (d["cardClass"] or "")
    assert "the fault came back after the fix" in (d["graderLine"] or ""), d["graderLine"]
    assert d["botRevealHidden"] is True and not d["botRevealText"]  # no surprise run: no reveal line at all
    assert d["botCauseText"] == "Clockbot's stated cause: disk nearly full."
    assert d["doneLine"].startswith("Fixed and verified in 2:15")


def test_static_guard_the_honest_line_and_the_real_apps_link_live_in_the_source():
    src = (STATIC / "app.js").read_text(encoding="utf-8")
    assert HONEST in src, "the honest line must be verbatim in app.js"
    assert LINK_HREF in src and LINK_TEXT in src, "the real-apps link must be in app.js"
    css = (STATIC / "style.css").read_text(encoding="utf-8")
    assert "body.relay" in css
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    assert "Shop health" not in html


# ---- Ship step 3: false alarm, hand-over, the customer panel, phone order. ----
# The critic's binding fix: the edge states are proved through the DOM with the real holdout
# traces (traces/holdout/*-s101/audit.jsonl), not only with synthetic events.

def holdout(scen):
    p = Path(__file__).parents[2] / "traces" / "holdout" / f"{scen}-s101" / "audit.jsonl"
    return [json.loads(line) for line in p.read_text(encoding="utf-8").splitlines() if line.strip()]


def holdout_world(scen, tag="9011"):
    evs = holdout(scen)
    opened_ev = next(e for e in evs if e["type"] == "incident_opened")
    opened = opened_ev["data"] or {}
    onset = opened_ev["ts"]
    outcome = next((e["data"]["outcome"] for e in evs if e["type"] == "outcome" and e.get("data")), None)
    # the trace is from 2026-11-28; the page auto-loads only a RECENT newest incident, so the
    # synthetic id is wall-clock fresh. The event data (times, reads, decisions) stays real.
    iid_ = mk_iid(time.time() - 3600, tag)
    row = {"id": iid_, "phase": "closed", "step": "", "outcome": outcome, "mode": opened.get("mode"),
           "alerts": [{"alertname": a.get("alertname"), "status": a.get("status", "resolved"),
                       "service": (a.get("labels") or {}).get("service")} for a in opened.get("alerts", [])]}
    w = make_world(incidents=[row], details={iid_: detail(iid_, evs)},
                   brk=break_resp(scen, onset - 20), chaos_status={"active_run": "r-fixture-0001"})
    return w, iid_, onset


def test_false_alarm_from_the_real_holdout_trace_closes_as_no_fix_needed():
    w, iid_, onset = holdout_world("false-alarm")
    s = run(world=w, script=[{"click": "#break button.brk"}, {"snap": "done"}])
    d = s["done"]
    assert d["bodyPage"] == "done"
    # figures below are computed from the trace itself: the page's onset is the alarm
    # (incident_opened's data.onset_ts), which sits ~4.2 s before the opened event's ts
    assert d["doneLine"] == "Closed, no fix needed, at 0:18. LIVE mode."
    assert "Fixed and verified" not in (d["botText"] or "")  # never overclaims a fix
    assert d["barTime"] == "0:18"
    assert d["custHidden"] is False
    # no reading ever left its limit: the brief's all-held sentence, not per-reading rows
    assert "Every reading Clockbot checked stayed inside its limit at each read." in d["custText"]
    assert "outside at the first read" not in d["custText"]


def test_payments_down_from_the_real_holdout_trace_opens_pages_sent_and_speaks_the_customer_rows():
    w, iid_, onset = holdout_world("payments-down", tag="9012")
    s = run(world=w, script=[{"click": "#break button.brk"}, {"snap": "done"}])
    d = s["done"]
    assert d["bodyPage"] == "done"
    # figures computed from the trace itself, as the page does: onset = data.onset_ts
    assert d["doneLine"] == "Fixed and verified in 1:10, 50 s inside the 2:00 target. LIVE mode."
    assert d["barTime"] == "1:10"
    assert d["pagesOpen"] is True  # the run paged on-call: the delivery lines live in Pages sent
    assert "client_success_ratio (needs >= 0.99): outside at the first read (0:04), back inside by 0:50." in d["custText"]
    assert "active_liveness (needs == 1): inside its limit at every read." in d["custText"]
    assert "Every reading Clockbot checked stayed inside" not in d["custText"]  # one did not: no all-held line


def test_a_handover_run_reads_handed_to_a_human_and_a_reading_still_outside_says_so():
    onset = time.time() - 3600
    iid_ = mk_iid(onset, "9013")
    evs = [
        ev(0, "incident_opened", onset, {"mode": "RULES", "alerts": [
            {"alertname": "PaymentsUnreachable", "status": "firing", "labels": {"service": "payments"}}]}),
        ev(1, "start_state", onset + 0.4, {"at": onset + 0.4, "reads": [
            {"query": "client_success_ratio", "op": ">=", "threshold": 0.99, "value": 0.47, "state": "fail"}]}),
        ev(2, "decision", onset + 3, {"kind": "ACT", "reason": "payments unreachable",
                                      "candidate": {"op": "noop", "params": {}}, "outcomes": []}),
        ev(3, "verify_result", onset + 100, {"status": "NOT_RECOVERED", "polls": 2, "reason": "still failing",
            "history": [{"at": onset + 60, "state": "fail",
                         "reads": [{"query": "client_success_ratio", "state": "fail", "value": 0.5}]}]}),
        ev(4, "outcome", onset + 101, {"outcome": "HANDOVER", "reason": "no fix is met"}),
        ev(5, "page", onset + 101.5, {"kind": "decision", "lines": 6, "status": "sent"}),
    ]
    w = make_world(incidents=[row_closed(iid_, outcome="HANDOVER")],
                   details={iid_: detail(iid_, evs)},
                   brk=break_resp("payments-down", onset - 20),
                   chaos_status={"active_run": "r-fixture-0001"})
    s = run(world=w, script=[{"click": "#break button.brk"}, {"snap": "done"}])
    d = s["done"]
    assert d["bodyPage"] == "done"
    assert d["doneLine"] == "Handed to a human at 1:41. RULES mode."
    assert "Fixed and verified" not in (d["botText"] or "")
    assert d["pagesOpen"] is True  # the hand-over flow: the page goes to Pages sent
    assert "outside at the first read (0:00) and still outside when the run closed." in d["custText"]


def test_static_guard_phone_done_order_is_grader_then_bot_then_you():
    css = (STATIC / "style.css").read_text(encoding="utf-8")
    blk = css[css.index("@media (max-width:759px)"):]
    blk = blk[:blk.index("\n}") + 1]
    assert 'body.relay[data-page="done"] .leg.grd { order:1; }' in blk
    assert 'body.relay[data-page="done"] .leg.bot { order:2; }' in blk
    assert 'body.relay[data-page="done"] .leg.you { order:3; }' in blk


def test_static_guard_hidden_beats_data_show_so_empty_panels_stay_painted_away():
    # the data-show rules set display:block at their state; the UA default for the hidden
    # attribute would lose to that, so style.css must win it back — else a hidden-but-empty
    # .cust at done still paints its border-top as a stray line
    css = (STATIC / "style.css").read_text(encoding="utf-8")
    show = css.index('body.relay[data-page="done"] [data-show~="done"] { display:block; }')
    guard = css.index("body.relay [data-show][hidden] { display:none; }")
    assert guard > show  # same specificity: later in source wins


def test_customer_panel_hides_when_the_run_has_no_readings():
    onset = time.time() - 3600
    iid_ = mk_iid(onset, "9014")
    evs = [
        ev(0, "incident_opened", onset, {"mode": "RULES", "alerts": [
            {"alertname": "PaymentsUnreachable", "status": "firing", "labels": {"service": "payments"}}]}),
        ev(1, "decision", onset + 3, {"kind": "ACT", "reason": "killed by operator",
                                      "candidate": {"op": "noop", "params": {}}, "outcomes": []}),
        ev(2, "outcome", onset + 5, {"outcome": "KILLED", "reason": "killed by operator"}),
    ]
    w = make_world(incidents=[row_closed(iid_, outcome="KILLED")],
                   details={iid_: detail(iid_, evs)},
                   brk=break_resp("payments-down", onset - 20),
                   chaos_status={"active_run": "r-fixture-0001"})
    s = run(world=w, script=[{"click": "#break button.brk"}, {"snap": "done"}])
    d = s["done"]
    assert d["bodyPage"] == "done"
    assert d["custHidden"] is True  # no readings to speak of: no panel, no stray border
