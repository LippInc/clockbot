"""The agent's incident rows (`/v1/incidents`) and the hand-over rule (lead, lane C's sealed C-T4c): a hand-over stays
open until its alert resolves or a newer incident on the same service replaces it. The dashboard decides; the agent's
job is that every row carries `outcome`, `mode` and, per alert, `service` and the alert's status NOW, closed rows and
rows from before a restart included. A resolved notice that comes after the close still reaches the row."""
from __future__ import annotations

import asyncio
import json

import httpx

from clockbot.agent import incident as incmod
from clockbot.agent import report as rep
from clockbot.agent import server
from clockbot.agent.audit import read_events

from .p7kit import chk
from .test_incident import VIEW, alert, finish, setup


async def handover(tmp_path, fp="fp1", **kw):
    """A refused fix: the incident hands over and pages (test_incident's refused-op case)."""
    clock, ops, m = setup(tmp_path, **kw)
    ops.check_rules["switch_back"] = [chk("deploy_in_window", "met", "deploy", "platform ledger")]
    ops.run_status["switch_back"] = "refused"
    [iid] = m.on_alerts([alert("ShopErrorRateHigh", fp)])
    await finish(m)
    assert m.incidents[iid].outcome == rep.HANDOVER
    return clock, ops, m, iid


def row_of(m, iid):
    return next(r for r in m.rows() if r["id"] == iid)


async def rows_over_http(m):
    app = server.create_app(manager=m, agent_key="k")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://agent") as c:
        return (await c.get("/v1/incidents")).json()["incidents"]


async def test_a_hand_over_row_carries_outcome_mode_and_each_alert_with_its_service(tmp_path):
    clock, ops, m, iid = await handover(tmp_path)
    (r,) = await rows_over_http(m)
    assert (r["id"], r["phase"], r["outcome"], r["mode"]) == (iid, "closed", rep.HANDOVER, "RULES")
    assert r["alerts"] == [{"alertname": "ShopErrorRateHigh", "status": "firing", "service": "shop",
                            "fingerprint": "fp1"}]


async def test_a_hand_over_then_its_alert_resolves_and_the_row_reads_resolved(tmp_path):
    clock, ops, m, iid = await handover(tmp_path)
    assert row_of(m, iid)["alerts"][0]["status"] == "firing"
    m.on_alerts([alert("ShopErrorRateHigh", "fp1", status="resolved")])
    assert [a["status"] for a in row_of(m, iid)["alerts"]] == ["resolved"]
    assert [a["status"] for a in (await rows_over_http(m))[0]["alerts"]] == ["resolved"]
    # the closed incident's log is not written again; the row file holds the new status
    assert "resolved_alert" not in [e["type"] for e in read_events(tmp_path / iid / "audit.jsonl")]
    assert json.loads((tmp_path / iid / incmod.ROW_FILE).read_text())["alerts"][0]["status"] == "resolved"


async def test_an_alert_that_never_resolves_keeps_the_row_open(tmp_path):
    clock, ops, m, iid = await handover(tmp_path)
    m.on_alerts([alert("SomethingElse", "fp-other", status="resolved")])   # another alert resolving changes nothing
    clock.t += 4 * 3600                                                    # nor does time passing
    r = row_of(m, iid)
    assert r["outcome"] == rep.HANDOVER and [a["status"] for a in r["alerts"]] == ["firing"]


async def test_after_a_restart_the_row_keeps_its_outcome_and_alerts_and_a_late_resolve_still_reaches_it(tmp_path):
    clock, ops, m, iid = await handover(tmp_path)
    m2 = incmod.Manager(ops, VIEW, tmp_path, clock=clock, sleep=clock.sleep, limits=m.limits, mode="RULES")
    (r,) = await rows_over_http(m2)
    assert (r["id"], r["outcome"], r["mode"]) == (iid, rep.HANDOVER, "RULES")
    assert [(a["alertname"], a["service"], a["status"]) for a in r["alerts"]] == [("ShopErrorRateHigh", "shop", "firing")]
    m2.on_alerts([alert("ShopErrorRateHigh", "fp1", status="resolved")])
    assert [a["status"] for a in row_of(m2, iid)["alerts"]] == ["resolved"]
    m3 = incmod.Manager(ops, VIEW, tmp_path, clock=clock, sleep=clock.sleep, limits=m.limits, mode="RULES")
    assert [a["status"] for a in row_of(m3, iid)["alerts"]] == ["resolved"]   # it was written, not only remembered


async def test_a_row_file_that_is_missing_is_read_from_the_log(tmp_path):
    clock, ops, m, iid = await handover(tmp_path)
    (tmp_path / iid / incmod.ROW_FILE).unlink()
    m2 = incmod.Manager(ops, VIEW, tmp_path, clock=clock, sleep=clock.sleep, limits=m.limits, mode="RULES")
    r = row_of(m2, iid)
    assert (r["outcome"], r["mode"], [a["service"] for a in r["alerts"]]) == (rep.HANDOVER, "RULES", ["shop"])


async def test_an_incident_open_when_the_agent_died_is_handed_over_with_its_alerts_in_its_row(tmp_path):
    clock, ops, m = setup(tmp_path)
    gate = asyncio.Event()

    async def never(*a, **k):
        await gate.wait()
    ops.check = never
    [iid] = m.on_alerts([alert("ShopErrorRateHigh", "fp9")])
    for _ in range(50):
        await asyncio.sleep(0)
    m.incidents[iid].task.cancel()      # the process dies mid-incident
    await asyncio.gather(m.incidents[iid].task, return_exceptions=True)
    ops.live_alerts = {"firing": [alert("ShopErrorRateHigh", "fp9")], "recently_resolved": []}  # it still fires
    m2 = incmod.Manager(ops, VIEW, tmp_path, clock=clock, sleep=clock.sleep, limits=m.limits, mode="RULES")
    assert await m2.recover() == [iid]
    r = row_of(m2, iid)
    assert r["outcome"] == rep.HANDOVER and [(a["fingerprint"], a["status"]) for a in r["alerts"]] == [("fp9", "firing")]
    m2.on_alerts([alert("ShopErrorRateHigh", "fp9", status="resolved")])
    assert [a["status"] for a in row_of(m2, iid)["alerts"]] == ["resolved"]


async def test_a_harness_reset_row_is_not_left_reading_as_running(tmp_path):
    clock, ops, m = setup(tmp_path)
    gate = asyncio.Event()

    async def never(*a, **k):
        await gate.wait()
    ops.check = never
    [iid] = m.on_alerts([alert("ShopErrorRateHigh", "fp5")])
    for _ in range(50):
        await asyncio.sleep(0)
    await m.reset("e1")
    r = row_of(m, iid)
    assert (r["phase"], r["outcome"]) == ("closed", incmod.RESET_OUTCOME)
    (tmp_path / iid / incmod.ROW_FILE).unlink()
    m2 = incmod.Manager(ops, VIEW, tmp_path, clock=clock, sleep=clock.sleep, limits=m.limits, mode="RULES")
    assert row_of(m2, iid)["outcome"] == incmod.RESET_OUTCOME   # the log's reset marker says the same


async def test_the_rows_are_newest_first_and_a_running_incident_has_no_outcome(tmp_path):
    clock, ops, m, first = await handover(tmp_path)
    gate = asyncio.Event()

    async def never(*a, **k):
        await gate.wait()
    ops.check = never
    clock.t += 5
    [second] = m.on_alerts([alert("ShopErrorRateHigh", "fp2")])
    for _ in range(50):
        await asyncio.sleep(0)
    rows = m.rows()
    assert [r["id"] for r in rows] == sorted([first, second], reverse=True)
    assert row_of(m, second)["outcome"] is None and row_of(m, second)["phase"] != "closed"
    m.incidents[second].task.cancel()
    await asyncio.gather(m.incidents[second].task, return_exceptions=True)


async def test_c2_passed_on_alert_after_restart_with_no_row_file(tmp_path):
    """A2 review L3: an alert passed on to another incident is no longer the first one's, also when its row is read
    back from the log (row file missing, or a recovered incident)."""
    from . import test_verify_join as vj

    clock, ops, m = vj.switch_world(tmp_path)
    [a] = m.on_alerts([vj.alert("ShopErrorRateHigh", "a")])
    await vj.verifying(m, a)
    m.on_alerts([vj.alert("ShopMemoryHigh", "b")])
    await vj.drain(m)
    assert [x["fingerprint"] for x in row_of(m, a)["alerts"]] == ["a"]          # in memory
    (tmp_path / a / incmod.ROW_FILE).unlink()
    m2 = incmod.Manager(ops, VIEW, tmp_path, clock=clock, sleep=clock.sleep, limits=m.limits, mode="RULES")
    assert [x["fingerprint"] for x in row_of(m2, a)["alerts"]] == ["a"]         # read back from the log


async def test_a_recovered_hand_over_holds_back_a_repeat_page_after_a_restart(tmp_path):
    """Addition 6: after an agent restart, the hand-over the restart made for an incident the crash left open is one the
    repeat-page backstop sees: a new alert on the same service within repeat_page_s pages nobody a second time."""
    clock, ops, m = setup(tmp_path, repeat_page_s=600, handover_settle_s=0)
    gate = asyncio.Event()

    async def never(*a, **k):
        await gate.wait()
    real_services = ops.services
    ops.services = never                # it hangs while the evidence is read
    [iid] = m.on_alerts([alert("NoSuchAlert", "fpR")])
    for _ in range(50):
        await asyncio.sleep(0)
    assert m.incidents[iid].step == "collect"
    m.incidents[iid].task.cancel()      # the process dies mid-incident
    await asyncio.gather(m.incidents[iid].task, return_exceptions=True)
    ops.services = real_services
    assert ops.pages == []
    ops.live_alerts = {"firing": [alert("NoSuchAlert", "fpR")], "recently_resolved": []}  # it still fires (N1)
    m2 = incmod.Manager(ops, VIEW, tmp_path, clock=clock, sleep=clock.sleep, limits=m.limits, mode="RULES")
    assert await m2.recover() == [iid]
    assert [p["incident_id"] for p in ops.pages] == [iid] and ops.pages[0]["kind"] == "your_turn"
    clock.t += 5
    [new] = m2.on_alerts([alert("NoSuchAlert", "fpS")])
    await finish(m2)
    assert [p["incident_id"] for p in ops.pages] == [iid]           # one page, not two
    held = [e["data"] for e in read_events(tmp_path / new / "audit.jsonl") if e["type"] == "page_held_back"]
    assert held and held[0]["already_paged"] == iid
    # the recovered incident is only a record: closed, no task, and a second recover finds nothing to do
    assert m2.incidents[iid].phase == incmod.CLOSED and m2.incidents[iid].task is None
    assert await m2.recover() == []


async def test_a_recovered_intake_incident_never_holds_back_a_real_page(tmp_path):
    from clockbot.agent.audit import AuditLog

    clock, ops, m = setup(tmp_path, repeat_page_s=600, handover_settle_s=0)
    folder = tmp_path / "inc-20270115-075959-aaaa"
    log = AuditLog(folder / "audit.jsonl", clock=clock)
    claim = {"alertname": "NoSuchAlert", "fingerprint": "fpI", "status": "firing", "service": "shop",
             "labels": {"alertname": "NoSuchAlert", "service": "shop", "source": "intake"}}
    log.append("incident_opened", alerts=[claim], mode="RULES", onset_ts=None, source="intake", read_only=True)
    log.append("outcome", outcome=rep.WAITING, reason="intake")
    m2 = incmod.Manager(ops, VIEW, tmp_path, clock=clock, sleep=clock.sleep, limits=m.limits, mode="RULES")
    assert await m2.recover() == [folder.name]
    clock.t += 5
    [new] = m2.on_alerts([alert("NoSuchAlert", "fpT")])
    await finish(m2)
    assert new in [p["incident_id"] for p in ops.pages]             # the real alert still pages
