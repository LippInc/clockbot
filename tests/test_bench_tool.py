"""tools/bench.py: one live stack at a time, shared by every worktree."""
import os
import subprocess
import sys
import time
from pathlib import Path

TOOL = Path(__file__).resolve().parents[1] / "tools" / "bench.py"


def _env(tmp_path):
    return {**os.environ, "CLOCKBOT_BENCH_DIR": str(tmp_path)}


def _bench(tmp_path, *args, **kw):
    return subprocess.run([sys.executable, str(TOOL), *args], capture_output=True, text=True,
                          env=_env(tmp_path), timeout=60, **kw)


def test_the_command_runs_and_its_exit_code_comes_back(tmp_path):
    r = _bench(tmp_path, "run", "--label", "t", "--", sys.executable, "-c", "import sys; sys.exit(3)")
    assert r.returncode == 3


def test_a_second_run_waits_and_gives_up_naming_the_holder(tmp_path):
    holder = subprocess.Popen([sys.executable, str(TOOL), "run", "--label", "holder-run", "--",
                               sys.executable, "-c", "import time; time.sleep(6)"], env=_env(tmp_path))
    try:
        for _ in range(50):  # wait until the holder has written its note
            if (tmp_path / "bench.owner.json").exists():
                break
            time.sleep(0.1)
        r = _bench(tmp_path, "run", "--label", "second", "--wait-s", "1", "--", sys.executable, "-c", "print('ran')")
        assert r.returncode == 75
        assert "ran" not in r.stdout
        assert "holder-run" in r.stderr
        s = _bench(tmp_path, "status")
        assert s.returncode == 1 and "holder-run" in s.stdout
    finally:
        holder.wait(timeout=30)


def test_the_machine_is_free_again_after_the_holder_ends_even_by_a_crash(tmp_path):
    crashed = _bench(tmp_path, "run", "--label", "crash", "--", sys.executable, "-c", "raise SystemExit(9)")
    assert crashed.returncode == 9
    s = _bench(tmp_path, "status")
    assert s.returncode == 0 and "free" in s.stdout
    r = _bench(tmp_path, "run", "--label", "next", "--wait-s", "1", "--", sys.executable, "-c", "print('ran')")
    assert r.returncode == 0 and "ran" in r.stdout


def test_run_without_a_command_is_refused(tmp_path):
    r = _bench(tmp_path, "run", "--label", "t")
    assert r.returncode == 2
