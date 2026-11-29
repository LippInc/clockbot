"""Follow-up 4 (A2 delta review N1 and L78), on the sandbox setup file's view.

N1: a hand-over the restart keeps as a record (addition 6) holds back a repeat page on its service. Its alerts come from
its log; a resolve sent while the agent was down never reached it, so recovery reads what fires now from the ops API
and marks the rest resolved. When that read fails it keeps none: fewer pages held back, never more.

L78: a disk that refuses the report (a disk fill is exactly when it does) must not swallow the hand-over's page: the
page goes out with the plain text that says the report could not be written, and a restart does not skip a folder
whose HANDOVER outcome has no page record.
"""
from __future__ import annotations

import asyncio

from clockbot.agent import incident as incmod
from clockbot.agent import report as rep
from clockbot.agent.audit import read_events
from clockbot.agent.opsclient import SourceDown

from .p7kit import chk
from .test_incident import VIEW, alert, finish, setup


def types(path):
    return [e["type"] for e in read_events(path)]


async def died_while_collecting(tmp_path, fp="fpR", **limits):
    """An incident on shop that hangs reading the evidence, then the process dies: its log is open, nothing paged."""
    clock, ops, m = setup(tmp_path, repeat_page_s=600, handover_settle_s=0, **limits)
    gate = asyncio.Event()

    async def never(*a, **k):
        await gate.wait()
    real_services = ops.services
    ops.services = never
    [iid] = m.on_alerts([alert("NoSuchAlert", fp)])
    for _ in range(50):
        await asyncio.sleep(0)
    m.incidents[iid].task.cancel()
    await asyncio.gather(m.incidents[iid].task, return_exceptions=True)
    ops.services = real_services
    assert ops.pages == []
    return clock, ops, m, iid


def restarted(ops, clock, tmp_path, m):
    return incmod.Manager(ops, VIEW, tmp_path, clock=clock, sleep=clock.sleep, limits=m.limits, mode="RULES")


# ---- N1 ----------------------------------------------------------------------------------------------------------
async def test_a_resolve_lost_while_the_agent_was_down_does_not_hold_back_a_new_fault_on_that_service(tmp_path):
    clock, ops, m, iid = await died_while_collecting(tmp_path)
    ops.live_alerts = {"firing": [], "recently_resolved": []}      # the ops API: fpR no longer fires
    m2 = restarted(ops, clock, tmp_path, m)
    assert await m2.recover() == [iid]
    assert [a["status"] for a in m2.incidents[iid].alerts] == ["resolved"]
    clock.t += 300
    [new] = m2.on_alerts([alert("NoSuchAlert", "fpS")])
    await finish(m2)
    assert [p["incident_id"] for p in ops.pages] == [iid, new]      # the new fault is paged
    assert "page_held_back" not in types(tmp_path / new / "audit.jsonl")


async def test_control_a_record_whose_alert_still_fires_holds_back_the_repeat_page(tmp_path):
    clock, ops, m, iid = await died_while_collecting(tmp_path)
    ops.live_alerts = {"firing": [alert("NoSuchAlert", "fpR")], "recently_resolved": []}
    m2 = restarted(ops, clock, tmp_path, m)
    assert await m2.recover() == [iid]
    assert [a["status"] for a in m2.incidents[iid].alerts] == ["firing"]
    clock.t += 300
    [new] = m2.on_alerts([alert("NoSuchAlert", "fpS")])
    await finish(m2)
    assert [p["incident_id"] for p in ops.pages] == [iid]
    held = [e["data"] for e in read_events(tmp_path / new / "audit.jsonl") if e["type"] == "page_held_back"]
    assert held and held[0]["already_paged"] == iid


async def test_when_what_fires_cannot_be_read_no_record_is_kept(tmp_path):
    clock, ops, m, iid = await died_while_collecting(tmp_path)
    ops.live_alerts = {"firing": [alert("NoSuchAlert", "fpR")], "recently_resolved": []}
    ops.down.add("alerts")                                          # the read fails
    m2 = restarted(ops, clock, tmp_path, m)
    assert await m2.recover() == [iid]                              # still handed over and paged
    assert iid not in m2.incidents
    ops.down.discard("alerts")
    clock.t += 300
    [new] = m2.on_alerts([alert("NoSuchAlert", "fpS")])
    await finish(m2)
    assert [p["incident_id"] for p in ops.pages] == [iid, new]
