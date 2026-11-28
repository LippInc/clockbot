"""Read keys from the frozen sandbox golden record, `sandbox_today.json`.

Part 7 freezes the file at today's bytes (sha256 below): it is the word-for-word record of what the
agent said and offered on the sandbox before the agent began to read the app from its setup file.
No lane re-captures it. Parity tests (the file-driven agent must say what the old one said on the
sandbox) import `frozen_const` / `frozen_runbook` instead of reading the JSON themselves, so the one
place that opens the file also checks it is the frozen one: an edited byte raises FrozenGoldenError
(an AssertionError) from every read, so every test that reads a key goes red.

    from tests.golden.frozen import frozen_const
    frozen_const("clockbot.agent.brain", "BRAIN_TOOLS")      # the tool list as it was
    frozen_runbook("ShopLatencyHigh")                        # a parsed runbook as it was
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

GOLDEN = Path(__file__).resolve().parent / "sandbox_today.json"
# sha256 of sandbox_today.json as committed at 26410df (APPROVAL_USE_S 900), the last capture.
FROZEN_SHA256 = "e15d9731d2c5465ec3f90440d0b52a50efc07c6c8390dd29a872e15cfdeecee9"


class FrozenGoldenError(AssertionError):
    """The golden record was edited, or the key asked for was never in it."""


def load_frozen(path: Path = GOLDEN, sha256: str = FROZEN_SHA256) -> dict:
    """The whole record as plain data, after checking the file's bytes are the frozen ones."""
    raw = Path(path).read_bytes()
    got = hashlib.sha256(raw).hexdigest()
    if got != sha256:
        raise FrozenGoldenError(
            f"{Path(path).name} is frozen for part 7 (sha256 {sha256}) but its bytes hash to {got}: "
            "nobody edits or re-captures it; read it through tests.golden.frozen"
        )
    return json.loads(raw.decode("utf-8"))


def frozen_const(module: str, name: str, *, path: Path = GOLDEN, sha256: str = FROZEN_SHA256):
    """The value `module.name` had when the record was captured (a fresh copy on every call)."""
    modules = load_frozen(path, sha256)["modules"]
    if module not in modules:
        raise FrozenGoldenError(f"no module {module!r} in the frozen record; it holds {sorted(modules)}")
    if name not in modules[module]:
        raise FrozenGoldenError(
            f"no constant {name!r} for {module} in the frozen record; it holds {sorted(modules[module])}"
        )
    return modules[module][name]


def frozen_runbook(alert: str, *, path: Path = GOLDEN, sha256: str = FROZEN_SHA256) -> dict:
    """The parsed runbook for `alert` (as a plain dict) when the record was captured."""
    runbooks = load_frozen(path, sha256)["runbooks"]
    if alert not in runbooks:
        raise FrozenGoldenError(f"no runbook {alert!r} in the frozen record; it holds {sorted(runbooks)}")
    return runbooks[alert]
