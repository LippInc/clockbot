"""sandbox/clockbot.yaml loads with the loader on this branch; the keys the loader does not know yet stay commented.

Every `# sandbox-only:` line must name the line of today's code it comes from. The F10 list of the plan critic
(build/returns/p2-plan-critic.md) must each carry one.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

from clockbot.profile import ProfileError, load

REPO = Path(__file__).resolve().parents[2]
FILE = REPO / "sandbox" / "clockbot.yaml"
TRACE = re.compile(r"[\w./-]+\.(?:py|ya?ml|cfg|md|toml):\d+")


@pytest.fixture(scope="module")
def profile():
    return load(FILE)


@pytest.fixture(scope="module")
def lines():
    return FILE.read_text(encoding="utf-8").splitlines()


def test_the_file_loads_and_has_the_shape_the_graded_shop_needs(profile):
    assert profile.app.name == "shop"
    assert set(profile.services) == {"shop", "shop-blue", "shop-green", "payments"}
    assert set(profile.actions) == {
        "switch_back", "restart_service", "compress_logs", "flag_log_level_info", "flag_degraded_on",
        "flag_degraded_off", "flag_recommendations_off", "flag_log_level_debug", "flag_recommendations_on"}
    assert set(profile.runbooks) == {"ShopErrorRateHigh", "ShopLatencyHigh", "ShopLogVolumeFull",
                                     "ShopMemoryHigh", "PaymentsUnreachable"}


def test_the_colours_are_product_docker_services_and_the_router_is_demo(profile):
    for sid in ("shop-blue", "shop-green"):
        p = profile.services[sid].platform
        assert (p.kind, p.project, p.service) == ("docker", "clockbot", sid)
    router = profile.services["shop"].platform
    assert router.kind == "demo" and router.model_extra["role"] == "router"
    assert router.model_extra["colors"] == {"blue": "shop-blue", "green": "shop-green"}
    assert [a for a in profile.actions.values() if a.verb == "rollback" and a.targets != ["shop"]] == []


def test_every_graded_action_runs_in_the_modes_today_does(profile):
    table = profile.mode_table()
    assert {k for k, v in table.items() if v == "auto"} == {
        "switch_back", "restart_service", "compress_logs", "flag_log_level_info", "flag_degraded_on",
        "flag_degraded_off", "flag_recommendations_off"}
    assert {k for k, v in table.items() if v == "watch"} == {"flag_log_level_debug", "flag_recommendations_on"}


def test_no_rollback_floor_number_is_written(lines):
    """Critic F3: the warm fact waives the floor; the file never writes a number (and never a zero)."""
    assert not [l for l in lines if re.match(r"\s*min_previous_live_s\s*:", l)]


def test_payments_probe_values_are_commented_until_the_loader_knows_them(profile, lines):
    probe = profile.readings["payments.probe_1s"]
    assert probe.kind == "probe"
    want = {"samples": "3", "gap_s": "0.3", "fail_min": "2", "timeout_s": "1"}
    for key, val in want.items():
        assert any(re.match(rf"\s*# GAP-z13: {key}: {val}\b", l) for l in lines), key


def test_the_two_watch_switches_are_reversible_and_undo_the_forward_action(profile):
    for rev, fwd in (("flag_log_level_debug", "flag_log_level_info"),
                     ("flag_recommendations_on", "flag_recommendations_off")):
        assert profile.actions[rev].mode == "watch"
        assert profile.actions[rev].reversible is True and profile.actions[rev].undo == fwd
        assert profile.actions[fwd].undo == rev


def test_flag_checks_are_unnamed_readings_and_already_lines_are_gap_comments(profile, lines):
    assert not [l for l in lines if re.match(r"\s*[^#\s].*\bname:\s*flag_differs", l)]
    assert sum(1 for l in lines if re.match(r"\s*# GAP-z14: already:", l)) == 4
    for a in ("flag_log_level_info", "flag_degraded_on", "flag_degraded_off", "flag_recommendations_off"):
        assert profile.actions[a].when


def test_every_gap_line_is_a_comment(lines):
    gap = [l for l in lines if "GAP-" in l]
    assert gap
    assert all("GAP-" not in l.split("#")[0] for l in gap)
    ids = {m.group(1) for l in gap for m in [re.search(r"GAP-([A-Za-z0-9]+)", l)] if m}
    assert {"G1", "z10", "z11", "z13", "z14", "B1", "A1", "S1", "L1", "R1", "F2", "HDR", "T", "EXT"} <= ids


def test_a_gap_key_left_uncommented_is_refused_by_this_loader(tmp_path):
    """Proves the loader is a real test of the file: uncomment one unknown key and the load fails."""
    sandbox = tmp_path / "sandbox"
    sandbox.mkdir()
    text = FILE.read_text(encoding="utf-8").replace("# GAP-G1: members:", "members:")
    (sandbox / "clockbot.yaml").write_text(text, encoding="utf-8")
    with pytest.raises(ProfileError) as ei:
        load(sandbox / "clockbot.yaml")
    assert "members" in str(ei.value.reasons)


# ---- the F10 list: every sandbox-only value carries a trace to today's code ---------------------------------
F10 = [r"rollback_safe:", r"stateless:", r"reversible:", r"rules:", r"mode: auto", r"mode: watch",
       r"kind: demo", r"GAP-F2: runbook_fallback", r"GAP-B1: budget_scope", r"GAP-z13: timeout_s",
       r"GAP-A1: alias", r"platform: \{kind: demo, role: external"]


def _block_above(lines: list[str], i: int) -> list[str]:
    """The line itself plus the unbroken run of comment lines just above it."""
    out = [lines[i]]
    j = i - 1
    while j >= 0 and lines[j].lstrip().startswith("#"):
        out.append(lines[j])
        j -= 1
    return out


def test_every_ceiling_word_and_sandbox_value_is_marked_sandbox_only(lines):
    missing = []
    for i, l in enumerate(lines):
        if l.lstrip().startswith("#") and "GAP-" not in l:
            continue
        if any(re.search(p, l) for p in F10):
            if not any("sandbox-only:" in b for b in _block_above(lines, i)):
                missing.append(f"line {i + 1}: {l.strip()}")
    assert missing == []


def test_every_sandbox_only_comment_traces_to_a_line_of_todays_code(lines):
    bad = []
    for i, l in enumerate(lines):
        if "sandbox-only:" not in l:
            continue
        # the trace may sit on the line or on the comment lines that continue it
        chunk = [l]
        j = i + 1
        while j < len(lines) and lines[j].lstrip().startswith("#") and "sandbox-only:" not in lines[j]:
            chunk.append(lines[j])
            j += 1
        if not TRACE.search(" ".join(chunk)):
            bad.append(f"line {i + 1}: {l.strip()[:90]}")
    assert bad == []
