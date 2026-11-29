"""Check-live fix run 2, the hand-over of a failed fix: D2-1, D2-2, P-R1. Each is red on the fix-run-1 tip."""
import json

from clockbot.agent import report as rep

from .fakemodel import Script, cite, eid, hyp, message, propose, turn, verdict
from .fakeops import chk
from .test_live import (ERR, BLUE_UP, alert, events_of, finish, live, of_type, outcomes, report_of, s1)

CREDS_LOG = ('2027-01-15T08:00:02.000Z {"ts": "2027-01-15T08:00:02Z", "level": "error", "status": 500, '
             '"path": "/login", "msg": "database rejected the password for the app user"}')
REASON = ("The log says the database rejected the password for the app user, so the app cannot reach it. "
          "Rolling back is the table's choice and the only fix listed. If it fails, hand over to check the credentials.")


def _credential_turn(reason=REASON):
    def build(body):
        err, blue, logs = eid(body, "metrics", "shop"), eid(body, "probe", "shop-blue"), eid(body, "logs", "shop-green")
        return [hyp("H1", "Shop throws 5xx errors and the database rejects the app's password.", "ONE SOURCE",
                    [cite(err, ERR), cite(blue, BLUE_UP), cite(logs, "databaseˆrejectedˆtheˆpassword")]),
                propose("ACT", "switch_back", reason, ["H1"], [cite(err, ERR)])]
    return turn(build)


async def _running_fix(tmp_path, reason=REASON):
    script = Script(brain=[_credential_turn(reason)], checker=[verdict("yes")])
    clock, ops, m = live(tmp_path, script)
    s1(ops)
    ops.run_status["switch_back"] = "running"      # the fix is still running when its wait ends
    # Train 11: since incident-autonomy A, a running answer WITH a job id is waited for and verified (tests in
    # test_running_job.py); D2-1/D2-2 are about the answer that gives nothing to wait on, so it carries no job id here.
    run = ops.run_op

    async def no_job_id(*a, **k):
        got = await run(*a, **k)
        got.body.pop("job_id", None)
        return got
    ops.run_op = no_job_id
    ops.log_lines["shop-green"] = [CREDS_LOG]
    [iid] = m.on_alerts([alert("ShopErrorRateHigh")])
    await finish(m)
    return ops, iid


# ---- D2-1 ------------------------------------------------------------------------------------------------------
async def test_d2_1_a_fix_that_did_not_complete_hands_over_with_the_models_reason_and_its_fallback(tmp_path):
    ops, iid = await _running_fix(tmp_path)
    r = report_of(tmp_path, iid)
    assert r["outcome"] == rep.HANDOVER
    page, md = "\n".join(r["page_lines"]), (tmp_path / iid / "report.md").read_text(encoding="utf-8")
    for text in (page, md):
        assert "The log says the database rejected the password for the app user, so the app cannot reach it." in text
        assert "If it fails, hand over to check the credentials." in text
        assert "part untrusted" in text            # the reason quotes an app log: marked the way findings are
    assert r["cause"]["fault_class"] != "unknown" or "top finding" in md


async def test_d2_1_known_bad_a_fix_that_completed_adds_no_lead_to_the_page(tmp_path):
    script = Script(brain=[_credential_turn(), message(propose("HANDOVER", reason="Still failing; a person should look."))],
                    checker=[verdict("yes")])
    clock, ops, m = live(tmp_path, script)
    s1(ops)
    ops.log_lines["shop-green"] = [CREDS_LOG]
    [iid] = m.on_alerts([alert("ShopErrorRateHigh")])
    await finish(m)
    page = "\n".join(report_of(tmp_path, iid)["page_lines"])
    assert "If it fails, hand over" not in page




# ---- D2-2 ------------------------------------------------------------------------------------------------------
async def test_d2_2_an_op_still_running_when_its_wait_ends_reads_started_but_not_healthy_within_the_wait(tmp_path):
    ops, iid = await _running_fix(tmp_path)
    r = report_of(tmp_path, iid)
    [reason] = [d["reason"] for d in of_type(events_of(tmp_path, iid), "outcome")]
    assert reason == "roll shop back to its previous release (switch_back) started, but shop was not healthy within 45 s"
    assert "status running" not in "\n".join(r["page_lines"])


async def test_d2_2_known_bad_a_refused_op_keeps_its_own_reason(tmp_path):
    script = Script(brain=[_credential_turn()], checker=[verdict("yes")])
    clock, ops, m = live(tmp_path, script)
    s1(ops)
    ops.run_status["switch_back"] = "refused"
    [iid] = m.on_alerts([alert("ShopErrorRateHigh")])
    await finish(m)
    [reason] = [d["reason"] for d in of_type(events_of(tmp_path, iid), "outcome")]
    assert "did not complete" in reason and "started, but" not in reason


# ---- D2-1 (Cause line) and P-R1: a hand-over where no fix finished ------------------------------------------------
def _model_finding(text="The database refuses the app's password.", label="ONE SOURCE"):
    return ("hypothesis", {"id": "H1", "text": text, "label": label, "label_proposed": label, "ruled_out": False,
                           "citations": [{"eid": "E5", "quote": "q", "found": True, "exists": True, "trust": "TRUSTED"}],
                           "untrusted": [], "uncited": False, "rests_on": []})


def test_d2_1_a_hand_over_with_no_cause_label_but_a_finding_shows_the_top_finding_on_the_cause_line():
    from .test_report import VIEW, base
    r = rep.build("inc-x", base(outcome="HANDOVER", extra=[_model_finding()]), view=VIEW)
    assert r.cause == {"fault_class": "unknown", "target": "unknown"}
    assert r.cause_line() == "not proven; the top finding: [ONE SOURCE] The database refuses the app's password. (E5) (shop)"
    assert "Cause: not proven; the top finding: [ONE SOURCE] The database refuses" in r.markdown()
    assert "unknown on unknown" not in r.markdown()


def test_d2_1_known_bad_with_no_finding_at_all_the_cause_stays_unknown_and_nothing_is_invented():
    from .test_report import VIEW, base
    r = rep.build("inc-x", base(outcome="HANDOVER"), view=VIEW)
    # train10: cascade-page words an unknown cause "not settled" in the markdown (report.json's cause dict unchanged)
    assert r.top_finding == "" and "Cause: not settled" in r.markdown().splitlines()
    assert r.cause == {"fault_class": "unknown", "target": "unknown"} and "top finding" not in r.markdown()


def test_d2_1_the_strongest_finding_is_the_top_one_and_a_long_one_is_cut_at_a_word():
    from .test_report import VIEW, base
    long_ = "The upstream queue is saturated " * 12
    evs = base(outcome="HANDOVER", extra=[_model_finding("Weak guess.", "UNVERIFIED"),
                                          ("hypothesis", {**_model_finding(long_, "CONFIRMED")[1], "id": "H2"})])
    top = rep.build("inc-x", evs, view=VIEW).top_finding
    shown = top.rsplit(" (shop)", 1)[0]
    assert shown.startswith("[CONFIRMED] The upstream queue is saturated") and shown.endswith("…") and len(shown) <= 160
    assert shown[:-1].split()[-1] in {"The", "upstream", "queue", "is", "saturated"}   # a whole word, not "satur"


def test_p_r1_a_watch_mode_hand_over_gets_the_label_its_fix_would_have_had_marked_not_proven(tmp_path):
    from . import c_rig as rig
    from .test_reads_right import watch_events
    view = rig.view_of(rig.p_profile(tmp_path))
    r = rig.build_report(watch_events(), view)
    assert r.cause == {"fault_class": "service_down", "target": rig.P_SERVICE}
    assert f"Cause: service_down on {rig.P_SERVICE} (not proven: no fix ran)" in r.markdown()
    assert r.as_dict()["cause"] == {"fault_class": "service_down", "target": rig.P_SERVICE}


def test_p_r1_known_bad_a_fix_that_ran_keeps_its_plain_proven_label(tmp_path):
    from . import c_rig as rig
    view = rig.view_of(rig.p_profile(tmp_path, mode="auto", stateless=True))
    r = rig.build_report(rig.p_incident(), view)
    assert r.cause_unproven == "" and f"Cause: service_down on {rig.P_SERVICE}\n" in r.markdown()
