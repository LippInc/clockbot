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

import pytest

from clockbot.agent import incident as incmod
from clockbot.agent import report as rep
from clockbot.agent.audit import read_events
from clockbot.agent.opsclient import OpResult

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


# ---- L78 ---------------------------------------------------------------------------------------------------------
def refused_switch(ops):
    ops.check_rules["switch_back"] = [chk("deploy_in_window", "met", "deploy", "platform ledger")]
    ops.run_status["switch_back"] = "refused"


async def test_a_report_the_disk_refuses_still_pages_the_hand_over_saying_the_report_could_not_be_written(
        tmp_path, monkeypatch):
    clock, ops, m = setup(tmp_path)
    refused_switch(ops)

    def full_disk(report, folder):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(rep, "write", full_disk)
    [iid] = m.on_alerts([alert("ShopErrorRateHigh", "fpW")])
    await finish(m)
    evs = read_events(tmp_path / iid / "audit.jsonl")
    assert [e["data"]["outcome"] for e in evs if e["type"] == "outcome"] == [rep.HANDOVER]  # one close, not two
    [page] = ops.pages
    assert page["incident_id"] == iid and page["kind"] == "your_turn"
    assert any("could not write its full report" in ln and "No space left on device" in ln for ln in page["lines"])
    assert any(e["type"] == "error" and e["data"].get("where") == "report_write" for e in evs)
    assert [e["data"]["kind"] for e in evs if e["type"] == "page"] == ["your_turn"]


async def test_a_restart_pages_a_hand_over_whose_outcome_has_no_page_record(tmp_path):
    clock, ops, m = setup(tmp_path)
    refused_switch(ops)
    real_page = ops.page

    async def died_before_paging(*a, **k):
        raise asyncio.CancelledError()  # the process stops between the logged outcome and the page
    ops.page = died_before_paging
    [iid] = m.on_alerts([alert("ShopErrorRateHigh", "fpP")])
    await asyncio.gather(*(i.task for i in m.incidents.values() if i.task), return_exceptions=True)
    assert ops.pages == [] and "page" not in types(tmp_path / iid / "audit.jsonl")
    ops.page = real_page
    m2 = restarted(ops, clock, tmp_path, m)
    assert await m2.recover() == [iid]
    assert [(p["incident_id"], p["kind"]) for p in ops.pages] == [(iid, "your_turn")]
    assert await restarted(ops, clock, tmp_path, m).recover() == []   # paged now: a second restart skips it


async def test_control_a_hand_over_that_was_paged_or_held_back_is_never_paged_again_by_a_restart(tmp_path):
    # two hand-overs for an alert no fix covers (a refused fix is an op tried: never held back)
    clock, ops, m = setup(tmp_path, repeat_page_s=600, handover_settle_s=0)
    [first] = m.on_alerts([alert("NoSuchAlert", "fp1")])
    await finish(m)
    clock.t += 5
    [second] = m.on_alerts([alert("NoSuchAlert", "fp2")])
    await finish(m)
    assert [p["incident_id"] for p in ops.pages] == [first]
    assert "page_held_back" in types(tmp_path / second / "audit.jsonl")
    m2 = restarted(ops, clock, tmp_path, m)
    assert await m2.recover() == [] and [p["incident_id"] for p in ops.pages] == [first]


# ---- follow-up 5: only a page the ops API sent counts as paged ----------------------------------------------------
@pytest.mark.parametrize("answer,repaged", [
    (OpResult(409, {"status": "refused", "detail": "page budget used up"}), True),   # the ops API did not send it
    (OpResult(500, {"detail": "internal error"}), True),                              # no status at all
    (OpResult(200, {"status": "sent"}), False),                                       # control: it went out
], ids=["refused", "http_500", "sent"])
async def test_a_restart_pages_a_hand_over_whose_page_the_ops_api_did_not_send(tmp_path, answer, repaged):
    clock, ops, m = setup(tmp_path)
    refused_switch(ops)
    real_page = ops.page

    async def first_page(*a, **k):
        return answer
    ops.page = first_page
    [iid] = m.on_alerts([alert("ShopErrorRateHigh", "fpQ")])
    await finish(m)
    [ev] = [e["data"] for e in read_events(tmp_path / iid / "audit.jsonl") if e["type"] == "page"]
    assert ev["status"] == answer.body.get("status") and ev["http"] == answer.status_code
    ops.page = real_page
    m2 = restarted(ops, clock, tmp_path, m)
    assert await m2.recover() == ([iid] if repaged else [])
    assert [(p["incident_id"], p["kind"]) for p in ops.pages] == ([(iid, "your_turn")] if repaged else [])


# ---- follow-up 5 item 3: the audit log is on the same full disk ---------------------------------------------------
async def test_when_the_report_and_the_audit_log_are_both_refused_the_page_still_goes_out_once(tmp_path, monkeypatch):
    clock, ops, m = setup(tmp_path)
    refused_switch(ops)
    full = {"disk": False}

    def full_disk(report, folder):
        full["disk"] = True                  # from here on the disk refuses every write
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(rep, "write", full_disk)
    [iid] = m.on_alerts([alert("ShopErrorRateHigh", "fpD")])
    inc = m.incidents[iid]
    real_append = inc.audit.append

    def append(type_, **data):
        if full["disk"]:
            raise OSError(28, "No space left on device")
        return real_append(type_, **data)
    monkeypatch.setattr(inc.audit, "append", append)
    await finish(m)
    assert [(p["incident_id"], p["kind"]) for p in ops.pages] == [(iid, "your_turn")]   # once, not twice
    assert any("could not write its full report" in ln for ln in ops.pages[0]["lines"])
    assert inc.phase == incmod.CLOSED and inc.outcome == rep.HANDOVER
    outcomes = [e["data"]["outcome"] for e in read_events(tmp_path / iid / "audit.jsonl") if e["type"] == "outcome"]
    assert outcomes == [rep.HANDOVER]        # logged before the disk filled; the close is not made twice
