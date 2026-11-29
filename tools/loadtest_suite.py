"""Runs the timing-sensitive intake tests with every core but one kept busy.

The wall-clock checks in the suite must hold on a stranger's loaded laptop, not only on a quiet build
machine. This script starts one busy process per spare core (all but one), each a tight Python loop, and
keeps them running for the length of a pytest run over the files that assert on time. While a graded run
holds the machine it waits, rechecking every two minutes for at most forty minutes. If the graded run is
still there after that, it exits with code GAVE_UP and starts no load: load beside a graded run would
slow the graded run, and the numbers would say nothing about the tests.
"""
from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

FILES = [
    "tests/intake/test_parse.py",
    "tests/intake/test_review_findings.py",
    "tests/intake/test_r5_round2.py",
]

SPINNER = "while True:\n    pass\n"
WAIT_MINUTES = 40
CHECK_EVERY_S = 120
GAVE_UP = 2  # exit code when a graded run still holds the machine: nothing was run


def graded_run_names() -> list[str]:
    """Docker container names holding a graded run, or an empty list when docker cannot answer."""
    try:
        out = subprocess.run(["docker", "ps", "--format", "{{.Names}}"], capture_output=True, text=True,
                             check=True)
    except (OSError, subprocess.CalledProcessError):
        return []
    return [name for name in out.stdout.split() if "grader-run" in name]


def wait_for_the_machine(minutes: int = WAIT_MINUTES, check_s: int = CHECK_EVERY_S) -> list[str]:
    """Wait while a graded run holds the machine, looking again every check_s seconds. The names of the
    runs still holding it once the minutes are up, or an empty list as soon as it is free."""
    waited = 0
    while True:
        names = graded_run_names()
        if not names:
            return []
        if waited >= minutes:
            return names
        print(f"a graded run ({', '.join(names)}) holds the machine; waited {waited} of {minutes} minutes",
              flush=True)
        time.sleep(check_s)
        waited += check_s // 60


def main() -> int:
    held = wait_for_the_machine()
    if held:
        print(f"a graded run ({', '.join(held)}) still holds the machine after {WAIT_MINUTES} minutes: no load "
              "is started and nothing is measured. Run this again once it has finished.")
        return GAVE_UP
    busy = max(1, (os.cpu_count() or 2) - 1)
    spinners = [subprocess.Popen([sys.executable, "-I", "-c", SPINNER]) for _ in range(busy)]
    print(f"{busy} busy processes started", flush=True)
    try:
        cmd = [sys.executable, "-m", "pytest", *FILES, "-q", "-p", "no:cacheprovider"]
        return subprocess.run(cmd, cwd=ROOT).returncode
    finally:
        for proc in spinners:
            proc.kill()
        for proc in spinners:
            proc.wait()


if __name__ == "__main__":
    raise SystemExit(main())
