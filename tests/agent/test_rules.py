"""Lane A's own rules tests on the app view (part 7), beside the sealed `test_p7_rules.py`.

The legacy tests of this file ran the shop's five runbooks (`clockbot.runbooks`); the sealed tests now hold that ground
on the view. What stays here is what they leave out:
  * G7: `cause_for` on the sandbox file's own view (`profile_view(load(sandbox/clockbot.yaml))`, so the file's
    `cause:` lines count): the owner's cause first, then the verb, a dependency down or slow by what its `up` read.
  * the ask path: an `ask` action whose evidence is met goes to a human and runs only with the approval's id.
  * watch mode: the outcome carries the owner's command (`allow_cmd`) and nothing runs.
  * G2: the ops API's check lines keep `reading` and `source_kind` in the audit's outcomes.
"""
import asyncio
from pathlib import Path

import pytest

from clockbot.agent import incident as incmod
from clockbot.agent import report as rep
from clockbot.agent import rules
from clockbot.agent.appview import AppView
from clockbot.agent.audit import read_events

from .fakeops import ProfileOps, ViewClock
from .p7kit import alert, chk, view_dict

REPO = Path(__file__).resolve().parents[2]
ALLOW = "python tools/setup.py allow switch_back ask"


@pytest.fixture(scope="module")
def file_view() -> AppView:
    from clockbot.opsapi.agentview import profile_view
    from clockbot.profile import load
    return AppView(profile_view(load(REPO / "sandbox" / "clockbot.yaml")))


# ---- G7: the structured cause -----------------------------------------------------------------------------------
CAUSES = [
    # (alert, its service, fixes done, outcome, impact, values read at decision, want)
    ("ShopErrorRateHigh", "shop", ["switch_back"], "RESOLVED", None, {}, ("bad_deploy", "shop")),
    ("ShopLogVolumeFull", "shop", ["flag_log_level_info", "compress_logs:shop-blue"], "RESOLVED", None, {},
     ("disk_fill", "shop")),                      # the file's `cause: disk_fill` on the switch
    ("ShopLogVolumeFull", "shop", ["compress_logs:shop-blue"], "RESOLVED", None, {}, ("disk_fill", "shop")),  # verb
    ("ShopMemoryHigh", "shop", ["restart_service:shop-green"], "RESOLVED", None, {}, ("memory_leak", "shop")),
    ("ShopMemoryHigh", "shop", ["flag_recommendations_off"], "RESOLVED", None, {}, ("memory_leak", "shop")),
    ("PaymentsUnreachable", "payments", ["flag_degraded_on"], "HOLDING", None, {"payments.up": 0},
     ("dependency_down", "payments")),
    ("ShopLatencyHigh", "shop", ["flag_degraded_on"], "HOLDING", None, {"payments.up": 1},
     ("dependency_slow", "payments")),
    # the alert's name does not decide: what payments.up read does
    ("ShopLatencyHigh", "shop", ["flag_degraded_on"], "HOLDING", None, {"payments.up": 0},
     ("dependency_down", "payments")),
    ("PaymentsUnreachable", "payments", ["flag_degraded_on"], "HOLDING", None, {"payments.up": 1},
     ("dependency_slow", "payments")),
    ("ShopErrorRateHigh", "shop", [], "NO_ACTION", "none", {}, ("false_alarm", "shop")),
    ("ShopErrorRateHigh", "shop", [], "NO_ACTION", "unknown", {}, ("unknown", "unknown")),  # never a guess
    ("ShopErrorRateHigh", "shop", [], "HANDED_OVER", "impact", {}, ("unknown", "unknown")),
]


@pytest.mark.parametrize("name,svc,fixes,outcome,impact,values,want", CAUSES)
def test_g7_cause_on_the_sandbox_file(file_view, name, svc, fixes, outcome, impact, values, want):
    got = rules.cause_for([name], fixes, outcome, impact, view=file_view, alerts=[alert(name, svc)], values=values)
    assert (got["fault_class"], got["target"]) == want


def test_g7_cause_reads_the_report_context_when_the_caller_passes_no_view(file_view):
    token = rules.REPORT_CONTEXT.set({"view": file_view, "alerts": [alert("PaymentsUnreachable", "payments")],
                                      "values": {"payments.up": 0}})
    try:
        got = rules.cause_for(["PaymentsUnreachable"], ["flag_degraded_on"], "HOLDING")
    finally:
        rules.REPORT_CONTEXT.reset(token)
    assert got == {"fault_class": "dependency_down", "target": "payments"}
    # no view and no context: no fix can be read, so the cause is unknown, never the old shop table's guess
    assert rules.cause_for(["ShopErrorRateHigh"], ["switch_back"], "RESOLVED")["fault_class"] == "unknown"


def test_known_bad_the_view_fixture_without_the_files_cause_lines_reads_the_switch_as_unknown(file_view):
    # the owner's `cause:` is what makes lowering the log level a disk fill: drop it and the verb cannot say
    bare = AppView({**file_view.data, "actions": {**file_view.actions, "flag_log_level_info": {
        **file_view.actions["flag_log_level_info"], "cause": None}}})
    got = rules.cause_for(["ShopLogVolumeFull"], ["flag_log_level_info"], "RESOLVED", view=bare,
                          alerts=[alert("ShopLogVolumeFull", "shop")])
    assert got["fault_class"] == "unknown"


# ---- ask and watch: the mode the ops API reports -------------------------------------------------------------------
class ModeOps(ProfileOps):
    """The ops stand-in answering `needs_approval` for an ask action, as the ops API's /v1/check does."""

    async def check(self, op, params):
        r = await super().check(op, params)
        if self.view["actions"].get(op, {}).get("mode") == "ask":
            r.body["needs_approval"] = True
        return r


def with_mode(mode: str) -> dict:
    d = view_dict("sandbox")
    d["actions"]["switch_back"]["mode"] = mode
    return d


def deploy_ops(mode: str) -> ModeOps:
    ops = ModeOps(with_mode(mode), ViewClock())
    ops.resolved["shop"] = "shop-green"
    ops.set(**{"shop-green.up": 1, "shop-blue.up": 1, "payments.up": 1, "client.success_ratio": 0.6})  # customers hit
    ops.check_rules["switch_back"] = [chk("trigger", "met", "shop.error_ratio_5xx is 0.4", reading="shop.error_ratio_5xx",
                                          source_kind="promql", value=0.4)]
    return ops


async def test_an_ask_action_whose_evidence_is_met_is_an_act_that_needs_approval():
    ops = deploy_ops("ask")
    view = AppView(ops.view)
    d = await rules.decide(ops, [alert("ShopErrorRateHigh", "shop")], view, {"shop": "shop-green"}, set())
    assert d.kind == rules.ACT and d.candidate.key == "switch_back"
    assert d.outcomes[-1].needs_approval and d.outcomes[-1].as_dict()["needs_approval"] is True
    assert "allow_cmd" not in d.outcomes[-1].as_dict()


def manager(tmp_path, ops):
    lim = incmod.Limits(settle_s=1, handover_settle_s=0, repeat_page_s=0)
    return incmod.Manager(ops, AppView(ops.view), tmp_path, clock=ops.clock, sleep=ops.clock.sleep, limits=lim)


async def finish(m, timeout=10.0):
    await asyncio.wait_for(asyncio.gather(*[i.task for i in m.incidents.values() if i.task],
                                          return_exceptions=True), timeout)


def evs(m):
    return read_events(next(iter(m.incidents.values())).audit.path)


async def test_rules_mode_asks_a_human_for_an_ask_action_and_runs_it_only_with_the_approval(tmp_path):
    ops = deploy_ops("ask")
    ops.approval_answer = "approved"
    m = manager(tmp_path, ops)
    m.on_alerts([alert("ShopErrorRateHigh", "shop")])
    await finish(m)
    [aid] = list(ops.approvals)
    assert ops.approvals[aid]["op"] == "switch_back"
    assert ops.ran() == ["switch_back"] and ops.run_approvals == [aid]
    types = [e["type"] for e in evs(m)]
    assert types.index("approval_requested") < types.index("approval_decided") < types.index("op_result")


async def test_known_bad_an_ask_action_nobody_approves_never_runs(tmp_path):
    ops = deploy_ops("ask")  # approval_answer None: denied at the deadline
    m = manager(tmp_path, ops)
    m.on_alerts([alert("ShopErrorRateHigh", "shop")])
    await finish(m, 30.0)
    assert ops.ran() == [] and len(ops.approvals) == 1
    assert [e["data"]["outcome"] for e in evs(m) if e["type"] == "outcome"][-1] == rep.HANDOVER


async def test_a_watch_action_that_would_fix_it_carries_the_owners_allow_command(tmp_path):
    ops = deploy_ops("watch")
    view = AppView(ops.view)
    d = await rules.decide(ops, [alert("ShopErrorRateHigh", "shop")], view, {"shop": "shop-green"}, set())
    assert d.kind == rules.HANDOVER and d.outcomes[0].state == rules.GATED and not d.outcomes[0].would_run
    row = d.outcomes[0].as_dict()
    assert row["mode"] == "watch" and row["allow_cmd"] == ALLOW
    assert ALLOW in d.reason and "watch mode" in d.reason
    m = manager(tmp_path, deploy_ops("watch"))
    m.on_alerts([alert("ShopErrorRateHigh", "shop")])
    await finish(m)
    assert m.ops.ran() == []
    rows = [r for e in evs(m) if e["type"] == "decision" for r in e["data"].get("outcomes") or []]
    assert any(r.get("allow_cmd") == ALLOW for r in rows)


async def test_a_watch_fix_met_while_every_impact_line_holds_is_no_action_said_plainly(tmp_path):
    """Lead ruling 3: NO_ACTION, and the decision and the outcome's reason name the fix whose evidence was met, say
    that no impact line failed, and that nothing was done."""
    ops = deploy_ops("watch")
    ops.set(**{"client.success_ratio": 1.0})  # customers fine
    d = await rules.decide(ops, [alert("ShopErrorRateHigh", "shop")], AppView(ops.view), {"shop": "shop-green"}, set())
    assert d.kind == rules.NO_ACTION and d.outcomes[0].state == rules.GATED
    for part in ("switch_back (roll shop back to its previous release (switch_back)): its evidence checks are met",
                 "watch mode", ALLOW, "no impact line failed (client.success_ratio 1.0 (needs >= 0.99)",
                 "so nothing was done"):
        assert part in d.reason, part
    m = manager(tmp_path, deploy_ops("watch"))
    m.ops.set(**{"client.success_ratio": 1.0})
    m.on_alerts([alert("ShopErrorRateHigh", "shop")])
    await finish(m)
    e = evs(m)
    assert m.ops.ran() == []
    [out] = [x["data"] for x in e if x["type"] == "outcome"]
    assert out["outcome"] == rep.NO_ACTION and "so nothing was done" in str(out)
    assert any("no impact line failed" in str(x["data"].get("reason")) for x in e if x["type"] == "decision")


async def test_known_bad_an_auto_action_never_carries_an_allow_command():
    ops = deploy_ops("auto")
    d = await rules.decide(ops, [alert("ShopErrorRateHigh", "shop")], AppView(ops.view), {"shop": "shop-green"}, set())
    assert d.kind == rules.ACT and "allow_cmd" not in d.outcomes[0].as_dict() and not d.outcomes[0].needs_approval


# ---- G2: check lines reach the audit as the ops API gave them --------------------------------------------------------
async def test_check_lines_keep_their_reading_and_source_kind():
    ops = deploy_ops("auto")
    d = await rules.decide(ops, [alert("ShopErrorRateHigh", "shop")], AppView(ops.view), {"shop": "shop-green"}, set())
    [trigger] = [c for c in d.as_dict()["outcomes"][0]["checks"] if c["name"] == "trigger"]
    assert trigger["reading"] == "shop.error_ratio_5xx" and trigger["source_kind"] == "promql"


# ---- the impact shape lane C reads ---------------------------------------------------------------------------------
async def test_the_impact_is_state_lines_and_errors():
    ops = ProfileOps("sandbox", ViewClock())  # every impact line holding
    view = AppView(ops.view)
    imp = await rules.read_impact(ops, view)
    got = imp.as_dict()
    assert got["state"] == "none" and got["errors"] == []
    assert [(ln["reading"], ln["op"], ln["value"]) for ln in got["lines"]] == [
        (ln["reading"], ln["op"], ln["value"]) for ln in view.impact_lines]
    assert all(ln["ok"] is True and isinstance(ln["actual"], float) for ln in got["lines"])
    ops.set(**{view.impact_lines[0]["reading"]: None})  # not checked
    assert (await rules.read_impact(ops, view)).state == "unknown"


# ---- fix run 1 (review L2, L3) ----------------------------------------------------------------------------------------
async def test_l2_a_fix_held_by_a_limit_names_the_check_that_held_it():
    ops = deploy_ops("auto")
    ops.check_rules["switch_back"] = [chk("trigger", "met", "shop.error_ratio_5xx is 0.4"),
                                      chk("budget", "not_met", "8 of 8 this hour")]
    d = await rules.decide(ops, [alert("ShopErrorRateHigh", "shop")], AppView(ops.view), {"shop": "shop-green"}, set())
    assert d.kind == rules.HANDOVER and d.outcomes[0].state == rules.GATED
    assert "but budget: 8 of 8 this hour" in d.reason
    ops.set(**{"client.success_ratio": 1.0})  # customers fine: the NO_ACTION line names it the same way
    d = await rules.decide(ops, [alert("ShopErrorRateHigh", "shop")], AppView(ops.view), {"shop": "shop-green"}, set())
    assert d.kind == rules.NO_ACTION and "but budget: 8 of 8 this hour; no impact line failed" in d.reason


async def test_l3_nothing_to_fix_lists_the_impact_values_it_rests_on():
    ops = deploy_ops("auto")
    ops.set(**{"client.success_ratio": 1.0})
    ops.check_rules["switch_back"] = [chk("trigger", "not_met", "shop.error_ratio_5xx is 0.01")]
    d = await rules.decide(ops, [alert("ShopErrorRateHigh", "shop")], AppView(ops.view), {"shop": "shop-green"}, set())
    assert d.kind == rules.NO_ACTION
    assert d.reason.startswith("no fix is met and every impact line holds: nothing to fix (")
    assert "client.success_ratio 1.0 (needs >= 0.99)" in d.reason and "client.checkout_p95_s" in d.reason
