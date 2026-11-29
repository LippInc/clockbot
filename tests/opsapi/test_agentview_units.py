"""The unit of a reading has one home for the suffix rule: `clockbot.profile.schema.default_unit` (the loader fills a
declared reading's unit with it). The agent view's `_unit` keeps two checks of its own, the explicit unit and the flags
(`up`, `running`, `oom`), and otherwise asks `default_unit`; this test says the two agree.

Known-bad (shown red when written, train 3): change `default_unit`'s `_bytes` answer (say to "count") and the
`x_bytes` row goes red.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from clockbot.opsapi.agentview import _unit, profile_view
from clockbot.profile import default_unit, load
from tests.opsapi.test_p2_core_kit import profile_text

PROBE = '{probe: "http://web:8000/healthz"%s}'
RESTART = '  restart_web: {verb: restart, targets: [web], when: [{reading: web.up, op: "==", value: 0}], mode: auto}\n'
SUFFIXED = {"x_ratio": "ratio", "x_s": "seconds", "x_bytes": "bytes", "x_total": "count",
            "x_per_s": "per_second", "x_per_sec": "per_second", "x_per_second": "per_second",
            "x_sec": "seconds", "x_seconds": "seconds", "x_bytes_per_s": "per_second"}
SANDBOX = Path(__file__).resolve().parents[2] / "sandbox" / "clockbot.yaml"


@pytest.fixture(scope="module")
def loaded(tmp_path_factory):
    rows = "".join(f"  {rid}: {PROBE % ''}\n" for rid in SUFFIXED)
    rows += f"  x_odd: {PROBE % ', unit: ratio'}\n"      # an explicit unit that the suffix rule would not give
    path = tmp_path_factory.mktemp("units") / "clockbot.yaml"
    path.write_text(profile_text(RESTART, readings=rows), encoding="utf-8", newline="\n")
    return load(path)


@pytest.mark.parametrize("rid,unit", sorted(SUFFIXED.items()))
def test_the_view_and_the_loader_give_one_unit_for_a_suffix(loaded, rid, unit):
    assert _unit(rid) == default_unit(rid) == loaded.readings[rid].unit == unit
    assert _unit(rid, loaded.readings[rid]) == unit
    assert _unit("web." + rid) == default_unit("web." + rid) == unit      # a service-prefixed id: same rule


def test_an_explicit_unit_wins_in_both(loaded):
    r = loaded.readings["x_odd"]
    assert r.unit == "ratio" and default_unit("x_odd") == "count"
    assert _unit("x_odd", r) == "ratio"


@pytest.mark.parametrize("rid", ["svc.up", "svc.running", "svc.oom", "up"])
def test_a_flag_is_the_views_own_answer(rid):
    assert _unit(rid) == "flag"
    assert default_unit(rid) == "count"       # the loader's suffix rule does not know flags: the view keeps this check


def test_the_sandbox_view_shows_a_rate_as_per_second(tmp_path):
    """sandbox/clockbot.yaml declares no `shop.memory_growth_bytes_per_s` on 352d6cf, so this copy adds it (the query is
    clockbot/opsapi/telemetry.py's own) before `shop.memory_high`; every other reading of the file is read as it is."""
    text = SANDBOX.read_text(encoding="utf-8")
    if "  shop.memory_growth_bytes_per_s:\n" not in text:  # train5: part 7's file declares it itself; then read as it is
        anchor = "  shop.memory_high:\n"
        assert text.count(anchor) == 1
        text = text.replace(anchor, "  shop.memory_growth_bytes_per_s:\n    promql: 'max(deriv(shop_memory_rss_bytes[2m]))'\n" + anchor)
    path = tmp_path / "sandbox" / "clockbot.yaml"       # the file's sandbox-only keys need a folder named sandbox
    path.parent.mkdir()
    path.write_text(text, encoding="utf-8", newline="\n")
    view = profile_view(load(path))["readings"]
    assert view["shop.memory_growth_bytes_per_s"]["unit"] == "per_second"
    assert view["client.checkout_p95_s"]["unit"] == "seconds"             # a latency stays seconds
    assert all(v["unit"] == default_unit(rid) for rid, v in view.items())  # the whole file: view and loader rule agree


def test_the_real_sandbox_view_agrees_with_the_rule_for_every_reading():
    view = profile_view(load(SANDBOX))["readings"]
    assert view and all(v["unit"] == default_unit(rid) for rid, v in view.items())
