"""A reading's default unit knows a rate (`_per_s`, `_per_sec`, `_per_second`) and Prometheus' base-unit name
(`_seconds`, `_sec`). Before: `memory_growth_bytes_per_s` read as "seconds" in the agent view and
`http_request_duration_seconds` as "count".

Known-bad (shown red when written): delete the `_per_s` branch of `default_unit` and the per_second rows (and the
sandbox view test in tests/opsapi/test_agentview_units.py) go red; delete the `_seconds` branch and the seconds rows do.
"""
from __future__ import annotations

import pytest

from clockbot.profile import default_unit, load
from tests.profile.test_loader_unit import GOOD, named, refused, write
from tests.profile.test_loader_round14 import probe

RATES = ["memory_growth_bytes_per_s", "web.requests_per_s", "jobs_per_sec", "rows_per_second", "web.memory_growth_bytes_per_s"]
SECONDS = ["http_request_duration_seconds", "queue_wait_sec", "web.http_request_duration_seconds", "p95_s", "wait_seconds"]
# Last suffix wins and a bare suffix is no suffix: these were pinned before and do not move.
OLD = [("disk_bytes_s", "seconds"), ("up_ratio_s", "seconds"), ("disk_used_ratio", "ratio"), ("mem_bytes", "bytes"),
       ("errors", "count"), ("s", "count"), ("bytes", "count"), ("ratio", "count"), ("per_s", "seconds"), ("x_per_", "count"),
       ("seconds", "count"), ("x_total", "count"), ("jobs_per_s_bytes", "bytes"), ("rate_per_s_ratio", "ratio")]
CASES = [(r, "per_second") for r in RATES] + [(r, "seconds") for r in SECONDS] + OLD


@pytest.mark.parametrize("rid,unit", CASES)
def test_default_unit_and_the_loader_agree(tmp_path, rid, unit):
    assert default_unit(rid) == unit
    assert load(write(tmp_path, GOOD + probe(rid))).readings[rid].unit == unit


def test_per_second_is_a_unit_an_owner_may_write_and_it_wins_over_the_suffix(tmp_path):
    p = load(write(tmp_path, GOOD + probe("queue_s", ", unit: per_second") + "  hits_per_s: {probe: \"http://web:8000/healthz\", unit: count}\n"))
    assert p.readings["queue_s"].unit == "per_second"
    assert p.readings["hits_per_s"].unit == "count"


@pytest.mark.parametrize("unit", ["per_s", "per-second", "per_second ", "rate", "Per_Second"])
def test_another_unit_is_refused_naming_all_six(tmp_path, unit):
    r = named(refused(tmp_path, GOOD + probe("queue", f", unit: '{unit}'")), "readings.queue.unit")
    assert all(w in r.message for w in ("ratio", "seconds", "count", "bytes", "flag", "per_second")), r.message
