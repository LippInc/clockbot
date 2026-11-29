"""The agent's reach, read from docker-compose.yml.

The agent may only talk to the ops API, the dashboard, the oncall tool and the
egress proxy. It must never share a network with the fault injector (chaos),
the grader, the grader's verdict card or a Docker socket proxy, hold a Docker
socket, publish a port, or carry a secret that lets it approve, unlock or reset
anything.

isolation_problems() returns every broken rule as text; the real file must give
none, and each planted break below must be caught.
"""
import copy
from pathlib import Path

import yaml

COMPOSE = Path(__file__).resolve().parents[1] / "docker-compose.yml"

AGENT = "agent"
AGENT_MAY_REACH = {"opsapi", "dashboard", "oncall", "egress"}
NEVER_NEXT_TO_AGENT = {"chaos", "grader", "verdict-card", "sockproxy-chaos", "sockproxy-ops"}
SOCKET_HOLDERS = {"sockproxy-chaos", "sockproxy-ops"}
# Secrets that would let the agent approve, unlock, reset the harness or the
# platform, or post fake alerts. AGENT_KEY is its own key and is expected.
AGENT_MUST_NOT_HOLD = {
    "APPROVAL_TOKEN", "CLOCKBOT_APPROVAL_TOKEN", "HARNESS_KEY",
    "PLATFORM_KEY", "CLOCKBOT_PLATFORM_KEY", "ALERT_WEBHOOK_TOKEN",
}


def load():
    return yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))


def _nets(svc):
    n = svc.get("networks") or []
    return set(n.keys() if isinstance(n, dict) else n)


def _env_names(svc):
    env = svc.get("environment") or {}
    if isinstance(env, dict):
        return set(env)
    return {e.split("=", 1)[0] for e in env}


def _env_values(svc):
    env = svc.get("environment") or {}
    vals = env.values() if isinstance(env, dict) else [e.split("=", 1)[-1] for e in env]
    return [str(v) for v in vals if v is not None]


def isolation_problems(compose):
    out = []
    services = compose.get("services") or {}
    networks = compose.get("networks") or {}
    agent = services.get(AGENT)
    if agent is None:
        return ["no agent service"]

    agent_nets = _nets(agent)
    if not agent_nets:
        out.append("agent has no networks listed (would join the default network)")
    for net in sorted(agent_nets):
        if not (networks.get(net) or {}).get("internal"):
            out.append(f"agent network {net} is not internal")

    for name, svc in services.items():
        if name == AGENT:
            continue
        shared = agent_nets & _nets(svc)
        if shared and name not in AGENT_MAY_REACH:
            out.append(f"agent shares {sorted(shared)} with {name}")
        if shared and name in NEVER_NEXT_TO_AGENT:
            out.append(f"agent can reach {name}")

    if agent.get("ports"):
        out.append("agent publishes a port")
    if agent.get("network_mode"):
        out.append("agent sets network_mode")
    if agent.get("privileged"):
        out.append("agent is privileged")
    if "ALL" not in (agent.get("cap_drop") or []):
        out.append("agent does not drop all capabilities")
    if not agent.get("read_only"):
        out.append("agent root filesystem is writable")

    held = _env_names(agent) & AGENT_MUST_NOT_HOLD
    if held:
        out.append(f"agent holds {sorted(held)}")
    for v in _env_values(agent):
        for secret in AGENT_MUST_NOT_HOLD:
            if "${" + secret in v:
                out.append(f"agent reads {secret} through another variable")

    for name, svc in services.items():
        if any("docker.sock" in str(v) for v in svc.get("volumes") or []):
            if name not in SOCKET_HOLDERS:
                out.append(f"{name} mounts the Docker socket")
        for p in svc.get("ports") or []:
            if not str(p).startswith("127.0.0.1:"):
                out.append(f"{name} publishes {p} beyond localhost")

    for name in ("chaos", "grader", "verdict-card", "sockproxy-chaos"):
        if name in services and "opsnet" in _nets(services[name]):
            out.append(f"{name} is on opsnet")
    return out


def test_real_compose_keeps_the_agent_boxed_in():
    assert isolation_problems(load()) == []


def test_agent_neighbours_are_exactly_the_allowed_four():
    c = load()
    agent_nets = _nets(c["services"][AGENT])
    neighbours = {n for n, s in c["services"].items()
                  if n != AGENT and agent_nets & _nets(s)}
    assert neighbours == AGENT_MAY_REACH


def _break(mutate):
    c = copy.deepcopy(load())
    mutate(c)
    return isolation_problems(c)


def test_planted_breaks_are_caught():
    s = lambda c: c["services"]
    planted = {
        "agent on appnet": lambda c: s(c)[AGENT]["networks"].append("appnet"),
        "agent on dockchaos": lambda c: s(c)[AGENT]["networks"].append("dockchaos"),
        "chaos on opsnet": lambda c: s(c)["chaos"]["networks"].append("opsnet"),
        "grader on opsnet": lambda c: s(c)["grader"]["networks"].append("opsnet"),
        "verdict card on opsnet": lambda c: s(c)["verdict-card"]["networks"].append("opsnet"),
        "opsnet not internal": lambda c: c["networks"]["opsnet"].pop("internal"),
        "agent on front": lambda c: s(c)[AGENT]["networks"].append("front"),
        "agent without networks": lambda c: s(c)[AGENT].pop("networks"),
        "agent gets socket": lambda c: s(c)[AGENT]["volumes"].append(
            "/var/run/docker.sock:/var/run/docker.sock:ro"),
        "agent gets token": lambda c: s(c)[AGENT]["environment"].update(
            {"APPROVAL_TOKEN": "x"}),
        "agent gets token by alias": lambda c: s(c)[AGENT]["environment"].update(
            {"T": "${CLOCKBOT_APPROVAL_TOKEN:-}"}),
        "agent publishes": lambda c: s(c)[AGENT].update({"ports": ["127.0.0.1:7100:7100"]}),
        "agent host net": lambda c: s(c)[AGENT].update({"network_mode": "host"}),
        "agent keeps caps": lambda c: s(c)[AGENT].update({"cap_drop": []}),
        "agent writable": lambda c: s(c)[AGENT].update({"read_only": False}),
        "dashboard on all interfaces": lambda c: s(c)["dashboard"].update(
            {"ports": ["8080:8080"]}),
        "opsapi mounts socket": lambda c: s(c)["opsapi"]["volumes"].append(
            "/var/run/docker.sock:/var/run/docker.sock"),
    }
    missed = [name for name, m in planted.items() if not _break(m)]
    assert missed == []
