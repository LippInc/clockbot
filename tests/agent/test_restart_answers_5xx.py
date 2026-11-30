"""The agent side of the serving-error guard: the restart's trigger check reads not_met (HTTP 500 while the process
runs), impact is failing, so the table has no fix that would run -- a HANDOVER goes out and pages the human once,
and nothing runs."""
from __future__ import annotations

from clockbot.agent import report as rep

from .fakemodel import Script, message, propose
from .fakeops import chk
from .test_live import alert, customers, events_of, finish, live, of_type, outcomes


async def test_a_hand_over_when_the_only_fixs_trigger_says_not_met(tmp_path):
    # The shape the guard produces on the ops API: the trigger names the serving error, so restart_service for
    # shop-green would not run, and customers are hurting (the view's impact lines fail).
    script = Script(brain=[message(propose("HANDOVER",
                                           reason="The app answers its health check with HTTP 500 while it runs; "
                                           "a restart would not clear that."))])
    clock, ops, m = live(tmp_path, script)
    ops.resolved["shop"] = "shop-green"
    ops.check_rules["restart_service:shop-green"] = [
        chk("trigger", "not_met",
            "shop-green answers its health check with HTTP 500 while it runs: the error is in what it serves, "
            "which a restart alone does not clear (an action's own when lines can say otherwise)", "readings")]
    customers(ops, 0.8)
    [iid] = m.on_alerts([alert("ShopMemoryHigh", color="green")])
    await finish(m)
    evs = events_of(tmp_path, iid)
    assert ops.ran() == [] and ops.approvals == {}
    assert script.of("checker") == [] and not script.overrun
    assert outcomes(evs) == [rep.HANDOVER]
    assert [p["kind"] for p in ops.pages] == ["your_turn"]
