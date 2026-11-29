"""Install polish F9: init "starts, stops and changes nothing" is true of state, not of the app's own log: its health search
asks up to len(HEALTH_PATHS) paths per port and the app may log them."""
from __future__ import annotations

import re
from pathlib import Path

from clockbot.setup import init_docker

REPO = Path(__file__).resolve().parents[2]


def flat(name: str) -> str:
    return (REPO / name).read_text(encoding="utf-8").replace(chr(10), " ")


def test_f9_both_readmes_say_the_health_search_may_show_up_in_the_apps_log():
    n = len(init_docker.HEALTH_PATHS)
    assert n == 7, "the README says 7 paths: update it with HEALTH_PATHS"
    for name in ("README.md", "deploy/docker/README.md"):
        t = flat(name)
        assert re.search(r"up to 7 paths per port", t), name
        assert re.search(r"the app may (write|log) (them|those)", t), name
