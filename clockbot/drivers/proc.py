"""The one way the host drivers (systemd, sudoers check) run a command: one argv, no shell, a scrubbed
environment, a timeout. Everything else a driver shares lives in `clockbot.drivers.base`."""
from __future__ import annotations

import subprocess
from typing import Callable

# run(argv, timeout_s) -> (return code, stdout, stderr). Executes one argv, never through a shell.
Run = Callable[[list[str], float], "tuple[int, str, str]"]

SCRUBBED_ENV = {"PATH": "/usr/bin:/bin", "LANG": "C"}
RC_TIMEOUT = 124      # the default `run` reports a command that outlived its timeout as this code
RC_NOT_FOUND = 127    # ... and a program that does not exist as this one


def default_run(argv: list[str], timeout_s: float) -> tuple[int, str, str]:
    """Run one argv with no shell, a scrubbed environment and a timeout."""
    try:
        p = subprocess.run(argv, shell=False, env=dict(SCRUBBED_ENV), capture_output=True, text=True,
                           errors="replace", timeout=timeout_s, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        return RC_TIMEOUT, "", f"timed out after {timeout_s:g} s"
    except OSError as exc:
        return RC_NOT_FOUND, "", f"could not start {argv[0]}: {exc}"
    return p.returncode, p.stdout, p.stderr
