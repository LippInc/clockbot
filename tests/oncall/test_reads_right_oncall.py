"""R9: `oncall show` lines (`oncall.describe`) read right on app P.

Today the start_state line reads "shop state <state> on <active_color>". On any app it reads "app state <state> on
<service>", plus the member the service resolves to when there is one. An event with no `active_color` (every event on
P, since P has no colours) must not crash and must not print one.

## Interface assumptions
`start_state` data (see tests/agent/c_rig.py, assumption 3): `{state, service, resolved: {service: member} | {},
reads: [{reading, query, value, op, threshold, state}]}`. `query` repeats `reading` so that a reader of either field
sees the same name.
"""
from __future__ import annotations

import pytest

from clockbot import oncall

BAD_READ = {"reading": "victoriametrics.up", "query": "victoriametrics.up", "value": 0.0, "op": "==", "threshold": 1.0,
            "state": "fail"}
OK_READ = {"reading": "grafana.up", "query": "grafana.up", "value": 1.0, "op": "==", "threshold": 1.0, "state": "pass"}


def start_state(**data) -> dict:
    return {"seq": 1, "ts": 1_800_000_000.0, "type": "start_state", "data": data}


def test_r9_the_line_reads_app_state_on_the_service_and_names_the_failing_reading():
    out = oncall.describe(start_state(state="impact", service="victoriametrics", resolved={}, reads=[BAD_READ, OK_READ]))
    assert out.startswith("app state impact on victoriametrics")
    assert "victoriametrics.up" in out and "grafana.up" not in out  # only what is not passing is listed


@pytest.mark.parametrize("data", [
    {"state": "none", "service": "victoriametrics", "resolved": {}, "reads": []},
    {"state": "impact", "service": "victoriametrics", "reads": [BAD_READ]},   # no `resolved` key at all
])
def test_r9_an_event_with_no_active_color_neither_crashes_nor_prints_one(data):
    out = oncall.describe(start_state(**data))
    assert "None" not in out and "active_color" not in out and "color" not in out.lower()
    assert "on victoriametrics" in out


def test_r9_no_word_of_the_demo_shop_in_the_line():
    out = oncall.describe(start_state(state="impact", service="victoriametrics", resolved={}, reads=[BAD_READ]))
    assert "shop" not in out.lower()


def test_r9_a_service_that_resolves_to_a_member_names_it():
    out = oncall.describe(start_state(state="impact", service="web", resolved={"web": "web-2"}, reads=[BAD_READ]))
    assert out.startswith("app state impact on web") and "web-2" in out


def test_r9_a_hostile_service_name_is_cleaned_like_every_other_field():
    out = oncall.describe(start_state(state="impact", service="x\x1b[31m\nred", resolved={}, reads=[]))
    assert out.startswith("app state impact on x") and "\x1b" not in out and "\n" not in out
