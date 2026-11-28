"""Runs the timing-sensitive intake tests with every core but one kept busy.

The wall-clock checks in the suite must hold on a stranger's loaded laptop, not only on a quiet build
machine. This script starts one busy process per spare core (all but one), each a tight Python loop, and
keeps them running for the length of a pytest run over the files that assert on time. While a graded run
holds the machine it waits, rechecking every two minutes for at most forty, then runs anyway and says so.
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


def graded_run_names() -> list[str]:
    """Docker container names holding a graded run, or an empty list when docker cannot answer."""
    try:
        out = subprocess.run(["docker", "ps", "--format", "{{.Names}}"], capture_output=True, text=True,
                             check=True)
    except (OSError, subprocess.CalledProcessError):
        return []
    return [name for name in out.stdout.split() if "grader-run" in name]


def wait_for_the_machine(minutes: int = 40) -> None:
    waited = 0
    while True:
        names = graded_run_names()
        if not names:
            return
        if waited >= minutes:
            print(f"a graded run ({', '.join(names)}) still holds the machine after {minutes} minutes; "
                  "the load run starts anyway, so its numbers may read worse than a quiet machine's")
            return
        print(f"a graded run ({', '.join(names)}) holds the machine; waited {waited} of {minutes} minutes")
        time.sleep(120)
        waited += 2


def main() -> int:
    wait_for_the_machine()
    busy = max(1, (os.cpu_count() or 2) - 1)
    spinners = [subprocess.Popen([sys.executable, "-I", "-c", SPINNER]) for _ in range(busy)]
    print(f"{busy} busy processes started")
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
