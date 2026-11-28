"""Names every platform driver shares (contract section 6).

A driver supplies steps and TRUSTED readings; it never decides. Every driver is async and built as
Driver(<platform settings>, http=None, clock=None). No driver defines its own check or error type.
"""
from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass

from clockbot.opsapi.jobs import Step
from clockbot.opsapi.preconditions import Check

__all__ = ["Check", "DriverError", "DriverRefused", "DriverStep", "SystemClock"]


class DriverError(Exception):
    """A refusal or a failure that names its limit (a count, a status, a name), never a secret."""


class DriverRefused(DriverError):
    """The driver will not do this verb on this platform; the message says why and what to do instead."""


@dataclass
class DriverStep(Step):
    """A job step that also names its longest uninterruptible wait, in seconds."""
    longest_wait_s: float = 0.0


class SystemClock:
    """The clock a driver takes: now() in unix seconds and await sleep(seconds). Tests pass a fake one."""

    def now(self) -> float:
        return time.time()

    async def sleep(self, seconds: float) -> None:
        await asyncio.sleep(seconds)
