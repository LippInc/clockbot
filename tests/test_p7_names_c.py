"""G15, lane C's files: after part 7 the report, the dashboard, intake and oncall hold none of the demo shop's
identifiers, whole-identifier match, zero tolerance (no allowlist, no count).

The list (map G15, plan "Critic answers"): the five alert names, `restart_service`, `set_flag`, `log_level`,
`flag_differs`, `active_liveness`, and every name in today's `QUERY_NAMES` (brain.py:40-43, copied here because lane B
removes it) except `memory_ratio`: that one is also a built-in reading of the contract (`<service>.memory_ratio`,
clockbot/profile/schema.py SERVICE_READINGS), which the report's restart note must name. DERIVED; the lead confirms.

"Whole identifier" is the name test's rule (tests/test_product_names.py): the name must not continue into
[A-Za-z0-9_-] on either side, so `restart_services` or `my-log_level` is a different word.

Lane C's product files (map section 3 "Owns"): clockbot/agent/report.py, clockbot/agent/cause.py, clockbot/dashboard/*
(app.py and static/*), clockbot/intake/*, clockbot/oncall.py. The CSS colour table in intake/parse.py is the name
test's business (Q8), not this list's: none of these identifiers is in it.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
PRODUCT = REPO / "clockbot"
EXTENSIONS = (".py", ".js", ".html", ".css")

ALERT_NAMES = ("ShopErrorRateHigh", "ShopLatencyHigh", "ShopLogVolumeFull", "ShopMemoryHigh", "PaymentsUnreachable")
OP_NAMES = ("restart_service", "set_flag", "log_level", "flag_differs", "active_liveness")
QUERY_NAMES = ("error_ratio_5xx", "error_ratio_4xx", "error_ratio_all", "request_rate", "checkout_p95_s",
               "payments_p95_s", "payments_error_rate", "memory_rss_bytes", "memory_growth_bytes_per_s",
               "log_volume_ratio", "payments_up", "payments_up_min_1m", "client_success_ratio", "client_checkout_p95_s")
FORBIDDEN = ALERT_NAMES + OP_NAMES + QUERY_NAMES


def hits(text: str) -> list[tuple[str, int]]:
    """(name, line number) for every whole-identifier match of a forbidden name."""
    out = []
    for name in FORBIDDEN:
        rx = re.compile(r"(?<![A-Za-z0-9_-])" + re.escape(name) + r"(?![A-Za-z0-9_-])")
        for no, line in enumerate(text.splitlines(), 1):
            out += [(name, no) for _ in rx.finditer(line)]
    return sorted(out, key=lambda h: (h[1], h[0]))


def lane_c_files() -> list[Path]:
    files = [PRODUCT / "agent" / "report.py", PRODUCT / "agent" / "cause.py", PRODUCT / "oncall.py"]
    for folder in (PRODUCT / "dashboard", PRODUCT / "intake"):
        files += [p for p in sorted(folder.rglob("*")) if p.is_file() and p.suffix.lower() in EXTENSIONS]
    return [p for p in files if p.exists()]


def rel(path: Path) -> str:
    return path.relative_to(REPO).as_posix()


def test_the_scan_covers_every_file_of_lane_c():
    got = {rel(p) for p in lane_c_files()}
    assert {"clockbot/agent/report.py", "clockbot/oncall.py", "clockbot/dashboard/app.py", "clockbot/dashboard/static/app.js",
            "clockbot/dashboard/static/index.html", "clockbot/dashboard/static/style.css", "clockbot/intake/triage.py",
            "clockbot/intake/claimcheck.py", "clockbot/intake/parse.py"} <= got


@pytest.mark.parametrize("path", lane_c_files(), ids=rel)
def test_g15_no_sandbox_identifier_in_lane_c_file(path):
    found = hits(path.read_text(encoding="utf-8"))
    assert found == [], f"{rel(path)}: {[f'{n} (line {no})' for n, no in found]}"


# ---- the scanner itself (these are green by design: they prove the list above can fail) ------------------------------
@pytest.mark.parametrize("text, name", [
    ("op = 'restart_service'", "restart_service"),
    ("if (x === \"set_flag\") {}", "set_flag"),
    ("ALERT = 'ShopMemoryHigh'", "ShopMemoryHigh"),
    ("q = ops.metric('client_success_ratio')", "client_success_ratio"),
    ("<td>log_level</td>", "log_level"),
    ("name == 'active_liveness'", "active_liveness"),
])
def test_scanner_catches_a_planted_name(text, name):
    assert [n for n, _ in hits(text)] == [name]


@pytest.mark.parametrize("text", ["restart_services = 1", "my-log_level", "log_levels", "victoriametrics.memory_ratio",
                                  "a restart, then set a flag"])
def test_scanner_does_not_flag_other_words(text):
    assert hits(text) == []
