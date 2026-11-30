"""Design A's demo page: the real dashboard, guided by its own Break it panel (polish round, 2026-11-30).

The page is keyed on chaos_url (public demo and README local demo); without chaos_url it stays the operator page.
Each test here was shown RED before it counted: on the old code (17ff30c, via CLOCKBOT_STATIC_DIR) or on a planted
break; the record is in scratch/demo-redesign/a/POLISH-RETURN.md.
"""
from __future__ import annotations

import time

import pytest

from .test_public_demo import STATIC, _run_dashboard_dom
from .test_relay_dom import (
    HONEST, LINK_HREF, break_resp, cards_payload, config, detail, events_for, holdout_world, make_world, mk_iid,
    pass_card, report_for, row_closed, run, world_status,
)


def sig(name, value, unit, op, th):
    return {"name": name, "label": name, "value": value, "unit": unit, "limit": {"op": op, "value": th}}


GOOD = [sig("client.success_ratio", 1.0, "ratio", ">=", 0.99), sig("client.checkout_p95_s", 0.05, "seconds", "<", 1.0),
        sig("payments.up", 1, "flag", "==", 1)]
BAD = [sig("client.success_ratio", 0.353, "ratio", ">=", 0.99), sig("client.checkout_p95_s", 0.05, "seconds", "<", 1.0),
       sig("payments.up", 0, "flag", "==", 1)]


def status_with(signals):
    st = world_status()
    st["summary"]["signals"] = signals
    return st


def test_arrive_is_the_dashboard_with_the_break_panel_first_and_one_main_button():
    s = run(world=make_world(status=status_with(GOOD)))
    assert s["bodyGuide"] is True and s["bodyPage"] == "arrive"
    assert s["gridFirst"] == "break"                        # the action leads the page
    assert s["nowH"] == "Break this store and watch Clockbot fix it."
    assert "not told which" in s["nowSub"]
    assert s["surpriseBtn"] == {"hidden": False, "disabled": False}
    assert s["faultsInDisclosure"] == "details"             # the named faults sit behind "Or pick the fault yourself"
    assert s["breakHidden"] is False
    assert HONEST in (s["footText"] or "") and s["footHref"] == LINK_HREF
    assert s["bannerText"] is None                          # the break panel says it, no banner on top


def test_own_app_without_a_chaos_url_stays_the_operator_page():
    s = run(config(chaos_url=None, card_url=None, public_demo=False), world=make_world())
    assert s["bodyGuide"] is False and s["nowH"] is None and s["storeTone"] is None
    assert s["breakHidden"] is True and s["bodyPage"] is None


@pytest.mark.parametrize("n,line", [
    (61, "Fixed and verified in 1:01, 59 s inside the 2:00 target."),
    (61.6, "Fixed and verified in 1:01, 59 s inside the 2:00 target."),
    (120, "Fixed and verified in 2:00, exactly on the 2:00 target."),
    (135, "Fixed and verified in 2:15, 15 s over the 2:00 target."),
])
def test_done_line_and_dial_show_the_same_second(n, line):
    onset = time.time() - 300        # recent enough that the dial still shows this run (pickShown's RECENT_S)
    iid_ = mk_iid(onset, "9101")
    w = make_world(incidents=[row_closed(iid_)], details={iid_: detail(iid_, events_for(onset, n), report_for(iid_, onset, n))},
                   brk=break_resp("disk-fill", onset - 20), cards=cards_payload([pass_card(iid_, onset)]))
    s = run(world=w, script=[{"click": "#break button.brk"}, {"wait": 6}, {"snap": "done"}])
    d = s["done"]
    assert d["bodyPage"] == "done"
    assert d["nowH"] == line
    # the dial floors elapsed seconds; the line floors too, so 61.6 s reads 1:01 on both (it read 1:02 before),
    # and the dial's "inside" text matches the line's "N s inside" (for 61.6 s it said 0:58 before: unfloored)
    assert d["dialTime"] == line.split(" in ")[1].split(",")[0], d["dialTime"]
    if "inside" in line:
        assert d["dialSub"] == f"0:{120 - int(n):02d} inside 2:00", d["dialSub"]


def test_holdout_payments_down_reads_done_with_the_dials_second():
    w, iid_, onset = holdout_world("payments-down", tag="9112")
    s = run(world=w, script=[{"click": "#break button.brk"}, {"snap": "done"}])
    d = s["done"]
    assert d["bodyPage"] == "done"
    assert d["nowH"].startswith("Fixed and verified in ") and "mode" not in d["nowH"]
    # recovered.ts - onset is 69.x s in the trace: floored like the dial, 1:09 (the old rounded line said 1:10)
    assert d["nowH"] == "Fixed and verified in 1:09, 51 s inside the 2:00 target.", d["nowH"]


def test_holdout_false_alarm_strikes_the_fix_steps_and_never_claims_a_fix():
    w, iid_, onset = holdout_world("false-alarm", tag="9113")
    s = run(world=w, script=[{"click": "#break button.brk"}, {"snap": "done"}])
    d = s["done"]
    assert d["nowH"].startswith("Closed, no fix needed, at ")
    assert "Fixed" not in d["nowH"]
    assert d["stepClasses"][2] == "is-skip" and d["stepClasses"][3] == "is-skip"


def test_surprise_says_the_break_is_in_names_nothing_and_narrates_the_alarm_wait():
    onset = time.time() - 3600
    old = mk_iid(onset, "9107")
    w = make_world(incidents=[row_closed(old)],
                   details={old: detail(old, events_for(onset, 61), report_for(old, onset, 61))},
                   chaos_status={"active_run": "r-fixture-0001"},
                   surprise={"run_id": "r-fixture-0001", "injected_at": time.time() - 4.0})
    s = run(world=w, script=[{"click": "#surprise-btn"}, {"snap": "after"}])
    a = s["after"]
    assert a["bodyPage"] == "waiting"
    assert a["nowH"] == "The fault is in. Waiting for the store's alarm."
    assert "15 to 20 s" in a["nowSub"]                      # the real wait is said with its size, never silent
    for name in ("disk-fill", "bad-deploy", "Fill the disk", "Bad deploy"):
        assert name not in a["nowH"] + a["nowSub"] + (a["breakMsg"] or "")
    assert a["breakDisabled"] is True and a["surpriseBtn"]["disabled"] is True
    assert a["stepClasses"][0] == "is-now"


def test_the_store_side_reads_shoppers_words_and_turns_bad():
    ok = run(world=make_world(status=status_with(GOOD)))
    assert ok["storeTone"] == "ok" and ok["storeWord"] == "Shoppers are checking out normally"
    bad = run(world=make_world(status=status_with(BAD)))
    assert bad["storeTone"] == "bad" and bad["storeWord"] == "Shoppers are getting errors"
    assert "35.3%" in bad["storeSub"] and "payments service" in bad["storeSub"]
    none = run(world=make_world(status=status_with([])))
    assert none["storeTone"] == "nodata"


def _just_closed_world(ago, signals):
    onset = time.time() - ago - 70
    iid_ = mk_iid(onset, "9120")
    evs = events_for(onset, 61)
    # the run's close (its outcome event) is `ago` seconds before now
    for e in evs:
        if e["type"] == "outcome":
            e["ts"] = time.time() - ago
    return make_world(status=status_with(signals), incidents=[row_closed(iid_)],
                      details={iid_: detail(iid_, evs, report_for(iid_, onset, 61))})


def test_after_a_close_our_store_reset_reads_neutral_not_as_errors():
    s = run(world=_just_closed_world(20, BAD))
    assert s["storeTone"] == "reset"
    assert s["storeWord"] == "Resetting the practice store for the next visitor"
    assert "errors" not in (s["storeWord"] + s["storeSub"]).lower()
    assert s["bodyResetting"] is True
    later = run(world=_just_closed_world(400, BAD))       # long after a close, bad readings are a real problem again
    assert later["storeTone"] == "bad"


def test_the_pause_after_a_run_shuts_surprise_me_and_says_when_it_opens():
    s = run(world=_just_closed_world(30, GOOD))
    assert s["surpriseBtn"]["disabled"] is True
    assert s["goText"].startswith("Opens in ") and "short pause" in s["goText"]
    free = run(world=_just_closed_world(400, GOOD))
    assert free["surpriseBtn"]["disabled"] is False


def test_before_anyone_presses_the_clock_says_it_is_the_last_run():
    s = run(world=_just_closed_world(400, GOOD))
    assert s["bodyPage"] == "arrive"
    assert (s["clockCap"] or "").startswith("Last run")


def test_static_guard_the_demo_page_scrolls_at_laptop_width():
    import os
    from pathlib import Path
    css = (Path(os.environ.get("CLOCKBOT_STATIC_DIR") or STATIC) / "style.css").read_text(encoding="utf-8")
    assert "body.guide { display: block; overflow: visible; }" in css
    assert "html:has(body.guide), body.guide { height: auto; }" in css


# ---- the fault's name stays hidden until the gate reveals it (ported from the relay tests H2 and M4) ----
from .test_relay_dom import row_active, running_card  # noqa: E402
from .test_relay_fix1_dom import HIDDEN, _run_with_session, blank_running  # noqa: E402


def test_a_reload_mid_surprise_keeps_the_mask():
    import json
    onset = time.time() - 5
    iid_ = mk_iid(onset, "9202")
    w = make_world(incidents=[row_active(iid_)], details={iid_: detail(iid_, events_for(onset, 0, recovered=False))},
                   chaos_status={"active_run": "r-fixture-0001"}, cards=cards_payload([blank_running(iid_, onset)]),
                   reveal={"revealed": False})
    s = _run_with_session(w, {"clockbot.surprise": json.dumps({"run_id": "r-fixture-0001", "injected_at": onset - 20})})
    assert s["cardTitle"] == HIDDEN
    for name in ("disk-fill", "Fill the disk"):
        assert name not in (s["nowH"] or "") + (s["nowSub"] or "")


def test_a_reload_after_the_close_shows_the_reveal_for_its_own_run():
    import json
    onset = time.time() - 70
    iid_ = mk_iid(onset, "9203")
    w = make_world(incidents=[row_closed(iid_)], details={iid_: detail(iid_, events_for(onset, 61), report_for(iid_, onset, 61))},
                   chaos_status={"active_run": "r-fixture-0001"}, cards=cards_payload([pass_card(iid_, onset)]),
                   reveal={"revealed": True, "template": "disk-fill", "title": "Fill the disk"})
    s = _run_with_session(w, {"clockbot.surprise": json.dumps({"run_id": "r-fixture-0001", "injected_at": onset - 20})}, wait=12)
    assert s["bodyPage"] == "done"
    assert "The fault was: Fill the disk." in (s["nowSub"] or ""), s["nowSub"]


def test_buttons_stay_shut_while_the_grader_still_reads():
    onset = time.time() - 400
    iid_ = mk_iid(onset, "9431")
    w = make_world(incidents=[row_closed(iid_)], details={iid_: detail(iid_, events_for(onset, 61), report_for(iid_, onset, 61))},
                   chaos_status={"active_run": None}, cards=cards_payload([running_card(iid_, onset)]))
    s = run(world=w)
    assert s["breakDisabled"] is True and s["surpriseBtn"]["disabled"] is True
    assert "The grader is still checking the last run" in (s["breakMsg"] or "")


def test_buttons_open_when_the_grader_has_written_and_the_pause_is_over():
    onset = time.time() - 400
    iid_ = mk_iid(onset, "9432")
    w = make_world(incidents=[row_closed(iid_)], details={iid_: detail(iid_, events_for(onset, 61), report_for(iid_, onset, 61))},
                   chaos_status={"active_run": None}, cards=cards_payload([pass_card(iid_, onset)]))
    s = run(world=w)
    assert s["breakDisabled"] is False and s["surpriseBtn"]["disabled"] is False


# ---- the reveal belongs to its own Surprise me run only (ported from relay H2, N2, N7) and N6 ----
from .test_relay_dom import card  # noqa: E402
from .test_relay_fix1_dom import _surprise_then_named_world  # noqa: E402


def _revealed(snap):
    sub = snap["nowSub"] or ""
    return sub[sub.index("The fault was: "):].split(".")[0] + "." if "The fault was: " in sub else None


def test_a_reveal_is_not_shown_on_a_later_named_run():
    onset = time.time() - 70
    s = run(world=_surprise_then_named_world(onset),
            script=[{"click": "#surprise-btn"}, {"wait": 12}, {"snap": "a"},
                    {"click": "#break button.brk"}, {"wait": 12}, {"snap": "b"}])
    assert _revealed(s["a"]) == "The fault was: Disk filling: debug logging left on.", s["a"]["nowSub"]
    assert s["b"]["bodyPage"] == "done"
    assert _revealed(s["b"]) is None, s["b"]["nowSub"]


def test_the_old_surprise_reveal_is_not_shown_next_to_another_visitors_run():
    now = time.time()
    own, other = mk_iid(now - 280, "9204"), mk_iid(now - 60, "9205")
    w = make_world(incidents=[row_closed(other), row_closed(own)],
                   details={own: detail(own, events_for(now - 280, 61), report_for(own, now - 280, 61)),
                            other: detail(other, events_for(now - 60, 50), report_for(other, now - 60, 50))},
                   chaos_status={"active_run": "r-other-2"},
                   surprise={"run_id": "r-sur-1", "injected_at": now - 300},
                   reveal={"revealed": True, "template": "disk-fill", "title": "Disk filling: debug logging left on"})
    a = run(world=w, script=[{"click": "#surprise-btn"}, {"wait": 12}, {"snap": "a"}])["a"]
    assert _revealed(a) is None, a["nowSub"]
    assert a["sessionSurprise"] is None, a["sessionSurprise"]


def test_a_restored_reveal_with_no_break_time_is_not_shown_on_another_visitors_run():
    import json
    now = time.time()
    other = mk_iid(now - 60, "9301")
    c = card("RUNNING", "still running", [], other, now - 60)
    c.update({"run_id": "r-other-2", "template": None, "state": "running"})
    w = make_world(incidents=[row_closed(other)],
                   details={other: detail(other, events_for(now - 60, 50), report_for(other, now - 60, 50))},
                   chaos_status={"active_run": "r-other-2"}, cards=cards_payload([c]))
    sess = {"clockbot.surprise": json.dumps({"run_id": "r-sur-1", "injected_at": None,
                                             "revealed": {"template": "disk-fill", "title": "Disk filling: debug logging left on"}})}
    s = _run_dashboard_dom(config(), world=w, script=[{"wait": 10}, {"snap": "s"}], session=sess)["s"]
    assert s["bodyPage"] == "done"
    assert _revealed(s) is None, s["nowSub"]


def test_buttons_open_again_when_the_card_service_stops_answering_mid_check():
    onset = time.time() - 400          # long past the pause after a run, so only the grader's check could shut them
    iid_ = mk_iid(onset, "9601")
    w = make_world(incidents=[row_closed(iid_)], details={iid_: detail(iid_, events_for(onset, 61), report_for(iid_, onset, 61))},
                   chaos_status={"active_run": None}, cards=cards_payload([running_card(iid_, onset)]), cards_fail_after=1)
    a = run(world=w, script=[{"wait": 12}, {"snap": "a"}])["a"]
    assert a["breakDisabled"] is False and a["surpriseBtn"]["disabled"] is False, a["breakMsg"]
    assert "The grader is still checking" not in (a["breakMsg"] or ""), a["breakMsg"]


def test_the_store_side_says_no_readings_when_the_dashboard_api_stops_answering():
    w = make_world(status=status_with(GOOD))
    w["status_fail_after"] = 1
    a = run(world=w, script=[{"wait": 12}, {"snap": "a"}])["a"]
    assert a["storeTone"] == "nodata", (a["storeTone"], a["storeWord"])


def test_waiting_for_the_alarm_the_clock_still_says_last_run():
    onset = time.time() - 300        # the previous run is still on the dial (closed under 15 min ago)
    old = mk_iid(onset, "9108")
    w = make_world(incidents=[row_closed(old)], details={old: detail(old, events_for(onset, 61), report_for(old, onset, 61))},
                   chaos_status={"active_run": "r-fixture-0001"},
                   surprise={"run_id": "r-fixture-0001", "injected_at": time.time() - 4.0})
    a = run(world=w, script=[{"click": "#surprise-btn"}, {"snap": "a"}])["a"]
    assert a["bodyPage"] == "waiting"
    assert (a["clockCap"] or "").startswith("Last run"), a["clockCap"]


def test_a_page_from_another_run_than_the_one_on_screen_says_so():
    onset = time.time() - 300
    iid_ = mk_iid(onset, "9130")
    st = status_with(GOOD)
    st["pages"] = [{"incident_id": "inc-20200101-000000-0001", "ts": time.time() - 3000, "kind": "fyi",
                    "title": "Old run on shop", "lines": ["fixed"], "delivery": {}}]
    w = make_world(status=st, incidents=[row_closed(iid_)], details={iid_: detail(iid_, events_for(onset, 61), report_for(iid_, onset, 61))})
    a = run(world=w, script=[{"wait": 6}, {"snap": "a"}])["a"]
    assert "from an earlier run" in (a["pagesText"] or ""), a["pagesText"]
    op = _run_dashboard_dom(config(chaos_url=None, card_url=None, public_demo=False), world=w)
    assert "from an earlier run" not in (op["pagesText"] or "")      # the operator page is unchanged



# ---- round 3: the store card is the one loud thing; fewer things on the page ----
def test_a_failing_reading_turns_the_store_card_red_with_its_tape_and_a_reset_turns_it_neutral():
    bad = run(world=make_world(status=status_with(BAD)), script=[{"wait": 6}, {"snap": "a"}])["a"]
    assert bad["healthTone"] == "bad" and bad["storeTone"] == "bad"
    assert bad["storeWord"] == "Shoppers are getting errors"
    assert bad["tapeBad"] >= 1                                  # the 2-minute tape shows the bad readings as red bars
    ok = run(world=make_world(status=status_with(GOOD)))
    assert ok["healthTone"] == "ok"
    reset = run(world=_just_closed_world(20, BAD))
    assert reset["healthTone"] == "reset" and reset["storeTone"] == "reset"   # our cleanup is never shown red


def test_the_public_page_keeps_two_chips_and_folds_the_log():
    s = run(world=make_world(status=status_with(GOOD)))
    assert set(s["chipLabels"]) <= {"Agent", "Cost so far", "Incident cost", "Dashboard"}, s["chipLabels"]
    assert "Agent" in s["chipLabels"]
    assert s["logMore"] == "Show the full log"
    op = run(config(chaos_url=None, card_url=None, public_demo=False), world=make_world(status=status_with(GOOD)))
    assert "Stream" in op["chipLabels"] and op["logMore"] is None     # the operator page is unchanged


def test_done_says_in_one_line_whether_this_run_paged_the_human():
    onset = time.time() - 300
    iid_ = mk_iid(onset, "9140")
    w = make_world(incidents=[row_closed(iid_)], details={iid_: detail(iid_, events_for(onset, 61), report_for(iid_, onset, 61))},
                   brk=break_resp("disk-fill", onset - 20), cards=cards_payload([pass_card(iid_, onset)]))
    d = run(world=w, script=[{"click": "#break button.brk"}, {"wait": 6}, {"snap": "done"}])["done"]
    assert d["bodyPage"] == "done"
    assert "No page: it fixed it alone." in d["nowSub"], d["nowSub"]
