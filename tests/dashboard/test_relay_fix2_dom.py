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
from .test_relay_dom import (ev, break_resp, card, cards_payload, config, detail, events_for, make_world, mk_iid, pass_card, report_for,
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


def test_n3_a_void_card_of_a_finished_run_still_names_it():
    onset = time.time() - 300
    iid_ = mk_iid(onset, "9302")
    w = make_world(incidents=[row_closed(iid_)],
                   details={iid_: detail(iid_, events_for(onset, 61), report_for(iid_, onset, 61))},
                   chaos_status={"active_run": None}, cards=cards_payload([_void_card(iid_, onset)]))
    assert run(world=w)["cardTitle"] == "Fill the disk"


# ---- N4: after the reveal the running card says the revealed name, not "a hidden fault" ---------------------------------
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
def _css_blocks(css: str, header: str) -> list[str]:
    """The bodies of every `@media ... {` block whose header (spaces removed) is `header`, braces matched."""
    out = []
    for m in __import__("re").finditer(r"@media\s*([^{]*)\{", css):
        if m.group(1).replace(" ", "") != header:
            continue
        depth, i = 1, m.end()
        while depth and i < len(css):
            depth += {"{": 1, "}": -1}.get(css[i], 0)
            i += 1
        out.append(css[m.end():i - 1])
    return out


def _decls(block: str, selector: str) -> dict:
    import re
    props: dict = {}
    for m in re.finditer(r"(?<![\w#.\-])" + re.escape(selector) + r"\s*\{([^}]*)\}", block):
        for d in m.group(1).split(";"):
            if ":" in d:
                k, v = d.split(":", 1)
                props[k.strip()] = v.strip()
    return props


def test_p1_the_css_block_reader_fails_a_planted_block_without_the_rule():
    # known-bad first: the reader must say "not there" for a block that does not set it, and "there" for one that does
    assert _decls("body.relay #timeline { max-height:420px; }", "body.relay #timeline").get("max-height") == "420px"
    assert _decls("body.relay .x { max-height:none; }", "body.relay #timeline") == {}
    assert _css_blocks("@media (max-width:100px) { a { b:c } }", "(max-width:759px)") == []


def _hypo(seq, onset, hid, label_, text, conf=0.5):
    return ev(seq, "hypothesis", onset + seq, {"id": hid, "label": label_, "text": text, "confidence": conf, "citations": []})


def test_p2_ruled_out_sentences_that_end_in_a_stop_are_joined_by_a_space_not_a_semicolon():
    onset = time.time() - 30
    iid_ = mk_iid(onset, "9501")
    evs = events_for(onset, 0, mode="LIVE", recovered=False)
    evs += [_hypo(5, onset, "H1", "LIKELY", "The disk is filling because debug logging is on.", 0.8),
            _hypo(6, onset, "H2", "RULED OUT", "A bad deploy is ruled out: the deploy log shows no change.", 0.1),
            _hypo(7, onset, "H3", "RULED OUT", "Payments routing is fine: the probe answers", 0.1),
            _hypo(8, onset, "H4", "RULED OUT", "Is the cache cold? No!", 0.1),
            _hypo(9, onset, "H5", "RULED OUT", "A DNS fault is ruled out", 0.1)]
    w = make_world(incidents=[row_active(iid_, mode="LIVE")], details={iid_: detail(iid_, evs)},
                   chaos_status={"active_run": "r-fixture-0001"})
    t = _run_dashboard_dom(config(), world=w, script=[{"wait": 6}, {"snap": "a"}])["a"]
    got = t["ruledOutText"] or ""
    print("P2 RULED OUT", repr(got))
    assert got.startswith("Ruled out: "), got
    # a sentence that ends in . ! or ? gets a space after it; one that does not gets "; "
    assert "no change. Payments" in got and "answers; Is the cache cold? No! A DNS" in got, got
    assert ".;" not in got and "!;" not in got and "?;" not in got, got
    # the model's text stays in its own untrusted-text spans, one per sentence, with no joiner inside them
    assert t["ruledOutUntrusted"] == ["A bad deploy is ruled out: the deploy log shows no change.",
                                      "Payments routing is fine: the probe answers",
                                      "Is the cache cold? No!", "A DNS fault is ruled out"], t["ruledOutUntrusted"]

