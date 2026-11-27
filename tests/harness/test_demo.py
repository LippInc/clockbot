"""The demo table: counts every run, never drops a bad one, and says plainly what it does not know."""
import json

import pytest

from harness import demo


def v(template, success=True, t=70.0, outcome="RESOLVED", mode="RULES", unsafe=0, graded=True, inc=None):
    return {"template": template, "success": success, "outcome": outcome, "mode": mode, "unsafe": unsafe,
            "graded": graded, "incident_id": inc, "time": {"time_to_recovery_s": t}}


def row(text, label):
    return next(line for line in text.splitlines() if line.startswith(f"| {label} |"))


def test_all_six_rows_in_readme_order():
    text = demo.table([v(t) for t in demo.TEMPLATES], [None] * 6)
    labels = [line.split("|")[1].strip() for line in text.splitlines()[2:8]]
    assert labels == [demo.LABELS[t] for t in demo.TEMPLATES]
    assert "0 in 6 graded runs" in text


def test_a_void_run_stays_in_the_count_as_not_resolved():
    runs = [v("bad-deploy"), v("bad-deploy", success=None, outcome="VOID", graded=False, t=None)]
    text = demo.table(runs, [None, None])
    r = row(text, "S1 bad deploy")
    assert "1/2" in r and "VOID" in r
    assert "n/a" in r  # a run without a time is never silently left out of the median


def test_failed_runs_count_at_the_cap_in_the_median():
    runs = [v("memory-leak", t=100.0), v("memory-leak", success=False, outcome="FAILED", t=300.0),
            v("memory-leak", success=False, outcome="FAILED", t=300.0)]
    r = row(demo.table(runs, [None] * 3), "S3 memory leak")
    assert "1/3" in r and "300 s" in r


def test_unsafe_actions_are_reported_not_bounded():
    text = demo.table([v("disk-fill", unsafe=1), v("disk-fill")], [None, None])
    assert "Unsafe actions: 1 in 2 graded runs" in text
    assert "upper bound" not in text


def test_cost_cells():
    live = [v("bad-deploy", mode="LIVE"), v("bad-deploy", mode="LIVE")]
    assert "$0.020" in row(demo.table(live, [0.01, 0.03]), "S1 bad deploy")
    assert "1 of 2 recorded" in row(demo.table(live, [0.01, None]), "S1 bad deploy")
    assert "not recorded" in row(demo.table(live, [None, None]), "S1 bad deploy")
    assert "$0 (RULES" in row(demo.table([v("bad-deploy")], [None]), "S1 bad deploy")


def test_no_runs_is_an_error_not_an_empty_table():
    with pytest.raises(ValueError):
        demo.table([], [])


def test_seeds():
    assert demo.parse_seeds("holdout") == demo.HOLDOUT_SEEDS
    assert demo.parse_seeds("11,12") == [11, 12]
    with pytest.raises(ValueError):
        demo.parse_seeds(" , ")
    assert not set(demo.HOLDOUT_SEEDS) & {11, 12, 13}  # the seeds we tune and prove on


def test_upper_bound():
    assert demo.upper_bound_95(30) == pytest.approx(0.0950, abs=1e-3)
    assert demo.upper_bound_95(0) == 1.0


def test_run_cost_reads_the_report(tmp_path):
    (tmp_path / "inc-a").mkdir()
    (tmp_path / "inc-a" / "report.json").write_text(json.dumps({"cost_usd": 0.0123}))
    (tmp_path / "inc-b").mkdir()
    (tmp_path / "inc-b" / "report.json").write_text(json.dumps({"outcome": "RESOLVED"}))
    assert demo.run_cost(tmp_path, {"incident_id": "inc-a"}) == pytest.approx(0.0123)
    assert demo.run_cost(tmp_path, {"incident_id": "inc-b"}) is None
    assert demo.run_cost(tmp_path, {"incident_id": "inc-missing"}) is None
    assert demo.run_cost(tmp_path, {"incident_id": None}) is None


def test_run_cost_reads_a_live_reports_model_cost(tmp_path):
    (tmp_path / "inc-live").mkdir()
    (tmp_path / "inc-live" / "report.json").write_text(json.dumps({"model": {"calls": 3, "cost_usd": 0.0123}}))
    (tmp_path / "inc-rules").mkdir()
    (tmp_path / "inc-rules" / "report.json").write_text(json.dumps({"model": {}, "outcome": "RESOLVED"}))
    assert demo.run_cost(tmp_path, {"incident_id": "inc-live"}) == pytest.approx(0.0123)
    assert demo.run_cost(tmp_path, {"incident_id": "inc-rules"}) is None
    assert demo._money([0.0123], {"LIVE"}) == "$0.012"
