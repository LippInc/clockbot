"""train10 (cascade-page on top of check-live fix 2 P-R2): the backstop holds back a watch-mode hand-over's decision
page as well as a "your turn" page (`kind=report.page_kind`), so the restart path that rebuilds held records
(`_held_back_event`) must find a held record of either kind, or a held decision page would never be re-opened after
a restart."""
from __future__ import annotations

import pytest

from clockbot.agent import incident as I
from clockbot.agent import report as rep


def _events(kind: str) -> list[dict]:
    return [
        {"seq": 0, "ts": 1.0, "type": "incident_opened", "data": {"alerts": [{"alertname": "A", "service": "web"}]}},
        {"seq": 1, "ts": 2.0, "type": "outcome", "data": {"outcome": rep.HANDOVER, "reason": "r"}},
        {"seq": 2, "ts": 3.0, "type": "page_held_back", "data": {"kind": kind, "already_paged": "inc-up"}},
    ]


@pytest.mark.parametrize("kind", I.PAGED_HANDOVER)
def test_a_held_record_of_every_kind_the_backstop_holds_is_found_on_restart(kind):
    evs = _events(kind)
    outcome = evs[1]
    assert I._held_back_event(evs, outcome) is evs[2]


def test_the_backstop_kinds_are_your_turn_and_decision():
    assert set(I.PAGED_HANDOVER) == {"your_turn", "decision"}


def test_an_fyi_hold_is_not_a_held_hand_over():
    evs = _events("fyi")
    assert I._held_back_event(evs, evs[1]) is None


# ---- the cascade rule (cascade-page) meets the watch-mode backstop (check-live fix 2 P-R2) ----------------------
# app_p: grafana and vmagent declare depends_on victoriametrics; every action is in watch mode.

async def _upstream_paged_your_turn(tmp_path):
    from .test_check_live_fix2_related import _run, _watch_app
    from .p7kit import alert as p_alert
    ops, m = await _watch_app(tmp_path)
    ops.check_rules.pop("restart_victoriametrics")          # no fix met: the upstream hand-over pages "your turn"
    await _run(m, [p_alert("ServiceDown", "victoriametrics", fp="a")])
    assert [p["kind"] for p in ops.pages] == ["your_turn"]
    ops.clock.t += 40
    return ops, m, _run, p_alert


async def test_a_dependent_your_turn_page_within_300_s_of_the_upstream_page_is_held(tmp_path):
    ops, m, run, p_alert = await _upstream_paged_your_turn(tmp_path)
    await run(m, [p_alert("ServiceDown", "vmagent", fp="b")])     # no fix met for vmagent: it would page "your turn"
    assert [p["kind"] for p in ops.pages] == ["your_turn"], "the dependent page is held behind the upstream page"


async def test_a_dependent_watch_mode_decision_page_is_not_held_by_the_cascade_rule(tmp_path):
    from .p7kit import chk
    ops, m, run, p_alert = await _upstream_paged_your_turn(tmp_path)
    ops.set(**{"grafana.up": 0})
    ops.check_rules["restart_grafana"] = [chk("trigger", "met", "grafana is down", reading="grafana.up")]
    await run(m, [p_alert("ServiceDown", "grafana", fp="b")])      # its fix is met but in watch mode: a decision page
    assert [p["kind"] for p in ops.pages] == ["your_turn", "decision"]
