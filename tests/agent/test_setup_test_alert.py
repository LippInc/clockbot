"""The agent side of `check --test-alert`: the marked test alert opens its own incident, which reads, decides once with the
rules table and reports, and never runs or asks for a fix, in any mode.

Known-bads (red before the build): the test incident ran the fix the ops API said would run (an op call); it asked for an
approval; it sent no page on a healthy app (NO_ACTION pages nobody); a real alert that came while it ran joined it.
"""
from __future__ import annotations

import asyncio

from clockbot.agent import incident as incmod
from clockbot.agent import report as rep
from clockbot.agent.appview import AppView
from clockbot.agent.audit import read_events
from clockbot.alerts import testalert

from .fakeops import ProfileOps, ViewClock
from .p7kit import chk


def marked(service: str = "grafana") -> dict:
    a = testalert.make(service, 1_800_000_000.0)
    return {"fingerprint": a.key, "alertname": a.name, "labels": dict(a.labels), "status": "firing",
            "starts_at": "2027-01-15T08:00:00Z", "ends_at": None, "annotations": dict(a.annotations),
            "source": a.source, "id": a.id, "severity": a.severity, "service": service, "key": a.key}


def real(name: str = "ServiceDown", service: str = "grafana", fp: str = "builtin:sd-grafana") -> dict:
    return {"fingerprint": fp, "alertname": name, "labels": {"service": service}, "status": "firing",
            "starts_at": "2027-01-15T08:00:00Z", "annotations": {}, "source": "builtin", "service": service}


def manager(tmp_path, mode="RULES", healthy=True, model=None):
    clock = ViewClock()
    ops = ProfileOps("p", clock, healthy=healthy)
    lim = incmod.Limits(settle_s=1, handover_settle_s=0, repeat_page_s=0)
    m = incmod.Manager(ops, AppView(ops.view), tmp_path, clock=clock, sleep=clock.sleep, limits=lim, mode=mode,
                       model=model)
    return clock, ops, m


async def done(m) -> None:
    for _ in range(3):
        tasks = [i.task for i in m.incidents.values() if i.task]
        await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), 10)


async def test_on_a_healthy_app_it_reports_nothing_to_fix_and_pages_once(tmp_path):
    _, ops, m = manager(tmp_path)
    [iid] = m.on_alerts([marked()])
    await done(m)
    inc = m.incidents[iid]
    assert inc.outcome == rep.NO_ACTION
    assert [c for c in ops.calls if c[0] == "run_op"] == [] and ops.approvals == {}
    assert len(ops.pages) == 1 and ops.pages[0]["kind"] == "fyi", ops.pages
    assert ops.pages[0]["title"].startswith("TEST: ClockbotTestAlert on grafana")
    events = read_events(inc.audit.path)
    assert events[0]["type"] == "incident_opened" and events[0]["data"]["test"] is True
    out = [e for e in events if e["type"] == "outcome"][-1]["data"]["reason"]
    assert "setup test alert" in out and "nothing was run" in out


async def test_it_never_runs_a_fix_the_ops_api_would_run(tmp_path):
    """Planted: the ops API says restart_grafana would run (every check met). A real incident would run it."""
    _, ops, m = manager(tmp_path)
    ops.check_rules["restart_grafana"] = [chk("grafana.up", "met")]
    ops.view["actions"]["restart_grafana"]["mode"] = "auto"
    m.view = AppView(ops.view)
    [iid] = m.on_alerts([marked()])
    await done(m)
    assert ("check", "restart_grafana") in ops.calls, "it did ask the read-only check"
    assert [c for c in ops.calls if c[0] == "run_op"] == [], "a test alert never runs a fix"
    assert m.incidents[iid].outcome == rep.NO_ACTION
    reason = [e for e in read_events(m.incidents[iid].audit.path) if e["type"] == "outcome"][-1]["data"]["reason"]
    assert "would run restart_grafana" in reason
    # control: the same app, a real alert: it runs
    _, ops2, m2 = manager(tmp_path / "real")
    ops2.check_rules["restart_grafana"] = [chk("grafana.up", "met")]
    ops2.view["actions"]["restart_grafana"]["mode"] = "auto"
    m2.view = AppView(ops2.view)
    m2.on_alerts([real()])
    await done(m2)
    assert [c for c in ops2.calls if c[0] == "run_op"], "control: a real alert runs the met fix"


async def test_it_never_asks_for_approval(tmp_path):
    _, ops, m = manager(tmp_path, healthy=False)
    ops.check_rules["restart_grafana"] = [chk("grafana.up", "met")]
    ops.view["actions"]["restart_grafana"]["mode"] = "ask"
    m.view = AppView(ops.view)
    [iid] = m.on_alerts([marked()])
    await done(m)
    assert ops.approvals == {} and [c for c in ops.calls if c[0] == "run_op"] == []
    assert len(ops.pages) == 1 and ops.pages[0]["kind"] == "fyi", "a test never pages your_turn or a decision"


async def test_the_ask_wording_says_what_a_real_alert_would_ask(tmp_path):
    """LOW-5 red: an ask action's test report said `would run X`, but a real alert would first ask the owner."""
    _, ops, m = manager(tmp_path, healthy=False)
    ops.check_rules["restart_grafana"] = [chk("grafana.up", "met")]
    ops.view["actions"]["restart_grafana"]["mode"] = "ask"
    m.view = AppView(ops.view)
    [iid] = m.on_alerts([marked()])
    await done(m)
    events = read_events(m.incidents[iid].audit.path)
    out = [e for e in events if e["type"] == "outcome"][-1]["data"]["reason"]
    assert "would ask you to approve restart_grafana" in out, out
    assert "would run" not in out, out


async def test_a_test_incidents_page_says_it_is_a_test_page(tmp_path):
    """LOW-4 red: pages went out with no source, so a test page drew on the real incidents' page budget."""
    _, ops, m = manager(tmp_path)
    [iid] = m.on_alerts([marked()])
    await done(m)
    assert len(ops.pages) == 1 and ops.pages[0]["kind"] == "fyi", ops.pages
    assert ops.pages[0]["source"] == "test", ops.pages[0]


async def test_a_sick_app_is_handed_over_in_words_with_one_fyi_page(tmp_path):
    _, ops, m = manager(tmp_path, healthy=False)
    [iid] = m.on_alerts([marked()])
    await done(m)
    inc = m.incidents[iid]
    assert inc.outcome == rep.HANDOVER
    assert [p["kind"] for p in ops.pages] == ["fyi"]
    reason = [e for e in read_events(inc.audit.path) if e["type"] == "outcome"][-1]["data"]["reason"]
    assert "would hand this to you" in reason


async def test_a_real_alert_never_joins_a_test_incident_nor_a_test_alert_a_real_one(tmp_path):
    _, ops, m = manager(tmp_path, healthy=False)
    gate = asyncio.Event()
    real_check = ops.check

    async def slow_check(op, params):
        await gate.wait()
        return await real_check(op, params)
    ops.check = slow_check
    [t] = m.on_alerts([marked()])
    for _ in range(50):
        await asyncio.sleep(0)
    [r] = m.on_alerts([real()])
    assert r != t, "the real alert opened its own incident"
    [t2] = m.on_alerts([marked("vmagent")])
    assert t2 not in (t, r), "a test alert never joins the real incident"
    gate.set()
    await done(m)
    assert [a["alertname"] for a in m.incidents[r].alerts] == ["ServiceDown"]
    assert len(m.incidents[t].alerts) == 1


async def test_live_mode_does_not_call_the_model_for_a_test(tmp_path):
    class NoModel:
        def __getattr__(self, name):
            raise AssertionError(f"the model was asked ({name}) for a test alert")
    _, ops, m = manager(tmp_path, mode="LIVE", model=NoModel())
    [iid] = m.on_alerts([marked()])
    await done(m)
    assert m.incidents[iid].outcome == rep.NO_ACTION
    assert [p["kind"] for p in ops.pages] == ["fyi"]
