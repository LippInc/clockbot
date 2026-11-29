"""A page whose outside send failed is not a page the human has: the ops API answers `send_failed` (the page is in
its local record and the dashboard, the setup file's sink did not take it), and the repeat-page backstop counts only
a page the ops API answered `sent`. So the next hand-over for the same fault pages again, inside the window."""
from clockbot.agent import report as rep
from clockbot.agent.opsclient import OpResult

from .test_one_page import evs, handed_over, of_type, outcomes, setup


def failing_first_send(ops):
    sent = ops.page
    calls = {"n": 0}

    async def page(incident_id, kind, title, lines, idempotency_key):
        calls["n"] += 1
        if calls["n"] == 1:
            ops.pages.append({"incident_id": incident_id, "kind": kind, "title": title, "lines": lines,
                              "key": idempotency_key})
            return OpResult(200, {"status": "send_failed", "delivery": {"status": "failed", "sink": "ntfy",
                                                                         "why": "connect failed", "attempts": 2}})
        return await sent(incident_id, kind, title, lines, idempotency_key)
    ops.page = page


async def test_a_hand_over_whose_send_failed_does_not_hold_back_the_next_one(tmp_path):
    clock, ops, m = setup(tmp_path)
    failing_first_send(ops)
    a = await handed_over(m, "ShopLatencyHigh", "a")
    assert m.incidents[a].paged_kind is None  # the ops API took it locally; no person was reached
    [page] = of_type(evs(tmp_path, a), "page")
    assert page["status"] == "send_failed"
    clock.t += 180  # inside the ten-minute window, the first alert still firing
    b = await handed_over(m, "ShopErrorRateHigh", "b")
    assert [(p["incident_id"], p["kind"]) for p in ops.pages] == [(a, "your_turn"), (b, "your_turn")]
    e = evs(tmp_path, b)
    assert outcomes(e) == [rep.HANDOVER] and of_type(e, "page_held_back") == []
    assert m.incidents[b].paged_kind == "your_turn"


async def test_control_a_sent_hand_over_still_holds_back_the_next_one(tmp_path):
    clock, ops, m = setup(tmp_path)
    a = await handed_over(m, "ShopLatencyHigh", "a")
    assert m.incidents[a].paged_kind == "your_turn"
    clock.t += 180
    b = await handed_over(m, "ShopErrorRateHigh", "b")
    assert [p["incident_id"] for p in ops.pages] == [a]
    assert of_type(evs(tmp_path, b), "page_held_back")
