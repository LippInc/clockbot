"""R1-R7 (map section 5): an incident on app P reads right, in the report and the page.

App P is VictoriaMetrics, set up by `init` (tests/agent/fixtures/app_p/clockbot.yaml, never edited; copies with one
line changed are built in the test, see c_rig.py). The reporter builds from the incident's audit events, so each check
builds the events a ServiceDown on victoriametrics leaves (c_rig.p_incident) and reads what the report says.

## Interface assumptions
All of them are listed at the top of tests/agent/c_rig.py (the view constructor, `report.build(..., view=)`, the
part-7 audit fields). Nothing in this module reads a name the map does not give, except those.
"""
from __future__ import annotations

import json
import re

import pytest

from clockbot.agent import report as rep

from . import c_rig as rig
from .c_rig import (IMPACT_UNKNOWN, P_ACTION, P_SERVICE, P_WORDS, build_report, check, ev, impact_down, line,
                    p_incident, p_items, p_profile, restart_outcome, sandbox_words_in, service_item, view_of)


@pytest.fixture
def auto_view(tmp_path):
    return view_of(p_profile(tmp_path, mode="auto", stateless=True))


@pytest.fixture
def ask_view(tmp_path):
    return view_of(p_profile(tmp_path, mode="ask"))


@pytest.fixture
def watch_view(tmp_path):
    return view_of(p_profile(tmp_path))  # as `init` wrote it: every action in watch mode


@pytest.fixture
def noimpact_view(tmp_path):
    return view_of(p_profile(tmp_path, mode="auto", stateless=True, impact=False))


def everything_said(r) -> str:
    return "\n".join([r.markdown(), *r.page_lines(), json.dumps(r.actions)])


def waiting_events(**kw):
    tail = [("approval_requested", {"approval_id": "ap-0123abcd", "op": P_ACTION, "params": {"service": P_SERVICE},
                                    "words": P_WORDS, "question": f"{P_WORDS}?", "readings": []})]
    return p_incident(outcome="WAITING", ran=False, verified=False, tail=tail,
                      reason=f"{P_WORDS} is waiting for a human's answer", **kw)


def watch_events(**kw):
    tail = [("op_result", {"op": P_ACTION, "params": {"service": P_SERVICE}, "status": "refused",
                           "reason": "mode_watch", "allow_cmd": rig.P_ALLOW, "words": P_WORDS})]
    return p_incident(outcome="HANDOVER", ran=False, verified=False, tail=tail,
                      reason=f"{P_WORDS} is in watch mode: it only reports what it would do", **kw)


# ---- R1: the title and the page's first line ------------------------------------------------------------------
def test_r1_title_and_first_page_line_name_the_alert_and_its_service(auto_view):
    r = build_report(p_incident(), auto_view)
    assert r.title == "ServiceDown on victoriametrics"
    assert r.page_lines()[0].startswith("ServiceDown on victoriametrics: ")


@pytest.mark.parametrize("service", ["grafana", "vmalert", "alertmanager"])
def test_r1_the_title_follows_the_alert_not_a_file_of_runbooks(auto_view, service):
    r = build_report(p_incident(service=service), auto_view)
    assert r.title == f"ServiceDown on {service}"


def test_r1_two_alerts_each_carry_their_own_service(auto_view):
    events = p_incident()
    events.insert(2, ev(2, "alert_attached", alerts=[rig.alert("ServiceDown", "vmalert")], phase="active"))
    r = build_report(events, auto_view)
    assert r.title == "ServiceDown on victoriametrics + ServiceDown on vmalert"


@pytest.mark.parametrize("which", ["auto", "ask", "watch", "no_impact", "logs_failed"])
def test_r1_no_word_of_the_demo_shop_on_the_page_or_in_the_report(which, auto_view, ask_view, watch_view,
                                                                 noimpact_view):
    cases = {"auto": (p_incident(), auto_view), "ask": (waiting_events(), ask_view),
             "watch": (watch_events(), watch_view),
             "no_impact": (p_incident(impact=IMPACT_UNKNOWN), noimpact_view),
             "logs_failed": (p_incident(items=p_items(failed_logs=True)), auto_view)}
    events, view = cases[which]
    assert sandbox_words_in(everything_said(build_report(events, view))) == []


# ---- R2: the state now ------------------------------------------------------------------------------------------
def test_r2_state_now_says_what_was_done_in_p_words_and_that_the_impact_lines_hold(auto_view):
    r = build_report(p_incident(), auto_view)
    assert P_WORDS in r.state_now
    assert "every impact line holds again" in r.state_now or "victoriametrics answers its health check again" in r.state_now
    assert P_ACTION not in r.state_now  # the bare action id is not words
    assert not {"slo", "degraded mode"} & {w for w in rig.SANDBOX_WORDS if rig.has_word(r.state_now, w)}


def test_r2_a_file_with_no_impact_lines_never_says_customers_are_back(noimpact_view):
    r = build_report(p_incident(impact=IMPACT_UNKNOWN), noimpact_view)
    assert "victoriametrics answers its health check again" in r.state_now
    assert "impact line" not in r.state_now and "customers" not in r.state_now
    assert not rig.has_word(r.state_now, "slo")


def test_r2_the_action_words_come_from_the_view_when_the_audit_gave_none(auto_view):
    r = build_report(p_incident(words=False), auto_view)
    assert P_WORDS in r.state_now and P_ACTION not in r.state_now
    assert [a["words"] for a in r.actions] == [P_WORDS]


# ---- R3: what Clockbot needs from you, and the page kind ----------------------------------------------------------
def test_r3_a_clean_auto_fix_needs_nothing_and_sends_no_page(auto_view):
    r = build_report(p_incident(), auto_view)  # P declares no `degrades`: a plain restart is not an fyi
    assert r.need == rep.NEED_NOTHING and r.page_kind is None


def test_r3_ask_mode_asks_for_a_decision_and_names_the_action_id(ask_view):
    r = build_report(waiting_events(), ask_view)
    assert r.page_kind == "decision"
    assert rep.NEED_DECISION in r.need and P_ACTION in r.need
    assert P_ACTION in "\n".join(r.page_lines())


def test_r3_watch_mode_hands_over_with_the_fix_named_and_the_command_that_allows_it(watch_view):
    r = build_report(watch_events(), watch_view)
    assert r.page_kind in ("decision", "your_turn")
    assert rig.P_ALLOW in r.need and rig.P_ALLOW in "\n".join(r.page_lines())
    assert P_WORDS in r.state_now or P_WORDS in r.need


def test_r3_a_hand_over_with_no_command_to_give_does_not_invent_one(watch_view):
    events = p_incident(outcome="HANDOVER", ran=False, verified=False, reason="nothing in the runbook fits")
    r = build_report(events, watch_view)
    assert r.page_kind == "your_turn" and "tools/setup.py allow" not in r.need


# ---- R4: the structured cause --------------------------------------------------------------------------------------
def test_r4_a_restart_on_a_down_service_is_service_down_on_that_service(auto_view):
    assert build_report(p_incident(), auto_view).cause == {"fault_class": "service_down", "target": P_SERVICE}


@pytest.mark.parametrize("service", ["grafana", "vmalert"])
def test_r4_the_target_is_the_alerts_service(auto_view, service):
    assert build_report(p_incident(service=service), auto_view).cause == {"fault_class": "service_down",
                                                                          "target": service}


def test_r4_a_restart_that_met_on_memory_is_a_memory_leak(auto_view):
    out = restart_outcome(trigger_reading=f"{P_SERVICE}.memory_ratio", trigger_detail="memory at 91% of its limit",
                          trigger_kind="runtime")
    r = build_report(p_incident(outcomes=[out], items=p_items(memory=0.91, up=1.0)), auto_view)
    assert r.cause == {"fault_class": "memory_leak", "target": P_SERVICE}


# ---- R5: findings and ruled-out ----------------------------------------------------------------------------------
def test_r5_the_finding_names_the_fix_in_words_and_its_readings(auto_view):
    r = build_report(p_incident(), auto_view)
    fix = next(f for f in r.findings if P_WORDS in f)
    assert "victoriametrics is down" in fix and "starts_10m" in fix
    assert P_ACTION not in fix


def test_r5_strength_follows_the_kinds_of_the_readings_not_the_source_string(auto_view):
    two_kinds = build_report(p_incident(), auto_view)
    fix = next(f for f in two_kinds.findings if P_WORDS in f)
    assert fix.startswith("[CONFIRMED] ")  # a probe reading and a runtime reading
    no_kinds = build_report(p_incident(outcomes=[restart_outcome(with_kinds=False)]), auto_view)
    fix = next(f for f in no_kinds.findings if P_WORDS in f)
    assert not fix.startswith("[CONFIRMED]")  # every line says only `readings`: one source at most


def test_r5_no_word_of_the_client_metrics_when_the_app_declares_other_impact_lines(auto_view):
    r = build_report(p_incident(), auto_view)
    said = "\n".join([*r.findings, *r.ruled_out, *r.not_checked, *r.timeline])
    assert not re.search(r"client metrics|success ratio|checkout|switch traffic back", said, re.I)
    assert any("impact line" in f and "holds" in f for f in r.findings) or any("impact" in f for f in r.findings)


def test_r5_a_fix_that_did_not_fit_is_ruled_out_in_words_with_its_value_and_source(auto_view):
    other = restart_outcome(action="restart_alertmanager", service="alertmanager", state="not_met",
                            trigger_reading="alertmanager.up", trigger_detail="no trigger reads failing (alertmanager "
                            "up, memory 12%, no OOM)", trigger_kind="probe")
    events = p_incident(outcomes=[restart_outcome(), other])
    r = build_report(events, auto_view)
    assert len(r.ruled_out) == 1
    assert r.ruled_out[0].startswith("restart alertmanager: ruled out, ")
    assert "no trigger reads failing" in r.ruled_out[0] and "restart_alertmanager" not in r.ruled_out[0]


# ---- R6: what was not checked ----------------------------------------------------------------------------------------
def test_r6_nothing_is_not_checked_when_every_source_the_bundle_read_answered(auto_view):
    r = build_report(p_incident(), auto_view)
    assert r.not_checked == []  # no "flags: never read", no "ledger: never read", no "metric ...: no data"


def test_r6_a_source_that_was_read_and_failed_is_listed_and_nothing_else(auto_view):
    r = build_report(p_incident(items=p_items(failed_logs=True)), auto_view)
    assert r.not_checked == ["logs victoriametrics: failed (connection refused)"]


def test_r6_a_missing_impact_is_not_checked_and_never_counted_as_fine(noimpact_view):
    r = build_report(p_incident(impact=IMPACT_UNKNOWN), noimpact_view)
    said = " ".join(r.findings).lower()
    assert "fine" not in said and "holds" not in said and "every impact line" not in said
    assert any("impact" in n for n in r.not_checked)
    assert not any("never read" in n for n in r.not_checked)


def test_r6_an_impact_line_outside_its_limit_is_a_finding_not_a_pass(auto_view):
    events = p_incident(outcome="HANDOVER", ran=False, verified=False, impact=impact_down(),
                        outcomes=[restart_outcome(state="not_met", trigger_detail="no trigger reads failing")],
                        reason="no fix fits")
    r = build_report(events, auto_view)
    said = " ".join(r.findings)
    assert "victoriametrics.up" in said and "fine" not in said.lower()


# ---- R7: the restart note and the action words ----------------------------------------------------------------------------
def test_r7_a_restart_with_no_sign_of_a_leak_gets_the_flat_note_only(auto_view):
    r = build_report(p_incident(), auto_view)
    assert r.restart_note == rep.RESTART_NOTE_FLAT
    assert not re.search(r"recommendations|per container per hour", r.restart_note, re.I)


def test_r7_a_rising_memory_reading_gets_the_leak_note_with_the_actions_own_budget(auto_view):
    rising = [service_item(P_SERVICE, [line(f"{P_SERVICE}.up", 1), line(f"{P_SERVICE}.memory_ratio", 0.88, "runtime")])]
    first = p_items(memory=0.40, up=1.0)
    r = build_report(p_incident(items=first, extra_evidence=[rising]), auto_view)
    note = r.restart_note
    assert note and note != rep.RESTART_NOTE_FLAT and "leak" in note.lower()
    assert re.search(r"2/h|\b2 restarts?\b|twice", note) and "hour" in note
    assert not re.search(r"recommendations|per container per hour", note, re.I)


def test_r7_action_words_in_the_report_are_verb_words_never_the_raw_id(auto_view):
    r = build_report(p_incident(), auto_view)
    assert [a["words"] for a in r.actions] == [P_WORDS]
    assert P_ACTION not in " ".join(r.timeline) or P_WORDS in " ".join(r.timeline)
    assert not any(a["words"] == P_ACTION for a in r.actions)
