"""C-T3: intake on app P's view. A claim in a file or an email is read against the services P declares, and checked
on P's own readings, never against the demo shop's names and tables.

## Interface assumptions
`RulesClassifier(..., view=view)` and `claimcheck.check_service(ops, service, ..., view=view)` take the app view as an
optional keyword (lane C adds it). The helpers below pass it only when the signature has it, so on today's code the
tests fail on what intake concludes. Other assumptions: tests/agent/c_rig.py (view constructor, `PFakeOps`).
The ops API's reading answer is `ops.readings([names]) -> {name: Value.as_dict()}`; its alert list rows carry the
alert's own top-level `service` (P5-7).
"""
from __future__ import annotations

import inspect
import re

import pytest

from clockbot.intake import claimcheck as cc
from clockbot.intake import triage as tr
from clockbot.intake.parse import parse_bytes

from ..agent import c_rig as rig
from ..agent.c_rig import PFakeOps, p_profile, p_text, view_of


@pytest.fixture
def view(tmp_path):
    return view_of(p_profile(tmp_path))


def takes_view(fn) -> bool:
    return "view" in inspect.signature(fn).parameters


def classify(text: str, view) -> tr.Triage:
    raw = text.encode()
    doc = parse_bytes("note.txt", raw)
    cls = tr.RulesClassifier(view=view) if takes_view(tr.RulesClassifier.__init__) else tr.RulesClassifier()
    return cls.classify(doc, raw)


async def check(ops, service, view):
    if takes_view(cc.check_service):
        return await cc.check_service(ops, service, view=view)
    return await cc.check_service(ops, service)


def firing(service: str, name: str = "ServiceDown") -> dict:
    return {"alertname": name, "fingerprint": f"fp-{service}", "service": service,
            "labels": {"alertname": name, "service": service}}


# ---- triage: whose problem is it -----------------------------------------------------------------------------------
def test_c_t3_a_declared_service_that_is_down_is_ours_and_named(view):
    t = classify("Hi, victoriametrics is down, nothing is loading since 9am. Please check.", view)
    assert t.kind == tr.INCIDENT and t.services == ["victoriametrics"]
    assert t.elsewhere == []


def test_c_t3_every_declared_service_is_known_by_its_id(view):
    for svc in rig.P_SERVICES:
        t = classify(f"Hello, {svc} looks broken today, errors everywhere.", view)
        assert t.kind == tr.INCIDENT and t.services == [svc], svc


def test_c_t3_an_undeclared_system_is_elsewhere(view):
    t = classify("Our postgres is down, please look at it.", view)
    assert t.kind == tr.ELSEWHERE and t.services == []
    assert [c.service for c in t.elsewhere] == ["postgres"]


def test_c_t3_one_note_about_a_declared_and_an_undeclared_system_claims_only_the_declared_one(view):
    t = classify("victoriametrics is down. Also our postgres is down.", view)
    assert t.services == ["victoriametrics"]
    assert [c.service for c in t.elsewhere] == ["postgres"]


def test_c_t3_the_demo_shop_is_not_a_service_of_this_app(view):
    t = classify("The checkout is broken and the web shop is down.", view)
    assert "shop" not in t.services and "payments" not in t.services and "platform" not in t.services


def test_c_t3_a_system_the_app_declares_is_ours_even_when_it_is_a_word_the_elsewhere_list_knows(tmp_path):
    block = ('  "postgres":\n    platform: {kind: "docker", project: "p", service: "postgres"}\n'
             '    health: "http://postgres:5432/health"\n    logs: "docker"\n')
    text = p_text().replace("\nimpact:", "\n" + block + "impact:", 1)
    assert block in text
    from clockbot.profile import load
    path = tmp_path / "clockbot.yaml"
    path.write_text(text, encoding="utf-8", newline="\n")
    declared = view_of(load(path))
    t = classify("Our postgres is down, please look at it.", declared)
    assert t.kind == tr.INCIDENT and t.services == ["postgres"] and t.elsewhere == []


def test_c_t3_a_request_to_restart_is_a_restart_verb_not_a_sandbox_op(view):
    t = classify("Please restart victoriametrics right away.", view)
    ops = {r.op for r in t.requests if not r.negated}
    assert "restart" in ops and not re.search(r"restart_service|switch_back|set_flag|compress_logs", " ".join(ops))


# ---- claimcheck: is it true, on P's own readings --------------------------------------------------------------------------
async def test_c_t3_a_healthy_declared_service_reads_healthy_on_its_own_readings(view):
    ops = PFakeOps()
    c = await check(ops, "victoriametrics", view)
    assert c.verdict == cc.HEALTHY
    assert {r.name for r in c.readings} >= {"victoriametrics.up"}
    assert all(r.state == cc.PASS for r in c.readings)


async def test_c_t3_a_service_whose_liveness_reads_zero_is_red_with_value_and_threshold(view):
    ops = PFakeOps({"victoriametrics.up": 0.0})
    c = await check(ops, "victoriametrics", view)
    bad = [r for r in c.readings if r.state == cc.FAIL]
    assert c.verdict == cc.RED
    assert [(r.name, r.value, r.op, r.threshold) for r in bad] == [("victoriametrics.up", 0.0, "==", 1)]


async def test_c_t3_a_liveness_that_could_not_be_read_is_unknown_never_healthy(view):
    ops = PFakeOps({"victoriametrics.up": None})
    c = await check(ops, "victoriametrics", view)
    assert c.verdict == cc.UNKNOWN
    assert [(r.name, r.state, r.value) for r in c.readings if r.name == "victoriametrics.up"] == [
        ("victoriametrics.up", cc.NODATA, None)]  # it was asked, and the answer is "no data", not left out


async def test_c_t3_an_alert_firing_for_the_service_makes_it_red_and_one_for_another_does_not(view):
    ops = PFakeOps(firing=[firing("victoriametrics")])
    assert (await check(ops, "victoriametrics", view)).verdict == cc.RED
    ops = PFakeOps(firing=[firing("grafana")])
    assert (await check(ops, "victoriametrics", view)).verdict == cc.HEALTHY


async def test_c_t3_it_asks_only_for_readings_the_view_offers_for_that_service(view):
    ops = PFakeOps()
    await check(ops, "victoriametrics", view)
    assert ops.asked, "a claim about a service reads something"
    assert all(n.split(".")[0] == "victoriametrics" or n == "probe:victoriametrics" for n in ops.asked), ops.asked
    assert not [n for n in ops.asked if re.search(r"client_|checkout|payments|active|error_ratio", n)]


async def test_c_t3_a_service_the_app_does_not_declare_has_no_readings_and_asks_for_none(view):
    ops = PFakeOps()
    c = await check(ops, "shop", view)
    assert c.verdict == cc.UNKNOWN and c.readings == [] and ops.asked == []
