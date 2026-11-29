"""Check-live fix run 2: what the drill on real open-source apps showed. Each case is red on the fix-run-1 tip (the
commit messages quote the line) and carries a known-bad twin."""
from clockbot.agent import report as rep

from .fakemodel import Script, message, propose
from .fakeops import chk
from .test_live import alert, events_of, finish, live, of_type, report_of


# ---- D2-3: no mid-word cuts --------------------------------------------------------------------------------------
def _long_reason():
    """401 characters; the 400th is inside the last word, "overflowing"."""
    filler = ("the queue keeps growing slowly " * 20)[:390]
    reason = filler[:389] + " " + "overflowing"
    assert len(reason) == 400 + 1 and reason[390:] == "overflowing" and reason[399] == "n"
    return reason


def test_d2_3_the_helper_cuts_at_the_last_word_and_marks_the_cut():
    reason = _long_reason()
    cut = rep.cut_words(reason, 400)
    assert len(cut) <= 400 and cut.endswith("…")
    assert "overflow" not in cut and cut[:-1] == reason[:len(cut) - 1].rstrip()    # a whole-word prefix, then the mark
    assert rep.cut_words("short text", 400) == "short text"
    assert rep.cut_words("x" * 450, 400) == "x" * 399 + "…"          # one word longer than the limit: cut at the limit
    assert rep.cut_words("a" * 399 + " b" * 5, 400).endswith("…")      # a boundary exactly at the cut is kept


def test_d2_3_known_bad_text_that_fits_is_never_touched():
    assert rep.cut_words("a" * 400, 400) == "a" * 400
    assert rep.cut_words("", 400) == ""


async def test_d2_3_a_models_hand_over_reason_is_cut_at_a_word_not_in_the_middle_of_one(tmp_path):
    reason = _long_reason()
    script = Script(brain=[message(propose("HANDOVER", reason=reason)), message(propose("HANDOVER", reason=reason))])
    clock, ops, m = live(tmp_path, script)
    ops.check_rules["switch_back"] = [chk("deploy_in_window", "not_met", "no deploy in the ledger", "platform ledger")]
    ops.check_rules["flag_degraded_on"] = [chk("dependency_failing", "not_met", "payments probe failed 0 of 3", "probe")]
    [iid] = m.on_alerts([alert("ShopErrorRateHigh")])
    await finish(m)
    r = report_of(tmp_path, iid)
    assert r["outcome"] == rep.HANDOVER
    [shown] = [x for x in r["page_lines"] if x.startswith("What I need from you")]
    assert shown.endswith("…") and "overflow" not in shown
    decision = of_type(events_of(tmp_path, iid), "decision")[-1]["reason"]
    assert decision.endswith("…") and len(decision) <= 400
