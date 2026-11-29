"""G15 (design map section 2), lane B's files: the second zero-tolerance list, for after part 7.

In `clockbot/agent/brain.py`, `prompt.py` and `basis.py` (lane B owns them, map section 3) none of these may appear as a
whole identifier, in code, strings or comments: the five alert names, `restart_service`, `set_flag`, `log_level`,
`flag_differs`, `active_liveness`, and every name in today's `QUERY_NAMES`. The existing name test misses them
because it joins `_` and `-` into the word; this one does not.

## Interface assumptions
`clockbot/agent/prompt.py` exists (map section 3, B owns it); `basis.py` is checked when it exists.
"""
import re
from pathlib import Path

import pytest

from .tb_rig import REPO, golden

ALERTS = ("PaymentsUnreachable", "ShopErrorRateHigh", "ShopLatencyHigh", "ShopLogVolumeFull", "ShopMemoryHigh")
OPS = ("restart_service", "set_flag", "log_level", "flag_differs", "active_liveness")
FILES = ["brain.py", "prompt.py"] + (["basis.py"] if (REPO / "clockbot" / "agent" / "basis.py").exists() else [])


def names() -> list[str]:
    return list(ALERTS) + list(OPS) + list(golden("QUERY_NAMES"))


def find(text: str, words) -> list[tuple[int, str]]:
    """Whole-identifier matches: not preceded or followed by a letter, digit or underscore."""
    hits = []
    for w in words:
        for m in re.finditer(rf"(?<![A-Za-z0-9_]){re.escape(w)}(?![A-Za-z0-9_])", text):
            hits.append((text.count("\n", 0, m.start()) + 1, w))
    return sorted(hits)


def test_the_list_is_the_one_the_plan_names():
    assert len(golden("QUERY_NAMES")) == 15 and "client_success_ratio" in golden("QUERY_NAMES")
    stems = {p.stem for p in (REPO / "runbooks").glob("*.yaml")}
    assert stems in (set(), set(ALERTS)), stems


def test_the_matcher_takes_whole_identifiers_only():
    assert find('x = "restart_service"', ["restart_service"]) == [(1, "restart_service")]
    assert find("restart_service:shop-blue", ["restart_service"]) == [(1, "restart_service")]
    assert find("flag_restart_service2 restart_services", ["restart_service"]) == []
    assert find("client_checkout_p95_s", ["checkout_p95_s"]) == []
    assert find("a\nShopMemoryHigh", ALERTS) == [(2, "ShopMemoryHigh")]


def test_prompt_py_exists_in_the_brain_lane():
    assert (REPO / "clockbot" / "agent" / "prompt.py").exists(), "map section 3: lane B owns a new clockbot/agent/prompt.py"


@pytest.mark.parametrize("fname", FILES)
def test_no_sandbox_identifier_is_left_in_the_brain_lanes_files(fname):
    path = REPO / "clockbot" / "agent" / fname
    assert path.exists(), f"clockbot/agent/{fname} does not exist"
    hits = find(path.read_text(encoding="utf-8"), names())
    assert hits == [], f"{fname} still holds sandbox identifiers (line, name): {hits[:12]}"
