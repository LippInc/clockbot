"""Lane A2's wiring checks (launch notes from lanes B and C): the incident flow hands its own app view to the LIVE
brain, takes every fix key from that view (never from a closed list in brain.py), keeps the owner's fix descriptions
out of the runbook evidence item, and the Manager exposes the view intake and the report read."""
from __future__ import annotations

import ast
import re
from pathlib import Path

from clockbot.agent import collector
from clockbot.agent import incident as incmod
from clockbot.agent.appview import AppView

from clockbot.opsapi.agentview import profile_view
from clockbot.profile import load

from . import rig
from .fakemodel import Script
from .fakeops import ProfileOps
from .test_incident import VIEW, alert, finish, healthy

INCIDENT_PY = Path(incmod.__file__)
SANDBOX_FILE = Path(__file__).resolve().parents[2] / "sandbox" / "clockbot.yaml"


def file_view() -> dict:
    """The sandbox file's own view, as the ops API serves it: it carries today's fix prose as descriptions (Q5)."""
    return profile_view(load(SANDBOX_FILE))


class Recorder:
    """Stands in for brain.LiveRun: records how the incident built it, then stops the model loop."""
    calls: list[dict] = []

    def __init__(self, *args, **kw):
        Recorder.calls.append({"args": args, "kw": kw})
        raise RuntimeError("recorder: stop here")


async def test_the_live_brain_is_built_with_the_incidents_own_view(tmp_path, monkeypatch):
    Recorder.calls = []
    monkeypatch.setattr(incmod.br, "LiveRun", Recorder)
    clock, ops, m = rig.live(tmp_path, Script())
    healthy(ops)
    [iid] = m.on_alerts([alert("ShopErrorRateHigh")])
    await finish(m)
    (call,) = Recorder.calls
    view = call["kw"].get("view")
    assert isinstance(view, AppView) and view is m.incidents[iid].view and view.sha256 == m.view.sha256


def _brain_names_used(tree: ast.AST) -> set[str]:
    """Every `br.<name>` the incident module reads."""
    return {n.attr for n in ast.walk(tree)
            if isinstance(n, ast.Attribute) and isinstance(n.value, ast.Name) and n.value.id == "br"}


LEGACY_BRAIN_NAMES = ("ACTIONS", "parse_action", "QUERY_NAMES", "LOG_SERVICES", "PROBE_SERVICES", "READ_SOURCES")


def test_the_incident_flow_reads_no_closed_key_list_from_the_brain():
    """B's marked shim (brain.ACTIONS, parse_action) can go: incident.py names none of the legacy closed lists, not as
    `br.<name>` and not as a string (a getattr), so its keys come from the view only."""
    src = INCIDENT_PY.read_text(encoding="utf-8")
    used = _brain_names_used(ast.parse(src))
    assert not used & set(LEGACY_BRAIN_NAMES), used
    assert not re.findall(r"\b(?:" + "|".join(LEGACY_BRAIN_NAMES) + r")\b", src)


def test_the_planted_key_pattern_is_the_views_offered_keys():
    pat = incmod._key_pattern(VIEW)
    keys = VIEW.offered_keys()
    assert pat is not None
    assert all(pat.search(f"please run {k} now") for k in keys)
    assert not pat.search("please run drop_database now")


def test_no_owner_description_reaches_the_runbook_evidence_item():
    view = AppView(file_view())
    descs = {aid: a["description"] for aid, a in view.actions.items() if a.get("description")}
    assert len(descs) >= 7  # the sandbox file carries today's fix prose as descriptions (Q5)
    for name, entries in view.runbooks.items():
        for svc in [None, *view.services]:
            if not view.runbook_entries(name, svc):
                continue
            _, text = collector.runbook_text(view, name, svc)
            for aid, d in descs.items():
                assert d not in text, (name, aid)
                assert d[:40] not in text, (name, aid)


async def test_no_owner_description_reaches_any_evidence_item_of_a_collected_bundle():
    ops = ProfileOps(file_view())
    healthy(ops)
    view = AppView(ops.view)
    descs = [a["description"] for a in view.actions.values() if a.get("description")]
    assert len(descs) >= 7
    b = await collector.collect(ops, alert("ShopErrorRateHigh"), view, 1_800_000_000.0)
    assert any(e.source == "runbook" for e in b.items)
    blob = "\n".join(f"{e.text}\n{e.data!r}" for e in b.items)
    assert not [d for d in descs if d[:40] in blob]


def test_the_manager_exposes_its_view_for_intake_and_the_report(tmp_path):
    clock, ops, m = rig.rules(tmp_path)
    assert isinstance(m.view, AppView) and m.view.sha256 == ops.view["sha256"]
