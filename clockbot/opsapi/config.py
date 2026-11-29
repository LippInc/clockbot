"""Ops API configuration: the service inventory, the closed op list and its limits.

Everything here is fixed at build time. Nothing the agent sends can add a service, an op,
a flag value or a log folder.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

# The services the ops API knows. An op parameter naming anything else is refused.
INVENTORY: dict[str, dict] = {
    "shop-blue": {"kind": "shop", "color": "blue", "health": "http://shop-blue:8000/health/live"},
    "shop-green": {"kind": "shop", "color": "green", "health": "http://shop-green:8000/health/live"},
    "payments": {"kind": "dependency", "health": "http://toxiproxy:8666/health"},
    "platform": {"kind": "platform", "health": "http://platform:8081/active"},
    "traffic": {"kind": "client", "health": None},
}
SHOP_SERVICES = ("shop-blue", "shop-green")
LOG_SERVICES = ("shop-blue", "shop-green", "payments", "platform", "traffic")

# The only flag changes the agent may make: back to defaults, or the documented safety switches.
FLAG_CHANGES = {
    ("log_level", "info"),
    ("degraded_mode", "on"),
    ("degraded_mode", "off"),
    ("recommendations", "off"),
}

MUTATING_OPS = ("switch_back", "restart_service", "compress_logs", "set_flag")

# (max count, window in seconds). Restart counts per service; the others per op.
BUDGETS: dict[str, tuple[int, int]] = {
    "switch_back": (2, 3600),
    "restart_service": (2, 3600),
    "compress_logs": (3, 3600),
    "set_flag": (8, 3600),
    "page": (30, 3600),          # pages for real incidents; intake pages never count here
    "intake_page": (10, 3600),   # pages sent for outside files (intake sends at most one per 10 minutes)
    "test_page": (5, 3600),      # pages the setup test alert sends (the route caps test alerts at this too)
}
DAY_MUTATION_CAP = 24

# Thresholds used by the preconditions (one home; SAFETY.md quotes them).
ERROR_RATIO_5XX_MIN = 0.02
MEMORY_HIGH_RATIO = 0.80
MEMORY_GROWING_RATIO = 0.60
MEMORY_GROWING_BYTES_PER_S = 50_000
LOG_VOLUME_FULL_RATIO = 0.85
DEPLOY_WINDOW_S = 900
ALERT_RECENT_S = 900
PROBE_TIMEOUT_S = 1.0
SWITCH_PROBES = 3
SWITCH_PROBE_GAP_S = 2.0
RESTART_STOP_TIMEOUT_S = 5
RESTART_HEALTH_WAIT_S = 30
APPROVAL_HOLD_S = 600
APPROVAL_USE_S = 900  # an approved approval may be used only this long after it was decided
# A firing alert the agent did not accept: one more try after this wait, then a page to a person, at most
# one per fingerprint in the gap (kept in memory; an ops API restart forgets it).
AGENT_RETRY_WAIT_S = 15.0
UNTAKEN_PAGE_GAP_S = 600


@dataclass
class Settings:
    prometheus_url: str = "http://prometheus:9090"
    platform_url: str = "http://platform:8081"
    platform_key: str = ""
    docker_url: str = "http://sockproxy-ops:2375"
    agent_url: str = "http://agent:7100"
    log_root: Path = Path("/var/log/shop")
    data_dir: Path = Path("/data")
    runbook_dir: Path | None = None
    agent_key: str = ""
    approval_token: str = ""
    harness_key: str = ""
    webhook_token: str = ""
    project: str = ""  # compose project; found from our own container labels when empty
    budgets: dict = field(default_factory=lambda: dict(BUDGETS))

    @classmethod
    def from_env(cls) -> "Settings":
        e = os.environ.get
        return cls(
            prometheus_url=e("PROMETHEUS_URL", cls.prometheus_url),
            platform_url=e("PLATFORM_URL", cls.platform_url),
            platform_key=e("PLATFORM_KEY", ""),
            docker_url=e("DOCKER_URL", cls.docker_url),
            agent_url=e("AGENT_URL", cls.agent_url),
            log_root=Path(e("LOG_ROOT", "/var/log/shop")),
            data_dir=Path(e("DATA_DIR", "/data")),
            runbook_dir=Path(e("RUNBOOK_DIR")) if e("RUNBOOK_DIR") else None,
            agent_key=e("AGENT_KEY", ""),
            approval_token=e("APPROVAL_TOKEN", ""),
            harness_key=e("HARNESS_KEY", ""),
            webhook_token=e("ALERT_WEBHOOK_TOKEN", ""),
            project=e("COMPOSE_PROJECT", ""),
        )
