"""The setup-file fields loader round 14 added (d23b425) that lane C reads: G7 `cause`, G9 `degrades`, G14 `aka`.
(G10's `label`/`unit` reach lane C only through the ops API's summary, which tests/dashboard/test_reads_right_dashboard.py
covers with a label on every reading.)

On the base these tests are red because the old loader refuses the field (a ProfileError naming it); once the
loader's commit is merged they are red or green on what the report and intake do with it.
"""
from __future__ import annotations

import pytest

from clockbot.agent import report as rep
from clockbot.intake import triage as tr
from clockbot.intake.parse import parse_bytes

from . import c_rig as rig
from .c_rig import P_SERVICE, build_report, p_incident, p_items, p_profile, restart_outcome, view_of


# ---- G7: the owner's own cause label wins over the one the report finds -----------------------------------------------
def test_g7_an_owner_written_cause_is_the_reports_cause(tmp_path):
    view = view_of(p_profile(tmp_path, mode="auto", stateless=True, cause="overload"))
    assert build_report(p_incident(), view).cause == {"fault_class": "overload", "target": P_SERVICE}


def test_g7_the_owner_label_also_wins_when_the_memory_line_was_the_met_one(tmp_path):
    view = view_of(p_profile(tmp_path, mode="auto", stateless=True, cause="service_down"))
    out = restart_outcome(trigger_reading=f"{P_SERVICE}.memory_ratio", trigger_detail="memory at 91% of its limit",
                          trigger_kind="runtime")
    r = build_report(p_incident(outcomes=[out], items=p_items(memory=0.91, up=1.0)), view)
    assert r.cause == {"fault_class": "service_down", "target": P_SERVICE}


def test_g7_with_no_owner_label_the_found_one_stands(tmp_path):
    view = view_of(p_profile(tmp_path, mode="auto", stateless=True))
    assert build_report(p_incident(), view).cause["fault_class"] == "service_down"


# ---- G9: a switch marked `degrades` leaves the app running reduced until its undo runs ---------------------------------------
def switch_events():
    out = restart_outcome(action=rig.PAUSE_ID, trigger_reading=f"{P_SERVICE}.up", trigger_detail=f"{P_SERVICE} is down")
    return p_incident(op=rig.PAUSE_ID, outcomes=[out])


def test_g9_a_degrading_switch_that_stays_on_is_an_fyi_page_naming_the_switch(tmp_path):
    view = view_of(p_profile(tmp_path, mode="auto", stateless=True, switch="degrades"))
    r = build_report(switch_events(), view)
    assert r.page_kind == "fyi" and r.need == rep.NEED_NOTHING
    assert f"running with {rig.PAUSE_ID} on" in r.state_now
    assert rig.RESUME_ID in "\n".join(r.page_lines())  # the way back is named


def test_g9_the_same_switch_without_the_mark_is_a_plain_fix_and_sends_no_page(tmp_path):
    view = view_of(p_profile(tmp_path, mode="auto", stateless=True, switch="plain"))
    r = build_report(switch_events(), view)
    assert r.page_kind is None and "running with" not in r.state_now


def test_g9_a_restart_never_counts_as_running_reduced(tmp_path):
    view = view_of(p_profile(tmp_path, mode="auto", stateless=True, switch="degrades"))
    r = build_report(p_incident(), view)
    assert r.page_kind is None and "running with" not in r.state_now


# ---- G14: other names people use for a service ----------------------------------------------------------------------------------
def classify(text, view):
    import inspect
    raw = text.encode()
    doc = parse_bytes("note.txt", raw)
    cls = tr.RulesClassifier(view=view) if "view" in inspect.signature(tr.RulesClassifier.__init__).parameters \
        else tr.RulesClassifier()
    return cls.classify(doc, raw)


def test_g14_a_claim_in_the_owners_own_words_names_the_service(tmp_path):
    view = view_of(p_profile(tmp_path, aka=["metrics store"]))
    t = classify("Hello, the metrics store is down since this morning.", view)
    assert t.kind == tr.INCIDENT and t.services == [P_SERVICE]


def test_g14_without_the_aka_the_same_words_claim_nothing(tmp_path):
    view = view_of(p_profile(tmp_path))
    t = classify("Hello, the metrics store is down since this morning.", view)
    assert t.services == [] and t.kind != tr.INCIDENT


def test_g14_an_aka_belongs_to_its_own_service_only(tmp_path):
    view = view_of(p_profile(tmp_path, aka=["metrics store"]))
    t = classify("Hello, the metrics store is down, and grafana looks broken too.", view)
    assert t.services == [P_SERVICE, "grafana"] or t.services == ["grafana", P_SERVICE]
    assert "alertmanager" not in t.services and "vmagent" not in t.services
