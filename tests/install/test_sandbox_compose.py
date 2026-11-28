"""The fixes of lane I-docker that also apply to the sandbox's own docker-compose.yml (the graded stack).

MED-2: opsnet and dockops give the host no gateway address (inhibit_ipv4), so the agent on opsnet has no route to a
host process. The rule is the install's (tests/install/test_docker_install.py inhibits_ipv4).
"""
from __future__ import annotations

import copy

import yaml

from tests.install.test_docker_install import REPO, inhibits_ipv4

SANDBOX = REPO / "docker-compose.yml"


def load():
    return yaml.safe_load(SANDBOX.read_text(encoding="utf-8"))


def sandbox_problems(doc) -> list[str]:
    out = []
    nets = doc.get("networks") or {}
    for net in ("opsnet", "dockops"):
        if not (nets.get(net) or {}).get("internal"):
            out.append(f"{net} is not internal")
        if not inhibits_ipv4(nets.get(net)):
            out.append(f"{net} gives the host a gateway address (no inhibit_ipv4)")
    return out


def test_the_sandbox_file_has_no_problem():
    assert sandbox_problems(load()) == []


def test_planted_breaks_are_caught():
    planted = {
        "opsnet gives the host a gateway": lambda d: d["networks"]["opsnet"].pop("driver_opts"),
        "dockops gives the host a gateway": lambda d: d["networks"]["dockops"].pop("driver_opts"),
    }
    for name, mutate in planted.items():
        d = copy.deepcopy(load())
        mutate(d)
        assert sandbox_problems(d), name
