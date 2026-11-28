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
    assert [a for a in profile.actions.values() if a.verb == "rollback" and list(a.targets) != ["shop"]] == []


def test_every_graded_action_runs_in_the_modes_today_does(profile):
    table = profile.mode_table()
    assert {k for k, v in table.items() if v == "auto"} == {
        "switch_back", "restart_service", "compress_logs", "flag_log_level_info", "flag_degraded_on",
        "flag_degraded_off", "flag_recommendations_off"}
    assert {k for k, v in table.items() if v == "watch"} == {"flag_log_level_debug", "flag_recommendations_on"}


def test_no_rollback_floor_number_is_written(lines):
    """Critic F3: the warm fact waives the floor; the file never writes a number (and never a zero)."""
    assert not [l for l in lines if re.match(r"\s*min_previous_live_s\s*:", l)]


def test_payments_probe_asks_three_times_and_fails_on_two(profile):
    probe = profile.readings["payments.probe_1s"]
    assert probe.kind == "probe"
    assert (probe.samples, probe.gap_s, probe.fail_min, probe.timeout_s) == (3, 0.3, 2, 1.0)


def test_the_two_watch_switches_are_reversible_and_undo_the_forward_action(profile):
    for rev, fwd in (("flag_log_level_debug", "flag_log_level_info"),
                     ("flag_recommendations_on", "flag_recommendations_off")):
        assert profile.actions[rev].mode == "watch"
        assert profile.actions[rev].reversible is True and profile.actions[rev].undo == fwd
        assert profile.actions[fwd].undo == rev


def test_flag_checks_carry_no_typed_name_and_already_is_the_semantic_line(profile):
    """Critic F5: no `name: flag_differs`; the `already:` block says "already in state". The loader still needs one
    `when` line on a switch (load.py: needs_when), so the flag-differs reading stays there as a plain line."""
    flags = ("flag_log_level_info", "flag_degraded_on", "flag_degraded_off", "flag_recommendations_off")
    for a in flags:
        act = profile.actions[a]
        assert act.already is not None and act.already.op == "==" and act.when
        assert all(c.name is None for c in act.when)
    assert profile.actions["flag_degraded_on"].already.value == 1
    assert profile.actions["flag_degraded_off"].already.value == 0


def test_every_gap_of_the_first_draft_is_a_live_line_the_loader_understands(profile, lines):
    assert not [l for l in lines if re.match(r"\s*#\s*GAP-", l)]            # none left commented
    shop = profile.services["shop"]
    assert shop.members == ("shop-blue", "shop-green")                       # G1
    assert profile.services["payments"].platform.kind == "external"           # EXT
    assert profile.actions["switch_back"].when[0].reading == "shop.error_ratio_5xx"        # z10 (D2)
    assert profile.actions["restart_service"].when[0].reading == "{service}.memory_high"   # z10 (M1)
    assert profile.actions["restart_service"].budget_scope == "target"                      # B1
    assert profile.actions["compress_logs"].folder == {"shop-blue": "/var/log/shop/blue",
                                                       "shop-green": "/var/log/shop/green"}  # z11
    for a in ("flag_log_level_info", "flag_degraded_on", "flag_degraded_off", "flag_recommendations_off"):
        act = profile.actions[a]
        assert act.alias is None                      # A1: part 7 dropped the aliases; the fix key is the action id
        assert act.http.headers_env == {"X-Platform-Key": "PLATFORM_KEY"}                   # HDR
        assert act.http.body["idempotency_key"] == "{idempotency_key}"                      # S1
        assert act.timeout_s == 5                                                            # T
    assert any(c.reading == "shop.clockbot_restarts_1h" for c in profile.actions["flag_recommendations_off"].when)  # L1
    assert profile.runbook_fallback == "none"                                                # F2
    assert profile.runbook_entries("ShopLatencyHigh", "shop") == [
        ("flag_degraded_on", "firing"), ("flag_degraded_off", "resolved")]                   # R1


def test_members_means_what_the_demo_needs(profile):
    """G1 is a real service key now. The alert names `shop`; restart and compress act on the two colours, which
    must be exactly the members of `shop`, declared docker services, disjoint from each other."""
    shop = profile.services["shop"]
    assert set(shop.members) == {"shop-blue", "shop-green"}
    for m in shop.members:
        assert profile.services[m].platform.kind == "docker"
        assert profile.services[m].members == ()
    for aid in ("restart_service", "compress_logs"):
        assert set(profile.actions[aid].targets) == set(shop.members)
    # the router's own `colors:` block names the same two services, so the driver and the file cannot disagree
    assert set(shop.platform.model_extra["colors"].values()) == set(shop.members)


def test_the_loader_is_still_a_real_test_of_the_file(tmp_path):
    """A key the loader does not know is refused. (Every first-draft gap is closed, so this uses a made-up key.)"""
    sandbox = tmp_path / "sandbox"
    sandbox.mkdir()
    marker = "    rollback_safe: true" + chr(10)
    text = FILE.read_text(encoding="utf-8").replace(marker, marker + "    not_a_loader_key: 1" + chr(10), 1)
    assert "not_a_loader_key" in text
    (sandbox / "clockbot.yaml").write_text(text, encoding="utf-8")
    with pytest.raises(ProfileError) as ei:
        load(sandbox / "clockbot.yaml")
    assert "not_a_loader_key" in str(ei.value.reasons)


def test_a_reserved_check_name_is_refused(tmp_path):
    """Why the file has no `name:` on its `when` lines (critic F5): the code's own check names are reserved."""
    sandbox = tmp_path / "sandbox"
    sandbox.mkdir()
    text = FILE.read_text(encoding="utf-8").replace('op: ">", value: 0.02}', 'op: ">", value: 0.02, name: errors_on_new_version}', 1)
    (sandbox / "clockbot.yaml").write_text(text, encoding="utf-8")
    with pytest.raises(ProfileError) as ei:
        load(sandbox / "clockbot.yaml")
    assert "reserved" in str(ei.value.reasons)


# ---- the F10 list: every sandbox-only value carries a trace to today's code ---------------------------------
F10 = [r"rollback_safe:", r"stateless:", r"reversible:", r"rules:", r"mode: auto", r"mode: watch",
       r"kind: demo", r"runbook_fallback:", r"budget_scope:", r"^\s*timeout_s: 1", r"alias:"]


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
        if l.lstrip().startswith("#"):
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
