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


def test_a_bare_command_name_is_found_along_path_like_the_calling_shell_does(tmp_path):
    # Windows' process start looks in System32 before PATH, so a bare `bash` there was WSL's bash, which cannot
    # see C:/ paths: soak4 (2026-11-28) died at once with "No such file or directory". The tool now looks the
    # name up along PATH first, so the shell the caller sees is the shell that runs.
    import shutil
    bash = shutil.which("bash")
    if os.name != "nt" or not bash or "system32" in bash.lower():
        import pytest
        pytest.skip("needs a non-System32 bash first on PATH (Git bash on Windows)")
    script = tmp_path / "s.sh"
    script.write_text("exit 7\n", encoding="utf-8")
    r = _bench(tmp_path, "run", "--label", "t", "--", "bash", script.as_posix())
    assert r.returncode == 7, (r.returncode, r.stderr[-300:])
