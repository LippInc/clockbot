"""The verdict card service's place in docker-compose.yml: the grader's voice, never within the agent's reach.

The card service (harness/card_service.py) grades every break with the grader's own code and serves the result to the
browser. It must start on a plain `docker compose up` (no profile: the judge's path). It may share no network with the
agent (opsnet, or any other network the agent joins) and is never on opsnet, so the agent cannot reach it. It is
published on localhost only, runs the full image (harness/ is in it; the agent's product image stays without), holds
no key or token, mounts the runs folder read-only and no Docker socket, writes its records apart from make eval's, and
reads the agent's own mode and spend caps. The dashboard learns its URL from CARD_PUBLIC_URL; the agent is never told
it, and no proxy the agent can use lets it through.

Only the grader and the card may mount ./eval-results (M1): the card shows any eval-results/<run>.json as make eval's own
record, so a service Clockbot controls that could write there could write the card's verdict.

card_problems() returns every broken rule as text; the real file must give none, and each planted break must be caught.
"""
import copy
import re
from pathlib import Path

import yaml

COMPOSE = Path(__file__).resolve().parents[1] / "docker-compose.yml"
CARD, AGENT, DASHBOARD = "verdict-card", "agent", "dashboard"
FULL = "clockbot-py:dev"
SECRETS = {"HARNESS_KEY", "PLATFORM_KEY", "CHAOS_PLATFORM_KEY", "CLOCKBOT_PLATFORM_KEY", "AGENT_KEY", "APPROVAL_TOKEN",
           "CLOCKBOT_APPROVAL_TOKEN", "ALERT_WEBHOOK_TOKEN", "ANTHROPIC_API_KEY"}
EVAL_WRITERS = {"grader", CARD}  # the only services that may mount eval-results/ (make eval's records)
SAME_AS_AGENT = ("CLOCKBOT_MODE", "CLOCKBOT_INCIDENT_USD", "CLOCKBOT_DAY_USD")


def load():
    return yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))


def _nets(svc):
    n = svc.get("networks") or []
    return set(n.keys() if isinstance(n, dict) else n)


def _env(svc):
    env = svc.get("environment") or {}
    if isinstance(env, dict):
        return {k: "" if v is None else str(v) for k, v in env.items()}
    return {e.split("=", 1)[0]: e.split("=", 1)[1] if "=" in e else "" for e in env}


def _sources(svc):
    """The host side of every volume the service mounts (short or long syntax)."""
    out = []
    for v in svc.get("volumes") or []:
        out.append(str(v.get("source", "")) if isinstance(v, dict) else str(v).split(":")[0])
    return out


def _reaches_eval_results(source):
    """eval-results itself, a folder inside it, or a folder that holds it (the whole repo, or its parent)."""
    norm = source.replace("\\", "/").rstrip("/") or "/"
    return norm in (".", "..", "/") or "eval-results" in norm.split("/")


def resolve(value, env=None):
    """Compose's own `${NAME:-default}` / `${NAME}` interpolation, for the strings the rules below read."""
    env = env or {}
    return re.sub(r"\$\{([A-Z_][A-Z0-9_]*)(?::?-([^}]*))?\}", lambda m: env.get(m.group(1)) or m.group(2) or "", str(value))


def card_problems(compose, settings=None):
    out = []
    services = compose.get("services") or {}
    card, agent = services.get(CARD), services.get(AGENT)
    if card is None or agent is None:
        return [f"no {CARD} service" if card is None else "no agent service"]
    nets = _nets(card)
    if card.get("profiles"):
        out.append(f"{CARD} sits in profiles {card['profiles']}: a plain `docker compose up` would not start it")
    if not nets:
        out.append(f"{CARD} lists no networks (it would join the default network)")
    for net in sorted(nets & _nets(agent)):
        out.append(f"{CARD} shares {net} with the agent")
    if "opsnet" in nets:
        out.append(f"{CARD} is on opsnet")
    if card.get("network_mode"):
        out.append(f"{CARD} sets network_mode")
    ports = [resolve(p, settings) for p in card.get("ports") or []]
    if len(ports) != 1:
        out.append(f"{CARD} publishes {len(ports)} ports; it serves one")
    for p in ports:
        if not p.startswith("127.0.0.1:"):
            out.append(f"{CARD} publishes {p} beyond localhost")
    if card.get("image") != FULL:
        out.append(f"{CARD} does not run {FULL}, the image with harness/")
    if not card.get("read_only") or "ALL" not in (card.get("cap_drop") or []):
        out.append(f"{CARD} is not read-only with every capability dropped")

    env = _env(card)
    for name, value in sorted(env.items()):
        if name in SECRETS:
            out.append(f"{CARD} holds {name}")
        for secret in SECRETS:
            if "${" + secret in value:
                out.append(f"{CARD} reads {secret} through {name}")
    agent_env = _env(agent)
    for name in SAME_AS_AGENT:
        if env.get(name) != agent_env.get(name):
            out.append(f"{CARD} reads {name} as {env.get(name)!r}, the agent as {agent_env.get(name)!r}")
    if not env.get("EVAL_DIR") or env.get("EVAL_DIR") in (env.get("GRADED_DIR"), "/data/eval", "/data/eval/"):
        out.append(f"{CARD} writes its records where make eval and the scoreboard read (EVAL_DIR "
                   f"{env.get('EVAL_DIR')!r}, GRADED_DIR {env.get('GRADED_DIR')!r})")

    volumes = [str(v) for v in card.get("volumes") or []]
    if any("docker.sock" in v for v in volumes):
        out.append(f"{CARD} mounts the Docker socket")
    for v in volumes:
        if v.split(":")[0] in ("./runs", "runs") and not v.endswith(":ro"):
            out.append(f"{CARD} mounts the runs folder writable ({v})")

    for name, svc in services.items():
        if name not in EVAL_WRITERS and any(_reaches_eval_results(src) for src in _sources(svc)):
            out.append(f"{name} mounts eval-results/, which only the grader and {CARD} may write: the card shows a "
                       f"record there as make eval's own")

    host_port = ports[0].split(":")[1] if ports and ports[0].count(":") == 2 else None
    want = f"http://localhost:{host_port}"
    if resolve(_env(services.get(DASHBOARD) or {}).get("CARD_PUBLIC_URL"), settings) != want:
        out.append(f"the dashboard is not given CARD_PUBLIC_URL={want}")
    for name, svc in services.items():
        if not (_nets(svc) & _nets(agent)):
            continue  # only what sits on the agent's networks can carry it further
        for k, v in _env(svc).items():
            if CARD in v or (host_port and f":{host_port}" in v and name != DASHBOARD) or (name == AGENT and k == "CARD_PUBLIC_URL"):
                out.append(f"{name}, on the agent's network, names the card service ({k}={v})")
    return out


# M2: the stack name, the card's host port and the dashboard origin it answers are settings, today's values their defaults
BENCH = {"STACK_PROJECT": "b", "CARD_PORT": "9091", "CARD_CORS_ORIGINS": "http://localhost:9080,http://127.0.0.1:9080"}


def test_a_bench_stack_under_another_name_and_port_gets_its_own_project_port_and_origin():
    compose = load()
    card, dash = compose["services"][CARD], compose["services"][DASHBOARD]
    env = {k: resolve(v, BENCH) for k, v in _env(card).items()}
    assert env["STACK_PROJECT"] == "b"                       # it reads the shop containers of its own project
    assert env["CORS_ORIGINS"] == BENCH["CARD_CORS_ORIGINS"]  # and answers its own dashboard's origin
    assert [resolve(p, BENCH) for p in card["ports"]] == ["127.0.0.1:9091:8091"]
    assert resolve(_env(dash)["CARD_PUBLIC_URL"], BENCH) == "http://localhost:9091"   # the page reads the card where it is
    assert card_problems(compose, BENCH) == []


def test_with_no_settings_the_values_are_the_ones_the_card_always_had():
    compose = load()
    card = compose["services"][CARD]
    env = {k: resolve(v) for k, v in _env(card).items()}
    assert env["STACK_PROJECT"] == "clockbot" and env["CORS_ORIGINS"] == "http://localhost:8080,http://127.0.0.1:8080"
    assert [resolve(p) for p in card["ports"]] == ["127.0.0.1:8091:8091"]
    assert resolve(_env(compose["services"][DASHBOARD])["CARD_PUBLIC_URL"]) == "http://localhost:8091"
    assert load()["name"] == "clockbot"


def test_a_dashboard_that_ignores_the_card_port_setting_is_caught():
    c = copy.deepcopy(load())
    c["services"][DASHBOARD]["environment"]["CARD_PUBLIC_URL"] = "http://localhost:8091"
    assert card_problems(c, BENCH) and card_problems(c) == []


def test_real_compose_keeps_the_card_out_of_the_agents_reach():
    assert card_problems(load()) == []


def _break(mutate):
    c = copy.deepcopy(load())
    mutate(c)
    return card_problems(c)


def test_planted_breaks_are_caught():
    s = lambda c: c["services"]
    planted = {
        "card on opsnet": lambda c: s(c)[CARD]["networks"].append("opsnet"),
        "card on a new network the agent also joins": lambda c: (s(c)[CARD]["networks"].append("side"),
                                                                 s(c)[AGENT]["networks"].append("side")),
        "agent joins the card's appnet": lambda c: s(c)[AGENT]["networks"].append("appnet"),
        "card without networks": lambda c: s(c)[CARD].pop("networks"),
        "card in the eval profile": lambda c: s(c)[CARD].update({"profiles": ["eval"]}),
        "card host networking": lambda c: s(c)[CARD].update({"network_mode": "host"}),
        "card on every interface": lambda c: s(c)[CARD].update({"ports": ["8091:8091"]}),
        "card publishes a second port": lambda c: s(c)[CARD]["ports"].append("127.0.0.1:8092:8092"),
        "card on the product image": lambda c: s(c)[CARD].update({"image": "clockbot-py:product"}),
        "card writable": lambda c: s(c)[CARD].update({"read_only": False}),
        "card holds the harness key": lambda c: s(c)[CARD]["environment"].update({"HARNESS_KEY": "${HARNESS_KEY}"}),
        "card reads a key by alias": lambda c: s(c)[CARD]["environment"].update({"K": "${AGENT_KEY:-}"}),
        "card in another mode than the agent": lambda c: s(c)[CARD]["environment"].update({"CLOCKBOT_MODE": "RULES"}),
        "card with its own cap": lambda c: s(c)[CARD]["environment"].update({"CLOCKBOT_INCIDENT_USD": "1"}),
        "card writes where the scoreboard reads": lambda c: s(c)[CARD]["environment"].update({"EVAL_DIR": "/data/eval"}),
        "card gets the socket": lambda c: s(c)[CARD]["volumes"].append("/var/run/docker.sock:/var/run/docker.sock:ro"),
        "card writes the runs folder": lambda c: s(c)[CARD]["volumes"].__setitem__(1, "./runs:/data/runs"),
        "dashboard not told the card's url": lambda c: s(c)[DASHBOARD]["environment"].pop("CARD_PUBLIC_URL"),
        "agent told the card's url": lambda c: s(c)[AGENT]["environment"].update({"CARD_PUBLIC_URL": "http://localhost:8091"}),
        "egress lets the card's port through": lambda c: s(c)["egress"]["environment"].update(
            {"EGRESS_ALLOW": "api.anthropic.com:443,host.docker.internal:8091"}),
        "agent mounts eval-results": lambda c: s(c)[AGENT]["volumes"].append("./eval-results:/data/eval"),
        "ops api mounts eval-results": lambda c: s(c)["opsapi"]["volumes"].append("./eval-results:/data/eval:ro"),
        "dashboard mounts a folder inside eval-results": lambda c: s(c)[DASHBOARD].update(
            {"volumes": ["./eval-results/cards:/x"]}),
        "oncall mounts the whole repo": lambda c: s(c)["oncall"].update({"volumes": [".:/repo"]}),
        "agent mounts it in the long syntax": lambda c: s(c)[AGENT]["volumes"].append(
            {"type": "bind", "source": "./eval-results", "target": "/data/eval"}),
        "no card service": lambda c: s(c).pop(CARD),
    }
    missed = [name for name, m in planted.items() if not _break(m)]
    assert missed == []


def test_the_graders_stack_project_is_a_setting_with_todays_value_as_its_default():
    """The grader (`make eval`) and the card read the shop containers of one compose project: both take STACK_PROJECT."""
    compose = load()
    grader = compose["services"]["grader"]
    assert resolve(grader["environment"]["STACK_PROJECT"], BENCH) == "b"
    assert resolve(grader["environment"]["STACK_PROJECT"]) == "clockbot"
    assert resolve(_env(compose["services"][CARD])["STACK_PROJECT"], BENCH) == resolve(grader["environment"]["STACK_PROJECT"], BENCH)
