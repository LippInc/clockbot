"""A-T1 companion (sealed, lane TA): `sandbox/clockbot.yaml` as lane A1 extends it (M2: every part-7 line of the file is one A1
commit), held to the view fixture the agent tests run on and to the loader round 14 (d23b425).

## Interface assumptions
 1. `clockbot.profile` is the loader of round 14: `load`, `offered_keys(profile)` (the one home of the key count),
    `owner_text_problem`, and the fields `description`, `cause`, `degrades` on an action, `recovery` on the profile. This
    module imports them inside each test, so on the old loader every test is red on behaviour, not at collection.
 2. `tests/agent/fixtures/view_sandbox.json` is the G1 view of this file. It is written by TA from the loader's reading of
    today's file plus the A1 deltas below; this module holds the file to it on everything except prose (`description`,
    `label`) and the reading sources' text. R's own test holds the fixture to `profile_view(load(yaml))` byte for byte.
 3. The A1 deltas the fixture has (G8, G9, G13, Q5, M2): `logs: docker` on shop-blue and shop-green; the two declared promql
    readings `shop.log_volume_ratio` and `shop.memory_used_ratio`; `recovery` for ShopLogVolumeFull (`shop.log_volume_ratio <
    0.7`) and ShopMemoryHigh (`shop.memory_used_ratio < 0.6`); `degrades: true` on flag_degraded_on and
    flag_recommendations_off; no `alias` line anywhere; a G6 `description` of at most 200 characters on each of the nine
    offered actions; the app description is today's prompt sentence about the shop (Q5), not the 110-character p2-demo line.
"""
import json
import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
FILE = REPO / "sandbox" / "clockbot.yaml"
FIXTURE = REPO / "tests" / "agent" / "fixtures" / "view_sandbox.json"
NINE = ["switch_back", "restart_service:shop-blue", "restart_service:shop-green", "compress_logs:shop-blue",
        "compress_logs:shop-green", "flag_log_level_info", "flag_degraded_on", "flag_degraded_off", "flag_recommendations_off"]
OFFERED_ACTIONS = ["switch_back", "restart_service", "compress_logs", "flag_log_level_info", "flag_degraded_on",
                   "flag_degraded_off", "flag_recommendations_off"]


def profile():
    from clockbot.profile import load
    return load(FILE)


def fixture() -> dict:
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


def test_the_file_loads_with_the_round_14_loader_and_offers_exactly_the_nine_keys():
    from clockbot.profile import offered_keys
    p = profile()
    assert offered_keys(p) == NINE
    assert p.runbook_fallback == "none"


def test_known_bad_the_two_watch_reverse_switches_are_in_no_runbook_so_never_offered():
    from clockbot.profile import offered_keys
    p = profile()
    assert "flag_log_level_debug" in p.actions and "flag_recommendations_on" in p.actions
    assert not {"flag_log_level_debug", "flag_recommendations_on"} & {k.split(":")[0] for k in offered_keys(p)}


def test_the_alias_lines_are_gone_and_the_fix_keys_are_action_ids():
    text = FILE.read_text(encoding="utf-8")
    assert not [l for l in text.splitlines() if re.match(r"\s*alias\s*:", l)]
    p = profile()
    assert all(a.alias is None for a in p.actions.values())
    assert not any(k.startswith("set_flag") for k in NINE)


def test_g13_logs_docker_on_the_two_colours_and_nowhere_else():
    p = profile()
    assert p.services["shop-blue"].logs == "docker" and p.services["shop-green"].logs == "docker"
    assert p.services["shop"].logs is None and p.services["payments"].logs is None


def test_g8_recovery_lines_for_the_log_volume_and_memory_alerts():
    p = profile()
    got = {a: [(c.reading, c.op, c.value) for c in cs] for a, cs in p.recovery.items()}
    assert got == {"ShopLogVolumeFull": [("shop.log_volume_ratio", "<", 0.7)],
                   "ShopMemoryHigh": [("shop.memory_used_ratio", "<", 0.6)]}
    for rid in ("shop.log_volume_ratio", "shop.memory_used_ratio"):
        assert p.readings[rid].promql


def test_g9_degrades_is_on_the_two_switches_that_run_the_app_reduced_and_nowhere_else():
    p = profile()
    assert {a for a, act in p.actions.items() if act.degrades} == {"flag_degraded_on", "flag_recommendations_off"}


def test_q5_g6_the_owner_prose_lives_in_the_file_on_every_offered_action_and_clears_the_owner_text_rule():
    from clockbot.profile import owner_text_problem
    p = profile()
    for aid in OFFERED_ACTIONS:
        d = p.actions[aid].description
        assert 20 <= len(d) <= 200, aid
        assert owner_text_problem(d) is None, aid
    d = p.app.description
    assert 150 < len(d) <= 300 and owner_text_problem(d) is None
    assert all(w in d for w in ("shop-blue", "shop-green", "payments"))     # the topology the prompt used to carry


def test_the_view_fixture_agrees_with_the_file_on_everything_the_agent_tests_rely_on():
    p, fx = profile(), fixture()
    assert list(fx["services"]) == list(p.services)
    for sid, s in p.services.items():
        f = fx["services"][sid]
        assert (f["kind"], f["health"], f["logs"], f["depends_on"], f["members"], f["external"]) == (
            s.platform.kind, s.health is not None, s.logs, list(s.depends_on), list(s.members), s.platform.kind == "external")
    assert list(fx["actions"]) == list(p.actions)
    for aid, a in p.actions.items():
        f = fx["actions"][aid]
        assert (f["verb"], f["targets"], f["mode"], f["undo"], f["reversible"], f["degrades"]) == (
            a.verb, list(a.targets), a.mode, a.undo, a.reversible, a.degrades), aid
        assert [(c["reading"], c["op"], c["value"]) for c in f["when"]] == [(c.reading, c.op, c.value) for c in a.when], aid
        assert f["offered"] is a.offered
    phases = {n: [[a, ph] for a, ph in p.runbook_entries(n, "shop")] for n in p.runbooks}
    assert fx["runbooks"] == phases
    assert fx["runbook_fallback"] == p.runbook_fallback and fx["app"]["hold_s"] == p.app.hold_s
    assert fx["impact"] == [{"reading": c.reading, "op": c.op, "value": c.value} for c in p.impact]
    assert fx["recovery"] == {a: [{"reading": c.reading, "op": c.op, "value": c.value} for c in cs] for a, cs in p.recovery.items()}
    assert set(fx["readings"]) == set(p.readings)
    for rid, r in p.readings.items():
        kind = next(k for k in ("promql", "probe", "log_count", "log_text", "http_body") if getattr(r, k) is not None)
        assert fx["readings"][rid]["kind"] == kind, rid


def test_the_fixtures_offered_keys_are_the_loaders_own_count():
    from clockbot.profile import offered_keys
    fx = fixture()
    from clockbot.profile.schema import offered_keys_of

    class A:  # offered_keys_of reads .verb .targets .offered
        def __init__(self, d):
            self.verb, self.targets, self.offered = d["verb"], d["targets"], d["offered"]
    runbooks = {n: [a for a, _ in es] for n, es in fx["runbooks"].items()}
    assert offered_keys_of({k: A(v) for k, v in fx["actions"].items()}, runbooks, fx["runbook_fallback"]) == NINE
    assert offered_keys(profile()) == NINE
