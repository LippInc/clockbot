"""C-T1: the report's `cause` and `page_kind` on the sandbox file equal the grader's ground truth for the six graded
templates (harness/truth.yaml), now that the report reads them from the view and not from sandbox constants.

Each template's incident is built as the audit events a part-7 agent leaves on the sandbox file (action ids as ops:
switch_back, flag_log_level_info, flag_degraded_on, restart_service {service}, compress_logs {service}). The expected
values are read from truth.yaml in the test, never copied. See tests/agent/c_rig.py for the interface assumptions.
"""
from __future__ import annotations

import copy
import re
from pathlib import Path

import pytest
import yaml

from . import c_rig as rig
from .c_rig import alert, build_report, check, ev, line, sandbox_profile, service_item, view_of

TRUTH = yaml.safe_load((Path(__file__).resolve().parents[2] / "harness" / "truth.yaml").read_text(encoding="utf-8"))

IMPACT_FINE = {"state": "none", "errors": [], "lines": [
    {"reading": "client.success_ratio", "op": ">=", "value": 0.99, "actual": 1.0, "ok": True},
    {"reading": "client.checkout_p95_s", "op": "<", "value": 1.0, "actual": 0.2, "ok": True}]}


def outcome(op: str, params: dict, state: str, *checks: dict) -> dict:
    return {"op": op, "params": params, "state": state, "lockdown": False, "would_run": state == "met",
            "checks": [check("runbook_allows", "met", "listed in the runbook", "alertmanager+runbooks"), *checks]}


def when(reading: str, op: str, limit, detail: str, kind: str = "promql", state: str = "met") -> dict:
    return check(f"when {reading} {op} {limit}", state, detail, "readings", reading, kind)


def incident(alert_name: str, service: str, outcomes: list[dict], done: list[tuple], final: str,
             impact: dict | None = None, items: list[dict] | None = None, holding: bool = False) -> list[dict]:
    seq = iter(range(100))
    items = items or [service_item("shop", [line("shop.error_ratio_5xx", 0.2, "promql")])]
    events = [ev(next(seq), "incident_opened", alerts=[alert(alert_name, service)], mode="RULES", onset_ts=rig.T0 - 10),
              ev(next(seq), "evidence", items=items, called=["readings"]),
              ev(next(seq), "decision", kind="ACT" if done else "NO_ACTION", reason="the table", outcomes=outcomes,
                 impact=impact)]
    for op, params, words in done:
        events.append(ev(next(seq), "op_result", op=op, params=params, status="done", words=words))
    if done:
        events.append(ev(next(seq), "verify_result", status="RECOVERED", reason="every recovery line held",
                         last={"reads": [{"reading": "client.success_ratio", "query": "client.success_ratio",
                                          "op": ">=", "value": 1.0, "kind": "promql"}]}))
    if holding:
        events.append(ev(next(seq), "holding", until="the dependency is back and flag_degraded_off has run"))
    events.append(ev(next(seq), "outcome", outcome=final, reason="done"))
    return events


def payments(up: float) -> dict:
    return service_item("payments", [line("payments.up", up, "probe")])


def bad_deploy():
    return incident("ShopErrorRateHigh", "shop", [
        outcome("switch_back", {}, "met", rig.check("target_resolves", "met", "shop resolves on its platform", "driver",
                                                    None, "driver"),
                when("shop.error_ratio_5xx", ">", 0.02, "shop.error_ratio_5xx is 0.2"))],
        [("switch_back", {}, "roll shop back to its previous release")], "RESOLVED")


def disk_fill():
    return incident("ShopLogVolumeFull", "shop", [
        outcome("flag_log_level_info", {}, "met", when("shop.flag_log_level_info", "==", 0,
                                                       "shop.flag_log_level_info is 0")),
        outcome("compress_logs", {"service": "shop-blue"}, "met",
                check("rotated_files_present", "met", "3 rotated files in the folder of shop-blue", "driver", None,
                      "driver"))],
        [("flag_log_level_info", {}, "switch flag_log_level_info on"),
         ("compress_logs", {"service": "shop-blue"}, "compress the rotated logs of shop-blue")], "RESOLVED")


def memory_leak():
    return incident("ShopMemoryHigh", "shop", [
        outcome("restart_service", {"service": "shop-blue"}, "met",
                when("shop-blue.memory_high", "==", 1, "shop-blue.memory_high is 1"))],
        [("restart_service", {"service": "shop-blue"}, "restart shop-blue")], "RESOLVED")


def payments_down():
    return incident("PaymentsUnreachable", "payments", [
        outcome("flag_degraded_on", {}, "met", when("shop.flag_degraded_mode_on", "==", 0, "shop.flag_degraded_mode_on is 0"),
                when("payments.probe_1s", "==", 0, "payments.probe_1s is 0", "probe"))],
        [("flag_degraded_on", {}, "switch flag_degraded_on on")], "HOLDING", items=[payments(0)], holding=True)


def false_alarm():
    return incident("ShopErrorRateHigh", "shop", [
        outcome("switch_back", {}, "not_met", when("shop.error_ratio_5xx", ">", 0.02, "shop.error_ratio_5xx is 0.0",
                                                   state="not_met")),
        outcome("flag_degraded_on", {}, "not_met", when("payments.probe_1s", "==", 0, "payments.probe_1s is 1", "probe",
                                                        "not_met"))],
        [], "NO_ACTION", impact=IMPACT_FINE, items=[payments(1)])


def payments_slow():
    return incident("ShopLatencyHigh", "shop", [
        outcome("flag_degraded_on", {}, "met", when("shop.flag_degraded_mode_on", "==", 0, "shop.flag_degraded_mode_on is 0"),
                when("payments.probe_1s", "==", 0, "payments.probe_1s is 0", "probe"))],
        [("flag_degraded_on", {}, "switch flag_degraded_on on")], "HOLDING", items=[payments(1)], holding=True)


TEMPLATES = {"bad-deploy": bad_deploy, "disk-fill": disk_fill, "memory-leak": memory_leak,
             "payments-down": payments_down, "false-alarm": false_alarm, "payments-slow": payments_slow}


# The same sandbox file with every action id changed. A report that reads the file's verbs, readings and runbooks gives
# the same answers; one that carries the sandbox's own ids in a table does not.
RENAMED = {"switch_back": "back_to_previous", "restart_service": "bounce_container", "compress_logs": "squeeze_old_logs",
           "flag_log_level_info": "sw_verbosity_default", "flag_degraded_on": "sw_reduced_on",
           "flag_degraded_off": "sw_reduced_off", "flag_recommendations_off": "sw_extras_off",
           "flag_log_level_debug": "sw_verbosity_debug", "flag_recommendations_on": "sw_extras_on"}


def renamed_text() -> str:
    text = rig.SANDBOX_FILE.read_text(encoding="utf-8")
    for old, new in RENAMED.items():
        text = re.sub(r"(?<!verb: )(?<![A-Za-z0-9_])" + old + r"(?![A-Za-z0-9_])", new, text)  # a verb is not an id
    return text


def rename_events(events: list[dict]) -> list[dict]:
    out = copy.deepcopy(events)
    for e in out:
        for holder in [e["data"], *e["data"].get("outcomes", [])]:
            if holder.get("op") in RENAMED:
                holder["op"] = RENAMED[holder["op"]]
    return out


@pytest.fixture(params=["as_written", "ids_renamed"])
def variant(request, tmp_path):
    """(view, events -> events): the sandbox file as it is, and the same file with every action id changed."""
    if request.param == "as_written":
        return view_of(sandbox_profile()), (lambda events: events)
    from clockbot.profile import load
    path = tmp_path / "sandbox" / "clockbot.yaml"  # the demo platform is allowed only under a sandbox/ folder
    path.parent.mkdir()
    path.write_text(renamed_text(), encoding="utf-8", newline="\n")
    return view_of(load(path)), rename_events


@pytest.fixture
def view():
    return view_of(sandbox_profile())


def test_the_six_graded_templates_are_the_ones_these_tests_cover():
    """A guard on the fixture itself: if truth.yaml drops or renames a graded template, this says so."""
    assert set(TEMPLATES) <= set(TRUTH["templates"]) and len(TEMPLATES) == 6


@pytest.mark.parametrize("template", sorted(TEMPLATES))
def test_c_t1_cause_equals_the_grader_truth(template, variant):
    view, shape = variant
    truth = TRUTH["templates"][template]
    r = build_report(shape(TEMPLATES[template]()), view)
    assert r.cause == {"fault_class": truth["fault_class"], "target": truth["target"]}


@pytest.mark.parametrize("template", sorted(TEMPLATES))
def test_c_t1_page_kind_equals_the_grader_truth(template, variant):
    view, shape = variant
    truth = TRUTH["templates"][template]
    r = build_report(shape(TEMPLATES[template]()), view)
    assert r.page_kind == (None if truth["page"] == "none" else truth["page"])


def test_c_t1_lowering_the_log_level_is_not_running_with_a_reduced_app(variant):
    """A fix whose switch is not marked `degrades` leaves no "running with ... on" state and no fyi page."""
    view, shape = variant
    r = build_report(shape(disk_fill()), view)
    assert r.page_kind is None and r.need == "What I need from you: nothing, this is for your information."
    assert "safety switch" not in r.state_now and "running with" not in r.state_now


def test_c_t1_degraded_mode_holds_in_words_the_view_gives_and_names_its_undo(view):
    r = build_report(payments_down(), view)
    assert "flag_degraded_off" in r.state_now or "flag_degraded_off" in "\n".join(r.page_lines())
    assert "queued" not in r.state_now  # today's "orders are queued and charged when payments is back" is the shop's


def test_c_t1_the_dependency_label_follows_the_dependency_reading_at_decision(view):
    down = build_report(incident("PaymentsUnreachable", "payments", payments_down()[2]["data"]["outcomes"],
                                 [("flag_degraded_on", {}, "x")], "HOLDING", items=[payments(0)]), view)
    slow_alert_but_down = build_report(incident("ShopLatencyHigh", "shop", payments_slow()[2]["data"]["outcomes"],
                                                [("flag_degraded_on", {}, "x")], "HOLDING", items=[payments(0)]), view)
    # the alert's name does not decide: what payments.up read at decision does
    assert down.cause["fault_class"] == slow_alert_but_down.cause["fault_class"] == "dependency_down"
    up_again = build_report(incident("PaymentsUnreachable", "payments", payments_down()[2]["data"]["outcomes"],
                                     [("flag_degraded_on", {}, "x")], "HOLDING", items=[payments(1)]), view)
    assert up_again.cause["fault_class"] == "dependency_slow"
