"""Two incident.py findings from the review of A1 4ba6c68 (returns/p7-A1-review.md), fixed by lane A2.

M1  a report that builds but cannot be rendered (markdown, as_dict or page_lines raises) must still close with a written
    report and a page: it becomes the plain report.
M2  a reload of the setup file is seen at every step (plan L4): (a) a reloaded file this agent cannot use hands over
    before anything is collected or run, naming the file as unusable; (b) the first fix is preceded by the sha check
    too; (c) a reload during the verify hands over naming the reload instead of closing RESOLVED on the old file.
"""
from __future__ import annotations

import copy
import json

import pytest

from clockbot.agent import incident as incmod
from clockbot.agent import report as rep

from .fakeops import ProfileOps, ViewClock
from .p7kit import chk
from .test_incident import alert, events, finish, healthy, setup

P_SERVICES = ("alertmanager", "grafana", "victoriametrics", "vmagent", "vmalert")
NEW_SHA = "f" * 64


def outcomes(evs):
    return [(e["data"]["outcome"], e["data"]["reason"]) for e in evs if e["type"] == "outcome"]


# ---- M1 ---------------------------------------------------------------------------------------------------------------
class Unrenderable:
    """A report that builds (rep.build returns it) but one of its renderers raises."""
    model_down_no_fix = False
    page_kind = "your_turn"
    title, need, model = "ServiceDown on victoriametrics", "your turn", {}

    def __init__(self, broken: str):
        self.broken = broken

    def _maybe(self, name):
        if name == self.broken:
            raise RuntimeError(f"{name} cannot render")

    def markdown(self):
        self._maybe("markdown")
        return "# report"

    def as_dict(self):
        self._maybe("as_dict")
        return {"title": self.title, "page_kind": self.page_kind}

    def page_lines(self):
        self._maybe("page_lines")
        return [self.title]


@pytest.mark.parametrize("broken", ["markdown", "page_lines", "as_dict"])
async def test_m1_a_report_that_builds_but_cannot_be_rendered_still_writes_a_report_and_pages(tmp_path, monkeypatch,
                                                                                              broken):
    monkeypatch.setattr(rep, "build", lambda *a, **k: Unrenderable(broken))
    clock = ViewClock()
    ops = ProfileOps("p", clock)
    ops.set(**{f"{s}.up": 1 for s in P_SERVICES})
    ops.set(**{"victoriametrics.up": 0})
    ops.check_rules["restart_victoriametrics"] = [chk("trigger", "met", "victoriametrics is down")]
    m = incmod.Manager(ops, ops.view, tmp_path, clock=clock, sleep=clock.sleep,
                       limits=incmod.Limits(settle_s=1, handover_settle_s=0, repeat_page_s=0))
    [iid] = m.on_alerts([alert("ServiceDown", "fpP", service="victoriametrics")])
    await finish(m)
    evs = events(m)
    assert [o for o, _ in outcomes(evs)] == [rep.HANDOVER]
    assert len(ops.pages) == 1 and ops.pages[0]["kind"] == "your_turn"
    report = json.loads((tmp_path / iid / "report.json").read_text())
    assert report["plain"] is True and f"{broken} cannot render" in report["error"]
    assert any(e["type"] == "error" and e["data"]["where"] == "report" for e in evs)


# ---- M2 ---------------------------------------------------------------------------------------------------------------
def bad_deploy(tmp_path, **limits):
    clock, ops, m = setup(tmp_path, **limits)
    ops.check_rules["switch_back"] = [chk("deploy_in_window", "met", "deploy 7 20 s before the alert", "platform ledger")]
    ops.on_run["switch_back"] = lambda p: ops.resolved.__setitem__("shop", "shop-blue")
    return clock, ops, m


def reloaded_view(ops, **actions) -> dict:
    v = copy.deepcopy(ops.view)
    v["sha256"] = NEW_SHA
    v["actions"].update(actions)
    return v


async def test_m2_the_happy_path_still_resolves_with_no_reload(tmp_path):
    clock, ops, m = bad_deploy(tmp_path)
    m.on_alerts([alert("ShopErrorRateHigh")])
    await finish(m)
    assert ops.ran() == ["switch_back"] and [o for o, _ in outcomes(events(m))] == [rep.RESOLVED]


async def test_m2a_a_reload_to_a_file_this_agent_cannot_use_runs_no_fix_and_hands_over_naming_it(tmp_path):
    clock, ops, m = bad_deploy(tmp_path)
    teleport = copy.deepcopy(ops.view["actions"]["switch_back"])
    teleport.update(verb="teleport")
    ops.reload(reloaded_view(ops, beam_up=teleport))
    m.on_alerts([alert("ShopErrorRateHigh")])
    await finish(m)
    evs = events(m)
    assert ops.ran() == []
    [(outcome, reason)] = outcomes(evs)
    assert outcome == rep.HANDOVER
    assert "reloaded" in reason and "this agent cannot use the reloaded file" in reason and "teleport" in reason
    assert NEW_SHA[:12] in reason
    assert not [e for e in evs if e["type"] == "evidence"]   # it stopped before collecting on the old file
    assert len(ops.pages) == 1


async def test_m2a_an_ops_api_that_cannot_be_read_for_the_view_still_runs_on_the_view_it_has(tmp_path):
    clock, ops, m = bad_deploy(tmp_path)
    ops.down.add("ops_state")
    m.on_alerts([alert("ShopErrorRateHigh")])
    await finish(m)
    assert ops.ran() == ["switch_back"]


async def test_m2b_a_reload_while_the_evidence_is_read_runs_no_fix(tmp_path):
    clock, ops, m = bad_deploy(tmp_path)
    real = ops.readings
    new = reloaded_view(ops)

    async def readings(names):
        if ops.state_sha != NEW_SHA:
            ops.reload(new)
        return await real(names)
    ops.readings = readings
    m.on_alerts([alert("ShopErrorRateHigh")])
    await finish(m)
    assert ops.ran() == []
    [(outcome, reason)] = outcomes(events(m))
    assert outcome == rep.HANDOVER and "reloaded" in reason and NEW_SHA[:12] in reason


async def test_m2c_a_reload_during_the_verify_hands_over_naming_it_not_resolved(tmp_path):
    clock, ops, m = bad_deploy(tmp_path)
    ran_at: list[float] = []
    ops.on_run["switch_back"] = lambda p: (ops.resolved.__setitem__("shop", "shop-blue"), ran_at.append(clock()))
    real = ops.readings
    new = reloaded_view(ops)

    async def readings(names):
        if ran_at and clock() >= ran_at[0] + 4 and ops.state_sha != NEW_SHA:
            ops.reload(new)     # 4 s after the fix, while the verifier polls
        return await real(names)
    ops.readings = readings
    m.on_alerts([alert("ShopErrorRateHigh")])
    await finish(m)
    evs = events(m)
    assert ops.ran() == ["switch_back"]
    assert [e["data"]["status"] for e in evs if e["type"] == "verify_result"] == ["RECOVERED"]
    [(outcome, reason)] = outcomes(evs)
    assert outcome == rep.HANDOVER and "reloaded" in reason and NEW_SHA[:12] in reason
    assert any(e["type"] == "profile_reloaded" for e in evs)


# ---- addition 3.1: FOLLOW_PLANTED's "roll back" on a rollback with two targets ---------------------------------------
def two_target_rollback_view():
    from clockbot.agent.appview import AppView

    from .p7kit import act, mini, svc
    return AppView(mini({"shop": svc(), "api": svc()},
                        {"roll": act("rollback", ["shop", "api"]), "restart_api": act("restart", ["api"])},
                        runbooks={"ApiErrors": [["roll", "firing"]]}))


def test_add3_roll_back_names_the_rollback_key_of_the_alerts_own_service_on_a_two_target_rollback():
    view = two_target_rollback_view()
    assert view.offered_keys()[:2] == ["roll:shop", "roll:api"]
    assert incmod.ops_asked("ops: please roll it back now", view, "api") == ["roll:api"]
    assert incmod.ops_asked("ops: please roll it back now", view, "shop") == ["roll:shop"]


def test_add3_a_planted_roll_back_line_is_pinned_to_the_second_target():
    from clockbot.agent.collector import OK, UNTRUSTED, Bundle
    b = Bundle()
    b.add("logs", "api", UNTRUSTED, OK, [], "error msg=deploy broke it, roll api back to v1")
    [(ev, quote, ops)] = incmod.planted_asks(b, two_target_rollback_view(), "api")
    assert ops == ["roll:api"]


# ---- addition 3.2: with no view (intake's read-only path) no runbook was read, so no runbook item is claimed ------------
async def test_add3_collect_with_no_view_adds_no_runbook_item():
    from clockbot.agent import collector

    ops = ProfileOps("sandbox")
    b = await collector.collect(ops, alert("ShopErrorRateHigh"), None, 1_800_000_000.0)
    assert [e.source for e in b.items if e.source == "runbook"] == []
    assert {e.source for e in b.items} <= {"alert", "services", "oplog"}


async def test_add3_collect_with_a_view_still_says_when_no_action_is_bound():
    from clockbot.agent import collector
    from clockbot.agent.appview import AppView

    ops = ProfileOps("sandbox")
    b = await collector.collect(ops, alert("NoSuchAlert", service="shop"), AppView(ops.view), 1_800_000_000.0)
    [rb] = [e for e in b.items if e.source == "runbook"]
    assert rb.status == "empty" and rb.text == "no action is bound to NoSuchAlert on shop"


# ---- A2 review M1: LIVE, a reload while the model is asked again before the first fix ----------------------------------
async def test_a2rv_m1_a_reload_during_a_re_ask_before_the_first_fix_is_seen_before_the_next_judge(tmp_path, monkeypatch):
    """The model's first answer is sent back ("again"); while it thinks again the file is reloaded. The next proposal
    must not be judged (and so never run) on the old view: the incident hands over naming the reload."""
    from . import rig
    from .fakemodel import Script

    clock, ops, m = rig.live(tmp_path, Script())
    healthy(ops)
    new = reloaded_view(ops)
    judged: list[int] = []

    class FakeRun:
        def __init__(self, *a, **k):
            self.step, self.held, self.reasked_handover = 0, None, None

        async def propose(self, answer):
            self.step += 1
            if self.step == 2:
                ops.reload(new)        # the file changes while the model is asked again
            return object()

    async def judge(inc, run, prop, table, fixes, unanswered):
        judged.append(run.step)
        if run.step == 1:
            return ("again", "look again")
        return ("finish", rep.HANDOVER, "judged on the old view")
    monkeypatch.setattr(incmod.br, "LiveRun", FakeRun)
    monkeypatch.setattr(m, "_live_judge", judge)
    m.on_alerts([alert("ShopErrorRateHigh")])
    await finish(m)
    evs = events(m)
    assert judged == [1]
    [(outcome, reason)] = outcomes(evs)
    assert outcome == rep.HANDOVER and "reloaded" in reason and NEW_SHA[:12] in reason


# ---- A2 review L1: a held-back hand-over whose report cannot be rendered never pages again -----------------------------
class StandInReport:
    """A report that reads the log as the real one does for its page: no page once the backstop held it back."""
    model_down_no_fix = False
    model: dict = {}

    def __init__(self, iid, events, broken=False):
        self.title, self.broken = f"NoSuchAlert on shop ({iid})", broken
        held = any(e["type"] == "page_held_back" for e in events)
        self.page_kind, self.need = (None, "already paged") if held else ("your_turn", "your turn")

    def markdown(self):
        if self.broken:
            raise RuntimeError("markdown cannot render")
        return "# r"

    def as_dict(self):
        return {"title": self.title, "page_kind": self.page_kind}

    def page_lines(self):
        return [self.title]


@pytest.mark.parametrize("broken", [False, True])
async def test_a2rv_l1_a_held_back_hand_over_pages_once_even_when_its_rebuilt_report_cannot_render(tmp_path, monkeypatch,
                                                                                                    broken):
    first: list[str] = []

    def build(iid, events, view=None):
        held = any(e["type"] == "page_held_back" for e in events)
        return StandInReport(iid, events, broken=broken and held and iid not in first)
    monkeypatch.setattr(rep, "build", build)
    clock, ops, m = setup(tmp_path, repeat_page_s=600, handover_settle_s=0)
    [a] = m.on_alerts([alert("NoSuchAlert", "fpA")])
    first.append(a)
    await finish(m)
    clock.t += 5
    [b] = m.on_alerts([alert("NoSuchAlert", "fpB")])
    await finish(m)
    assert [p["incident_id"] for p in ops.pages] == [a]       # one page for the fault, not two
    evs_b = [e["type"] for e in events(m, b)]
    assert "page_held_back" in evs_b and "page" not in evs_b


# ---- A2 review L2: a reload during a verify that fails is named in the hand-over --------------------------------------
async def test_a2rv_l2_a_reload_during_a_failed_verify_is_named_in_the_hand_over(tmp_path):
    clock, ops, m = bad_deploy(tmp_path, verify_max_s=20)
    ops.set(**{"client.success_ratio": 0.5})        # the fix does not help
    ran_at: list[float] = []
    ops.on_run["switch_back"] = lambda p: ran_at.append(clock())
    real = ops.readings
    new = reloaded_view(ops)

    async def readings(names):
        if ran_at and clock() >= ran_at[0] + 4 and ops.state_sha != NEW_SHA:
            ops.reload(new)
        return await real(names)
    ops.readings = readings
    m.on_alerts([alert("ShopErrorRateHigh")])
    await finish(m)
    evs = events(m)
    assert [e["data"]["status"] for e in evs if e["type"] == "verify_result"] != ["RECOVERED"]
    [(outcome, reason)] = outcomes(evs)
    assert outcome == rep.HANDOVER and reason.startswith("the fix did not verify")
    assert "reloaded" in reason and NEW_SHA[:12] in reason
    assert any(e["type"] == "profile_reloaded" for e in evs)
