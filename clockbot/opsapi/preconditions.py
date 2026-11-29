"""The three check results and the check row every precondition is written in.

Whatever the agent cited, an action runs only when every check is "met". Each check has three results: met, not_met,
not_checked. A source that failed or returned no data gives not_checked, which blocks the action like not_met but is
reported differently (the report must never say "ruled out" when the truth is "could not look"). The checks
themselves are the setup file's templates (`verbs.py`) and the runbook gate and budgets (`registry.py`).
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any

from . import config
from .telemetry import SourceError, Telemetry, rotated_files

MET, NOT_MET, NOT_CHECKED = "met", "not_met", "not_checked"


@dataclass
class Check:
    name: str
    state: str
    detail: str
    value: object = None
    threshold: object = None
    source: str = ""

    def as_dict(self) -> dict:
        return asdict(self)


def all_met(checks: list[Check]) -> bool:
    # all([]) is True; an action with no checks must never run.
    return bool(checks) and all(c.state == MET for c in checks)


async def compress_logs(tel: Telemetry, alerts: Any, params: dict) -> tuple[list[Check], dict]:
    """The old disk check, kept only for tests/agent/test_disk_evidence.py (part 2's legacy lane, scope 6: see
    config.INVENTORY). The ops API's own compress check is the `compress_logs` template in verbs.py."""
    service = params["service"]
    folder = tel.s.log_root / config.INVENTORY[service]["color"]
    try:
        d = tel.disk()
    except SourceError as exc:
        return [Check("log_volume_full", NOT_CHECKED, f"disk unreadable ({exc})", source="disk")], {}
    ratio = d["used_ratio"]
    checks = []
    if ratio is None:
        checks.append(Check("log_volume_full", NOT_CHECKED, "volume size unknown", source="disk"))
    else:
        checks.append(Check("log_volume_full", MET if ratio > config.LOG_VOLUME_FULL_RATIO else NOT_MET,
                            f"log volume {ratio:.0%} full", round(ratio, 3), config.LOG_VOLUME_FULL_RATIO, "disk"))
    files = rotated_files(folder)
    from clockbot.drivers.hostfiles import all_tiny_reason    # a cycle if imported at load: hostfiles imports opsapi
    why = None if files else all_tiny_reason(str(folder), service)    # None, or: they are all under TINY_BYTES
    checks.append(Check("rotated_files_present", MET if files else NOT_MET,
                        why or f"{len(files)} rotated files in the {folder.name} folder", len(files), 1, "disk"))
    return checks, {"service": service, "folder": str(folder), "files": [p.name for p in files]}
