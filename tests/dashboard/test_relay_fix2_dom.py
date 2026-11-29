"""Fix run 2 on the demo relay: the Opus re-review of fix run 1 (demo-relay-fix1-review.md), through the DOM.

Findings in this file: N2 another visitor's later run claimed as the tab's own (and its old reveal kept), N3 a VOID card
naming the fault while its run is in flight, N4 "a hidden fault" printed next to the reveal, N6 a dead card service
locking the buttons, N7 the reveal's own-run check on its own, N13 the "unknown on unknown" cause line.
Each was RED on 372dd0c first; the failing lines are in the lane return file.
"""
from __future__ import annotations

import json
import time

from .test_public_demo import _run_dashboard_dom
from .test_relay_dom import (break_resp, card, cards_payload, config, detail, events_for, make_world, mk_iid, pass_card, report_for,
                             row_active, row_closed, run, running_card)

HIDDEN = "a hidden fault"
UNNAMED = "a fault (named when the check ends)"


# ---- N2: a tab left open must not adopt the next visitor's run -----------------------------------------------------
def test_n2_another_visitors_later_run_is_not_shown_as_this_tabs_own():
    now = time.time()
    own, other = mk_iid(now - 280, "9202"), mk_iid(now - 20, "9203")
    w = make_world(incidents=[row_active(other), row_closed(own)],
                   details={own: detail(own, events_for(now - 280, 61), report_for(own, now - 280, 61)),
                            other: detail(other, events_for(now - 20, 0, recovered=False))},
                   chaos_status={"active_run": "r-other-2"}, brk=break_resp("bad-deploy", now - 300))
    s = run(world=w, script=[{"click": "#break button.brk"}, {"wait": 12}, {"snap": "a"}])
    a = s["a"]
    assert "You broke it" not in (a["receiptText"] or ""), a["receiptText"]
    assert "Bad deploy" not in (a["receiptText"] or ""), a["receiptText"]


def test_n2_the_old_surprise_reveal_is_not_shown_next_to_another_visitors_run():
    # the tab pressed Surprise me (run r-sur-1, long over); another visitor's run r-other-2 is now the active one
    now = time.time()
    own, other = mk_iid(now - 280, "9204"), mk_iid(now - 60, "9205")
    w = make_world(incidents=[row_closed(other), row_closed(own)],
                   details={own: detail(own, events_for(now - 280, 61), report_for(own, now - 280, 61)),
                            other: detail(other, events_for(now - 60, 50), report_for(other, now - 60, 50))},
                   chaos_status={"active_run": "r-other-2"},
                   surprise={"run_id": "r-sur-1", "injected_at": now - 300},
                   reveal={"revealed": True, "template": "disk-fill", "title": "Disk filling: debug logging left on"})
    s = run(world=w, script=[{"click": "#surprise-btn"}, {"wait": 12}, {"snap": "a"}])
    a = s["a"]
    assert a["botRevealHidden"] is True and not a["botRevealText"], (a["botRevealText"], a["botRevealHidden"])
    assert a["sessionSurprise"] is None, a["sessionSurprise"]


# ---- N1: the named buttons are one full-width row each inside the leg ------------------------------------------------
def test_n1_the_named_fault_buttons_are_one_column_on_the_relay_page_at_any_width():
    import re
    from .test_public_demo import STATIC
    css = (STATIC / "style.css").read_text(encoding="utf-8")
    m = re.search(r"body\.relay \.break-grid,\s*body\.relay \.grid\.has-card \.break-grid\s*\{([^}]*)\}", css)
    assert m, "no relay rule for .break-grid"
    assert "grid-template-columns:1fr" in m.group(1).replace(" ", ""), m.group(1)
    # it comes after every rule that sets the operator page's multi-column grid; its specificity (0,2,1 and 0,4,1) beats
    # `.grid.has-card .break-grid` (0,3,0) and the plain `.break-grid` rules in the media queries (0,1,0)
    last_multi = max(x.start() for x in re.finditer(r"\.break-grid\s*\{\s*grid-template-columns:\s*repeat", css))
    assert m.start() > last_multi


# ---- N3: a not-graded card of a run still in flight does not name the fault -------------------------------------------
def _void_card(iid_, onset, template="disk-fill"):
    c = card("UNKNOWN", "not graded: the stack was not clean before the break",
             [{"k": "state", "tone": "warn", "src": "grader", "text": "not graded"}], iid_, onset)
    c["state"] = "unknown"
    c["template"] = template  # an old grader: the page must not print it either
    return c


def test_n3_a_void_card_of_the_active_run_does_not_name_the_fault_in_another_tab():
    onset = time.time() - 5
    iid_ = mk_iid(onset, "9301")
    w = make_world(incidents=[row_active(iid_)], details={iid_: detail(iid_, events_for(onset, 0, recovered=False))},
                   chaos_status={"active_run": "r-fixture-0001"}, cards=cards_payload([_void_card(iid_, onset)]))
    s = run(world=w)
    assert s["cardTitle"] == "a fault (named when the run ends)", s["cardTitle"]
    assert "Fill the disk" not in (s["grdText"] or "") and "disk-fill" not in (s["grdText"] or "")


def test_f1_no_verdict_and_trace_button_on_a_not_graded_card_of_the_run_in_flight():
    # the button opens the raw verdict JSON, which names the fault (fix 2 review F1); it comes back once the run is over
    onset = time.time() - 5
    iid_ = mk_iid(onset, "9303")
    w = make_world(incidents=[row_active(iid_)], details={iid_: detail(iid_, events_for(onset, 0, recovered=False))},
                   chaos_status={"active_run": "r-fixture-0001"}, cards=cards_payload([_void_card(iid_, onset)]))
    s = run(world=w)
    assert s["cardTitle"] == "a fault (named when the run ends)", s["cardTitle"]  # the probe is on the not-graded card
    assert "Verdict and trace" not in (s["grdText"] or ""), s["grdText"]


def test_f1_the_verdict_and_trace_button_is_there_on_a_finished_run():
    onset = time.time() - 300
    iid_ = mk_iid(onset, "9304")
    w = make_world(incidents=[row_closed(iid_)],
                   details={iid_: detail(iid_, events_for(onset, 61), report_for(iid_, onset, 61))},
                   chaos_status={"active_run": None}, cards=cards_payload([_void_card(iid_, onset)]))
    assert "Verdict and trace" in (run(world=w)["grdText"] or "")


def test_n3_a_void_card_of_a_finished_run_still_names_it():
    onset = time.time() - 300
    iid_ = mk_iid(onset, "9302")
    w = make_world(incidents=[row_closed(iid_)],
                   details={iid_: detail(iid_, events_for(onset, 61), report_for(iid_, onset, 61))},
                   chaos_status={"active_run": None}, cards=cards_payload([_void_card(iid_, onset)]))
    assert run(world=w)["cardTitle"] == "Fill the disk"


# ---- N4: after the reveal the running card says the revealed name, not "a hidden fault" ---------------------------------
def test_n4_after_the_reveal_the_running_card_names_the_fault_the_page_just_revealed():
    # the gate closed the run and revealed its name; the grader still reads the app (its card is still RUNNING)
    onset = time.time() - 80
    iid_ = mk_iid(onset, "9401")
    c = running_card(iid_, onset)
    c["template"] = None
    w = make_world(incidents=[row_closed(iid_)],
                   details={iid_: detail(iid_, events_for(onset, 61), report_for(iid_, onset, 61))},
                   chaos_status={"active_run": None}, cards=cards_payload([c]),
                   reveal={"revealed": True, "template": "disk-fill", "title": "Disk filling: debug logging left on"})
    # a reload of the tab that pressed Surprise me: the session key restores the surprise
    sess = {"clockbot.surprise": json.dumps({"run_id": "r-fixture-0001", "injected_at": onset - 20})}
    a = _run_dashboard_dom(config(), world=w, script=[{"wait": 12}, {"snap": "a"}], session=sess)["a"]
    assert a["botRevealText"] == "The fault was: Disk filling: debug logging left on.", a["botRevealText"]
    assert a["cardTitle"] == "Fill the disk", a["cardTitle"]
    assert "hidden fault" not in (a["grdText"] or ""), a["grdText"]


def test_n4_before_the_reveal_the_running_card_still_says_a_hidden_fault():
    onset = time.time() - 5
    iid_ = mk_iid(onset, "9402")
    c = running_card(iid_, onset)
    c["template"] = None
    w = make_world(incidents=[row_active(iid_)], details={iid_: detail(iid_, events_for(onset, 0, recovered=False))},
                   chaos_status={"active_run": "r-fixture-0001"}, cards=cards_payload([c]), reveal={"revealed": False})
    sess = {"clockbot.surprise": json.dumps({"run_id": "r-fixture-0001", "injected_at": onset - 20})}
    a = _run_dashboard_dom(config(), world=w, script=[{"wait": 8}, {"snap": "a"}], session=sess)["a"]
    assert a["cardTitle"] == HIDDEN, a["cardTitle"]


def test_n2_a_stale_tab_shows_its_own_run_by_the_grader_cards_incident_link_not_the_newest_one():
    # the tab pressed Surprise me (r-sur-1, 61 s run); another visitor's later run (50 s) is already closed, nothing is
    # active any more, so the tab never saw it going. The grader's card for r-sur-1 names the tab's own incident.
    now = time.time()
    own, other = mk_iid(now - 280, "9206"), mk_iid(now - 60, "9207")
    c = pass_card(own, now - 280)
    c["run_id"] = "r-sur-1"
    w = make_world(incidents=[row_closed(other), row_closed(own)],
                   details={own: detail(own, events_for(now - 280, 61), report_for(own, now - 280, 61)),
                            other: detail(other, events_for(now - 60, 50), report_for(other, now - 60, 50))},
                   chaos_status={"active_run": None}, cards=cards_payload([c]),
                   surprise={"run_id": "r-sur-1", "injected_at": now - 300},
                   reveal={"revealed": True, "template": "disk-fill", "title": "Disk filling: debug logging left on"})
    a = run(world=w, script=[{"click": "#surprise-btn"}, {"wait": 12}, {"snap": "a"}])["a"]
    assert a["bodyPage"] == "done" and "in 1:01" in (a["doneLine"] or ""), a["doneLine"]
    assert a["botRevealText"] == "The fault was: Disk filling: debug logging left on."


# ---- N6: a dead card service must not keep the buttons shut with a false message --------------------------------------
def test_n6_buttons_open_again_when_the_card_service_stops_answering_mid_check():
    onset = time.time() - 80
    iid_ = mk_iid(onset, "9601")
    w = make_world(incidents=[row_closed(iid_)],
                   details={iid_: detail(iid_, events_for(onset, 61), report_for(iid_, onset, 61))},
                   chaos_status={"active_run": None}, cards=cards_payload([running_card(iid_, onset)]),
                   cards_fail_after=1)
    s = run(world=w, script=[{"wait": 12}, {"snap": "a"}])
    a = s["a"]
    assert a["breakDisabled"] is False and a["surpriseBtn"]["disabled"] is False, a["breakMsg"]
    assert "The grader is still checking" not in (a["breakMsg"] or ""), a["breakMsg"]


# ---- N13: the report's "unknown on unknown" fallback is not a stated cause --------------------------------------------
def test_n13_an_empty_reports_cause_line_is_not_shown_as_a_stated_cause():
    onset = time.time() - 3600
    iid_ = mk_iid(onset, "9701")
    rep = report_for(iid_, onset, 61)
    rep["cause_line"] = "unknown on unknown"
    w = make_world(incidents=[row_closed(iid_)], details={iid_: detail(iid_, events_for(onset, 61), rep)},
                   brk=break_resp("disk-fill", onset - 20), chaos_status={"active_run": "r-fixture-0001"})
    d = run(world=w, script=[{"click": "#break button.brk"}, {"snap": "done"}])["done"]
    assert d["bodyPage"] == "done"
    assert not d["botCauseText"], d["botCauseText"]  # no stated-cause line at all, not "unknown on unknown"


# ---- N7: only the `mine` check keeps a restored reveal (stored injected_at null) off another visitor's run -------------
# (the fix 2 reviewer's test, test_review_n7_probe.py: a session restore whose stored injected_at is null leaves
# S.surprise + S.revealed set with no S.lastBreak)
def test_n7_a_restored_reveal_with_no_break_time_is_not_shown_on_another_visitors_run():
    now = time.time()
    other = mk_iid(now - 60, "9301")
    c = card("RUNNING", "still running", [], other, now - 60)   # the other visitor's run, card injected_at = now - 80
    c.update({"run_id": "r-other-2", "template": None, "state": "running"})
    w = make_world(incidents=[row_closed(other)],
                   details={other: detail(other, events_for(now - 60, 50), report_for(other, now - 60, 50))},
                   chaos_status={"active_run": "r-other-2"}, cards=cards_payload([c]))
    sess = {"clockbot.surprise": json.dumps({"run_id": "r-sur-1", "injected_at": None,
                                             "revealed": {"template": "disk-fill", "title": "Disk filling: debug logging left on"}})}
    s = _run_dashboard_dom(config(), world=w, script=[{"wait": 10}, {"snap": "s"}], session=sess)["s"]
    print("\nN7 PAGE", s["bodyPage"], "REVEAL", repr(s["botRevealText"]), s["botRevealHidden"])
    assert s["bodyPage"] == "done"
    assert s["botRevealHidden"] is True, s["botRevealText"]
