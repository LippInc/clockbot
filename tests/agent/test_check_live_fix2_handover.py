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
    ops.log_lines["shop-green"] = [CREDS_LOG]
    [iid] = m.on_alerts([alert("ShopErrorRateHigh")])
    await finish(m)
    return ops, iid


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
