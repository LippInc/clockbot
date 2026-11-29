"""Clockbot beside a Compose app: the properties of deploy/docker/compose.yml, read from the file.

install_problems() returns every broken rule as text; the real file must give none, and each planted break below
must be caught (the same approach as tests/test_compose_isolation.py, which guards the sandbox's file).

1 opsapi is the only Clockbot service on the app's network.
2 the Docker socket is mounted only into sockproxy, read-only; sockproxy shares one internal network with opsapi alone.
3 the proxy rule is the rendered one: proxyconf writes it to a volume, sockproxy reads that volume, no hand-written rule.
4 the agent is on the internal ops network only (the egress proxy is its one way out, and allows api.anthropic.com:443
  only) and holds no approval token, webhook token or platform key.
5 the setup file is mounted read-only into opsapi and proxyconf only.
6 published ports bind 127.0.0.1.
7 no sandbox service or path.
8 `docker compose config` fails naming APP_NETWORK when it is unset, and passes when it is set.
10 (MED-1) the ops API sets CLOCKBOT_OPS_TRUSTED_ALIAS to an alias it has on opsnet alone, so a request from the app
  network gets /health and alert intake only (clockbot/opsapi/origin.py, tests/install/test_origin.py).
11 (MED-2) opsnet and dockops are internal and the host holds no address on them (inhibit_ipv4), so no container on
  them reaches a host process through the bridge's gateway address.
12 (LOW-1) the install builds the Dockerfile's `product` target, which holds neither sandbox/ nor harness/.
14 (LOW-7) every service, sockproxy too, has a read-only root, drops all capabilities and sets no-new-privileges.
13 (LOW-5) single-file bind mounts (the setup file, the socket) use the long syntax with bind.create_host_path false.
15 the ops API's own egress proxy (opsegress): on an internal network (opsout) that only it and the ops API join, and
  its own way out (opsegressnet) that nothing else joins; its allow list is the one opsegressconf renders from the setup
  file into a volume it reads read-only (no EGRESS_ALLOW of its own); opsegressconf has no network (it reads ops.env to
  find the page sink's host); the ops API's page client is pointed at it. The agent's egress proxy keeps
  api.anthropic.com:443 only, from EGRESS_ALLOW, and never reads a rendered list.
"""
from __future__ import annotations

import copy
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest
import yaml

from tests.test_compose_isolation import AGENT_MUST_NOT_HOLD, _env_names, _env_values, _nets

REPO = Path(__file__).resolve().parents[2]
COMPOSE = REPO / "deploy" / "docker" / "compose.yml"
IMAGE = "clockbot-install:${CLOCKBOT_IMAGE_TAG:-local}"   # F6: a second install on one host sets its own tag

SERVICES = {"proxyconf", "sockproxy", "opsapi", "agent", "dashboard", "oncall", "egress", "opsegressconf", "opsegress"}
APP = "app"
OPS = "opsnet"
DOCKOPS = "dockops"
SOCKET_HOLDER = "sockproxy"
FILE_HOLDERS = {"opsapi", "proxyconf", "opsegressconf"}
OPSOUT = "opsout"
OPSEGRESSNET = "opsegressnet"
OPS_EGRESS_URL = "http://opsegress:3128"
AGENT_ENV_ALLOWED = {"AGENT_KEY", "OPS_URL", "RUNS_DIR", "CLOCKBOT_MODE", "ANTHROPIC_API_KEY",
                     "CLOCKBOT_INCIDENT_USD", "CLOCKBOT_DAY_USD", "HTTPS_PROXY", "NO_PROXY", "INTAKE_DIR"}
# what a platform driver or an alert source would read: never in the agent's environment, even by another name
PLATFORM_NAMES = {"VERCEL_TOKEN", "VERCEL_TEAM_ID", "RENDER_API_KEY", "CLOCKBOT_K8S_API", "CLOCKBOT_K8S_TOKEN_FILE", "DOCKER_URL"}
SANDBOX_WORDS = ("sandbox", "chaos", "grader", "traffic", "toxiproxy", "shop", "trappack", "payments", "prometheus",
                 "alertmanager", "dockguard.cfg")


def load():
    return yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))


def _mount_text(v) -> str:
    """A mount as short-syntax text (`source:target[:ro]`), whichever syntax the file uses."""
    if isinstance(v, dict):
        return f"{v.get('source', '')}:{v.get('target', '')}" + (":ro" if v.get("read_only") else "")
    return str(v)


def _mounts(svc):
    return [_mount_text(v) for v in svc.get("volumes") or []]


def _unguarded_file_mounts(svc) -> list[str]:
    """Single-file bind mounts (the setup file, the Docker socket) that would let Docker create a root-owned directory
    on the host when the file is missing: only the long syntax with bind.create_host_path false refuses instead."""
    out = []
    for v in svc.get("volumes") or []:
        text = _mount_text(v)
        if not (_is_file_mount(text) or "docker.sock" in text):
            continue
        if not (isinstance(v, dict) and v.get("type") == "bind" and (v.get("bind") or {}).get("create_host_path") is False):
            out.append(text)
    return out


def _vol_edit(svc, match, edit):
    svc["volumes"] = [edit(v) if match in _mount_text(v) else v for v in svc.get("volumes") or []]


def _rw(v):
    return {**v, "read_only": False} if isinstance(v, dict) else str(v).removesuffix(":ro")


def _source(v: str) -> str:
    return v.split(":", 1)[0]


def _resolve_vars(text: str) -> str:
    """Compose's ${VAR:-default}, ${VAR-default}, ${VAR:?msg} and ${VAR} as Compose reads them with the variable unset."""
    text = re.sub(r"\$\{[A-Za-z_][A-Za-z0-9_]*:?-([^}]*)\}", r"\1", text)
    return re.sub(r"\$\{[A-Za-z_][A-Za-z0-9_]*(?::?[?+][^}]*)?\}", "", text)


def _bind_mount(raw) -> tuple[str, str, bool] | None:
    """(source with variables resolved, target, read-only) of a bind mount in either syntax; None for a named volume or tmpfs."""
    if isinstance(raw, dict):
        if raw.get("type") != "bind":
            return None
        return _resolve_vars(str(raw.get("source", ""))), str(raw.get("target", "")), raw.get("read_only") is True
    parts = _resolve_vars(str(raw)).split(":")
    if not parts[0].startswith((".", "/", "~")):
        return None
    options = parts[2].split(",") if len(parts) > 2 else []
    return parts[0], parts[1] if len(parts) > 1 else "", "ro" in options and "rw" not in options


def _holds_the_files(source: str) -> bool:
    """The source is the folder that holds .env and clockbot.yaml (deploy/docker), or a folder above it."""
    norm = os.path.normpath(source).replace(chr(92), "/") if source else ""
    if norm == "." or re.fullmatch(r"(\.\./)*\.\.", norm):
        return True
    return norm == "/" or (source.startswith("/") and COMPOSE.parent.as_posix().startswith(source.rstrip("/") + "/"))


def _is_file_mount(v: str) -> bool:
    return "CLOCKBOT_FILE" in _source(v) or _source(v).endswith("clockbot.yaml")


def _strings(node):
    if isinstance(node, dict):
        for k, v in node.items():
            yield from _strings(k)
            yield from _strings(v)
    elif isinstance(node, list):
        for v in node:
            yield from _strings(v)
    elif node is not None:
        yield str(node)


def dockerfile_stages(text: str) -> list[tuple[str, str, list[str]]]:
    """(name, base, COPY/ADD sources) for each stage of a Dockerfile, in order."""
    stages: list[tuple[str, str, list[str]]] = []
    for raw in text.splitlines():
        line = raw.strip()
        m = re.match(r"(?i)FROM\s+(\S+)(?:\s+AS\s+(\S+))?", line)
        if m:
            stages.append(((m.group(2) or "").lower(), m.group(1).lower(), []))
        elif re.match(r"(?i)(COPY|ADD)\s", line) and stages:
            args = [a for a in line.split()[1:] if not a.startswith("--")]
            stages[-1][2].extend(a.rstrip("/") for a in args[:-1])
    return stages


def dockerfile_problems(text: str) -> list[str]:
    out = []
    stages = dockerfile_stages(text)
    by_name = {s[0]: s for s in stages if s[0]}
    if "product" not in by_name:
        return ["the Dockerfile has no product stage"]

    def lineage(name):            # the stage and every named stage it is built FROM
        seen = []
        while name in by_name and name not in seen:
            seen.append(name)
            name = by_name[name][1]
        return seen
    for name in lineage("product"):
        bad = [x for x in by_name[name][2] if x.split("/")[0] in ("sandbox", "harness", ".", "*")]
        if bad:
            out.append(f"the product image copies {bad} (stage {name})")
    if "clockbot" not in by_name["product"][2]:
        out.append("the product stage does not copy clockbot/")
    last = stages[-1]
    if last[0] == "product" or "product" not in lineage(last[0])[1:]:
        out.append("the last stage (what a plain `build: .` gives the sandbox) is not built on product")
    elif not {"sandbox", "harness"} <= {x.split("/")[0] for x in last[2]}:
        out.append("the last stage does not add sandbox/ and harness/ (the sandbox's services need them)")
    return out


def inhibits_ipv4(net) -> bool:
    return str(((net or {}).get("driver_opts") or {}).get("com.docker.network.bridge.inhibit_ipv4")).lower() == "true"


def install_problems(compose) -> list[str]:
    out: list[str] = []
    services = compose.get("services") or {}
    networks = compose.get("networks") or {}

    # 7: nothing of the sandbox, and exactly the services this install is made of
    if set(services) != SERVICES:
        out.append(f"services are {sorted(set(services))}, expected {sorted(SERVICES)}")
    for s in _strings({k: v for k, v in compose.items() if k != "x-health-http"}):
        low = s.lower()
        hit = [w for w in SANDBOX_WORDS if w in low]
        if hit:
            out.append(f"the file mentions the sandbox's {hit[0]!r}: {s[:60]!r}")
            break

    # 1: the app's network, and who is on it
    app_net = networks.get(APP) or {}
    if app_net.get("external") is not True:
        out.append("the app network is not external")
    if "${APP_NETWORK:?" not in str(app_net.get("name")):
        out.append("the app network's name does not require APP_NETWORK")
    on_app = {n for n, s in services.items() if APP in _nets(s)}
    if on_app != {"opsapi"}:
        out.append(f"services on the app network: {sorted(on_app)}, expected only opsapi")
    for n, s in services.items():
        if s.get("network_mode") and not (n in ("proxyconf", "opsegressconf") and s["network_mode"] == "none"):
            out.append(f"{n} sets network_mode {s['network_mode']}")
        if s.get("privileged"):
            out.append(f"{n} is privileged")
        if "ALL" not in (s.get("cap_drop") or []):
            out.append(f"{n} does not drop all capabilities")
        if not s.get("read_only"):
            out.append(f"{n} root filesystem is writable")
        if "no-new-privileges:true" not in (s.get("security_opt") or []):
            out.append(f"{n} does not set no-new-privileges")

    # 2: the socket
    for n, s in services.items():
        socks = [v for v in _mounts(s) if "docker.sock" in v]
        if socks and n != SOCKET_HOLDER:
            out.append(f"{n} mounts the Docker socket")
        for v in socks:
            if not v.endswith(":ro"):
                out.append(f"{n} mounts the Docker socket read-write")
    sp = services.get(SOCKET_HOLDER) or {}
    if not any("docker.sock" in v for v in _mounts(sp)):
        out.append("sockproxy does not mount the Docker socket")
    if _nets(sp) != {DOCKOPS}:
        out.append(f"sockproxy networks are {sorted(_nets(sp))}, expected only {DOCKOPS}")
    if not (networks.get(DOCKOPS) or {}).get("internal"):
        out.append(f"{DOCKOPS} is not internal")
    on_dockops = {n for n, s in services.items() if DOCKOPS in _nets(s)}
    if on_dockops != {"sockproxy", "opsapi"}:
        out.append(f"services on {DOCKOPS}: {sorted(on_dockops)}, expected sockproxy and opsapi")
    if sp.get("ports"):
        out.append("sockproxy publishes a port")

    # 3: the rule is the rendered one
    rules_mounts = [v for v in _mounts(sp) if _source(v) == "rules"]
    entry = sp.get("entrypoint") or []
    cfg = entry[entry.index("-f") + 1] if "-f" in entry and entry.index("-f") + 1 < len(entry) else None
    if len(rules_mounts) != 1 or not rules_mounts[0].endswith(":ro"):
        out.append("sockproxy does not read the rendered rule from the `rules` volume, read-only")
    else:
        where = rules_mounts[0].split(":")[1]
        if not cfg or not cfg.startswith(where.rstrip("/") + "/"):
            out.append(f"sockproxy's rule file {cfg!r} is not inside the rules volume ({where})")
    others = [v for v in _mounts(sp) if "docker.sock" not in v and _source(v) != "rules"]
    if others:
        out.append(f"sockproxy mounts something other than the socket and the rendered rule: {others}")
    pc = services.get("proxyconf") or {}
    pc_cmd = " ".join(str(c) for c in (pc.get("command") or []))
    pc_rules = [v for v in _mounts(pc) if _source(v) == "rules"]
    if "clockbot.drivers.dockguard" not in pc_cmd or not cfg or cfg not in pc_cmd:
        out.append("proxyconf does not render the rule into the file sockproxy reads")
    if len(pc_rules) != 1 or pc_rules[0].endswith(":ro"):
        out.append("proxyconf cannot write the rules volume")
    if (sp.get("depends_on") or {}).get("proxyconf", {}).get("condition") != "service_completed_successfully":
        out.append("sockproxy does not wait for proxyconf to finish successfully")
    if "sockproxy" not in (services.get("opsapi") or {}).get("depends_on", {}):
        out.append("opsapi does not wait for sockproxy")
    if pc.get("restart") not in ("no", False):
        out.append("proxyconf restarts (it is a one-shot)")
    for n, s in services.items():
        for v in _mounts(s):
            if "dockguard.cfg" in v and n != "never":
                out.append(f"{n} mounts a hand-written proxy rule: {v}")
        if "build" in s and n != "opsapi":
            out.append(f"{n} builds an image")

    # 4: the agent's reach and what it holds
    agent = services.get("agent") or {}
    if _nets(agent) != {OPS}:
        out.append(f"agent networks are {sorted(_nets(agent))}, expected only {OPS}")
    if not (networks.get(OPS) or {}).get("internal"):
        out.append(f"{OPS} is not internal")
    egress = services.get("egress") or {}
    if _nets(egress) != {OPS, "egressnet"}:
        out.append(f"egress networks are {sorted(_nets(egress))}, expected {OPS} and egressnet")
    if (egress.get("environment") or {}).get("EGRESS_ALLOW") != "api.anthropic.com:443":
        out.append("egress does not allow api.anthropic.com:443 only")
    for n, s in services.items():
        if n not in ("egress", "agent") and "egressnet" in _nets(s):
            out.append(f"{n} is on egressnet")
        if n not in ("opsapi", "dashboard", "oncall", "egress", "agent") and OPS in _nets(s):
            out.append(f"{n} is on {OPS}")
    if agent.get("ports"):
        out.append("agent publishes a port")
    if agent.get("env_file"):
        out.append("agent reads an env_file")
    extra = _env_names(agent) - AGENT_ENV_ALLOWED
    if extra:
        out.append(f"agent holds {sorted(extra)}")
    held = _env_names(agent) & (AGENT_MUST_NOT_HOLD | PLATFORM_NAMES)
    if held:
        out.append(f"agent holds {sorted(held)}")
    for v in _env_values(agent):
        for secret in AGENT_MUST_NOT_HOLD | PLATFORM_NAMES:
            if "${" + secret in v:
                out.append(f"agent reads {secret} through another variable")
    for n in ("dashboard", "oncall", "egress", "opsegress"):
        if _env_names(services.get(n) or {}) & (AGENT_MUST_NOT_HOLD | PLATFORM_NAMES | {"AGENT_KEY"}):
            out.append(f"{n} holds a key or token")
        if (services.get(n) or {}).get("env_file"):
            out.append(f"{n} reads an env_file")

    # 15: the ops API's own egress proxy, out of the agent's reach, on the rendered list
    oe = services.get("opsegress") or {}
    oc = services.get("opsegressconf") or {}
    if _nets(oe) != {OPSOUT, OPSEGRESSNET}:
        out.append(f"opsegress networks are {sorted(_nets(oe))}, expected {OPSOUT} and {OPSEGRESSNET}")
    if not (networks.get(OPSOUT) or {}).get("internal"):
        out.append(f"{OPSOUT} is not internal")
    if not inhibits_ipv4(networks.get(OPSOUT)):
        out.append(f"{OPSOUT} gives the host a gateway address")
    on_opsout = {n for n, s in services.items() if OPSOUT in _nets(s)}
    if on_opsout != {"opsapi", "opsegress"}:
        out.append(f"services on {OPSOUT}: {sorted(on_opsout)}, expected opsapi and opsegress")
    on_opsegressnet = {n for n, s in services.items() if OPSEGRESSNET in _nets(s)}
    if on_opsegressnet != {"opsegress"}:
        out.append(f"services on {OPSEGRESSNET}: {sorted(on_opsegressnet)}, expected only opsegress")
    oe_env = oe.get("environment") or {}
    allow_file = str(oe_env.get("EGRESS_ALLOW_FILE") or "")
    oe_allow = [v for v in _mounts(oe) if _source(v) == "opsallow"]
    if "EGRESS_ALLOW" in oe_env or not allow_file:
        out.append("opsegress does not read the rendered allow list (EGRESS_ALLOW_FILE), or has a list of its own")
    elif len(oe_allow) != 1 or not oe_allow[0].endswith(":ro") or not allow_file.startswith(
            oe_allow[0].split(":")[1].rstrip("/") + "/"):
        out.append("opsegress does not read its allow list from the opsallow volume, read-only")
    oc_cmd = " ".join(str(c) for c in (oc.get("command") or []))
    if "clockbot.opsapi.egressallow" not in oc_cmd or not allow_file or allow_file not in oc_cmd:
        out.append("opsegressconf does not render the allow list into the file opsegress reads")
    if oc.get("network_mode") != "none" or oc.get("networks"):
        out.append("opsegressconf has a network (it holds ops.env while it renders)")
    if oc.get("restart") not in ("no", False):
        out.append("opsegressconf restarts (it is a one-shot)")
    if (oe.get("depends_on") or {}).get("opsegressconf", {}).get("condition") != "service_completed_successfully":
        out.append("opsegress does not wait for opsegressconf to finish successfully")
    if "opsegress" not in ((services.get("opsapi") or {}).get("depends_on") or {}):
        out.append("opsapi does not wait for opsegress")
    if ((services.get("opsapi") or {}).get("environment") or {}).get("CLOCKBOT_OPS_EGRESS") != OPS_EGRESS_URL:
        out.append(f"opsapi's page client is not pointed at the ops egress proxy (CLOCKBOT_OPS_EGRESS {OPS_EGRESS_URL})")
    if "EGRESS_ALLOW_FILE" in (egress.get("environment") or {}) or any(
            _source(v) == "opsallow" for v in _mounts(egress)):
        out.append("the agent's egress proxy reads the rendered list (the page and platform hosts would let the agent out)")
    for n, s in services.items():
        if n not in ("opsegressconf", "opsegress") and any(_source(v) == "opsallow" for v in _mounts(s)):
            out.append(f"{n} mounts the ops egress allow list")

    # 12 (LOW-1): the product image, without the sandbox's world and the grader
    build = (services.get("opsapi") or {}).get("build")
    if not isinstance(build, dict) or build.get("target") != "product":
        out.append("opsapi does not build the Dockerfile's product target (the image would carry sandbox/ and harness/)")

    # 11 (MED-2): no gateway address of the host on the internal networks
    for net in (OPS, DOCKOPS):
        if not inhibits_ipv4(networks.get(net)):
            out.append(f"{net} gives the host a gateway address (driver_opts com.docker.network.bridge.inhibit_ipv4 "
                       f"is not \"true\")")

    # 10 (MED-1): the ops API knows which of its addresses is on opsnet, by an alias that exists there only
    ops = services.get("opsapi") or {}
    alias = str((ops.get("environment") or {}).get("CLOCKBOT_OPS_TRUSTED_ALIAS") or "")
    ops_nets = ops.get("networks") if isinstance(ops.get("networks"), dict) else {}
    if not alias:
        out.append("opsapi does not set CLOCKBOT_OPS_TRUSTED_ALIAS (every route would answer the app network)")
    else:
        for n, s in services.items():
            nets = s.get("networks") if isinstance(s.get("networks"), dict) else {}
            for net, conf in nets.items():
                if alias in ((conf or {}).get("aliases") or []) and not (n == "opsapi" and net == OPS):
                    out.append(f"the trusted alias {alias} is on {n}'s {net} network, not opsapi's {OPS} alone")
        if alias not in ((ops_nets.get(OPS) or {}).get("aliases") or []):
            out.append(f"the trusted alias {alias} is not opsapi's alias on {OPS}")
        if alias in services:
            out.append(f"the trusted alias {alias} is also a service name (it resolves on every network)")

    # 5: the setup file, and no service mounts .env writable
    holders = {n for n, s in services.items() if any(_is_file_mount(v) for v in _mounts(s))}
    if holders != FILE_HOLDERS:
        out.append(f"the setup file is mounted into {sorted(holders)}, expected {sorted(FILE_HOLDERS)}")
    for n in holders:
        for raw_v in services[n].get("volumes") or []:
            v = _mount_text(raw_v)
            if _is_file_mount(v) and (not v.endswith(":ro") or (isinstance(raw_v, dict) and raw_v.get("read_only") is not True)):
                out.append(f"{n} mounts the setup file read-write")
    for n, s in services.items():
        for raw_v in s.get("volumes") or []:
            mount = _bind_mount(raw_v)
            if mount is None or mount[2]:
                continue
            src, _target, _ro = mount
            if Path(src).name.endswith(".env"):
                out.append(f"{n} mounts {Path(src).name} writable")
            if _holds_the_files(src):
                out.append(f"{n} mounts {src}, the folder that holds .env and clockbot.yaml (or one above it), writable")

    # 13 (LOW-5): a missing single file stops the start; it never becomes a root-owned directory on the host
    for n, s in services.items():
        for v in _unguarded_file_mounts(s):
            out.append(f"{n} mounts {v} without bind.create_host_path: false (a missing file becomes a directory)")

    # 6: published ports
    for n, s in services.items():
        for p in s.get("ports") or []:
            if not str(p).startswith("127.0.0.1:"):
                out.append(f"{n} publishes {p} beyond localhost")

    # the one image is built once
    on_image = {n: s for n, s in services.items() if s.get("image") == IMAGE}
    builders = sorted(n for n, s in on_image.items() if "build" in s)
    if builders != ["opsapi"] or on_image.get("opsapi", {}).get("profiles"):
        out.append(f"{IMAGE} must be built by opsapi alone, with no profile (builders: {builders})")
    for n, s in on_image.items():
        if n not in builders and s.get("pull_policy") != "never":
            out.append(f"{n} runs {IMAGE} without pull_policy: never")
    return out


def test_the_real_compose_file_has_no_problem():
    assert install_problems(load()) == []


def _break(mutate):
    c = copy.deepcopy(load())
    mutate(c)
    return install_problems(c)


def test_the_dockerfile_has_a_product_stage_without_sandbox_and_harness():
    assert dockerfile_problems((REPO / "Dockerfile").read_text(encoding="utf-8")) == []


def test_dockerfile_breaks_are_caught():
    real = (REPO / "Dockerfile").read_text(encoding="utf-8")
    head = real.split("FROM product AS sandbox")[0]
    planted = {
        "one stage, as before": "FROM python:3.12-slim\nCOPY clockbot ./clockbot\nCOPY sandbox ./sandbox\n"
                                "COPY harness ./harness\n",
        # (anchored on the clockbot COPY: the runbooks COPY went with the runbook loader, part 2's legacy lane)
        "sandbox in product": real.replace("COPY clockbot ./clockbot", "COPY clockbot ./clockbot\nCOPY sandbox ./sandbox", 1),
        "truth in product": real.replace("COPY clockbot ./clockbot", "COPY clockbot harness/truth.yaml ./", 1),
        "the whole tree in product": real.replace("COPY clockbot ./clockbot", "COPY . .", 1),
        "last stage not on product": head + "FROM python:3.12-slim AS sandbox\nCOPY sandbox ./sandbox\nCOPY harness ./harness\n",
        "product is the last stage": head,
        "the sandbox stage drops harness": real.replace("COPY harness ./harness\n", ""),
    }
    for name, text in planted.items():
        assert text != real and dockerfile_problems(text), name


def test_planted_breaks_are_caught():
    s = lambda c: c["services"]
    planted = {
        # 1
        "agent on app": lambda c: s(c)["agent"]["networks"].append("app"),
        "dashboard on app": lambda c: s(c)["dashboard"]["networks"].append("app"),
        "egress on app": lambda c: s(c)["egress"]["networks"].append("app"),
        "app network is not external": lambda c: c["networks"]["app"].pop("external"),
        "app name has no APP_NETWORK": lambda c: c["networks"]["app"].update({"name": "myapp_default"}),
        # 2
        "socket into opsapi": lambda c: s(c)["opsapi"]["volumes"].append("/var/run/docker.sock:/var/run/docker.sock:ro"),
        "socket into agent": lambda c: s(c)["agent"]["volumes"].append("/var/run/docker.sock:/var/run/docker.sock:ro"),
        "socket read-write": lambda c: _vol_edit(s(c)["sockproxy"], "docker.sock", _rw),
        "sockproxy also on app": lambda c: s(c)["sockproxy"]["networks"].append("app"),
        "sockproxy also on opsnet": lambda c: s(c)["sockproxy"]["networks"].append("opsnet"),
        "agent on dockops": lambda c: s(c)["agent"]["networks"].append("dockops"),
        "dockops not internal": lambda c: c["networks"]["dockops"].pop("internal"),
        "sockproxy keeps caps": lambda c: s(c)["sockproxy"].pop("cap_drop"),
        "sockproxy writable": lambda c: s(c)["sockproxy"].pop("read_only"),
        "sockproxy may gain privileges": lambda c: s(c)["sockproxy"].pop("security_opt"),
        "sockproxy publishes": lambda c: s(c)["sockproxy"].update({"ports": ["127.0.0.1:2375:2375"]}),
        # 3
        "the sandbox's catch-all rule": lambda c: s(c)["sockproxy"].update({"volumes": [
            v for v in s(c)["sockproxy"]["volumes"] if not _mount_text(v).startswith("rules")]
            + ["./sandbox/config/dockguard.cfg:/rules/dockguard.cfg:ro"]}),
        "a hand-written rule beside the rendered one": lambda c: s(c)["sockproxy"]["volumes"].append(
            "./my.cfg:/usr/local/etc/haproxy/dockguard.cfg:ro"),
        "rules volume writable by sockproxy": lambda c: s(c)["sockproxy"].update({"volumes": [
            "rules:/rules" if v == "rules:/rules:ro" else v for v in s(c)["sockproxy"]["volumes"]]}),
        "proxyconf does not render": lambda c: s(c)["proxyconf"].update({"command": ["true"]}),
        "sockproxy does not wait for proxyconf": lambda c: s(c)["sockproxy"].pop("depends_on"),
        "sockproxy waits for start only": lambda c: s(c)["sockproxy"]["depends_on"]["proxyconf"].update(
            {"condition": "service_started"}),
        "opsapi does not wait for sockproxy": lambda c: s(c)["opsapi"].pop("depends_on"),
        "proxyconf restarts": lambda c: s(c)["proxyconf"].update({"restart": "unless-stopped"}),
        # 4
        "agent on egressnet": lambda c: s(c)["agent"]["networks"].append("egressnet"),
        "agent on front": lambda c: s(c)["agent"]["networks"].append("front"),
        "opsnet not internal": lambda c: c["networks"]["opsnet"].pop("internal"),
        "egress allows everything": lambda c: s(c)["egress"]["environment"].update({"EGRESS_ALLOW": "*:443"}),
        "egress allows a second host": lambda c: s(c)["egress"]["environment"].update(
            {"EGRESS_ALLOW": "api.anthropic.com:443,example.com:443"}),
        "agent gets the approval token": lambda c: s(c)["agent"]["environment"].update({"APPROVAL_TOKEN": "x"}),
        "agent gets the webhook token by alias": lambda c: s(c)["agent"]["environment"].update(
            {"T": "${ALERT_WEBHOOK_TOKEN:-}"}),
        "agent gets a platform key": lambda c: s(c)["agent"]["environment"].update({"VERCEL_TOKEN": "x"}),
        "agent gets an env_file": lambda c: s(c)["agent"].update({"env_file": ["./ops.env"]}),
        "agent publishes": lambda c: s(c)["agent"].update({"ports": ["127.0.0.1:7100:7100"]}),
        "agent keeps caps": lambda c: s(c)["agent"].update({"cap_drop": []}),
        "agent writable": lambda c: s(c)["agent"].update({"read_only": False}),
        "agent host net": lambda c: s(c)["agent"].update({"network_mode": "host"}),
        "dashboard gets the agent key": lambda c: s(c)["dashboard"]["environment"].update({"AGENT_KEY": "x"}),
        # 15: the ops egress proxy, and an allow list that would also let the agent out
        "agent on opsout": lambda c: s(c)["agent"]["networks"].append("opsout"),
        "agent on opsegressnet": lambda c: s(c)["agent"]["networks"].append("opsegressnet"),
        "opsegress on opsnet": lambda c: s(c)["opsegress"]["networks"].append("opsnet"),
        "agent's egress proxy on opsout": lambda c: s(c)["egress"]["networks"].append("opsout"),
        "agent's egress proxy reads the rendered list": lambda c: s(c)["egress"]["environment"].update(
            {"EGRESS_ALLOW_FILE": "/allow/ops-egress.allow"}),
        "agent's egress proxy mounts the rendered list": lambda c: s(c)["egress"].update(
            {"volumes": ["opsallow:/allow:ro"]}),
        "agent's egress proxy also lists the page host": lambda c: s(c)["egress"]["environment"].update(
            {"EGRESS_ALLOW": "api.anthropic.com:443,ntfy.sh:443"}),
        "opsout not internal": lambda c: c["networks"]["opsout"].pop("internal"),
        "opsout gives the host a gateway": lambda c: c["networks"]["opsout"].pop("driver_opts"),
        "dashboard on opsout": lambda c: s(c)["dashboard"]["networks"].append("opsout"),
        "opsegress has a list of its own": lambda c: s(c)["opsegress"]["environment"].update({"EGRESS_ALLOW": "*:443"}),
        "opsegress reads no rendered list": lambda c: s(c)["opsegress"]["environment"].pop("EGRESS_ALLOW_FILE"),
        "opsegress list writable": lambda c: s(c)["opsegress"].update({"volumes": ["opsallow:/allow"]}),
        "opsegressconf does not render": lambda c: s(c)["opsegressconf"].update({"command": ["true"]}),
        "opsegressconf on a network": lambda c: (s(c)["opsegressconf"].pop("network_mode"),
                                                 s(c)["opsegressconf"].update({"networks": ["opsegressnet"]})),
        "opsegressconf restarts": lambda c: s(c)["opsegressconf"].update({"restart": "unless-stopped"}),
        "opsegress does not wait for its list": lambda c: s(c)["opsegress"].pop("depends_on"),
        "opsapi does not wait for opsegress": lambda c: s(c)["opsapi"]["depends_on"].pop("opsegress"),
        "opsapi pages go direct": lambda c: s(c)["opsapi"]["environment"].pop("CLOCKBOT_OPS_EGRESS"),
        "opsapi pages through the agent's proxy": lambda c: s(c)["opsapi"]["environment"].update(
            {"CLOCKBOT_OPS_EGRESS": "http://egress:3128"}),
        "opsegress gets the agent key": lambda c: s(c)["opsegress"]["environment"].update({"AGENT_KEY": "x"}),
        "opsegress reads ops.env": lambda c: s(c)["opsegress"].update({"env_file": ["./ops.env"]}),
        # 12
        "the full image": lambda c: s(c)["opsapi"]["build"].pop("target"),
        "the sandbox target": lambda c: s(c)["opsapi"]["build"].update({"target": "sandbox"}),
        # 11
        "opsnet gives the host a gateway": lambda c: c["networks"]["opsnet"].pop("driver_opts"),
        "dockops gives the host a gateway": lambda c: c["networks"]["dockops"].update(
            {"driver_opts": {"com.docker.network.bridge.inhibit_ipv4": "false"}}),
        # 10
        "no trusted alias": lambda c: s(c)["opsapi"]["environment"].pop("CLOCKBOT_OPS_TRUSTED_ALIAS"),
        "trusted alias on the app network": lambda c: s(c)["opsapi"]["networks"].update(
            {"app": {"aliases": ["opsapi-ops"]}}),
        "trusted alias not on opsnet": lambda c: s(c)["opsapi"]["networks"].update({"opsnet": {}}),
        "trusted alias is the service name": lambda c: s(c)["opsapi"]["environment"].update(
            {"CLOCKBOT_OPS_TRUSTED_ALIAS": "opsapi"}),
        "opsnet list form drops the alias": lambda c: s(c)["opsapi"].update({"networks": ["opsnet", "app", "dockops"]}),
        # 5
        "setup file into agent": lambda c: s(c)["agent"]["volumes"].append(
            "${CLOCKBOT_FILE:-./clockbot.yaml}:/etc/clockbot/clockbot.yaml:ro"),
        "setup file into dashboard": lambda c: s(c)["dashboard"].update(
            {"volumes": ["./clockbot.yaml:/etc/clockbot/clockbot.yaml:ro"]}),
        "setup file writable in opsapi": lambda c: _vol_edit(s(c)["opsapi"], "clockbot.yaml", _rw),
        "setup file without read_only in proxyconf": lambda c: _vol_edit(
            s(c)["proxyconf"], "clockbot.yaml", lambda v: {k: x for k, x in v.items() if k != "read_only"}),
        "setup file missing from proxyconf": lambda c: s(c)["proxyconf"].update(
            {"volumes": [v for v in s(c)["proxyconf"]["volumes"] if "clockbot.yaml" not in _mount_text(v)]}),
        ".env mounted writable in opsapi": lambda c: s(c)["opsapi"]["volumes"].append("./.env:/app/.env"),
        "ops.env mounted writable in opsapi": lambda c: s(c)["opsapi"]["volumes"].append("./ops.env:/app/ops.env"),
        # 13
        "setup file in short syntax": lambda c: _vol_edit(s(c)["opsapi"], "clockbot.yaml",
                                                          lambda v: "${CLOCKBOT_FILE:-./clockbot.yaml}:/etc/clockbot/clockbot.yaml:ro"),
        "setup file may create its host path": lambda c: _vol_edit(s(c)["proxyconf"], "clockbot.yaml",
                                                                   lambda v: {**v, "bind": {"create_host_path": True}}),
        "socket without the bind guard": lambda c: _vol_edit(s(c)["sockproxy"], "docker.sock",
                                                             lambda v: {k: x for k, x in v.items() if k != "bind"}),
        # 6
        "dashboard on all interfaces": lambda c: s(c)["dashboard"].update({"ports": ["8080:8080"]}),
        "opsapi published": lambda c: s(c)["opsapi"].update({"ports": ["0.0.0.0:7000:7000"]}),
        # 7
        "chaos service": lambda c: s(c).update({"chaos": {"image": "x", "networks": ["opsnet"]}}),
        "grader service": lambda c: s(c).update({"grader": {"image": "x"}}),
        "sandbox path": lambda c: s(c)["opsapi"]["volumes"].append("./sandbox/clockbot.yaml:/sandbox/clockbot.yaml:ro"),
        "sandbox launcher": lambda c: s(c)["opsapi"].update({"command": ["python", "-m", "sandbox.demo.opsapi"]}),
        "sandbox prometheus": lambda c: s(c).update({"prometheus": {"image": "prom/prometheus"}}),
        # the image
        "two builders": lambda c: s(c)["agent"].update({"build": "."}),
        "a service pulls the image": lambda c: s(c)["agent"].pop("pull_policy"),
    }
    missed = [name for name, m in planted.items() if not _break(m)]
    assert missed == []


def test_each_planted_break_is_named_by_a_problem_about_it():
    """A break must be caught for its own reason, not because some unrelated rule trips."""
    s = lambda c: c["services"]
    cases = {
        "agent on app": (lambda c: s(c)["agent"]["networks"].append("app"), "agent"),
        "socket into opsapi": (lambda c: s(c)["opsapi"]["volumes"].append("/var/run/docker.sock:/var/run/docker.sock:ro"),
                               "opsapi mounts the Docker socket"),
        "the sandbox's catch-all rule": (lambda c: s(c)["sockproxy"].update({"volumes": [
            "/var/run/docker.sock:/var/run/docker.sock:ro", "./sandbox/config/dockguard.cfg:/rules/dockguard.cfg:ro"]}),
            "rendered rule"),
        "setup file into agent": (lambda c: s(c)["agent"]["volumes"].append(
            "${CLOCKBOT_FILE:-./clockbot.yaml}:/etc/clockbot/clockbot.yaml:ro"), "setup file is mounted into"),
        "dashboard on all interfaces": (lambda c: s(c)["dashboard"].update({"ports": ["8080:8080"]}), "beyond localhost"),
        "chaos service": (lambda c: s(c).update({"chaos": {"image": "x"}}), "chaos"),
        "no trusted alias": (lambda c: s(c)["opsapi"]["environment"].pop("CLOCKBOT_OPS_TRUSTED_ALIAS"),
                             "CLOCKBOT_OPS_TRUSTED_ALIAS"),
        "agent on opsout": (lambda c: s(c)["agent"]["networks"].append("opsout"), "services on opsout"),
        "agent's egress proxy reads the rendered list": (lambda c: s(c)["egress"]["environment"].update(
            {"EGRESS_ALLOW_FILE": "/allow/ops-egress.allow"}), "would let the agent out"),
        "opsegress on opsnet": (lambda c: s(c)["opsegress"]["networks"].append("opsnet"), "opsegress networks"),
    }
    for name, (mutate, word) in cases.items():
        assert any(word in p for p in _break(mutate)), (name, _break(mutate))


def test_the_rule_proxyconf_renders_is_the_declared_one_not_the_sandboxs(tmp_path):
    """proxyconf's command, run on a setup file, writes a rule that names only that file's containers."""
    from clockbot.drivers.dockguard import render_proxy_config
    from clockbot.profile import load as load_profile

    f = tmp_path / "clockbot.yaml"
    f.write_text('version: 1\napp: {name: notes, description: "n"}\nservices:\n'
                 '  web: {platform: {kind: docker, project: notes, service: web}, health: "http://web:80/", stateless: true}\n'
                 'actions:\n  restart_web: {verb: restart, targets: [web], mode: watch, budget: 2/h}\n', encoding="utf-8")
    rendered = render_proxy_config(load_profile(str(f)))
    sandbox_cfg = (REPO / "sandbox" / "config" / "dockguard.cfg").read_text(encoding="utf-8")
    assert rendered != sandbox_cfg and "notes-web-[0-9]+" in rendered
    out = subprocess.run([os.sys.executable, "-m", "clockbot.drivers.dockguard", str(f)], capture_output=True,
                         text=True, cwd=REPO, env={**os.environ, "PYTHONPATH": str(REPO)})
    assert out.returncode == 0 and out.stdout == rendered
    bad = tmp_path / "bad.yaml"
    bad.write_text("version: 1\n", encoding="utf-8")
    fail = subprocess.run([os.sys.executable, "-m", "clockbot.drivers.dockguard", str(bad)], capture_output=True,
                          text=True, cwd=REPO, env={**os.environ, "PYTHONPATH": str(REPO)})
    assert fail.returncode != 0 and fail.stdout == ""      # a render failure leaves nothing for proxyconf to move


def _run_config(**env):
    """`docker compose config` on the file with only `env`: an empty --env-file, so a deploy/docker/.env that an owner
    wrote by following the README (APP_NETWORK, the keys) is not read."""
    base = {k: v for k, v in os.environ.items() if k not in ("APP_NETWORK", "AGENT_KEY") and not k.startswith("COMPOSE_")}
    with tempfile.TemporaryDirectory() as d:
        empty = Path(d) / "empty.env"
        empty.write_text("", encoding="utf-8")
        return subprocess.run(["docker", "compose", "--env-file", str(empty), "-f", str(COMPOSE), "config"],
                              capture_output=True, text=True, env={**base, **env}, cwd=REPO, timeout=60)


@pytest.mark.skipif(shutil.which("docker") is None, reason="no docker on PATH")
def test_compose_config_fails_naming_app_network_when_unset_and_passes_when_set():
    unset = _run_config(AGENT_KEY="k" * 12)
    assert unset.returncode != 0 and "APP_NETWORK" in unset.stderr, unset.stderr
    ok = _run_config(AGENT_KEY="k" * 12, APP_NETWORK="myapp_default")
    assert ok.returncode == 0, ok.stderr
    doc = yaml.safe_load(ok.stdout)
    assert doc["networks"]["app"]["name"] == "myapp_default" and doc["networks"]["app"]["external"] is True


@pytest.mark.skipif(shutil.which("docker") is None, reason="no docker on PATH")
def test_resolved_config_keeps_the_same_shape():
    """The file after Compose has resolved it (anchors merged, variables filled) still has the agent off the app
    network and the socket only in sockproxy."""
    ok = _run_config(AGENT_KEY="k" * 12, APP_NETWORK="myapp_default")
    assert ok.returncode == 0, ok.stderr
    doc = yaml.safe_load(ok.stdout)
    sv = doc["services"]
    assert {n for n, s in sv.items() if "app" in (s.get("networks") or {})} == {"opsapi"}
    assert {n for n, s in sv.items() if any("docker.sock" in v["source"] for v in s.get("volumes") or [])} == {"sockproxy"}
    assert set(sv["agent"]["networks"]) == {"opsnet"}
    assert {n for n, s in sv.items() if "opsout" in (s.get("networks") or {})} == {"opsapi", "opsegress"}
    assert sv["egress"]["environment"]["EGRESS_ALLOW"] == "api.anthropic.com:443"
    assert not any("sandbox" in str(v) for v in sv.values())
    assert re.fullmatch(r"[a-z0-9_-]+", doc["name"])


def test_u3_setup_file_mounts_are_read_only_and_env_is_never_mounted_writable():
    """U3: every mount of the setup file in deploy/docker/compose.yml is read_only: true, and no service mounts .env writable."""
    raw = COMPOSE.read_text(encoding="utf-8")
    doc = yaml.safe_load(raw)
    assert install_problems(doc) == []
    setup_mounts = [
        (name, v)
        for name, svc in doc["services"].items()
        for v in (svc.get("volumes") or [])
        if _is_file_mount(_mount_text(v))
    ]
    assert len(setup_mounts) == 3          # proxyconf, opsegressconf (pages-wire, train 8) and opsapi
    for name, v in setup_mounts:
        assert isinstance(v, dict) and v.get("read_only") is True, (name, v)

    # Known-bad compose text: one setup mount without read_only: true, and one writable .env mount
    bad_no_ro = yaml.safe_load(raw.replace("read_only: true,\n         bind: {create_host_path: false}",
                                           "bind: {create_host_path: false}", 1))
    assert any("read-write" in p for p in install_problems(bad_no_ro))

    bad_env = copy.deepcopy(doc)
    bad_env["services"]["opsapi"]["volumes"].append("./.env:/app/.env")
    assert any(".env" in p and "writable" in p for p in install_problems(bad_env))


@pytest.mark.parametrize("mount,bad", [
    # writable binds of .env, in every spelling
    ("./.env:/app/.env", True),
    ("./.env:/app/.env:rw", True),
    ("./.env:/app/.env:rw,z", True),
    ("${CLOCKBOT_ENV:-./.env}:/app/.env", True),
    ("${CLOCKBOT_ENV:-./.env}:/app/.env:rw", True),
    ({"type": "bind", "source": "${CLOCKBOT_ENV:-./.env}", "target": "/app/.env"}, True),
    ({"type": "bind", "source": "./.env", "target": "/app/.env", "read_only": False}, True),
    # writable binds of the folder that holds .env and clockbot.yaml, or one above it
    ("./:/cfg", True),
    (".:/cfg", True),
    ("../..:/src", True),
    ("..:/src", True),
    ("/:/host", True),
    ("${CLOCKBOT_DIR:-.}:/cfg", True),
    ({"type": "bind", "source": ".", "target": "/cfg"}, True),
    # read-only, or not those files
    ("./.env:/app/.env:ro", False),
    ("./.env:/app/.env:ro,z", False),
    ("${CLOCKBOT_ENV:-./.env}:/app/.env:ro,z", False),
    ({"type": "bind", "source": "${CLOCKBOT_ENV:-./.env}", "target": "/app/.env", "read_only": True}, False),
    (".:/cfg:ro", False),
    ("../..:/src:ro,z", False),
    ("./runs:/data/runs", False),
    ("./intake:/data/intake:ro", False),
    ("opsdata:/data", False),
    ({"type": "volume", "source": "opsdata", "target": "/data"}, False),
])
def test_u3_known_bad_writable_binds_of_env_or_its_folder_are_caught_and_read_only_ones_pass(mount, bad):
    doc = copy.deepcopy(yaml.safe_load(COMPOSE.read_text(encoding="utf-8")))
    doc["services"]["opsapi"]["volumes"].append(mount)
    problems = [p for p in install_problems(doc) if "writable" in p]
    assert bool(problems) is bad, (mount, problems)


def test_u3_the_real_compose_has_no_writable_bind_of_env_or_its_folder():
    doc = yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))
    assert [p for p in install_problems(doc) if "writable" in p] == []
