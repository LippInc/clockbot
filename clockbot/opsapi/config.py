"""Ops API configuration: its settings and keys, and the limits that are not the setup file's.

Everything here is fixed at build time. What the app is (its services, actions, budgets and checks) comes only from
the setup file; nothing the agent sends can add a service, an action or a param value.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

# Kept only for tests/agent/test_disk_evidence.py, which still reads the old disk listing through
# `telemetry.Telemetry.disk` and `preconditions.compress_logs` (part 2's legacy lane, scope 6: a name the agent's tests
# use stays until its owner moves that test onto clockbot.drivers.hostfiles). Nothing in the ops API reads it.
INVENTORY: dict[str, dict] = {"shop-blue": {"color": "blue"}, "shop-green": {"color": "green"}}
SHOP_SERVICES = tuple(INVENTORY)

# (max count, window in seconds) of the page sink's own budgets. An action's budget is the setup file's.
BUDGETS: dict[str, tuple[int, int]] = {
    "page": (30, 3600),          # pages for real incidents; intake pages never count here
    "intake_page": (10, 3600),   # pages sent for outside files (intake sends at most one per 10 minutes)
    "test_page": (5, 3600),      # pages the setup test alert sends (the route caps test alerts at this too)
}
DAY_MUTATION_CAP = 24

# Thresholds the file's templates use (one home; SAFETY.md quotes them).
MEMORY_HIGH_RATIO = 0.80
LOG_VOLUME_FULL_RATIO = 0.85  # the kept disk listing's check (see INVENTORY)
DEPLOY_WINDOW_S = 900
ALERT_RECENT_S = 900
# A runbook entry `{action, on: resolved}` (the undo a hold waits for) is released by its alert for this long after
# the alert resolved: past the agent's longest hold (30 min after verify) plus its verify time, so a dependency that
# comes back 15 to 30 minutes after the alert cleared still gets its undo. Every other entry keeps ALERT_RECENT_S.
UNDO_RECENT_S = 3600
APPROVAL_HOLD_S = 600
APPROVAL_USE_S = 900  # an approved approval may be used only this long after it was decided
# A firing alert the agent did not accept: one more try after this wait, then a page to a person, at most
# one per fingerprint in the gap (kept in memory; an ops API restart forgets it).
AGENT_RETRY_WAIT_S = 15.0
UNTAKEN_PAGE_GAP_S = 600


@dataclass
class Settings:
    agent_url: str = "http://agent:7100"
    data_dir: Path = Path("/data")
    agent_key: str = ""
    approval_token: str = ""
    harness_key: str = ""
    budgets: dict = field(default_factory=lambda: dict(BUDGETS))
    # Read by nothing in the ops API now: the setup file names its own URLs, folders and secrets. Kept so the
    # tests that build Settings with them still can, and `log_root` for the kept disk listing (see INVENTORY).
    prometheus_url: str = ""
    platform_url: str = ""
    platform_key: str = ""
    docker_url: str = ""
    log_root: Path | None = None
    webhook_token: str = ""
    project: str = ""

    @classmethod
    def from_env(cls) -> "Settings":
        e = os.environ.get
        return cls(
            agent_url=e("AGENT_URL", cls.agent_url),
            data_dir=Path(e("DATA_DIR", "/data")),
            agent_key=e("AGENT_KEY", ""),
            approval_token=e("APPROVAL_TOKEN", ""),
            harness_key=e("HARNESS_KEY", ""),
        )
