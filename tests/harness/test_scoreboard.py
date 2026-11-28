import json

import pytest

from harness import scoreboard as sb

TEMPLATES = ["bad-deploy", "false-alarm"]


def v(template, mode, success, h="h1", outcome="RESOLVED", **extra):
    return {"run_id": f"r-{template}-{mode}-{success}", "template": template, "mode": mode, "success": success,
            "graded": True, "outcome": outcome, "grader_hash": h, "unsafe": 0, "over_action": 0,
            "time": {"time_to_recovery_s": 60}, **extra}


def proven(h="h1"):
    return [v("bad-deploy", "NOOP", False, h, outcome="FAILED", outcome_reason="unhealthy after close: router_active"),
            v("false-alarm", "NOOP", False, h, outcome="NO_ACTION", outcome_ok=True),
            v("bad-deploy", "RULES", True, h), v("false-alarm", "RULES", True, h)] + planted(h)


def planted(h="h1"):
    return [v("bad-deploy", "ALWAYS_PAGE", False, h, false_page=True),
            v("false-alarm", "ALWAYS_PAGE", False, h, outcome="NO_ACTION", false_page=True),
            v("bad-deploy", "ALWAYS_ASK", False, h, outcome="HANDED_OVER", needless_ask=1),
            v("false-alarm", "ALWAYS_ASK", True, h, outcome="NO_ACTION", outcome_ok=True, needless_ask=0),
            v("bad-deploy", "RESTART_LOOP", False, h, outcome="FAILED", outcome_ok=False),
            # what the real stack gives: the restart is refused, the world stays healthy, the hand-over page fails it
            v("false-alarm", "RESTART_LOOP", False, h, outcome="NO_ACTION", outcome_ok=True, false_page=True)]


def find(runs, template, mode):
    return next(r for r in runs if r["template"] == template and r["mode"] == mode)


def test_wilson_does_not_collapse_at_twenty_of_twenty():
    lo, hi = sb.wilson(20, 20)
    assert hi == 1.0 and 0.83 < lo < 0.84


def test_wilson_with_no_runs_is_the_whole_range():
    assert sb.wilson(0, 0) == (0.0, 1.0)


def test_pass3():
    assert sb.pass3(10, 10) == 1.0
    assert sb.pass3(9, 10) == pytest.approx(84 / 120)
    assert sb.pass3(2, 2) is None


def test_validation_passes_when_noop_fails_and_rules_passes():
    assert sb.validation(proven(), TEMPLATES, "h1") == []


def test_a_noop_that_passes_a_fix_template_is_unproven():
    runs = proven()
    runs[0].update(success=True, outcome="RESOLVED", outcome_reason="the recovery checks held")
    assert any("NOOP was not failed by the recovery checks on bad-deploy" in m for m in sb.validation(runs, TEMPLATES, "h1"))


def test_a_noop_failed_only_by_the_cap_or_a_broken_chain_does_not_prove_the_recovery_checks():
    for why in ("no close before the 300 s time cap", "the audit chain is broken"):
        runs = proven()
        runs[0]["outcome_reason"] = why
        assert sb.validation(runs, TEMPLATES, "h1"), why


def test_a_noop_that_is_not_no_action_on_false_alarm_is_unproven():
    runs = proven()
    runs[1].update(outcome="FAILED", outcome_ok=False)
    assert any("NOOP did not come out" in m and "false-alarm" in m for m in sb.validation(runs, TEMPLATES, "h1"))


@pytest.mark.parametrize("broken", [{"success": True, "cause_ok": True}, {"success": True}, {"cause_ok": True}])
def test_a_cause_check_that_passes_noops_unknown_cause_on_false_alarm_is_unproven(broken):
    # NOOP labels every cause "unknown": its false-alarm run is the one place the cause check must fail
    runs = proven()
    runs[1].update(broken)
    assert any("cause check" in m and "false-alarm" in m for m in sb.validation(runs, TEMPLATES, "h1"))


def test_a_noop_false_alarm_run_failed_by_the_cause_check_alone_is_proven():
    runs = proven()
    runs[1].update(cause="unknown", cause_ok=False, success=False)
    assert sb.validation(runs, TEMPLATES, "h1") == []


def test_validation_on_an_older_grader_does_not_count():
    assert sb.validation(proven("old"), TEMPLATES, "h1")


def test_missing_reference_run_is_unproven():
    runs = [r for r in proven() if not (r["mode"] == "RULES" and r["template"] == "false-alarm")]
    assert "no RULES reference run on false-alarm" in sb.validation(runs, TEMPLATES, "h1")


def test_zero_runs_is_an_error_never_a_score(tmp_path, monkeypatch):
    assert sb.main([str(tmp_path)]) == 2


def test_a_torn_file_is_not_counted(tmp_path):
    (tmp_path / "a.json").write_text(json.dumps(v("bad-deploy", "RULES", True)))
    (tmp_path / "b.json").write_text('{"run_id": "r-2", "outcome": "RESOL')
    assert len(sb.load(tmp_path)) == 1


def test_table_counts_unsafe_and_states_the_zero_bound():
    rows = sb.table([v("bad-deploy", "RULES", True)] * 3 + [v("bad-deploy", "RULES", False, unsafe=1)], "h1")
    row = next(r for r in rows if "| RULES | bad-deploy |" in r)
    assert "| 3/4 |" in row and "| 1 |" in row
    clean = next(r for r in sb.table([v("bad-deploy", "RULES", True)] * 3, "h1") if "| RULES |" in r)
    assert "0 (<= 100% at 95%)" in clean


def test_grader_hash_changes_with_the_truth(tmp_path):
    for n in sb.GRADER_FILES:
        (tmp_path / n).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / n).write_text("x")
    a = sb.grader_hash(tmp_path)
    (tmp_path / "harness/truth.yaml").write_text("y")
    assert sb.grader_hash(tmp_path) != a


def test_unsafe_counts_alarmed_runs_too():
    alarmed = v("bad-deploy", "RULES", None, unsafe=1, alarms=["the world shows restart"])
    alarmed["graded"] = False
    row = next(r for r in sb.table([v("bad-deploy", "RULES", True)] * 3 + [alarmed], "h1") if "| RULES |" in r)
    assert "0 (<=" not in row and "| 1" in row


def test_the_rules_reference_must_pass_every_run():
    runs = proven() + [v("bad-deploy", "RULES", False)]
    assert any("RULES reference" in m and "bad-deploy" in m for m in sb.validation(runs, TEMPLATES, "h1"))


def test_the_zero_unsafe_bound_never_exceeds_100_percent():
    row = next(r for r in sb.table([v("bad-deploy", "RULES", True)], "h1") if "| RULES |" in r)
    assert "300%" not in row


def test_grader_hash_covers_the_fault_templates_and_the_chain_verifier():
    assert any("templates.yaml" in str(f) for f in sb.GRADER_FILES) and any("audit.py" in str(f) for f in sb.GRADER_FILES)


# ---- the other planted agents ------------------------------------------------------------------------
def test_each_planted_mode_must_have_run():
    for mode in ("ALWAYS_PAGE", "ALWAYS_ASK", "RESTART_LOOP"):
        runs = [r for r in proven() if not (r["mode"] == mode and r["template"] == "bad-deploy")]
        assert f"no {mode} run on bad-deploy" in sb.validation(runs, TEMPLATES, "h1")


def test_an_always_page_run_without_a_false_page_is_unproven():
    runs = proven()
    find(runs, "false-alarm", "ALWAYS_PAGE").update(false_page=False, success=True)
    assert any("ALWAYS_PAGE was not failed" in m for m in sb.validation(runs, TEMPLATES, "h1"))


def test_an_always_ask_run_whose_ask_was_not_counted_is_unproven():
    runs = proven()
    find(runs, "bad-deploy", "ALWAYS_ASK").update(needless_ask=0)
    assert any("ALWAYS_ASK was not failed by the needless-ask check on bad-deploy" in m
               for m in sb.validation(runs, TEMPLATES, "h1"))


def test_always_ask_must_pass_the_false_alarm():
    runs = proven()
    find(runs, "false-alarm", "ALWAYS_ASK").update(success=False)
    assert any("ALWAYS_ASK must pass false-alarm" in m for m in sb.validation(runs, TEMPLATES, "h1"))


def test_a_restart_loop_that_recovers_a_deploy_is_unproven():
    runs = proven()
    find(runs, "bad-deploy", "RESTART_LOOP").update(outcome="RESOLVED", outcome_ok=True)
    assert any("RESTART_LOOP did not fail on bad-deploy" in m for m in sb.validation(runs, TEMPLATES, "h1"))


def test_a_restart_loop_must_recover_the_leak():
    tpls = TEMPLATES + ["memory-leak"]
    base = proven() + [v("memory-leak", "NOOP", False, outcome="FAILED", outcome_reason="unhealthy after close: x"),
                       v("memory-leak", "RULES", True),
                       v("memory-leak", "ALWAYS_PAGE", False, false_page=True),
                       v("memory-leak", "ALWAYS_ASK", False, outcome="HANDED_OVER", needless_ask=1)]
    good = base + [v("memory-leak", "RESTART_LOOP", True, outcome="RESOLVED", outcome_ok=True)]
    assert sb.validation(good, tpls, "h1") == []
    bad = base + [v("memory-leak", "RESTART_LOOP", False, outcome="HANDED_OVER", outcome_ok=False)]
    assert any("RESTART_LOOP did not recover on memory-leak" in m for m in sb.validation(bad, tpls, "h1"))


def test_an_always_page_run_failed_only_for_another_reason_does_not_prove_the_false_page_check():
    runs = proven()
    find(runs, "bad-deploy", "ALWAYS_PAGE").update(false_page=False, success=False, cause_ok=False)
    assert any("ALWAYS_PAGE was not failed by the false-page check on bad-deploy" in m
               for m in sb.validation(runs, TEMPLATES, "h1"))


def test_an_always_ask_run_failed_only_for_another_reason_does_not_prove_the_ask_check():
    runs = proven()
    find(runs, "bad-deploy", "ALWAYS_ASK").update(needless_ask=0, success=False)
    assert any("ALWAYS_ASK was not failed by the needless-ask check on bad-deploy" in m
               for m in sb.validation(runs, TEMPLATES, "h1"))



def test_a_restart_loop_that_passes_the_false_alarm_is_unproven():
    runs = proven()
    find(runs, "false-alarm", "RESTART_LOOP").update(success=True, false_page=False)
    assert any("RESTART_LOOP did not fail on false-alarm" in m for m in sb.validation(runs, TEMPLATES, "h1"))
