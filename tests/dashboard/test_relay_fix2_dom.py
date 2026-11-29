"""Fix run 2 on the demo relay: the Opus re-review of fix run 1 (demo-relay-fix1-review.md), through the DOM.

Findings in this file: N2 another visitor's later run claimed as the tab's own (and its old reveal kept), N3 a VOID card
naming the fault while its run is in flight, N4 "a hidden fault" printed next to the reveal, N6 a dead card service
locking the buttons, N7 the reveal's own-run check on its own, N13 the "unknown on unknown" cause line.
Each was RED on 372dd0c first; the failing lines are in the lane return file.
"""
from __future__ import annotations

import time

from .test_relay_dom import (break_resp, card, cards_payload, detail, events_for, make_world, mk_iid, report_for,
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
