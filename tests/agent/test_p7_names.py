"""A-T6, G15 and the import surface (sealed, lane TA): lane A's product files carry no sandbox word, and keep every name the
other lanes import until A3.

Lane A's product files (map section 3 "Owns"; `audit.py` is lane H's since M5 and is left out):
`clockbot/agent/{appview,opsclient,collector,rules,verifier,incident,server,__main__,smoke}.py` and `clockbot/runbooks.py`
(deleted at A3: a file that is gone is not scanned).

## Interface assumptions
 1. `tests/product_names_allowlist/agent-a.json` (T0's M1 file) is the lane's pin list; A-T6 wants it empty. `audit.py`'s one
    entry belongs to lane H and is not held against A.
 2. The scan is TA's own, not `tests/test_product_names.py`'s, so a change there cannot loosen it: the 14 words of that test
    (whole word, `_` and `-` join into the word), case-insensitive, over every line of every scanned file, comments included.
 3. G15 (the second zero-tolerance list): the five alert names, `restart_service`, `set_flag`, `log_level`, `flag_differs`,
    `active_liveness` and every name of today's QUERY_NAMES (read from the frozen golden), as WHOLE IDENTIFIERS (a match may
    not touch `[A-Za-z0-9_]` on either side; unlike the name test, `_` is not hidden inside a longer word, so
    `restart_service:shop-blue` is found). One name is left out: `memory_ratio` is a built-in reading of the contract
    (SERVICE_READINGS), which lane A's code must be able to say.
"""
import json
import re
from pathlib import Path

import pytest

from tests.golden.frozen import frozen_const

REPO = Path(__file__).resolve().parents[2]
A_FILES = ["appview", "opsclient", "collector", "rules", "verifier", "incident", "server", "__main__", "smoke"]
NAMES14 = ("shop", "shop-blue", "shop-green", "shop_blue", "shop_green", "payments", "degraded_mode", "recommendations",
           "checkout", "switch_back", "toxiproxy", "active_color", "blue", "green")
G15 = ["ShopErrorRateHigh", "ShopLatencyHigh", "ShopLogVolumeFull", "ShopMemoryHigh", "PaymentsUnreachable",
       "restart_service", "set_flag", "log_level", "flag_differs", "active_liveness"]
ALLOW_IN_G15 = {"memory_ratio"}


def a_files() -> list[Path]:
    out = [REPO / "clockbot" / "agent" / f"{n}.py" for n in A_FILES] + [REPO / "clockbot" / "runbooks.py"]
    return [p for p in out if p.exists()]


def word_hits(text: str) -> list[tuple[int, str]]:
    """(line number, name) of every sandbox word, by the name test's rule."""
    pats = [(n, re.compile("(?<![A-Za-z0-9_-])" + re.escape(n) + "(?![A-Za-z0-9_-])", re.I)) for n in NAMES14]
    return [(i, n) for i, line in enumerate(text.splitlines(), 1) for n, p in pats if p.search(line)]


def identifier_hits(text: str, names) -> list[tuple[int, str]]:
    pats = [(n, re.compile("(?<![A-Za-z0-9_])" + re.escape(n) + "(?![A-Za-z0-9_])")) for n in names]
    return [(i, n) for i, line in enumerate(text.splitlines(), 1) for n, p in pats if p.search(line)]


def g15_names() -> list[str]:
    q = [n for n in frozen_const("clockbot.agent.brain", "QUERY_NAMES") if n not in ALLOW_IN_G15]
    return list(dict.fromkeys(G15 + q))


# ---- the scanners catch what they must (known-bads planted in text, not in the files) -----------------------------------
def test_known_bad_the_scanners_catch_a_planted_name_in_a_real_file_text():
    base = (REPO / "clockbot" / "agent" / "verifier.py").read_text(encoding="utf-8")
    assert word_hits(base + '\nURL = "http://shop-blue:8000/health"\n')[-1][1] == "shop-blue"
    assert word_hits(base + "\n# the blue shop\n")[-1][1] == "blue"
    assert identifier_hits(base + "\nKEY = 'restart_service:shop-blue'\n", g15_names())[-1][1] == "restart_service"
    assert identifier_hits(base + "\nQ = 'client_checkout_p95_s'\n", g15_names())[-1][1] == "client_checkout_p95_s"
    assert identifier_hits(base + "\nN = 'ShopMemoryHigh'\n", g15_names())[-1][1] == "ShopMemoryHigh"
    # whole-identifier only: a longer name that merely contains one is not a hit
    assert identifier_hits("x = my_set_flag_helper(restart_services)", g15_names()) == []
    assert identifier_hits("memory_ratio = 1", g15_names()) == []        # the contract's own built-in reading


# ---- A-T6 ---------------------------------------------------------------------------------------------------------------------
def test_a_t6_lane_a_files_hold_no_sandbox_word():
    found = {}
    for p in a_files():
        hits = word_hits(p.read_text(encoding="utf-8"))
        if hits:
            found[p.relative_to(REPO).as_posix()] = sorted({n for _, n in hits})
    assert not found, found


def test_a_t6_the_agent_a_allowlist_is_empty_apart_from_lane_hs_audit_file():
    pins = json.loads((REPO / "tests" / "product_names_allowlist" / "agent-a.json").read_text(encoding="utf-8"))
    assert {f: n for f, n in pins.items() if f != "clockbot/agent/audit.py"} == {}


# ---- G15 -------------------------------------------------------------------------------------------------------------------------
def test_g15_no_alert_name_op_name_flag_word_or_query_name_in_lane_a_files():
    found = {}
    for p in a_files():
        hits = identifier_hits(p.read_text(encoding="utf-8"), g15_names())
        if hits:
            found[p.relative_to(REPO).as_posix()] = sorted({n for _, n in hits})
    assert not found, found


# ---- M1: the import surface other lanes keep until A3 ------------------------------------------------------------------
def test_m1_the_names_brain_report_intake_and_the_safety_test_import_still_exist():
    """A2 changes nothing these lines import until A3 (they are lanes B's, C's and the harness's lines)."""
    import importlib
    wanted = {
        "clockbot.agent.collector": ["FAILED", "OK", "TRUSTED", "UNTRUSTED", "Bundle", "Evidence", "LOG_KEEP", "LOG_TAIL",
                                     "metric_text", "parse_log_line", "render", "collect", "datamark"],   # brain.py:29-30, intake/service.py:48, test_safety.py:450
        "clockbot.agent.rules": ["GATE_CHECKS", "SLO_CHECKOUT_P95_MAX_S", "SLO_SUCCESS_MIN", "condition_of", "op_key",
                                 "cause_for"],                                                         # brain.py:33, report.py:16
        "clockbot.agent.audit": ["AuditLog", "read_events"],                                         # brain.py:28, intake/service.py:47
        "clockbot.agent.opsclient": ["OpsClient", "SourceDown"],                                     # brain.py:32
        "clockbot.agent": ["incident", "report", "rules"],                                           # intake/service.py:44-46
    }
    missing = []
    for mod, names in wanted.items():
        m = importlib.import_module(mod)
        for n in names:
            if not hasattr(m, n):
                try:
                    importlib.import_module(f"{mod}.{n}")
                except ImportError:
                    missing.append(f"{mod}.{n}")
    assert not missing, missing
    from clockbot.agent.collector import datamark
    assert datamark("a b", "E1").startswith("<<untrusted E1 ")        # the harness test's call


def test_m1_the_intake_service_module_still_imports():
    import importlib
    importlib.import_module("clockbot.intake.service")
    importlib.import_module("clockbot.agent.brain")
    importlib.import_module("clockbot.agent.report")
