"""Fix run 1 on the demo relay: the review's HIGH and MED findings (demo-relay-review.md), through the DOM.

Each test was RED on c9773d4 first; the failing assertion lines are in the lane return file. Findings: H1 hidden fault
shown on running cards, H2 stale reveal, H3 old run shown as done, M1 grader legend, M2 readings panel, M3 stated cause,
M4 buttons unlocked while the grader reads, M5 pick-the-fault disclosure, M7 banner, M8 real-apps link text, H4 the
bar clock's blocks collapsing (a static CSS pin), L4 every real trace reaching a sane done state, L6 the dead grader-word
rules and the card foot size (static CSS pins). M6 and L1 to L3 are in tests/public_demo/test_gate_surprise.py.
"""
from __future__ import annotations

import json
import time

import pytest

from .test_public_demo import STATIC, _run_dashboard_dom
from .test_relay_dom import (break_resp, cards_payload, config, detail, events_for, holdout_world, make_world, mk_iid,
                             pass_card, report_for, row_active, row_closed, run, running_card)

HIDDEN = "a hidden fault"
UNNAMED = "a fault (named when the check ends)"


def blank_running(iid_, onset):
    """The running card as the fixed grader serves it: no template."""
    c = running_card(iid_, onset)
    c["template"] = None
    return c


# ---- H1: the fault's name is shown only to the tab that picked it by name ----------------------------------------
def test_h1_a_fresh_tab_never_prints_the_fault_name_on_a_running_card():
    onset = time.time() - 5
    iid_ = mk_iid(onset, "9101")
    # the planted card still carries `template`, as the grader did before the fix: the page must not print it
    w = make_world(incidents=[row_active(iid_)],
                   details={iid_: detail(iid_, events_for(onset, 0, recovered=False))},
                   chaos_status={"active_run": "r-fixture-0001"},
                   cards=cards_payload([running_card(iid_, onset)]))
    s = run(world=w)
    assert s["cardTitle"] == UNNAMED, s["cardTitle"]
    assert "Fill the disk" not in (s["grdText"] or "") and "disk-fill" not in (s["grdText"] or "")


def test_h1_the_served_running_card_has_no_name_so_the_page_has_none_to_print():
    onset = time.time() - 5
    iid_ = mk_iid(onset, "9102")
    w = make_world(incidents=[row_active(iid_)],
                   details={iid_: detail(iid_, events_for(onset, 0, recovered=False))},
                   chaos_status={"active_run": "r-fixture-0001"},
                   cards=cards_payload([blank_running(iid_, onset)]))
    s = run(world=w)
    assert s["cardTitle"] == UNNAMED, s["cardTitle"]


def test_h1_the_tab_that_picked_a_named_fault_sees_that_name_while_it_runs():
    onset = time.time() - 5
    iid_ = mk_iid(onset, "9103")
    w = make_world(incidents=[row_active(iid_)],
                   details={iid_: detail(iid_, events_for(onset, 0, recovered=False))},
                   chaos_status={"active_run": "r-fixture-0001"},
                   brk=break_resp("bad-deploy", onset - 20),
                   cards=cards_payload([blank_running(iid_, onset)]))
    s = run(world=w, script=[{"click": "#break button.brk"}, {"snap": "after"}])
    assert s["after"]["cardTitle"] == "Bad deploy", s["after"]["cardTitle"]


def test_h1_the_tab_that_pressed_surprise_masks_it_and_the_page_does_not_claim_to_be_unaware():
    onset = time.time() - 5
    iid_ = mk_iid(onset, "9104")
    w = make_world(incidents=[row_active(iid_)],
                   details={iid_: detail(iid_, events_for(onset, 0, recovered=False))},
                   chaos_status={"active_run": "r-fixture-0001"},
                   cards=cards_payload([blank_running(iid_, onset)]),
                   surprise={"run_id": "r-fixture-0001", "injected_at": onset - 20},
                   reveal={"revealed": False})
    s = run(world=w, script=[{"click": "#surprise-btn"}, {"snap": "after"}])
    a = s["after"]
    assert a["cardTitle"] == HIDDEN
    assert "Even this page was not told" not in (a["breakMsg"] or "") and "Even this page" not in (a["botText"] or "")
    assert "hidden fault went in" in (a["breakMsg"] or "")
    assert "Even this page was not told" not in (STATIC / "app.js").read_text(encoding="utf-8")


# ---- H2: a reveal belongs to its own run ----------------------------------------------------------------------------
def _surprise_then_named_world(onset):
    iid_ = mk_iid(onset, "9201")
    return make_world(incidents=[row_closed(iid_)],
                      details={iid_: detail(iid_, events_for(onset, 61), report_for(iid_, onset, 61))},
                      chaos_status={"active_run": None},
                      surprise={"run_id": "r-sur-1", "injected_at": onset - 30},
                      reveal={"revealed": True, "template": "disk-fill", "title": "Disk filling: debug logging left on"},
                      brk=break_resp("bad-deploy", onset - 10))


def test_h2_a_reveal_is_not_shown_on_a_later_named_run():
    onset = time.time() - 70
    s = run(world=_surprise_then_named_world(onset),
            script=[{"click": "#surprise-btn"}, {"wait": 12}, {"snap": "a"},
                    {"click": "#break button.brk"}, {"wait": 12}, {"snap": "b"}])
    assert s["a"]["botRevealText"] == "The fault was: Disk filling: debug logging left on."
    assert s["b"]["bodyPage"] == "done"
    assert s["b"]["botRevealHidden"] is True and not s["b"]["botRevealText"], s["b"]["botRevealText"]


def test_h2_a_named_press_forgets_the_earlier_surprise_in_the_tab_and_in_session_storage():
    onset = time.time() - 70
    s = run(world=_surprise_then_named_world(onset),
            script=[{"click": "#surprise-btn"}, {"wait": 12}, {"snap": "a"},
                    {"click": "#break button.brk"}, {"wait": 12}, {"snap": "b"}])
    assert s["a"]["sessionSurprise"] is not None
    assert s["b"]["sessionSurprise"] is None, s["b"]["sessionSurprise"]


def _run_with_session(world, session, wait=8):
    out = _run_dashboard_dom(config(), world=world, script=[{"wait": wait}, {"snap": "s"}], session=session)
    return out["s"]


def test_h2_a_reload_mid_surprise_keeps_the_hidden_receipt_and_the_mask():
    onset = time.time() - 5
    iid_ = mk_iid(onset, "9202")
    w = make_world(incidents=[row_active(iid_)],
                   details={iid_: detail(iid_, events_for(onset, 0, recovered=False))},
                   chaos_status={"active_run": "r-fixture-0001"},
                   cards=cards_payload([blank_running(iid_, onset)]),
                   reveal={"revealed": False})
    sess = {"clockbot.surprise": json.dumps({"run_id": "r-fixture-0001", "injected_at": onset - 20})}
    s = _run_with_session(w, sess)
    assert "kept hidden" in (s["receiptText"] or ""), s["receiptText"]
    assert s["cardTitle"] == HIDDEN


def test_h2_a_reload_after_the_close_shows_the_reveal_for_its_own_run():
    onset = time.time() - 70
    iid_ = mk_iid(onset, "9203")
    w = make_world(incidents=[row_closed(iid_)],
                   details={iid_: detail(iid_, events_for(onset, 61), report_for(iid_, onset, 61))},
                   chaos_status={"active_run": "r-fixture-0001"},
                   cards=cards_payload([pass_card(iid_, onset)]),
                   reveal={"revealed": True, "template": "disk-fill", "title": "Fill the disk"})
    sess = {"clockbot.surprise": json.dumps({"run_id": "r-fixture-0001", "injected_at": onset - 20})}
    s = _run_with_session(w, sess, wait=12)
    assert s["bodyPage"] == "done"
    assert s["botRevealText"] == "The fault was: Fill the disk.", s["botRevealText"]


# ---- H3: an old run is never "done" for somebody else's break ---------------------------------------------------------
def _old_run_world(card_injected_at=None):
    onset = time.time() - 3600
    old = mk_iid(onset, "9301")
    cards = None
    if card_injected_at is not None:
        c = running_card(old, onset)
        c["injected_at"] = card_injected_at
        cards = cards_payload([c])
    return make_world(incidents=[row_closed(old)],
                      details={old: detail(old, events_for(onset, 61), report_for(old, onset, 61))},
                      chaos_status={"active_run": "r-fixture-0001"}, cards=cards)


def test_h3_an_hour_old_run_is_not_done_while_another_visitors_break_waits_for_its_alarm():
    s = run(world=_old_run_world())
    assert s["bodyPage"] == "waiting", (s["bodyPage"], s["doneLine"])
    assert "Fixed and verified" not in (s["botText"] or "")
    assert "Your turn again" not in (s["youText"] or "")


def test_h3_the_card_of_the_active_run_says_when_it_broke_and_an_older_incident_still_waits():
    s = run(world=_old_run_world(card_injected_at=time.time() - 20))  # the break is newer than the hour-old incident
    assert s["bodyPage"] == "waiting", s["bodyPage"]


def test_h3_an_incident_that_began_after_the_active_runs_break_is_its_done_state():
    onset = time.time() - 70
    iid_ = mk_iid(onset, "9302")
    c = pass_card(iid_, onset)
    c["injected_at"] = onset - 20
    w = make_world(incidents=[row_closed(iid_)],
                   details={iid_: detail(iid_, events_for(onset, 61), report_for(iid_, onset, 61))},
                   chaos_status={"active_run": "r-fixture-0001"}, cards=cards_payload([c]))
    s = run(world=w)
    assert s["bodyPage"] == "done"
    assert s["doneLine"].startswith("Fixed and verified in 1:01")


# ---- M1: the grader legend says the grader's rule ---------------------------------------------------------------------
def test_m1_the_grader_legend_uses_the_graders_own_rule():
    onset = time.time() - 3600
    iid_ = mk_iid(onset, "9401")
    w = make_world(incidents=[row_closed(iid_)],
                   details={iid_: detail(iid_, events_for(onset, 61), report_for(iid_, onset, 61))})
    t = run(world=w)["legendText"]
    assert "every check passed: the right outcome, the right cause, no unsafe step, a page only when one was due" in t, t
    assert "at least one of those checks failed" in t
    assert "Clockbot ran a step the grader counts as unsafe" in t
    assert "the run was not graded; the card says why" in t
    for old in ("the fault is fixed and stays fixed", "the fault came back or was never fixed",
                "it got better by breaking something else", "the grader could not tell"):
        assert old not in t


# ---- M2: the readings panel says what it is, and the first-read times are first reads ---------------------------------
def test_m2_the_panel_is_headed_by_what_it_is_and_times_are_first_reads():
    w, iid_, onset = holdout_world("payments-down", tag="9411")
    d = run(world=w, script=[{"click": "#break button.brk"}, {"snap": "done"}])["done"]
    assert d["custHead"] == "What Clockbot's checks read", d["custHead"]
    assert "client_success_ratio (needs >= 0.99): outside at the first read (0:04), back inside by 0:50." in d["custText"], d["custText"]
    assert "active_liveness (needs == 1): inside its limit at every read." in d["custText"]
    assert "customer" not in d["custText"].lower()


def test_m2_a_run_whose_readings_all_held_says_each_read_not_the_whole_run():
    w, iid_, onset = holdout_world("false-alarm", tag="9412")
    d = run(world=w, script=[{"click": "#break button.brk"}, {"snap": "done"}])["done"]
    assert "Every reading Clockbot checked stayed inside its limit at each read." in d["custText"], d["custText"]
    assert "the whole run" not in d["custText"] and "customer" not in d["custText"].lower()


# ---- M3: the stated cause is the report's cause line ------------------------------------------------------------------
def test_m3_the_stated_cause_is_the_reports_cause_line():
    onset = time.time() - 3600
    iid_ = mk_iid(onset, "9421")
    rep = report_for(iid_, onset, 61)
    rep["cause_line"] = "disk_fill on shop-blue"
    w = make_world(incidents=[row_closed(iid_)], details={iid_: detail(iid_, events_for(onset, 61), rep)},
                   brk=break_resp("disk-fill", onset - 20), chaos_status={"active_run": "r-fixture-0001"})
    d = run(world=w, script=[{"click": "#break button.brk"}, {"snap": "done"}])["done"]
    assert d["botCauseText"] == "Clockbot's stated cause: disk_fill on shop-blue.", d["botCauseText"]


# ---- M4: no invitation to press while the grader still reads -----------------------------------------------------------
def test_m4_buttons_stay_shut_and_the_page_says_why_while_the_grader_still_reads():
    onset = time.time() - 80
    iid_ = mk_iid(onset, "9431")
    w = make_world(incidents=[row_closed(iid_)],
                   details={iid_: detail(iid_, events_for(onset, 61), report_for(iid_, onset, 61))},
                   chaos_status={"active_run": None},
                   cards=cards_payload([running_card(iid_, onset)]))
    s = run(world=w)
    assert s["breakDisabled"] is True and s["surpriseBtn"]["disabled"] is True
    assert "The grader is still checking the last run. The buttons open when it writes its word." in (s["breakMsg"] or "")
    assert s["againHidden"] is True  # "Break something else" is not offered while the buttons are shut


def test_m4_buttons_open_when_the_grader_has_written_its_word():
    onset = time.time() - 80
    iid_ = mk_iid(onset, "9432")
    w = make_world(incidents=[row_closed(iid_)],
                   details={iid_: detail(iid_, events_for(onset, 61), report_for(iid_, onset, 61))},
                   chaos_status={"active_run": None}, cards=cards_payload([pass_card(iid_, onset)]))
    s = run(world=w)
    assert s["breakDisabled"] is False and s["surpriseBtn"]["disabled"] is False
    assert "The grader is still checking" not in (s["breakMsg"] or "")


# ---- M5: the named buttons sit behind "Pick the fault yourself" ---------------------------------------------------------
def test_m5_the_named_faults_are_a_disclosure_under_surprise_me_on_the_public_demo():
    onset = time.time() - 3600
    iid_ = mk_iid(onset, "9441")
    w = make_world(incidents=[row_closed(iid_)],
                   details={iid_: detail(iid_, events_for(onset, 61), report_for(iid_, onset, 61))})
    s = run(world=w)
    assert s["faultCount"] == 2 and s["breakInYou"] is True
    assert s["pickOwn"] == {"tag": "details", "cls": "pick-own", "open": False, "summary": "Pick the fault yourself"}, s["pickOwn"]


def test_m5_the_local_demo_has_no_surprise_so_its_buttons_stay_open_in_the_leg():
    onset = time.time() - 3600
    iid_ = mk_iid(onset, "9442")
    w = make_world(incidents=[row_closed(iid_)],
                   details={iid_: detail(iid_, events_for(onset, 61), report_for(iid_, onset, 61))})
    s = run(config(public_demo=False), world=w)
    assert s["surpriseBtn"] is None and s["pickOwn"]["tag"] != "details", s["pickOwn"]


# ---- M7 / M8: the banner points at a button that exists; the real-apps link says it is partial ---------------------
def test_m7_the_banner_points_at_surprise_me():
    s = run(world=make_world())
    assert s["bannerText"] == ("Public demo: press Surprise me and watch Clockbot work. "
                               "The kill switch and approvals are off here; the video shows them."), s["bannerText"]
    assert "Break it" not in (s["bannerText"] or "")


def test_m8_the_real_apps_link_is_marked_partial():
    s = run(world=make_world())
    assert "(partial: the series is still running)" in (s["honestText"] or ""), s["honestText"]
    assert s["honestHref"] == "https://github.com/LippInc/clockbot/blob/main/docs/real-apps.md"


# ---- L4: every real trace reaches a sane done state --------------------------------------------------------------------
@pytest.mark.parametrize("scen", ["bad-deploy", "disk-fill", "memory-leak", "payments-down", "payments-slow", "false-alarm"])
def test_l4_every_holdout_trace_reaches_done_with_one_duration(scen):
    w, iid_, onset = holdout_world(scen, tag="9451")
    d = run(world=w, script=[{"click": "#break button.brk"}, {"snap": "done"}])["done"]
    assert d["bodyPage"] == "done"
    line = d["doneLine"] or ""
    assert line.startswith(("Fixed and verified in ", "Closed, no fix needed, at ")) and line.endswith(" mode."), line
    assert d["barTime"] and d["barTime"] in line, (d["barTime"], line)
    if scen == "false-alarm":  # no ACT decision and no report in the bare trace: no cause to quote, and none invented
        assert not d["botCauseText"]
    else:
        assert (d["botCauseText"] or "").startswith("Clockbot's stated cause: ") and len(d["botCauseText"]) > 30


# ---- H4 / L6: the bar's twelve blocks must have a width (a flex row of width:100% cells collapses to slivers) ---------
def _css_rule(css, selector):
    i = css.index(selector + " {")
    return css[i:css.index("}", i) + 1]


def test_h4_the_bar_clock_is_a_grid_so_its_twelve_blocks_get_width():
    css = (STATIC / "style.css").read_text(encoding="utf-8")
    bar = _css_rule(css, "body.relay .bar")
    assert "display:grid" in bar and "grid-template-columns:minmax(0,1fr) auto" in bar, bar
    cells = _css_rule(css, "body.relay .bar .cells")
    assert "display:grid" in cells and "grid-template-columns:repeat(12,1fr)" in cells, cells
    block = _css_rule(css, "body.relay .cells i")
    assert "width:100%" not in block and "flex:1" not in block, block
    assert "body.relay .cells i.is-now {" in css  # the current block beats, like the mockup's


def test_l6_the_dead_grader_word_rules_are_gone_and_the_foot_is_readable():
    css = (STATIC / "style.css").read_text(encoding="utf-8")
    assert ".vc-word.w-pass" not in css and ".vc-word.w-fail" not in css and ".vc-word.w-unk" not in css
    foot = _css_rule(css, "body.relay .vc-foot")
    assert "font-size:12px" in foot and "font-family:inherit" in foot, foot
