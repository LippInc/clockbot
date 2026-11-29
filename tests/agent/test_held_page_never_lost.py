"""Fix run 2 of lane cascade-page: a held-back "your turn" page is never lost and never sent twice.

Each test is a case where the page used to be lost (or delayed, or sent twice) when the ops API's alerts read failed
at a bad moment, when an upstream with two services resolved in part, or when the agent restarted in the middle."""
import asyncio
import shutil

from clockbot.agent import incident as incmod
from clockbot.agent.appview import AppView
from clockbot.agent.audit import verify
from clockbot.agent.opsclient import SourceDown

from .p7kit import svc
from .test_one_page import _am_alert, _wire_intake, evs, finish, of_type


def _restart(ops, clock, tmp_path, m, ik):
    m2 = incmod.Manager(ops, AppView(ops.view), tmp_path, clock=clock, sleep=clock.sleep, limits=m.limits, mode="RULES")
    ik.forward = lambda views: m2.on_alerts(views)
    return m2


def _db_web():
    return {"web": svc(health=True, depends_on=["db"]), "db": svc(kind="external", health=True)}


async def _held(tmp_path, services=None):
    """db is handed over and paged; web (depends on db) is held back behind it 50 s later."""
    clock, ops, m, ik = _wire_intake(services or _db_web(), tmp_path)
    t0 = clock.t
    db = _am_alert("ServiceDown", "fp-db", "db", t0)
    ik.accept([db], clock.t)
    await finish(m)
    db_inc = ops.pages[0]["incident_id"]
    clock.t += 50
    web = _am_alert("ServiceDown", "fp-web", "web", clock.t)
    ik.accept([web], clock.t)
    await finish(m)
    held = next(i for i in m.incidents if i != db_inc)
    assert len(ops.pages) == 1 and m.incidents[held].held_behind == [db_inc]
    return clock, ops, m, ik, t0, db, web, db_inc, held


def _fail_first(ops, n_fail, error="ops API down"):
    real = ops.alerts
    calls = {"n": 0}

    async def flaky():
        calls["n"] += 1
        if calls["n"] <= n_fail:
            raise SourceDown("alerts", error)
        return await real()
    ops.alerts = flaky
    return calls


# ---- HIGH1(a): the read keeps being retried past the backoff -------------------------------------------------
async def test_reads_fail_past_the_backoff_then_recover_held_alert_still_pages(tmp_path):
    clock, ops, m, ik, t0, db, web, db_inc, held = await _held(tmp_path)
    _fail_first(ops, 5)  # one more than the four backoff delays allow
    clock.t += 70
    ik.accept([_am_alert("ServiceDown", "fp-db", "db", t0, status="resolved"), web], clock.t)
    await finish(m)
    for _ in range(10):  # Alertmanager keeps resending web unchanged; the intake never forwards it
        clock.t += 60
        ik.accept([web], clock.t)
        await finish(m)
    assert len(ops.pages) == 2 and "web" in ops.pages[1]["title"], f"held web never paged: pages={len(ops.pages)}"
    assert m.incidents[held].held_behind == []


async def test_reads_that_never_answer_keep_retrying_and_log_the_first_failure_then_every_tenth(tmp_path):
    clock, ops, m, ik, t0, db, web, db_inc, held = await _held(tmp_path)
    calls = {"n": 0}

    async def always_down():
        calls["n"] += 1
        raise SourceDown("alerts", "alerts endpoint down")
    ops.alerts = always_down
    clock.t += 70
    ik.accept([_am_alert("ServiceDown", "fp-db", "db", t0, status="resolved"), web], clock.t)
    for _ in range(400):
        await asyncio.sleep(0)
    assert calls["n"] >= 25, calls  # it did not give up after the backoff
    failed = of_type(evs(tmp_path, held), "reopen_failed")
    assert [d["attempt"] for d in failed] == ([1] + list(range(10, calls["n"] + 1, 10)))[:len(failed)]
    assert len(failed) >= 3 and all("alerts endpoint down" in d["error"] for d in failed)
    assert len(ops.pages) == 1 and m.incidents[held].held_behind == [db_inc]
    await m.reset("next")  # a reset ends the retries
    seen = calls["n"]
    for _ in range(100):
        await asyncio.sleep(0)
    assert calls["n"] == seen
    assert verify(tmp_path / held / "audit.jsonl", [x for x in ops.anchors if x["incident_id"] == held]).ok


async def test_a_second_resolve_during_the_retries_does_not_page_twice(tmp_path):
    clock, ops, m, ik, t0, db, web, db_inc, held = await _held(tmp_path)
    _fail_first(ops, 12)
    clock.t += 70
    ik.accept([_am_alert("ServiceDown", "fp-db", "db", t0, status="resolved"), web], clock.t)
    await asyncio.sleep(0)
    ik.accept([_am_alert("ServiceDown", "fp-db", "db", t0, status="resolved"), web], clock.t)
    await finish(m)
    assert len(ops.pages) == 2 and len(of_type(evs(tmp_path, held), "held_released")) == 1


# ---- HIGH1(b) and HIGH2: a failed startup read ---------------------------------------------------------------
async def test_restart_startup_read_fails_upstream_resolved_while_down_web_still_pages(tmp_path):
    clock, ops, m, ik, t0, db, web, db_inc, held = await _held(tmp_path)
    ik.forward = lambda views: None  # the agent is down
    clock.t += 70
    ik.accept([_am_alert("ServiceDown", "fp-db", "db", t0, status="resolved"), web], clock.t)
    calls = _fail_first(ops, 1, "ops API still starting")
    m2 = _restart(ops, clock, tmp_path, m, ik)
    await m2.recover()
    await finish(m2)
    for _ in range(10):
        clock.t += 60
        ik.accept([web], clock.t)
        await finish(m2)
    assert len(ops.pages) == 2, f"held web never paged: pages={len(ops.pages)}, alerts calls={calls['n']}"
    assert "web" in ops.pages[1]["title"]


async def test_restart_startup_read_keeps_failing_a_while_then_works_held_page_still_comes(tmp_path):
    clock, ops, m, ik, t0, db, web, db_inc, held = await _held(tmp_path)
    ik.forward = lambda views: None
    clock.t += 70
    ik.accept([_am_alert("ServiceDown", "fp-db", "db", t0, status="resolved"), web], clock.t)
    _fail_first(ops, 9)
    m2 = _restart(ops, clock, tmp_path, m, ik)
    await m2.recover()
    await finish(m2)
    assert len(ops.pages) == 2 and "web" in ops.pages[1]["title"]
    m3 = _restart(ops, clock, tmp_path, m2, ik)  # a later restart adds nothing
    await m3.recover()
    await finish(m3)
    assert len(ops.pages) == 2


async def test_restart_startup_read_fails_upstream_still_firing_stays_held_then_pages_when_it_resolves(tmp_path):
    clock, ops, m, ik, t0, db, web, db_inc, held = await _held(tmp_path)
    ik.forward = lambda views: None
    clock.t += 30
    ik.accept([db, web], clock.t)  # nothing changed while the agent was down
    _fail_first(ops, 3)
    m2 = _restart(ops, clock, tmp_path, m, ik)
    await m2.recover()
    await finish(m2)
    assert len(ops.pages) == 1 and m2.incidents[held].held_behind == [db_inc]  # a read worked, db still fires
    clock.t += 70
    ik.accept([_am_alert("ServiceDown", "fp-db", "db", t0, status="resolved"), web], clock.t)
    await finish(m2)
    assert len(ops.pages) == 2 and "web" in ops.pages[1]["title"]


async def test_restart_startup_read_fails_new_dependent_fault_is_not_held_behind_stale_record(tmp_path):
    services = {"web": svc(health=True, depends_on=["db"]), "api": svc(health=True, depends_on=["db"]),
                "db": svc(kind="external", health=True)}
    clock, ops, m, ik, t0, db, web, db_inc, held = await _held(tmp_path, services)
    ik.forward = lambda views: None
    clock.t += 30
    ik.accept([_am_alert("ServiceDown", "fp-db", "db", t0, status="resolved"),
               _am_alert("ServiceDown", "fp-web", "web", t0 + 50, status="resolved")], clock.t)
    _fail_first(ops, 1, "ops API still starting")
    m2 = _restart(ops, clock, tmp_path, m, ik)
    await m2.recover()
    await finish(m2)
    clock.t += 30
    api = _am_alert("ServiceDown", "fp-api", "api", clock.t)  # a new real fault; db is fine
    ik.accept([api], clock.t)
    await finish(m2)
    for _ in range(10):
        clock.t += 60
        ik.accept([api], clock.t)
        await finish(m2)
    assert len(ops.pages) == 2, f"new api fault held behind a stale db record: pages={[p['title'] for p in ops.pages]}"
    assert "api" in ops.pages[1]["title"]


async def test_control_startup_read_ok_new_dependent_fault_pages(tmp_path):
    services = {"web": svc(health=True, depends_on=["db"]), "api": svc(health=True, depends_on=["db"]),
                "db": svc(kind="external", health=True)}
    clock, ops, m, ik, t0, db, web, db_inc, held = await _held(tmp_path, services)
    ik.forward = lambda views: None
    clock.t += 30
    ik.accept([_am_alert("ServiceDown", "fp-db", "db", t0, status="resolved"),
               _am_alert("ServiceDown", "fp-web", "web", t0 + 50, status="resolved")], clock.t)
    m2 = _restart(ops, clock, tmp_path, m, ik)
    await m2.recover()
    await finish(m2)
    clock.t += 30
    ik.accept([_am_alert("ServiceDown", "fp-api", "api", clock.t)], clock.t)
    await finish(m2)
    assert len(ops.pages) == 2 and "api" in ops.pages[1]["title"]


# ---- MED1: an upstream with two services that resolves in part -----------------------------------------------
async def _two_service_upstream(tmp_path, race):
    services = {"web": svc(health=True, depends_on=["db"]), "db": svc(kind="external", health=True),
                "cache": svc(kind="external", health=True)}
    clock, ops, m, ik = _wire_intake(services, tmp_path)
    t0 = clock.t
    db, cache = _am_alert("ServiceDown", "fp-db", "db", t0), _am_alert("ServiceDown", "fp-cache", "cache", t0)
    ik.accept([db, cache], clock.t)
    await finish(m)
    up = ops.pages[0]["incident_id"]
    assert {a["fingerprint"] for a in m.incidents[up].alerts} == {"am:fp-db", "am:fp-cache"}
    clock.t += 50
    web = _am_alert("ServiceDown", "fp-web", "web", clock.t)
    if race:
        real_anchor = m._anchor
        inside, go = asyncio.Event(), asyncio.Event()

        async def anchor(inc):
            if inc.id != up and inc.held_behind:
                inside.set()
                await go.wait()
            return await real_anchor(inc)
        m._anchor = anchor
        ik.accept([web], clock.t)
        await asyncio.wait_for(inside.wait(), 10)
        clock.t += 20
        ik.accept([_am_alert("ServiceDown", "fp-db", "db", t0, status="resolved"), cache, web], clock.t)
        go.set()
        await finish(m)
    else:
        ik.accept([web], clock.t)
        await finish(m)
        assert len(ops.pages) == 1
        clock.t += 20
        ik.accept([_am_alert("ServiceDown", "fp-db", "db", t0, status="resolved"), cache, web], clock.t)
        await finish(m)
    return ops, m, ik, clock, t0, cache, web, up


async def test_two_service_upstream_db_resolves_after_close_pages_web(tmp_path):
    ops, *_ = await _two_service_upstream(tmp_path, race=False)
    assert len(ops.pages) == 2 and "web" in ops.pages[1]["title"], ops.pages


async def test_two_service_upstream_db_resolves_during_anchor_pages_web(tmp_path):
    ops, *_ = await _two_service_upstream(tmp_path, race=True)
    assert len(ops.pages) == 2 and "web" in ops.pages[1]["title"], [p["title"] for p in ops.pages]


async def test_two_service_upstream_db_resolved_while_agent_was_down_pages_web_on_restart(tmp_path):
    services = {"web": svc(health=True, depends_on=["db"]), "db": svc(kind="external", health=True),
                "cache": svc(kind="external", health=True)}
    clock, ops, m, ik = _wire_intake(services, tmp_path)
    t0 = clock.t
    db, cache = _am_alert("ServiceDown", "fp-db", "db", t0), _am_alert("ServiceDown", "fp-cache", "cache", t0)
    ik.accept([db, cache], clock.t)
    await finish(m)
    clock.t += 50
    web = _am_alert("ServiceDown", "fp-web", "web", clock.t)
    ik.accept([web], clock.t)
    await finish(m)
    assert len(ops.pages) == 1
    ik.forward = lambda views: None
    clock.t += 20
    ik.accept([_am_alert("ServiceDown", "fp-db", "db", t0, status="resolved"), cache, web], clock.t)
    m2 = _restart(ops, clock, tmp_path, m, ik)
    await m2.recover()
    await finish(m2)
    assert len(ops.pages) == 2 and "web" in ops.pages[1]["title"], [p["title"] for p in ops.pages]


# ---- LOW2 and the double-page guards: the release is written after the new incident is opened ----------------
async def test_restart_twice_before_and_twice_after_release_pages_once(tmp_path):
    clock, ops, m, ik, t0, db, web, db_inc, held = await _held(tmp_path)
    m2 = _restart(ops, clock, tmp_path, m, ik)
    await m2.recover()
    await finish(m2)
    m3 = _restart(ops, clock, tmp_path, m2, ik)
    await m3.recover()
    await finish(m3)
    assert len(ops.pages) == 1 and m3.incidents[held].held_behind == [db_inc]
    clock.t += 70
    ik.accept([_am_alert("ServiceDown", "fp-db", "db", t0, status="resolved"), web], clock.t)
    await finish(m3)
    assert len(ops.pages) == 2
    m4 = _restart(ops, clock, tmp_path, m3, ik)
    await m4.recover()
    await finish(m4)
    m5 = _restart(ops, clock, tmp_path, m4, ik)
    await m5.recover()
    await finish(m5)
    assert len(ops.pages) == 2, [p["title"] for p in ops.pages]
    assert len(of_type(evs(tmp_path, held), "held_released")) == 1


async def test_release_then_crash_before_the_page_pages_once_after_restart(tmp_path):
    clock, ops, m, ik, t0, db, web, db_inc, held = await _held(tmp_path)
    real_open = m._open

    def open_then_crash(alerts):
        inc = real_open(alerts)
        inc.task.cancel()  # the process dies before the new incident gets anywhere
        return inc
    m._open = open_then_crash
    clock.t += 70
    ik.accept([_am_alert("ServiceDown", "fp-db", "db", t0, status="resolved"), web], clock.t)
    await finish(m)
    assert len(ops.pages) == 1
    assert of_type(evs(tmp_path, held), "held_released")
    m2 = _restart(ops, clock, tmp_path, m, ik)
    await m2.recover()
    await finish(m2)
    m3 = _restart(ops, clock, tmp_path, m2, ik)
    await m3.recover()
    await finish(m3)
    assert len(ops.pages) == 2 and "web" in ops.pages[1]["title"], [p["title"] for p in ops.pages]


async def test_crash_between_the_reopen_and_the_new_incident_opening_loses_no_page(tmp_path):
    clock, ops, m, ik, t0, db, web, db_inc, held = await _held(tmp_path)

    def crash(alerts):
        raise RuntimeError("process killed")
    real_on = m.on_alerts
    clock.t += 70
    ik.accept([_am_alert("ServiceDown", "fp-db", "db", t0, status="resolved")], clock.t)
    m.on_alerts = crash  # the reopen's own on_alerts call is the next one
    await finish(m)
    m.on_alerts = real_on
    m2 = _restart(ops, clock, tmp_path, m, ik)
    await m2.recover()
    await finish(m2)
    assert len(ops.pages) == 2, f"lost: no incident opened for the released alert; pages={len(ops.pages)}"


async def test_a_release_whose_new_incident_folder_is_gone_is_released_again(tmp_path):
    clock, ops, m, ik, t0, db, web, db_inc, held = await _held(tmp_path)
    real_open = m._open

    def open_then_crash(alerts):
        inc = real_open(alerts)
        inc.task.cancel()
        return inc
    m._open = open_then_crash
    clock.t += 70
    ik.accept([_am_alert("ServiceDown", "fp-db", "db", t0, status="resolved"), web], clock.t)
    await finish(m)
    new = [i for i in m.incidents if i not in (db_inc, held)]
    assert len(new) == 1
    released = of_type(evs(tmp_path, held), "held_released")
    assert released and released[0]["incidents"] == new
    shutil.rmtree(tmp_path / new[0])  # the disk lost the folder the release points at
    m2 = _restart(ops, clock, tmp_path, m, ik)
    await m2.recover()
    await finish(m2)
    assert len(ops.pages) == 2 and "web" in ops.pages[1]["title"], [p["title"] for p in ops.pages]


async def test_same_fingerprint_fires_again_later_as_a_new_fault_pages_once_each_time(tmp_path):
    clock, ops, m, ik, t0, db, web, db_inc, held = await _held(tmp_path)
    clock.t += 70
    ik.accept([_am_alert("ServiceDown", "fp-db", "db", t0, status="resolved"), web], clock.t)
    await finish(m)
    assert len(ops.pages) == 2
    clock.t += 60
    ik.accept([_am_alert("ServiceDown", "fp-web", "web", web.starts_at, status="resolved")], clock.t)
    await finish(m)
    clock.t += 3600  # an hour later the same web alert (same fingerprint) fires as a new fault, nothing upstream
    web2 = _am_alert("ServiceDown", "fp-web", "web", clock.t)
    ik.accept([web2], clock.t)
    await finish(m)
    assert len(ops.pages) == 3 and "web" in ops.pages[2]["title"]
    m2 = _restart(ops, clock, tmp_path, m, ik)  # the old release record must not stop anything or page again
    await m2.recover()
    await finish(m2)
    assert len(ops.pages) == 3
    clock.t += 3600  # a second cascade on the same fingerprints, restarts in between
    ik.accept([_am_alert("ServiceDown", "fp-web", "web", web2.starts_at, status="resolved")], clock.t)
    await finish(m2)
    t1 = clock.t
    ik.accept([_am_alert("ServiceDown", "fp-db", "db", t1)], clock.t)
    await finish(m2)
    assert len(ops.pages) == 4
    clock.t += 50
    web3 = _am_alert("ServiceDown", "fp-web", "web", clock.t)
    ik.accept([web3], clock.t)
    await finish(m2)
    assert len(ops.pages) == 4
    m3 = _restart(ops, clock, tmp_path, m2, ik)
    await m3.recover()
    await finish(m3)
    clock.t += 70
    ik.accept([_am_alert("ServiceDown", "fp-db", "db", t1, status="resolved"), web3], clock.t)
    await finish(m3)
    assert len(ops.pages) == 5 and "web" in ops.pages[4]["title"], [p["title"] for p in ops.pages]
    m4 = _restart(ops, clock, tmp_path, m3, ik)
    await m4.recover()
    await finish(m4)
    assert len(ops.pages) == 5


async def test_while_the_startup_read_still_fails_a_new_dependent_fault_pages_and_the_held_page_follows(tmp_path):
    services = {"web": svc(health=True, depends_on=["db"]), "api": svc(health=True, depends_on=["db"]),
                "db": svc(kind="external", health=True)}
    clock, ops, m, ik, t0, db, web, db_inc, held = await _held(tmp_path, services)
    ik.forward = lambda views: None
    clock.t += 30
    ik.accept([_am_alert("ServiceDown", "fp-db", "db", t0, status="resolved"), web], clock.t)  # web still fires
    real = ops.alerts
    state = {"down": True}

    async def alerts():
        if state["down"]:
            raise SourceDown("alerts", "ops API still starting")
        return await real()
    ops.alerts = alerts
    m2 = _restart(ops, clock, tmp_path, m, ik)
    await m2.recover()
    await asyncio.sleep(0)
    assert m2._reopen_tasks and not m2.incidents  # the held records wait for a read; none is registered meanwhile
    clock.t += 30
    api = _am_alert("ServiceDown", "fp-api", "api", clock.t)  # a new real fault; db is fine
    ik.accept([api], clock.t)
    [api_inc] = [i for i in m2.incidents]
    await asyncio.wait_for(m2.incidents[api_inc].task, 10)
    assert [p["title"] for p in ops.pages[1:]] == ["ServiceDown on api"], [p["title"] for p in ops.pages]
    state["down"] = False  # the ops API is back: the held web alert (db resolved while down) pages too
    await finish(m2)
    assert len(ops.pages) == 3 and "web" in ops.pages[2]["title"], [p["title"] for p in ops.pages]


# ---- cascade fix 2 re-review HIGH1: a resolve while the startup read fails must reach the rebuilt held records ----
async def _spin(cond, n=200000):
    for _ in range(n):
        if cond():
            return True
        await asyncio.sleep(0)
    return cond()


def _alerts_down_while(ops, ik, resend):
    """The alerts read is down while st["down"]; Alertmanager keeps resending `resend` meanwhile."""
    real = ops.alerts
    st = {"down": True, "calls": 0}

    async def alerts():
        st["calls"] += 1
        if resend:
            ik.accept(list(resend), ops.clock())
        if st["down"]:
            raise SourceDown("alerts", "alerts read down")
        return await real()
    ops.alerts = alerts
    return st


async def _refire_during_startup_outage(tmp_path, wait_after_page_s):
    clock, ops, m, ik, t0, db, web, db_inc, held = await _held(tmp_path)
    ik.forward = lambda views: None
    clock.t += 70
    ik.accept([_am_alert("ServiceDown", "fp-db", "db", t0, status="resolved"), web], clock.t)  # db back while down
    firing = [web]
    st = _alerts_down_while(ops, ik, firing)
    m2 = _restart(ops, clock, tmp_path, m, ik)
    await m2.recover()
    assert await _spin(lambda: st["calls"] >= 3)
    firing.clear()
    clock.t += 30
    ik.accept([_am_alert("ServiceDown", "fp-web", "web", web.starts_at, status="resolved")], clock.t)
    clock.t += 30
    web2 = _am_alert("ServiceDown", "fp-web", "web", clock.t)  # web fires again: a real new fault
    ik.accept([web2], clock.t)
    firing.append(web2)
    new = list(m2.incidents)
    assert len(new) == 1, new
    await asyncio.wait_for(m2.incidents[new[0]].task, 10)
    paged_at = clock.t
    assert [p["title"] for p in ops.pages] == ["ServiceDown on db", "ServiceDown on web"]
    assert await _spin(lambda: clock.t >= paged_at + wait_after_page_s)
    st["down"] = False
    await finish(m2)
    return [p["title"] for p in ops.pages]


async def test_web_resolves_and_fires_again_during_a_short_startup_outage_pages_web_once(tmp_path):
    assert await _refire_during_startup_outage(tmp_path, 120) == ["ServiceDown on db", "ServiceDown on web"]


async def test_web_resolves_and_fires_again_during_a_startup_outage_past_the_repeat_window_pages_web_once(tmp_path):
    # past Limits.repeat_page_s (10 min) the repeat-page backstop no longer hides a second page: only the resolve
    # reaching the rebuilt held record does
    assert await _refire_during_startup_outage(tmp_path, 700) == ["ServiceDown on db", "ServiceDown on web"]
