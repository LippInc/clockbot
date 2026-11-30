"""train12, start-verb x incident-autonomy A: a start the ops API was still running when its 45 s wait ended (the start's
own verify may take up to 60 s) is waited for, and its job's own last word (`job_result` done) makes it a fix that ran.
The FYI page after a start Clockbot ran on its own must follow it there too: a slow-booting service started after a crash
pages the same FYI as a quick one. A job that failed, or that never said done, gives no start sentence."""
from __future__ import annotations

from clockbot.agent import report as rep

from .test_report import chk, ev
from .test_start_report import view_of_yaml

CHECKS = [chk("not_running", "met", "db is not running", "driver"),
          chk("crashed", "met", "db crashed (OOM-killed)", "driver"), chk("seen_running", "met", "seen", "driver")]


def slow_start(job_status: str | None, steps=None):
    evs = [ev(0, "incident_opened", alerts=[{"alertname": "ServiceDown", "service": "db"}], onset_ts=1_799_999_990.0),
           ev(1, "op_result", op="start_db", params={}, status="running", job_id="job-7", checks=CHECKS,
              steps=[{"step": "start", "status": "done"}], words="start db if it crashed (start_db)")]
    if job_status is not None:
        evs.append(ev(2, "job_result", job_id="job-7", status=job_status, words="start db if it crashed (start_db)",
                      steps=steps if steps is not None else [{"step": "start", "status": "done"},
                                                             {"step": "wait_running", "status": "done"},
                                                             {"step": "wait_healthy", "status": "done"}]))
    evs += [ev(3, "verify_result", status="RECOVERED", reason="held"), ev(4, "outcome", outcome="RESOLVED", reason="recovered")]
    return evs


def test_a_start_whose_job_ended_done_after_the_wait_pages_the_same_fyi(tmp_path):
    view = view_of_yaml(tmp_path)
    r = rep.build("inc-x", slow_start("done"), view=view)
    assert r.outcome == rep.RESOLVED and r.page_kind == "fyi"
    assert r.need == (f"{rep.NEED_NOTHING} db had crashed (OOM-killed); Clockbot started it and it answers its health check "
                      "again. If you stopped it on purpose, stop it again.")
    assert rep.start_fyi(slow_start("done"), view) == [r.need[len(rep.NEED_NOTHING) + 1:]]


def test_known_bad_a_start_whose_job_failed_or_never_ended_gives_no_start_sentence(tmp_path):
    view = view_of_yaml(tmp_path)
    assert rep.start_fyi(slow_start("failed"), view) == []
    assert rep.start_fyi(slow_start(None), view) == []


def test_the_job_steps_count_for_the_health_words_when_the_view_is_silent(tmp_path):
    """A service with no health line in the view: the job's own wait_healthy step (read from job_result) still counts."""
    view = view_of_yaml(tmp_path, open_yaml_without_db_health())
    said = rep.start_fyi(slow_start("done"), view)
    assert said and "answers its health check again" in said[0]
    said = rep.start_fyi(slow_start("done", steps=[{"step": "start", "status": "done"},
                                                   {"step": "wait_running", "status": "done"}]), view)
    assert said and "it has no health check" in said[0]


def open_yaml_without_db_health() -> str:
    from .test_start_report import YAML
    out = YAML.replace(', health: "tcp://db:5432"', "")
    assert out != YAML
    return out
