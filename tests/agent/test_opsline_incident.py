"""The incident's own id reaches the ops-history line: a job of this incident reads `this incident`, never
`for incident <id>`, in the first bundle and in the fresh evidence after a fix (rules path and LIVE hand-over)."""
from __future__ import annotations

import json
import re

from clockbot.agent import incident as incmod
from clockbot.agent import report as rep

from .fakemodel import Script, message, propose, turn, verdict, cite, eid, hyp
from .test_live import alert, customers, events_of, finish, healthy, live, manager, of_type, outcomes, s1, s1_turn
from .fakeops import ProfileOps, ViewClock


def record(monkeypatch):
    """Wrap the incident's `collect`: keep each call's incident_id and the bundle it returned."""
    calls = []
    real = incmod.collect

    async def spy(ops, alert_, view, now, into=None, incident_id=None):
        b = await real(ops, alert_, view, now, into=into, incident_id=incident_id)
        calls.append({"incident_id": incident_id, "bundle": b})
        return b
    monkeypatch.setattr(incmod, "collect", spy)
    return calls


def log_each_run(ops):
    """The ops API's log of a run: a `job_started` row carrying the run's incident id, then its `job_finished`."""
    real = ops.run_op

    async def run_op(op, params, incident_id, *a, **k):
        t = ops.clock()
        ops.oplog_entries.append({"ts": t, "kind": "job_started", "job_id": "job-1", "op": op, "params": params,
                                  "incident_id": incident_id, "verb": "switch"})
        got = await real(op, params, incident_id, *a, **k)
        ops.oplog_entries.append({"ts": ops.clock(), "kind": "job_finished", "job_id": "job-1", "op": op,
                                  "params": params, "status": "done"})
        return got
    ops.run_op = run_op


def oplog_texts(bundle):
    return [e.text for e in bundle.items if e.source == "oplog"]


async def test_rules_path_fresh_evidence_marks_the_incidents_own_fix_this_incident(tmp_path, monkeypatch):
    calls = record(monkeypatch)
    clock = ViewClock()
    ops = ProfileOps("sandbox", clock)
    healthy(ops)
    m = manager(tmp_path, ops, "RULES", verify_max_s=30)
    log_each_run(ops)
    s1(ops)
    customers(ops, 0.6)   # the switch back does not verify: fresh evidence after the fix
    [iid] = m.on_alerts([alert("ShopErrorRateHigh")])
    await finish(m)
    assert ops.ran() == ["switch_back"] and outcomes(events_of(tmp_path, iid)) == [rep.HANDOVER]
    fresh = oplog_texts(calls[-1]["bundle"])[-1]
    assert "job_started switch_back" in fresh
    assert "this incident" in fresh, fresh
    assert f"for incident {iid}" not in fresh
    assert all(c["incident_id"] == iid for c in calls)


async def test_live_diagnosis_fresh_evidence_marks_the_incidents_own_fix_this_incident(tmp_path, monkeypatch):
    calls = record(monkeypatch)

    def diagnosis(body):
        ids = re.findall(r"\[(E\d+) TRUSTED metrics client \|", json.dumps(body["messages"]))
        return [hyp("D1", "Customers are still failing after the switch back.", "ONE SOURCE",
                    [cite(ids[-1], "client.success_ratio 0.6")]),
                propose("HANDOVER", reason="A human should look.")]
    script = Script(brain=[s1_turn(), message(propose("NO_ACTION", reason="done")), turn(diagnosis)],
                    checker=[verdict("yes")])
    clock, ops, m = live(tmp_path, script, verify_max_s=30)
    log_each_run(ops)
    s1(ops)
    customers(ops, 0.6)
    [iid] = m.on_alerts([alert("ShopErrorRateHigh")])
    await finish(m)
    fresh = oplog_texts(m.incidents[iid].live.bundle)[-1]
    assert "job_started switch_back" in fresh
    assert "this incident" in fresh, fresh
    assert f"for incident {iid}" not in fresh
    assert all(c["incident_id"] == iid for c in calls)


# ---- the brain's own log re-read shows the same line the first bundle shows -----------------------------------
T0 = 1795936197.0      # 07:09:57 UTC, a restart of grafana by Clockbot


def _restart_rows():
    return [{"ts": T0, "kind": "job_started", "job_id": "j9", "op": "restart_grafana", "params": {},
             "incident_id": "inc-20261129-070949-f68d", "verb": "restart", "plan": {"service": "grafana"}},
            {"ts": T0 + 20, "kind": "job_finished", "job_id": "j9", "op": "restart_grafana", "params": {},
             "status": "done"}]


async def _reread(tmp_path, lines):
    from .test_brain_view import Ops, app_p
    from .tb_rig import make_run, tool_use

    class LogOps(Ops):
        async def oplog(self, since):
            self.calls.append(("oplog",))
            return {"entries": _restart_rows()}
    run, session, *_ = make_run(tmp_path, app_p(), ops=LogOps(logs=lines))
    session.gw.clock = lambda: T0 + 40
    await run._run_tool(tool_use("read_logs", service="grafana"))
    return run, [i for i in run.bundle.items if i.source == "logs"][0]


def _first_bundle_form(lines):
    from clockbot.agent import collector, opsline
    from clockbot.agent.collector import Bundle
    b = Bundle()
    collector.add_logs(b, "grafana", {"lines": lines}, changes=opsline.own_changes({"entries": _restart_rows()}))
    return _body(b.get("logs", "grafana").text)


def _body(text):
    """The lines inside the bundle's untrusted wrapper (its id and hash differ), datamark spaces turned back."""
    return text.replace("ˆ", " ").splitlines()[1:-1]


async def test_the_brains_log_reread_shows_the_prefix_the_first_bundle_shows(tmp_path):
    from .test_opsline import UNCLEAN, stamp
    lines = [f"{stamp(T0 + 3)} warning {UNCLEAN}"]
    run, item = await _reread(tmp_path, lines)
    assert "(logged 3 s after Clockbot's own restart of grafana at 07:09:57 UTC) " in _body(item.text)[0], item.text
    assert _body(item.text) == _first_bundle_form(lines)


async def test_the_brains_log_reread_keeps_lines_in_the_first_bundles_form_whatever_their_level(tmp_path):
    from .test_opsline import stamp
    lines = [f'{stamp(T0 + 5)} {{"ts": "{stamp(T0 + 5)}", "level": "critical", "msg": "disk gone", "status": 500, "path": "/x"}}',
             f"{stamp(T0 + 6)} plain words with no level at all"]
    run, item = await _reread(tmp_path, lines)
    assert _body(item.text) == _first_bundle_form(lines)
    assert "disk gone" in item.text.replace("ˆ", " ") and "status=None" not in item.text


# ---- the report's "Seen before" lines say whose job and how long ago -------------------------------------------------
async def test_the_seen_before_lines_name_the_incident_and_the_age(tmp_path):
    other = "inc-20261129-070949-f68d"
    clock = ViewClock()
    ops = ProfileOps("sandbox", clock)
    healthy(ops)
    m = manager(tmp_path, ops, "RULES", verify_max_s=30)
    t = clock()
    ops.oplog_entries += [
        {"ts": t - 600, "kind": "job_started", "job_id": "jo", "op": "restart_x", "params": {}, "incident_id": other,
         "verb": "restart"},
        {"ts": t - 580, "kind": "job_finished", "job_id": "jo", "op": "restart_x", "params": {}, "status": "done"}]
    s1(ops)
    [iid] = m.on_alerts([alert("ShopErrorRateHigh")])
    await finish(m)
    lines = [d["line"] for d in of_type(events_of(tmp_path, iid), "seen_before")]
    assert len(lines) == 1, lines
    assert "9 min ago" in lines[0] and "status done" in lines[0] and f"for incident {other}" in lines[0], lines[0]
    assert lines[0].endswith("(ops log; a pointer, never a precondition)")
