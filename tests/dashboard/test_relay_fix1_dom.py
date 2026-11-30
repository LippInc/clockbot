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


def test_m5_the_local_demo_has_no_surprise_so_its_buttons_stay_open_in_the_leg():
    onset = time.time() - 3600
    iid_ = mk_iid(onset, "9442")
    w = make_world(incidents=[row_closed(iid_)],
                   details={iid_: detail(iid_, events_for(onset, 61), report_for(iid_, onset, 61))})
    s = run(config(public_demo=False), world=w)
    assert s["surpriseBtn"] is None and s["pickOwn"]["tag"] != "details", s["pickOwn"]


# ---- M7 / M8: the banner points at a button that exists; the real-apps link says it is partial ---------------------
def _css_rule(css, selector):
    i = css.index(selector + " {")
    return css[i:css.index("}", i) + 1]


