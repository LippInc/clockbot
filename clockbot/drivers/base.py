"""What every driver module shares: the refusal type, the check record, the clock and the default `run`."""
from __future__ import annotations

import subprocess
from dataclasses import dataclass
from typing import Callable, Protocol

# run(argv, timeout_s) -> (return code, stdout, stderr). Executes one argv, never through a shell.
Run = Callable[[list[str], float], "tuple[int, str, str]"]

SCRUBBED_ENV = {"PATH": "/usr/bin:/bin", "LANG": "C"}
RC_TIMEOUT = 124      # the default `run` reports a command that outlived its timeout as this code
RC_NOT_FOUND = 127    # ... and a program that does not exist as this one


class DriverError(Exception):
    """A loud refusal: the message names the rule or the limit that was broken."""


@dataclass(frozen=True)
class Check:
    """One read-only proof from `check(action)`: what was asked, whether it held, and what was seen."""
    name: str
    ok: bool
    detail: str = ""


class Clock(Protocol):
    def now(self) -> float: ...

    async def sleep(self, seconds: float, token) -> None: ...


class SystemClock:
    """Wall-clock unix seconds; `sleep` wakes at once when the job's cancel token fires (it raises Cancelled)."""

    def now(self) -> float:
        import time
        return time.time()

    async def sleep(self, seconds: float, token) -> None:
        await token.sleep(seconds)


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
