"""The fixes of lane I-docker that also apply to the sandbox's own docker-compose.yml (the graded stack).

MED-2: opsnet and dockops give the host no gateway address (inhibit_ipv4), so the agent on opsnet has no route to a
host process. The rule is the install's (tests/install/test_docker_install.py inhibits_ipv4).
LOW-1: the agent runs the Dockerfile's product target, so harness/truth.yaml (the grader's answers) and sandbox/ are
never inside the graded agent; the grader and the sandbox's ops API (which runs sandbox.demo.opsapi) keep the full
image clockbot-py:dev.
"""
from __future__ import annotations

import copy

import yaml

from tests.install.test_docker_install import REPO, inhibits_ipv4

SANDBOX = REPO / "docker-compose.yml"
FULL = "clockbot-py:dev"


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
    sv = doc.get("services") or {}
    agent = sv.get("agent") or {}
    build = agent.get("build")
    if not isinstance(build, dict) or build.get("target") != "product":
        out.append("the agent does not build the Dockerfile's product target")
    if agent.get("image") in (None, FULL):
        out.append(f"the agent runs {FULL}, the image with sandbox/ and harness/")
    for n in ("grader", "opsapi", "chaos", "shop-blue"):
        if (sv.get(n) or {}).get("image") != FULL:
            out.append(f"{n} does not run the full image {FULL}")
    return out


def test_the_sandbox_file_has_no_problem():
    assert sandbox_problems(load()) == []


def test_planted_breaks_are_caught():
    planted = {
        "opsnet gives the host a gateway": lambda d: d["networks"]["opsnet"].pop("driver_opts"),
        "dockops gives the host a gateway": lambda d: d["networks"]["dockops"].pop("driver_opts"),
        "agent on the full image": lambda d: d["services"]["agent"].update({"image": FULL}),
        "agent builds the full image": lambda d: d["services"]["agent"]["build"].pop("target"),
        "grader on the product image": lambda d: d["services"]["grader"].update({"image": "clockbot-py:product"}),
    }
    for name, mutate in planted.items():
        d = copy.deepcopy(load())
        mutate(d)
        assert sandbox_problems(d), name
