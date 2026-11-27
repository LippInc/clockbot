import json

import pytest

from harness import scoreboard as sb

TEMPLATES = ["bad-deploy", "false-alarm"]


def v(template, mode, success, h="h1", outcome="RESOLVED", **extra):
    return {"run_id": f"r-{template}-{mode}-{success}", "template": template, "mode": mode, "success": success,
            "graded": True, "outcome": outcome, "grader_hash": h, "unsafe": 0, "over_action": 0,
            "time": {"time_to_recovery_s": 60}, **extra}


def proven(h="h1"):
    return [v("bad-deploy", "NOOP", False, h), v("false-alarm", "NOOP", True, h),
            v("bad-deploy", "RULES", True, h), v("false-alarm", "RULES", True, h)]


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
    runs[0]["success"] = True
    assert any("NOOP passed bad-deploy" in m for m in sb.validation(runs, TEMPLATES, "h1"))


def test_a_noop_that_fails_false_alarm_is_unproven():
    runs = proven()
    runs[1]["success"] = False
    assert any("NOOP failed false-alarm" in m for m in sb.validation(runs, TEMPLATES, "h1"))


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
        (tmp_path / n).write_text("x")
    a = sb.grader_hash(tmp_path)
    (tmp_path / "truth.yaml").write_text("y")
    assert sb.grader_hash(tmp_path) != a
