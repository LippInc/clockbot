"""Tests for held-back fixes in LIVE mode, non-empty precondition facts, cause from held fixes, and report lines."""
from __future__ import annotations

import asyncio
import json

from clockbot.agent import incident as incmod
from clockbot.agent import report as rep
from clockbot.agent import rules
from clockbot.agent.appview import AppView
from clockbot.agent.audit import read_events

from .fakemodel import Script, cite, eid, gateway, hyp, propose, turn
from .fakeops import ProfileOps, ViewClock
from .p7kit import act, alert, chk, mini, svc


def _web_view(mode: str = "watch", extra_actions: dict | None = None, runbook: list | None = None) -> dict:
    services = {
        "web": svc(health=True, depends_on=["api"]),
        "web-worker": svc(health=True),
        "api": svc(kind="external", health=True),
    }
    actions = {
        "restart_web_worker": act(
            "restart", ["web-worker"], mode=mode,
            when=[{"reading": "web-worker.up", "op": "==", "value": 0}],
        ),
    }
    if extra_actions:
        actions.update(extra_actions)
    rb = runbook or [["restart_web_worker", "firing"]]
    return mini(
        services, actions,
        runbooks={"ServiceDown": rb},
        impact=[{"reading": "web-worker.up", "op": "==", "value": 1}],
        name="web",
    )


def _live(tmp_path, view_dict: dict, script: Script):
    clock = ViewClock()
    ops = ProfileOps(view_dict, clock, healthy=False)
    ops.set(**{"web.up": 1.0, "web-worker.up": 0.0, "api.up": 1.0})
    gw = gateway(tmp_path, script, clock)
    lim = incmod.Limits(settle_s=1, handover_settle_s=0, repeat_page_s=0)
    m = incmod.Manager(ops, AppView(ops.view), tmp_path, clock=ops.clock, sleep=ops.clock.sleep, limits=lim,
                       mode="LIVE", model=gw)
    return clock, ops, m


async def _finish(m, timeout: float = 10.0):
    tasks = [i.task for i in m.incidents.values() if i.task]
    await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), timeout)


def _events(tmp_path, iid: str) -> list[dict]:
    return read_events(tmp_path / iid / "audit.jsonl")


def _of_type(evs: list[dict], t: str) -> list[dict]:
    return [e["data"] for e in evs if e["type"] == t]


def _propose_action(action_key: str, service: str = "web-worker", reading: str = "web-worker.up 0"):
    def build(body):
        probe = eid(body, "probe", service)
        return [
            hyp("H1", f"{service} stopped answering its health check.", "ONE SOURCE", [cite(probe, reading)]),
            propose("ACT", action_key, f"{service} failed its health check.", ["H1"], [cite(probe, reading)]),
        ]
    return turn(build)


# ---- Item 1: Model path, GATED hold ------------------------------------------------------------------------
async def test_item1_watch_mode_gated_proposal_does_not_escalate_and_reports_held_reason(tmp_path):
    assert hasattr(rules, "held_why") and not hasattr(rules, "_held_why")
    script = Script(brain=[_propose_action("restart_web_worker")])
    _, ops, m = _live(tmp_path, _web_view(mode="watch"), script)
    ops.check_rules["restart_web_worker"] = [
        chk("trigger", "met", "web-worker is down", reading="web-worker.up", source_kind="probe"),
    ]
    [iid] = m.on_alerts([alert("ServiceDown", "web-worker")])
    await _finish(m)
    evs = _events(tmp_path, iid)
    assert ops.ran() == []
    assert _of_type(evs, "escalation") == []
    assert len(_of_type(evs, "model_call")) == 1
    out = _of_type(evs, "outcome")[-1]
    assert out["outcome"] == rep.HANDOVER
    assert "evidence checks are met" in out["reason"]
    assert "watch mode" in out["reason"]
    assert "python tools/setup.py allow restart_web_worker ask" in out["reason"]
    assert "()" not in out["reason"]
    dec = _of_type(evs, "decision")[-1]
    assert dec["kind"] == rules.HANDOVER
    assert "evidence checks are met" in dec["reason"] and "watch mode" in dec["reason"]
    assert "()" not in dec["reason"]
    assert any(o.get("state") == rules.GATED for o in dec["outcomes"])


async def test_item1_budget_limit_gated_proposal_does_not_escalate_and_names_limit(tmp_path):
    script = Script(brain=[_propose_action("restart_web_worker")])
    _, ops, m = _live(tmp_path, _web_view(mode="auto"), script)
    ops.check_rules["restart_web_worker"] = [
        chk("trigger", "met", "web-worker is down", reading="web-worker.up", source_kind="probe"),
        chk("budget", "not_met", "2 of 2 restarts in the last 60 min", source="ops job log"),
    ]
    [iid] = m.on_alerts([alert("ServiceDown", "web-worker")])
    await _finish(m)
    evs = _events(tmp_path, iid)
    assert ops.ran() == []
    assert _of_type(evs, "escalation") == []
    out = _of_type(evs, "outcome")[-1]
    assert out["outcome"] == rep.HANDOVER
    assert "evidence checks are met" in out["reason"]
    assert "budget: 2 of 2 restarts in the last 60 min" in out["reason"]
    assert "()" not in out["reason"]


async def test_item1_gated_proposal_that_differs_from_table_still_escalates_once(tmp_path):
    extra = {
        "rollback_web": act("rollback", ["web"], mode="auto",
                            when=[{"reading": "web.up", "op": "==", "value": 1}]),
    }
    v = _web_view(mode="watch", extra_actions=extra, runbook=[["rollback_web", "firing"], ["restart_web_worker", "firing"]])
    script = Script(brain=[_propose_action("restart_web_worker"), _propose_action("restart_web_worker")])
    _, ops, m = _live(tmp_path, v, script)
    ops.check_rules["rollback_web"] = [chk("trigger", "met", "web.up is 1", reading="web.up", source_kind="probe")]
    ops.check_rules["restart_web_worker"] = [
        chk("trigger", "met", "web-worker is down", reading="web-worker.up", source_kind="probe"),
    ]
    [iid] = m.on_alerts([alert("ServiceDown", "web-worker")])
    await _finish(m)
    evs = _events(tmp_path, iid)
    escs = _of_type(evs, "escalation")
    assert len(escs) == 1
    assert "the proposed fix differs from the rules table's concrete answer" in escs[0]["signals"]
    assert not any("failed precondition" in s for s in escs[0]["signals"])
    out = _of_type(evs, "outcome")[-1]
    assert out["outcome"] == rep.HANDOVER
    assert "evidence checks are met" in out["reason"] and "watch mode" in out["reason"]


# ---- Item 2: No empty parentheses --------------------------------------------------------------------------
async def test_item2_not_met_with_empty_failing_list_has_no_empty_parens(tmp_path):
    script = Script(brain=[_propose_action("restart_web_worker"), _propose_action("restart_web_worker")])
    _, ops, m = _live(tmp_path, _web_view(mode="auto"), script)

    async def all_met_but_refused(op, params):
        from clockbot.agent.opsclient import OpResult
        return OpResult(200, {
            "op": op, "params": params, "would_run": False, "lockdown": False, "mode": "auto",
            "checks": [chk("runbook_allows", "met", "listed", "setup file")],
        })
    ops.check = all_met_but_refused
    [iid] = m.on_alerts([alert("ServiceDown", "web-worker")])
    await _finish(m)
    evs = _events(tmp_path, iid)
    escs = _of_type(evs, "escalation")
    assert len(escs) == 1
    assert any("failed precondition" in s and "()" not in s and "runbook_allows: met" in s for s in escs[0]["signals"])
    out = _of_type(evs, "outcome")[-1]
    assert out["outcome"] == rep.HANDOVER
    assert "did not pass its preconditions" in out["reason"]
    assert "()" not in out["reason"] and "runbook_allows: met" in out["reason"]


async def test_item2_not_met_with_no_checks_at_all_says_no_check_result(tmp_path):
    script = Script(brain=[_propose_action("restart_web_worker"), _propose_action("restart_web_worker")])
    _, ops, m = _live(tmp_path, _web_view(mode="auto"), script)

    async def empty_checks(op, params):
        from clockbot.agent.opsclient import OpResult
        return OpResult(200, {"op": op, "params": params, "would_run": False, "lockdown": False, "mode": "auto", "checks": []})
    ops.check = empty_checks
    [iid] = m.on_alerts([alert("ServiceDown", "web-worker")])
    await _finish(m)
    evs = _events(tmp_path, iid)
    escs = _of_type(evs, "escalation")
    assert len(escs) == 1
    assert any("failed precondition" in s and "()" not in s and "no check result from the ops API" in s for s in escs[0]["signals"])
    out = _of_type(evs, "outcome")[-1]
    assert out["outcome"] == rep.HANDOVER
    assert "did not pass its preconditions" in out["reason"]
    assert "()" not in out["reason"] and "no check result from the ops API" in out["reason"]

