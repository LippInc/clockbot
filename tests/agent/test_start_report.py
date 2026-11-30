"""G8 and the runbook for the `start` verb, on the agent side.

After every start Clockbot ran on its own, the incident's report asks for one FYI page that says what crashed (the platform's
own record, taken from the `crashed` check the ops API judged), that Clockbot started it and (when the service has a health URL) it answers again, and that an owner
who stopped it on purpose should stop it again. A start a human approved (mode ask) is not told back to the human who said
yes; a start that did not finish is a hand-over like any other. A built-in alert's generated runbook tries the start before
the restart, and a file with no start action has the order it always had.
"""
from __future__ import annotations

import json

from clockbot.agent import report as rep
from clockbot.agent import rules
from clockbot.agent.appview import AppView
from clockbot.opsapi.agentview import profile_view
from clockbot.profile import load

from .test_report import chk, ev

YAML = """\
version: 1
app: {name: st}
services:
  db: {platform: {kind: docker, project: st, service: db}, stateful: true, health: "tcp://db:5432"}
  web: {platform: {kind: docker, project: st, service: web}, stateless: true, health: "http://web:8000/healthz"}
impact:
  - {reading: web.up, op: "==", value: 1}
alerts:
  sources: [{id: builtin, kind: builtin, rules: on}]
actions:
  restart_db: {verb: restart, targets: [db], mode: watch}
  start_db: {verb: start, targets: [db], mode: auto, budget: 1/h}
  start_web: {verb: start, targets: [web], mode: ask}
  restart_web: {verb: restart, targets: [web], mode: auto, budget: 2/h}
"""


def view_of_yaml(tmp_path, text=YAML):
    f = tmp_path / "clockbot.yaml"
    f.write_text(text, encoding="utf-8", newline="\n")
    return AppView(json.loads(json.dumps(profile_view(load(f)))))


def incident(op, status="done", outcome="RESOLVED", crash="db crashed (OOM-killed)", service="db"):
    checks = [chk("not_running", "met", f"{service} is not running", "driver"),
              chk("crashed", "met", crash, "driver"), chk("seen_running", "met", "seen", "driver")]
    return [ev(0, "incident_opened", alerts=[{"alertname": "ServiceDown", "service": service}], onset_ts=1_799_999_990.0),
            ev(1, "op_result", op=op, params={}, status=status, checks=checks, words=f"start {service} if it crashed ({op})"),
            ev(2, "verify_result", status="RECOVERED", reason="held"),
            ev(3, "outcome", outcome=outcome, reason="recovered")]


def test_a_start_that_ran_on_its_own_pages_an_fyi_saying_what_crashed(tmp_path):
    view = view_of_yaml(tmp_path)
    r = rep.build("inc-x", incident("start_db"), view=view)
    assert r.outcome == rep.RESOLVED and r.page_kind == "fyi"
    assert r.need == (f"{rep.NEED_NOTHING} db had crashed (OOM-killed); Clockbot started it and it answers its health check "
                      "again. If you stopped it on purpose, stop it again.")
    assert r.need in r.page_lines() and "fixed (" in r.state_now
    assert r.as_dict()["page_kind"] == "fyi"


def test_the_page_names_the_exit_code_of_a_crash_that_was_not_an_oom_kill(tmp_path):
    view = view_of_yaml(tmp_path)
    r = rep.build("inc-x", incident("start_db", crash="db crashed (exit 139)"), view=view)
    assert "db had crashed (exit 139); Clockbot started it" in r.need


def test_known_bad_a_resolved_incident_with_no_start_still_pages_nothing(tmp_path):
    """A clean restart fix wakes nobody, as before: only a start brings the FYI."""
    view = view_of_yaml(tmp_path)
    r = rep.build("inc-x", incident("restart_web", crash="x", service="web"), view=view)
    assert r.page_kind is None and r.need == rep.NEED_NOTHING


def test_a_start_a_human_approved_is_not_told_back_to_them(tmp_path):
    view = view_of_yaml(tmp_path)                                       # start_web is mode ask
    r = rep.build("inc-x", incident("start_web", crash="web crashed (exit 1)", service="web"), view=view)
    assert r.page_kind is None and "Clockbot started it" not in r.need


def test_a_start_that_failed_is_a_handover_not_an_fyi(tmp_path):
    view = view_of_yaml(tmp_path)
    evs = incident("start_db", status="failed", outcome="HANDOVER")
    r = rep.build("inc-x", evs, view=view)
    assert r.page_kind == "your_turn" and "Clockbot started it" not in r.need


def test_a_crash_check_with_no_readable_words_still_gives_the_sentence(tmp_path):
    view = view_of_yaml(tmp_path)
    evs = incident("start_db", crash="something else entirely")
    r = rep.build("inc-x", evs, view=view)
    assert "db had crashed (the platform's exit record); Clockbot started it" in r.need


def test_two_starts_in_one_incident_each_get_their_sentence_once(tmp_path):
    view = view_of_yaml(tmp_path, YAML.replace("start_web: {verb: start, targets: [web], mode: ask}",
                                               "start_web: {verb: start, targets: [web], mode: auto, budget: 1/h}"))
    evs = incident("start_db")
    web = incident("start_web", crash="web crashed (exit 1)", service="web")[1]
    web["seq"] = 10
    evs.insert(2, web)
    r = rep.build("inc-x", evs, view=view)
    assert "db had crashed (OOM-killed)" in r.need and "web had crashed (exit 1)" in r.need


def test_m3_a_service_with_no_health_check_is_not_told_it_is_healthy(tmp_path):
    """G7 checks only "running with a new start time" for a service with no health URL, so the page says exactly that."""
    text = YAML.replace(', health: "tcp://db:5432"', "")
    view = view_of_yaml(tmp_path, text)
    r = rep.build("inc-x", incident("start_db"), view=view)
    assert r.page_kind == "fyi"
    assert r.need == (f"{rep.NEED_NOTHING} db had crashed (OOM-killed); Clockbot started it and it is running again (it has "
                      "no health check, so Clockbot did not check that it answers). If you stopped it on purpose, stop it again.")
    assert "healthy" not in r.need and "answers its health check" not in r.need


def test_m3_a_wait_healthy_step_that_ran_counts_as_a_health_check_when_the_view_is_silent(tmp_path):
    evs = incident("start_db")
    evs[1]["data"]["steps"] = [{"step": "start", "ok": True}, {"step": "wait_running", "ok": True},
                               {"step": "wait_healthy", "ok": True}]
    r = rep.build("inc-x", evs, view=view_of_yaml(tmp_path, YAML.replace(', health: "tcp://db:5432"', "")))
    assert "answers its health check again" in r.need


def test_known_bad_m3_the_two_words_differ(tmp_path):
    with_h = rep.build("inc-x", incident("start_db"), view=view_of_yaml(tmp_path)).need
    without = rep.build("inc-x", incident("start_db"), view=view_of_yaml(tmp_path, YAML.replace(', health: "tcp://db:5432"', ""))).need
    assert with_h != without and "health check" in with_h and "no health check" in without


# ---- the runbook ------------------------------------------------------------------------------------------------------
def test_the_generated_runbook_tries_start_before_restart(tmp_path):
    view = view_of_yaml(tmp_path)
    assert view.verb_order.index("start") < view.verb_order.index("restart")
    entries = [a for a, _ in view.runbook_entries("ServiceDown", "db")]
    assert entries == ["start_db", "restart_db"]
    cands = rules.candidates([{"alertname": "ServiceDown", "service": "db", "status": "firing"}], view, None, set())
    assert [c.op for c in cands] == ["start_db", "restart_db"]


def test_a_file_without_a_start_action_has_the_order_it_always_had(tmp_path):
    view = view_of_yaml(tmp_path, YAML.replace("  start_db: {verb: start, targets: [db], mode: auto, budget: 1/h}\n", "")
                        .replace("  start_web: {verb: start, targets: [web], mode: ask}\n", ""))
    assert view.verb_order == ["rollback", "set_switch", "run_action", "restart", "scale", "compress_logs"]


# ---- L1: the docs sentence says what the code does -----------------------------------------------------------------------
def test_l1_the_promise_sentence_matches_the_code():
    from pathlib import Path
    root = Path(__file__).resolve().parents[2]
    for name in ("SAFETY.md", "README.md"):
        text = (root / name).read_text(encoding="utf-8")
        assert "only a crashed Docker or systemd service" in text, name
        assert "as its budget allows (the draft: 1 per hour)" in text and "an FYI page when it closes the incident" in text, name
        assert "never after a normal stop (exit 0, 130 or 143, or a kill)" in text, name
        assert "never after a clean stop; 1 per hour; an FYI page after each" not in text, name
        assert "runs on its own on any service" not in text, name
