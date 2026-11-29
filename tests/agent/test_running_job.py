"""A fix the ops API still ran after its 45 s answer is waited for and checked, not handed over.

The ops API answers `status: running` with a job id when the job outlives `wait_s`. The agent counts that as a fix
made, tries no further fix, and the verify reads the job once per poll (`GET /v1/jobs/{id}`): done -> the verify goes
on as normal, its normal window counted from the job's end; failed -> NOT recovered at once, the hand-over names the
job; still running `Limits.running_job_extra_s` after the verify began (the job body names no limit of its own) -> a
hand-over. `Limits.verify_max_s` is not part of that wait: it counts from the job's end.
"""
import asyncio
import json
import re

from clockbot.agent import incident as incmod
from clockbot.agent import report as rep
from clockbot.agent.appview import AppView
from clockbot.agent.audit import read_events
from clockbot.agent.opsclient import OpResult

from .fakemodel import Script, gateway
from .fakeops import ProfileOps, ViewClock
from .p7kit import chk
from .test_live import alert as live_alert, healthy as live_healthy, s1, s1_turn

SWITCH_BACK_WORDS = "roll shop back to its previous release (switch_back)"


def alert(name, fp="fp1", status="firing", service="shop", **labels):
    return {"alertname": name, "fingerprint": fp, "status": status, "service": service,
            "labels": {"alertname": name, "service": service, **labels},
            "starts_at": "2027-01-15T08:00:00Z", "annotations": {"summary": "shop errors"}}


class JobOps(ProfileOps):
    """The profile-mode stand-in whose run of an op in `run_status` answers `running` with a job id, and whose
    `GET /v1/jobs/{id}` answers by the clock: `end = (seconds after the run, status, error)`; None = never ends."""

    def __init__(self, clock):
        super().__init__("sandbox", clock)
        self.end: tuple | None = None
        self.started: float | None = None
        self.job_reads: list[float] = []
        self.no_job_id = False
        self.api_wait_s = 0.0   # the time the ops API's own wait takes before it answers `running`

    async def run_op(self, op, params, incident_id, idempotency_key, reason, approval_id=None, wait_s=45.0):
        began = self.clock()
        r = await super().run_op(op, params, incident_id, idempotency_key, reason, approval_id, wait_s)
        if r.body.get("status") == "running":
            self.started = began
            self.clock.t += self.api_wait_s
            if self.no_job_id:
                r.body.pop("job_id")
        return r

    async def job(self, job_id):
        self.job_reads.append(self.clock())
        body = {"job_id": job_id, "op": "switch_back", "params": {}, "status": "running", "steps": [], "pending": [],
                "error": None}
        if self.end and self.clock() - self.started >= self.end[0]:
            body.update(status=self.end[1], error=self.end[2] if len(self.end) > 2 else None)
        return body


def healthy(ops, member="shop-green"):
    ops.resolved["shop"] = member
    ops.set(**{"shop-green.up": 1, "shop-blue.up": 1, "payments.up": 1, "shop.log_volume_ratio": 0.4,
               "shop.memory_used_ratio": 0.3})


def world(tmp_path, mode="RULES", end=(60, "done"), model=None, **limits):
    """A bad deploy whose switch back runs for longer than the ops API's wait. Customers are hurt until the job's end."""
    clock = ViewClock()
    ops = JobOps(clock)
    healthy(ops)
    ops.end = end
    ops.run_status["switch_back"] = "running"
    ops.check_rules["switch_back"] = [chk("deploy_in_window", "met", "deploy 7 (v1 to v2)", "platform ledger"),
                                      chk("errors_on_new_version", "met", "5xx share on green is 41.0%", "prometheus")]
    ops.on_run["switch_back"] = lambda p: ops.resolved.__setitem__("shop", "shop-blue")
    ended_at = end[0] if end and end[1] == "done" else 10 ** 9
    ops.set(**{"client.success_ratio": lambda t: 1.0 if ops.started is not None and t >= ops.started + ended_at else 0.5,
               "client.checkout_p95_s": 0.2})
    lim = incmod.Limits(**{"settle_s": 1, "handover_settle_s": 0, "repeat_page_s": 0, **limits})
    m = incmod.Manager(ops, AppView(ops.view), tmp_path, clock=clock, sleep=clock.sleep, limits=lim, mode=mode,
                       model=model)
    return clock, ops, m


async def finish(m, timeout=10.0):
    tasks = [i.task for i in m.incidents.values() if i.task]
    await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), timeout)


def evs_of(tmp_path, iid):
    return read_events(tmp_path / iid / "audit.jsonl")


def outcome_of(evs):
    return [(e["data"]["outcome"], e["data"]["reason"]) for e in evs if e["type"] == "outcome"]


def report_of(tmp_path, iid):
    return json.loads((tmp_path / iid / "report.json").read_text(encoding="utf-8"))


# ---- 1: done a minute later -> resolved ----------------------------------------------------------------------
async def test_a_fix_still_running_after_the_wait_is_waited_for_and_resolves_when_the_job_is_done(tmp_path):
    clock, ops, m = world(tmp_path, end=(60, "done"))
    [iid] = m.on_alerts([alert("ShopErrorRateHigh")])
    await finish(m)
    evs = evs_of(tmp_path, iid)
    assert [o for o, _ in outcome_of(evs)] == [rep.RESOLVED] and ops.pages == []
    assert ops.ran() == ["switch_back"]
    assert [e["data"]["status"] for e in evs if e["type"] == "job_result"] == ["done"]
    assert clock.t - ops.started >= 60                       # the verify did wait for the job
    r = report_of(tmp_path, iid)
    assert rep.RAN_LONG_LINE.format(words=SWITCH_BACK_WORDS) in r["findings"]
    assert [a["status"] for a in r["actions"]] == ["done"] and r["page_kind"] is None
    assert r["times"]["first fix done"]


async def test_the_job_is_read_once_per_verify_poll(tmp_path):
    clock, ops, m = world(tmp_path, end=(60, "done"))
    m.on_alerts([alert("ShopErrorRateHigh")])
    await finish(m)
    reads = ops.job_reads
    assert len(reads) >= 2 and all(b - a >= m.limits.verify_poll_s for a, b in zip(reads, reads[1:]))
    # once the job ended done, the verify reads it no more
    assert sum(1 for t in reads if t >= ops.started + 60) == 1


# ---- 2: the job fails -> a hand-over that names it -----------------------------------------------------------
async def test_a_job_that_fails_while_waited_for_ends_the_verify_at_once_and_the_hand_over_names_it(tmp_path):
    clock, ops, m = world(tmp_path, end=(90, "failed", "the router did not answer"))
    [iid] = m.on_alerts([alert("ShopErrorRateHigh")])
    await finish(m)
    evs = evs_of(tmp_path, iid)
    [(outcome, reason)] = outcome_of(evs)
    assert outcome == rep.HANDOVER
    assert f"{SWITCH_BACK_WORDS} did not complete (the router did not answer)" in reason
    assert not reason.startswith("the fix did not verify")
    assert 90 <= clock.t - ops.started < 100                  # ended at the job's end, not at a deadline
    assert [e["data"]["status"] for e in evs if e["type"] == "verify_result"] == ["NOT_RECOVERED"]
    assert [p["kind"] for p in ops.pages] == ["your_turn"]
    assert [a["status"] for a in report_of(tmp_path, iid)["actions"]] == ["failed"]


# ---- 3: still running at the stretched deadline ---------------------------------------------------------------
async def test_a_job_still_running_when_the_stretched_deadline_ends_is_a_hand_over(tmp_path):
    clock, ops, m = world(tmp_path, end=None, verify_max_s=120, running_job_extra_s=300)
    [iid] = m.on_alerts([alert("ShopErrorRateHigh")])
    await finish(m)
    evs = evs_of(tmp_path, iid)
    [(outcome, reason)] = outcome_of(evs)
    assert outcome == rep.HANDOVER and "still running" in reason and SWITCH_BACK_WORDS in reason
    assert 300 <= clock.t - ops.started < 310                 # the job's own wait, then no more
    assert ops.ran() == ["switch_back"] and [p["kind"] for p in ops.pages] == ["your_turn"]


async def test_the_normal_verify_time_counts_from_the_end_of_the_job(tmp_path):
    # the job ends at 200 s; customers never recover: the verify gives its normal 120 s from there, then hands over
    clock, ops, m = world(tmp_path, end=(200, "done"), verify_max_s=120, running_job_extra_s=300)
    ops.set(**{"client.success_ratio": 0.5})
    [iid] = m.on_alerts([alert("ShopErrorRateHigh")])
    await finish(m)
    [(outcome, reason)] = outcome_of(evs_of(tmp_path, iid))
    assert outcome == rep.HANDOVER and "not recovered after" in reason
    assert 320 <= clock.t - ops.started < 330


# ---- 4: a kill during the wait ----------------------------------------------------------------------------------
async def test_a_kill_during_the_wait_closes_as_killed_and_runs_no_further_op(tmp_path):
    clock, ops, m = world(tmp_path, end=None)
    [iid] = m.on_alerts([alert("ShopErrorRateHigh")])
    for _ in range(500):
        await asyncio.sleep(0)
        if m.incidents[iid].phase == incmod.VERIFYING and ops.job_reads:
            break
    assert m.incidents[iid].phase == incmod.VERIFYING
    assert await m.kill("judge", clock.t) == [iid]
    evs = evs_of(tmp_path, iid)
    assert [o for o, _ in outcome_of(evs)] == [rep.KILLED]
    assert [e["type"] for e in evs].count("killed") == 1
    assert ops.ran() == ["switch_back"]


async def test_a_kill_during_the_job_wait_does_not_claim_the_result_was_checked(tmp_path):
    clock, ops, m = world(tmp_path, end=None)
    [iid] = m.on_alerts([alert("ShopErrorRateHigh")])
    for _ in range(500):
        await asyncio.sleep(0)
        if m.incidents[iid].phase == incmod.VERIFYING and ops.job_reads:
            break
    assert await m.kill("judge", clock.t) == [iid]
    evs = evs_of(tmp_path, iid)
    assert [o for o, _ in outcome_of(evs)] == [rep.KILLED]
    assert [e for e in evs if e["type"] == "job_result"] == []
    findings = report_of(tmp_path, iid)["findings"]
    assert rep.RAN_LONG_LINE.format(words=SWITCH_BACK_WORDS) not in findings
    assert rep.RAN_LONG_KILLED_LINE.format(words=SWITCH_BACK_WORDS) in findings


async def test_a_job_still_running_when_the_wait_ends_does_not_claim_the_result_was_checked(tmp_path):
    clock, ops, m = world(tmp_path, end=None, verify_max_s=120, running_job_extra_s=300)
    [iid] = m.on_alerts([alert("ShopErrorRateHigh")])
    await finish(m)
    evs = evs_of(tmp_path, iid)
    assert [o for o, _ in outcome_of(evs)] == [rep.HANDOVER] and [e for e in evs if e["type"] == "job_result"] == []
    findings = report_of(tmp_path, iid)["findings"]
    assert rep.RAN_LONG_LINE.format(words=SWITCH_BACK_WORDS) not in findings
    assert rep.RAN_LONG_UNFINISHED_LINE.format(words=SWITCH_BACK_WORDS) in findings


async def test_a_job_that_failed_is_a_result_that_was_checked(tmp_path):
    clock, ops, m = world(tmp_path, end=(60, "failed", "the rollback timed out"))
    [iid] = m.on_alerts([alert("ShopErrorRateHigh")])
    await finish(m)
    evs = evs_of(tmp_path, iid)
    assert [e["data"]["status"] for e in evs if e["type"] == "job_result"] == ["failed"]
    assert rep.RAN_LONG_LINE.format(words=SWITCH_BACK_WORDS) in report_of(tmp_path, iid)["findings"]


async def test_the_age_the_hand_over_states_counts_from_the_start_of_the_run_not_from_the_ops_api_answer(tmp_path):
    clock, ops, m = world(tmp_path, end=None, verify_max_s=120, running_job_extra_s=300)
    ops.api_wait_s = 45.0   # the ops API held the call for its 45 s, then answered running
    [iid] = m.on_alerts([alert("ShopErrorRateHigh")])
    await finish(m)
    [(outcome, reason)] = outcome_of(evs_of(tmp_path, iid))
    n = float(re.search(r"\((\d+) s after it started\)", reason).group(1))
    assert outcome == rep.HANDOVER and n >= 345                  # 45 s of the ops API's wait + the 300 s of the job wait
    assert abs(n - (clock.t - ops.started)) <= 6                 # the figure is the job's real age, not 45 s short


# ---- 5: no second fix after a running one -------------------------------------------------------------------------
async def test_no_second_fix_is_tried_after_a_running_one(tmp_path):
    clock, ops, m = world(tmp_path, end=(60, "done"))
    # a second fix is met too (the rules table would run it after the first)
    ops.disk_data = {"size_bytes": 100, "used_ratio": 0.93, "folders": {"shop-green": [{"name": "app.log"}, {"name": "app.log.1"}],
                                                                       "shop-blue": [{"name": "app.log"}]}}
    ops.check_rules["flag_log_level_info"] = [chk("already_in_place", "met", "log_level is debug", "platform")]
    ops.check_rules["compress_logs:shop-green"] = [chk("log_volume_full", "met", "log volume 93% full", "disk")]
    ops.run_status = {"flag_log_level_info": "running"}
    ops.set(**{"shop.log_volume_ratio": 0.5})
    [iid] = m.on_alerts([alert("ShopLogVolumeFull")])
    await finish(m)
    assert ops.ran() == ["flag_log_level_info"]
    assert [o for o, _ in outcome_of(evs_of(tmp_path, iid))] == [rep.RESOLVED]


async def test_no_second_fix_in_a_restart_loop_after_a_running_one(tmp_path):
    clock, ops, m = world(tmp_path, mode="RESTART_LOOP", end=(60, "done"))
    ops.run_status = {"restart_service:shop-green": "running"}
    ops.live_alerts = {"firing": [{"fingerprint": "fp1"}], "recently_resolved": []}
    ops.resolved["shop"] = "shop-green"
    ops.set(**{"client.success_ratio": lambda t: 1.0 if ops.started is not None and t >= ops.started + 60 else 0.5})
    [iid] = m.on_alerts([alert("ShopMemoryHigh")])
    await finish(m)
    assert ops.ran() == ["restart_service:shop-green"]
    assert [o for o, _ in outcome_of(evs_of(tmp_path, iid))] == [rep.RESOLVED]


# ---- 6: running with no job id keeps today's hand-over ----------------------------------------------------------
async def test_running_with_no_job_id_is_the_hand_over_it_always_was(tmp_path):
    clock, ops, m = world(tmp_path, end=(60, "done"))
    ops.no_job_id = True
    [iid] = m.on_alerts([alert("ShopErrorRateHigh")])
    await finish(m)
    [(outcome, reason)] = outcome_of(evs_of(tmp_path, iid))
    # train 11: the hand-over's words are check-live D2-2's (main) for a running answer, never "status running"
    assert outcome == rep.HANDOVER and reason == f"{SWITCH_BACK_WORDS} started, but shop was not healthy within 45 s"
    assert ops.job_reads == []


# ---- 7: LIVE, and after an approval -----------------------------------------------------------------------------
async def test_in_live_mode_a_running_fix_is_waited_for_and_no_second_model_fix_is_asked_for(tmp_path):
    clock = ViewClock()
    ops = JobOps(clock)
    live_healthy(ops)
    s1(ops)
    ops.run_status["switch_back"] = "running"
    ops.end = (60, "done")
    ops.set(**{"client.success_ratio": lambda t: 1.0 if ops.started is not None and t >= ops.started + 60 else 0.5,
               "client.checkout_p95_s": 0.2})
    from .fakemodel import verdict
    script = Script(brain=[s1_turn()], checker=[verdict("yes")])
    gw = gateway(tmp_path, script, clock)
    lim = incmod.Limits(settle_s=1, handover_settle_s=0, repeat_page_s=0)
    m = incmod.Manager(ops, AppView(ops.view), tmp_path, clock=clock, sleep=clock.sleep, limits=lim, mode="LIVE",
                       model=gw)
    [iid] = m.on_alerts([live_alert("ShopErrorRateHigh")])
    await finish(m)
    evs = evs_of(tmp_path, iid)
    assert ops.ran() == ["switch_back"]
    assert [o for o, _ in outcome_of(evs)] == [rep.RESOLVED] and ops.pages == []
    assert rep.RAN_LONG_LINE.format(words=SWITCH_BACK_WORDS) in report_of(tmp_path, iid)["findings"]
    assert not script.overrun


async def test_after_an_approval_a_running_fix_is_waited_for_and_resolves(tmp_path):
    clock, ops, m = world(tmp_path, mode="ALWAYS_ASK", end=(60, "done"))
    ops.approval_answer = "approved"
    [iid] = m.on_alerts([alert("ShopErrorRateHigh")])
    await finish(m)
    evs = evs_of(tmp_path, iid)
    assert [o for o, _ in outcome_of(evs)] == [rep.WAITING, rep.RESOLVED]
    assert ops.ran() == ["switch_back"] and ops.run_approvals == list(ops.approvals)
    assert [e["data"]["status"] for e in evs if e["type"] == "job_result"] == ["done"]
