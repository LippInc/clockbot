"""`init` for Docker apps: read the running containers, write a first draft of the setup file.

STANDARD LIBRARY ONLY: the host may have a bare Python 3.10+ without Clockbot's own packages.

`init` only reads. It never changes the app, never registers anything in the owner's tools, never starts or
runs anything inside a container. It copies identifiers only (project, service and image names, port numbers,
each matching `^[A-Za-z0-9_.-]{1,63}$`); a label value, an env value, a command line or any other text an image
author wrote never reaches the file or the summary. It never writes the words only a human may write
(`stateless`, `rollback_safe`, `reversible`, `undo`) and never writes `mode: ask` or `mode: auto`: whatever it
cannot read from the app stays a commented-out line that names what the human must decide.

Three injectable seams keep it testable without Docker or a network:
    run(argv) -> (exit_code, stdout)                          runs one command, no shell
    fetch(url, timeout_s) -> (status, elapsed_s) | None       one HTTP GET, no redirects, no body read
    read_file(path) -> str | None                             reads one small host file (the Alertmanager config)
"""
from __future__ import annotations

import argparse
import http.client
import ipaddress
import json
import math
import posixpath
import re
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

ID_RE = re.compile(r"[A-Za-z0-9_.-]{1,63}")
# The setup file's own limits are tighter than the shared identifier shape: a service id starts with a letter and
# has no dot (a reading id splits on the dot); a platform project starts with a letter or digit.
SERVICE_ID_RE = re.compile(r"[A-Za-z][A-Za-z0-9_-]{0,63}")
CONTAINER_ID_RE = re.compile(r"[0-9a-f]{12,64}")
PORT_RE = re.compile(r"[0-9]{1,5}")

HEALTH_PATHS = ("/health", "/healthz", "/livez", "/readyz", "/actuator/health", "/status", "/")
FETCH_TIMEOUT_S = 2.0
RUN_TIMEOUT_S = 20
MAX_PORTS_TRIED = 6          # published TCP ports asked per service (7 paths each)
MAX_CONFIG_BYTES = 256 * 1024
INSPECT_CHUNK = 50
ACTION_ID_MAX = 64           # the setup file's limit on an action id
RESOLVE_MAX_S = 86400        # the setup file's limit on resolve_after_s
RESOLVE_PAD_S = 900          # contract amendment z16: repeat_interval + 900 s

PROJECT_LABEL = "com.docker.compose.project"
SERVICE_LABEL = "com.docker.compose.service"
DEPENDS_LABEL = "com.docker.compose.depends_on"
ONEOFF_LABEL = "com.docker.compose.oneoff"

# Known tools and stores, matched on the image's repository name (last path segment, no registry, no tag).
DATABASE_IMAGES = frozenset({
    "postgres", "postgresql", "mysql", "mariadb", "mongo", "mongodb", "redis", "valkey", "memcached", "rabbitmq",
    "elasticsearch", "opensearch", "clickhouse", "clickhouse-server", "cassandra", "etcd", "zookeeper", "kafka",
})
TOOL_IMAGES = {
    "prometheus": "prometheus",
    "alertmanager": "alertmanager",
    "grafana": "grafana", "grafana-oss": "grafana",
    "uptime-kuma": "uptime_kuma",
}
TOOL_DEFAULT_PORT = {"prometheus": 9090, "alertmanager": 9093, "grafana": 3000, "uptime_kuma": 3001}
ALERTMANAGER_DEFAULT_CONFIG = "/etc/alertmanager/alertmanager.yml"

Run = Callable[[list], tuple]
Fetch = Callable[[str, float], Optional[tuple]]
ReadFile = Callable[[str], Optional[str]]


class Refusal(Exception):
    """A loud stop: the message names what was missing or over a limit. Exit code 2."""


# ---- the real seams ----------------------------------------------------------------------------------
def default_run(argv: list) -> tuple:
    try:
        p = subprocess.run(argv, capture_output=True, text=True, encoding="utf-8", errors="replace",
                           timeout=RUN_TIMEOUT_S, shell=False)
    except FileNotFoundError:
        return 127, ""
    except subprocess.TimeoutExpired:
        return 124, ""
    except OSError:
        return 126, ""
    return p.returncode, p.stdout


def default_fetch(url: str, timeout_s: float):
    """One GET with no redirect following and no body read: only the status line is used."""
    m = re.fullmatch(r"http://([0-9.]+):([0-9]{1,5})(/[A-Za-z0-9_./-]*)", url)
    if not m:
        return None
    host, port, path = m.group(1), int(m.group(2)), m.group(3)
    t0 = time.monotonic()
    conn = http.client.HTTPConnection(host, port, timeout=timeout_s)
    try:
        conn.request("GET", path, headers={"User-Agent": "clockbot-init", "Connection": "close"})
        status = conn.getresponse().status
    except (OSError, http.client.HTTPException):
        return None
    finally:
        conn.close()
    return status, time.monotonic() - t0


def default_read_file(path: str) -> Optional[str]:
    try:
        with open(path, "rb") as f:
            data = f.read(MAX_CONFIG_BYTES + 1)
    except OSError:
        return None
    if len(data) > MAX_CONFIG_BYTES:
        return None
    return data.decode("utf-8", errors="replace")


# ---- what was found ----------------------------------------------------------------------------------
@dataclass
class Svc:
    name: str
    image: Optional[str] = None            # repository name only, id-shaped, else None
    kind: Optional[str] = None             # database | prometheus | alertmanager | grafana | uptime_kuma | None
    exposed: list = field(default_factory=list)       # container ports (tcp), ascending
    published: list = field(default_factory=list)     # (host_ip, host_port, container_port), tcp
    has_healthcheck: bool = False
    restart_policy: Optional[str] = None
    depends_on: list = field(default_factory=list)
    health_url: Optional[str] = None       # the in-network URL
    health_note: str = ""
    health_elapsed_s: Optional[float] = None
    containers: int = 0
    inspect: list = field(default_factory=list)       # raw inspect dicts, used for the Alertmanager config only


@dataclass
class Found:
    project: str
    services: dict
    skipped: list                          # human lines, never carrying author text
    alert_tools: list = field(default_factory=list)   # [(Svc, source id, env name)]
    repeat_interval_s: Optional[int] = None
    am_note: str = ""
    prometheus: Optional[Svc] = None
    extra_prometheus: list = field(default_factory=list)


def _is_id(v) -> bool:
    return isinstance(v, str) and ID_RE.fullmatch(v) is not None


def _is_service_id(v) -> bool:
    return _is_id(v) and SERVICE_ID_RE.fullmatch(v) is not None


def _is_project(v) -> bool:
    return _is_id(v) and v[0].isalnum() and v[0].isascii()


def _port(v):
    if isinstance(v, str) and PORT_RE.fullmatch(v) and 1 <= int(v) <= 65535:
        return int(v)
    return None


def _repo_name(image) -> Optional[str]:
    """`registry:5000/team/web:1.2@sha256:...` -> `web`. None when not id-shaped."""
    if not isinstance(image, str):
        return None
    name = image.split("@", 1)[0].rsplit("/", 1)[-1].split(":", 1)[0]
    return name if _is_id(name) else None


def _short(cid) -> str:
    if isinstance(cid, str) and CONTAINER_ID_RE.fullmatch(cid[:12]):
        return cid[:12]
    return "unknown"


def _json_lines(text: str, what: str) -> list:
    out = []
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            v = json.loads(line)
        except ValueError:
            raise Refusal(f"{what} printed a line that is not JSON; init cannot read it")
        if isinstance(v, dict):
            out.append(v)
    return out


def list_containers(run: Run) -> list:
    code, out = run(["docker", "ps", "--format", "{{json .}}"])
    if code != 0:
        raise Refusal(f"could not run `docker ps` (exit {code}); is Docker installed, running, and "
                      "is this user allowed to use it?")
    return _json_lines(out, "`docker ps`")


def inspect_containers(run: Run, ids: list) -> list:
    out_all: list = []
    for i in range(0, len(ids), INSPECT_CHUNK):
        chunk = ids[i:i + INSPECT_CHUNK]
        code, out = run(["docker", "inspect", *chunk])
        if code != 0:
            raise Refusal(f"could not run `docker inspect` (exit {code})")
        try:
            data = json.loads(out)
        except ValueError:
            raise Refusal("`docker inspect` did not print JSON; init cannot read it")
        if not isinstance(data, list):
            raise Refusal("`docker inspect` did not print a JSON list; init cannot read it")
        out_all.extend(d for d in data if isinstance(d, dict))
    return out_all


def _get(d, *keys):
    for k in keys:
        if not isinstance(d, dict):
            return None
        d = d.get(k)
    return d


def _depends(label) -> list:
    """`db:service_started:false,cache:service_healthy:true` -> ['db', 'cache'] (id-shaped names only)."""
    if not isinstance(label, str):
        return []
    names = []
    for part in label.split(","):
        n = part.split(":", 1)[0].strip()
        if _is_service_id(n) and n not in names:
            names.append(n)
    return names


def _ports_of(ins: dict):
    exposed, published = set(), []
    for key in (_get(ins, "Config", "ExposedPorts") or {}):
        m = re.fullmatch(r"([0-9]{1,5})/tcp", key) if isinstance(key, str) else None
        if m and _port(m.group(1)):
            exposed.add(int(m.group(1)))
    ports = _get(ins, "NetworkSettings", "Ports")
    for key, binds in (ports.items() if isinstance(ports, dict) else []):
        m = re.fullmatch(r"([0-9]{1,5})/tcp", key) if isinstance(key, str) else None
        if not (m and _port(m.group(1))):
            continue
        cport = int(m.group(1))
        exposed.add(cport)
        for b in (binds if isinstance(binds, list) else []):
            hp = _port(_get(b, "HostPort"))
            if hp is None:
                continue
            ip = _get(b, "HostIp")
            if ip in (None, "", "0.0.0.0", "::", "::1"):
                ip = "127.0.0.1"
            try:
                if ipaddress.ip_address(ip).version != 4:
                    continue
            except ValueError:
                continue
            published.append((ip, hp, cport))
    return sorted(exposed), published


def group_projects(infos: list, skipped: list) -> dict:
    """project -> list of inspect dicts. Containers outside Compose, or with a name that is not id-shaped,
    go to `skipped` (never echoing author text)."""
    projects: dict = {}
    for ins in infos:
        labels = _get(ins, "Config", "Labels")
        labels = labels if isinstance(labels, dict) else {}
        cid = _short(ins.get("Id"))
        proj = labels.get(PROJECT_LABEL)
        if proj is None:
            nm = ins.get("Name")
            nm = nm.lstrip("/") if isinstance(nm, str) else None
            who = f"container {nm}" if _is_id(nm) else f"container {cid}"
            skipped.append(f"{who}: not part of a Compose app, skipped")
            continue
        if not _is_project(proj):
            skipped.append(f"container {cid}: skipped: not id-shaped (its Compose project name)")
            continue
        if str(labels.get(ONEOFF_LABEL, "")).lower() == "true":
            skipped.append(f"container {cid}: a one-off `compose run` container, skipped")
            continue
        projects.setdefault(proj, []).append(ins)
    return projects


def build_services(infos: list, skipped: list) -> dict:
    services: dict = {}
    for ins in infos:
        labels = _get(ins, "Config", "Labels")
        labels = labels if isinstance(labels, dict) else {}
        name = labels.get(SERVICE_LABEL)
        cid = _short(ins.get("Id"))
        if not _is_service_id(name):
            skipped.append(f"container {cid}: skipped: not id-shaped (its Compose service name; a service id "
                           "starts with a letter, then letters, digits, _ or -, 64 characters at most)")
            continue
        s = services.get(name)
        if s is None:
            s = services[name] = Svc(name=name)
        s.containers += 1
        s.inspect.append(ins)
        raw = _get(ins, "Config", "Image")
        if s.image is None and isinstance(raw, str):
            repo = raw.split("@", 1)[0].rsplit("/", 1)[-1].split(":", 1)[0]
            s.image = repo if _is_id(repo) else None
            base = repo.lower()
            if base in DATABASE_IMAGES:
                s.kind = "database"
            elif base in TOOL_IMAGES:
                s.kind = TOOL_IMAGES[base]
        exposed, published = _ports_of(ins)
        s.exposed = sorted(set(s.exposed) | set(exposed))
        for p in published:
            if p not in s.published:
                s.published.append(p)
        hc = _get(ins, "Config", "Healthcheck")
        test = _get(hc, "Test")
        if isinstance(hc, dict) and not (isinstance(test, list) and test[:1] == ["NONE"]):
            s.has_healthcheck = True
        rp = _get(ins, "HostConfig", "RestartPolicy", "Name")
        if s.restart_policy is None and isinstance(rp, str) and _is_id(rp):
            s.restart_policy = rp
        for d in _depends(labels.get(DEPENDS_LABEL)):
            if d not in s.depends_on and d != name:
                s.depends_on.append(d)
    # a dependency must be a service that is in the file
    for s in services.values():
        s.depends_on = [d for d in s.depends_on if d in services]
    return dict(sorted(services.items()))


def probe_health(svc: Svc, fetch: Fetch) -> None:
    if svc.kind == "database":
        svc.health_note = "a database or cache does not answer HTTP; init did not poke it"
        return
    if not svc.published:
        svc.health_note = "no published port, so init could not ask it"
        return
    ports = sorted({(hp, cp, ip) for ip, hp, cp in svc.published}, key=lambda t: (t[1], t[0]))
    tried = ports[:MAX_PORTS_TRIED]
    if len(ports) > len(tried):
        svc.health_note = f"only the first {MAX_PORTS_TRIED} published ports were tried; "
    for hp, cp, ip in tried:
        for path in HEALTH_PATHS:
            r = fetch(f"http://{ip}:{hp}{path}", FETCH_TIMEOUT_S)
            if r is not None and 200 <= r[0] < 300:
                svc.health_url = f"http://{svc.name}:{cp}{path}"
                svc.health_elapsed_s = r[1]
                svc.health_note = ""
                return
    svc.health_note += "none of the 7 usual paths (/health /healthz /livez /readyz /actuator/health /status /) answered 2xx"


# ---- the Alertmanager config -------------------------------------------------------------------------
_DUR_PART = re.compile(r"([0-9]+)(ms|y|w|d|h|m|s)")
_DUR_UNIT = {"ms": 0.001, "s": 1, "m": 60, "h": 3600, "d": 86400, "w": 7 * 86400, "y": 365 * 86400}


def parse_duration_s(text: str) -> Optional[int]:
    """Prometheus-style duration (`4h`, `1h30m`, `500ms`) in whole seconds, rounded up; None when not one."""
    t = text.strip().strip("\"'")
    if not re.fullmatch(r"(?:[0-9]+(?:ms|y|w|d|h|m|s))+", t):
        return None
    total = sum(int(n) * _DUR_UNIT[u] for n, u in _DUR_PART.findall(t))
    return math.ceil(total) if total > 0 else None


def repeat_interval_s(config_text: str) -> Optional[int]:
    """The largest `repeat_interval` anywhere in an Alertmanager config (the top route and every nested route),
    in seconds. Largest, so an alert is never expired before its slowest re-notification."""
    best = None
    for line in config_text.splitlines():
        m = re.match(r"\s*(?:-\s*)?repeat_interval:\s*([^#\s][^#]*?)\s*(?:#.*)?$", line)
        if not m:
            continue
        s = parse_duration_s(m.group(1))
        if s is not None and (best is None or s > best):
            best = s
    return best


def _config_host_path(svc: Svc) -> Optional[str]:
    """Where the Alertmanager config lives on the host, from the container's bind mounts."""
    ins = svc.inspect[0] if svc.inspect else {}
    cmd = _get(ins, "Config", "Cmd")
    args = ins.get("Args")
    argv = [a for a in ((cmd if isinstance(cmd, list) else []) + (args if isinstance(args, list) else []))
            if isinstance(a, str)]
    inside = ALERTMANAGER_DEFAULT_CONFIG
    for i, a in enumerate(argv):
        if a.startswith("--config.file="):
            inside = a.split("=", 1)[1]
        elif a == "--config.file" and i + 1 < len(argv):
            inside = argv[i + 1]
    inside = posixpath.normpath(inside)
    best = None
    mounts = ins.get("Mounts")
    for m in (mounts if isinstance(mounts, list) else []):
        if not (isinstance(m, dict) and m.get("Type") == "bind"):
            continue
        dest, src = m.get("Destination"), m.get("Source")
        if not (isinstance(dest, str) and isinstance(src, str) and dest.startswith("/") and src):
            continue
        dest = posixpath.normpath(dest)
        if inside == dest:
            cand = src
        elif inside.startswith(dest.rstrip("/") + "/"):
            cand = src.rstrip("/\\") + "/" + inside[len(dest.rstrip("/")) + 1:]
        else:
            continue
        if best is None or len(dest) > best[0]:
            best = (len(dest), cand)
    return best[1] if best else None


def read_alertmanager_interval(svc: Svc, read_file: ReadFile):
    """-> (repeat_interval seconds | None, note for the summary)."""
    path = _config_host_path(svc)
    if path is None:
        return None, "the Alertmanager config is not a bind mount init can see"
    text = read_file(path)
    if text is None:
        return None, "the Alertmanager config could not be read on this host"
    s = repeat_interval_s(text)
    if s is None:
        return None, "the Alertmanager config sets no repeat_interval (its default fits the loader's default)"
    return s, ""


# ---- discovery ---------------------------------------------------------------------------------------
def discover(run: Run, fetch: Fetch, read_file: ReadFile, app: Optional[str] = None) -> Found:
    if app is not None and not _is_project(app):
        raise Refusal("--app names a Compose project: letters, digits, `_`, `.` or `-`, 63 characters at most, "
                      "starting with a letter or digit")
    skipped: list = []
    ids = []
    for row in list_containers(run):
        cid = row.get("ID")
        if isinstance(cid, str) and CONTAINER_ID_RE.fullmatch(cid):
            ids.append(cid)
    infos = inspect_containers(run, ids) if ids else []
    projects = group_projects(infos, skipped)
    listing = "".join("\n  " + s for s in skipped)
    if not projects:
        raise Refusal("no Compose app found; init for systemd comes later, or name the app with --app" + listing)
    if app is None:
        if len(projects) > 1:
            raise Refusal("several Compose apps are running; name one with --app <name>:\n"
                          + "\n".join(f"  {p}" for p in sorted(projects)))
        project = next(iter(projects))
    else:
        if app not in projects:
            raise Refusal(f"no running Compose app named {app}; found:\n"
                          + "\n".join(f"  {p}" for p in sorted(projects)))
        project = app
    services = build_services(projects[project], skipped)
    if not services:
        raise Refusal("the Compose app has no service whose name is id-shaped; nothing to write"
                      + "".join("\n  " + s for s in skipped))
    for s in services.values():
        probe_health(s, fetch)
    found = Found(project=project, services=services, skipped=skipped)
    counts: dict = {}
    for s in services.values():
        if s.kind in ("alertmanager", "grafana", "uptime_kuma"):
            short = {"alertmanager": "am", "grafana": "grafana", "uptime_kuma": "kuma"}[s.kind]
            n = counts[s.kind] = counts.get(s.kind, 0) + 1
            sid = short if n == 1 else f"{short}{n}"
            found.alert_tools.append((s, sid, f"CLOCKBOT_{sid.upper()}_TOKEN"))
        elif s.kind == "prometheus":
            if found.prometheus is None:
                found.prometheus = s
            else:
                found.extra_prometheus.append(s)
    for s, sid, _env in found.alert_tools:
        if s.kind == "alertmanager" and sid == "am":     # the first Alertmanager's config sets the expiry
            found.repeat_interval_s, found.am_note = read_alertmanager_interval(s, read_file)
    return found


# ---- the draft ---------------------------------------------------------------------------------------
def q(value: str) -> str:
    """A YAML double-quoted scalar."""
    return json.dumps(value, ensure_ascii=True)


def resolve_after(found: Found):
    """-> (seconds | None, clamp note). Contract z16: repeat_interval + 900 s, or None to leave the key out."""
    if found.repeat_interval_s is None:
        return None, ""
    v = found.repeat_interval_s + RESOLVE_PAD_S
    if v > RESOLVE_MAX_S:
        return RESOLVE_MAX_S, (f"repeat_interval + {RESOLVE_PAD_S} s is {v} s, over the file's limit of "
                               f"{RESOLVE_MAX_S} s, so {RESOLVE_MAX_S} is written")
    return v, ""


def _container_port(s: Svc) -> Optional[int]:
    default = TOOL_DEFAULT_PORT.get(s.kind or "")
    if default in s.exposed:
        return default
    return s.exposed[0] if s.exposed else None


def render(found: Found) -> str:
    L: list = []
    add = L.append
    add("# clockbot.yaml: a first draft written by `python tools/setup.py init`, from the running containers.")
    add("# init only read. A line starting with # is something it could not read: you decide it.")
    add("# Every action is written in watch mode (Clockbot looks and pages; it changes nothing).")
    add("version: 1")
    add("app:")
    add(f"  name: {q(found.project)}")
    add("  # You write the description. It is shown to the model: say what the app is for, 300 characters at most.")
    add('  description: ""')
    add("services:")
    for s in found.services.values():
        add(f"  {q(s.name)}:")
        facts = []
        if s.image:
            facts.append(f"image {s.image}")
        if s.exposed:
            facts.append("ports " + ", ".join(str(p) for p in s.exposed))
        if s.restart_policy:
            facts.append(f"restart policy {s.restart_policy}")
        if s.has_healthcheck:
            facts.append("has a Docker healthcheck")
        if facts:
            add("    # found: " + "; ".join(facts))
        add(f"    platform: {{kind: \"docker\", project: {q(found.project)}, service: {q(s.name)}}}")
        if s.health_url:
            add(f"    health: {q(s.health_url)}")
        elif s.kind == "database":
            tcp = f"tcp://{s.name}:{s.exposed[0]}" if s.exposed else f"tcp://{s.name}:<port>"
            add(f"    # health: {q(tcp)}   # <- a database does not answer HTTP; write a tcp:// address "
                "if you want it probed, then remove the #")
        else:
            why = s.health_note or "no health URL found"
            port = str(s.exposed[0]) if s.exposed else "<port>"
            add(f"    # health: {q('http://' + s.name + ':' + port + '/<path>')}   # <- not found: {why}. "
                "Write the in-network URL, then remove the #.")
        if s.depends_on:
            add("    depends_on: [" + ", ".join(q(d) for d in s.depends_on) + "]")
        if s.kind == "database":
            add("    # Looks like a database or cache (from its image name): Clockbot will only watch it. "
                "Change this if it is wrong.")
            add("    stateful: true")
        else:
            add("    # stateless: true   <- only you can say this; until then restart stops at ask")
        add('    logs: "docker"')
    withhealth = [s for s in found.services.values() if s.health_url]
    if withhealth:
        add("impact:     # \"customers are fine\" when these hold; a missing value is unknown, never fine")
        for s in withhealth:
            add(f"  - {{reading: {q(s.name + '.up')}, op: \"==\", value: 1}}")
    else:
        add("# impact: no service has a health URL yet. Once one has, add a line like")
        add("#   - {reading: \"<service>.up\", op: \"==\", value: 1}")
    if found.prometheus is not None:
        p = found.prometheus
        port = _container_port(p)
        if port is not None:
            add("prometheus:")
            add(f"  url: {q(f'http://{p.name}:{port}')}")
            for x in found.extra_prometheus:
                add(f"  # another Prometheus is also running (service {x.name}); init used {p.name}")
        else:
            add(f"# prometheus: {{url: \"http://{p.name}:<port>\"}}   # <- Prometheus found as service {p.name}, "
                "but no port is known; write it")
    add("alerts:")
    add("  sources:")
    add('    - {id: "builtin", kind: "builtin", rules: "on"}')
    secs, _ = resolve_after(found)
    for s, sid, env in found.alert_tools:
        label = s.kind.replace("_", " ")
        add(f"    # {label} found as service {s.name}. To receive its alerts: remove the # on the next line, "
            "set the env var to a secret you choose, and paste the snippet init printed into its settings.")
        if s.kind == "alertmanager":
            extra = f", resolve_after_s: {secs}" if (secs is not None and sid == "am") else ""
            add(f"    # - {{id: {q(sid)}, kind: \"alertmanager\", secret_env: {q(env)}, "
                f"service_label: \"service\"{extra}}}   # <- service_label: the label your alert rules use "
                "for the service name")
        elif s.kind == "grafana":
            add(f"    # - {{id: {q(sid)}, kind: \"grafana\", secret_env: {q(env)}, auth: \"bearer\"}}   "
                "# <- auth: bearer, or signature if you set a signing key in Grafana; service_label defaults to service")
        else:
            add(f"    # - {{id: {q(sid)}, kind: \"uptime_kuma\", secret_env: {q(env)}}}")
    actions: list = []
    for s in found.services.values():
        if s.kind == "database":
            continue
        aid = f"restart_{s.name}"
        if len(aid) > ACTION_ID_MAX:
            found.skipped.append(f"service {s.name}: no restart action: skipped: its action id would be over "
                                 f"{ACTION_ID_MAX} characters")
            continue
        actions.append(f"  # restart stops at ask until service {s.name} says stateless: true "
                       "(the commented line above)")
        actions.append(f"  {q(aid)}: {{verb: \"restart\", targets: [{q(s.name)}], mode: \"watch\", budget: \"2/h\"}}")
    if actions:
        add("actions:")
        L.extend(actions)
    else:
        add("actions: {}   # no service here may be restarted by a draft; add actions by hand")
    add("page:")
    add('  kind: "file"')
    add('  path: "/data/pages-sent.jsonl"')
    add("# page: {kind: \"ntfy\", url_env: \"NTFY_URL\"}        # <- to be paged on your phone: "
        "the env var holds your ntfy topic URL")
    add("# page: {kind: \"slack\", url_env: \"SLACK_WEBHOOK_URL\"}   # <- to be paged in Slack: "
        "the env var holds the webhook URL")
    return "\n".join(L) + "\n"


# ---- the summary the owner reads ---------------------------------------------------------------------
def snippets(found: Found) -> list:
    out: list = []
    for s, sid, env in found.alert_tools:
        url = f"http://<ops API host>:<port>/v1/alerts/in/{sid}"
        if s.kind == "alertmanager":
            out += [
                f"Paste into Alertmanager's config (service {s.name}), then reload it. Put the same secret in the "
                f"file it names and in the env var {env} the ops API reads:",
                "  receivers:",
                '    - name: "clockbot"',
                "      webhook_configs:",
                f'        - url: "{url}"',
                "          send_resolved: true",
                "          http_config:",
                "            authorization:",
                "              type: Bearer",
                '              credentials_file: "/etc/alertmanager/clockbot-token"',
                "  route:",
                "    routes:",
                '      - receiver: "clockbot"',
                "        continue: true",
            ]
        elif s.kind == "grafana":
            out += [
                f"In Grafana (service {s.name}): Alerting, Contact points, add a Webhook contact point:",
                f"  URL: {url}",
                f"  Authorization header: scheme Bearer, credentials = the secret in the env var {env}",
                "  then route your alert rules to it in a notification policy.",
            ]
        else:
            out += [
                f"In Uptime Kuma (service {s.name}): Settings, Notifications, set up a Webhook notification:",
                f"  Post URL: {url}",
                "  Request body: the JSON preset",
                f'  Additional headers: {{"Authorization": "Bearer <the secret in the env var {env}>"}}',
                "  and turn it on for the monitors you want paged.",
            ]
        out.append("")
    return out


def summary(found: Found, out_path: str, wrote: str, note: str = "") -> list:
    L: list = [f"Found Compose app {found.project}: {len(found.services)} service(s)."]
    for s in found.services.values():
        bits = [f"image {s.image}"] if s.image else []
        bits.append("ports " + (", ".join(str(p) for p in s.exposed) if s.exposed else "none exposed"))
        if s.published:
            bits.append("published " + ", ".join(sorted({str(hp) for _ip, hp, _cp in s.published}, key=int)))
        if s.kind == "database":
            bits.append("looks like a database or cache: watched only, no action")
        elif s.kind:
            bits.append(f"looks like {s.kind.replace('_', ' ')}")
        if s.health_url:
            took = f" ({s.health_elapsed_s * 1000:.0f} ms)" if s.health_elapsed_s is not None else ""
            bits.append(f"health {s.health_url}{took}")
        else:
            bits.append("health: not found")
        if s.has_healthcheck:
            bits.append("Docker healthcheck: yes")
        if s.restart_policy:
            bits.append(f"restart policy {s.restart_policy}")
        L.append(f"  {s.name}: " + "; ".join(bits))
    if found.skipped:
        L.append("Skipped:")
        L += [f"  {x}" for x in found.skipped]
    L.append("")
    L.append("You decide these (each is a commented line, or an empty value, in the file):")
    n = 1
    L.append(f"  {n}. app.description: write what the app is for (shown to the model, 300 characters at most)")
    restartable = [s.name for s in found.services.values() if s.kind != "database"]
    if restartable:
        n += 1
        L.append(f"  {n}. services.<name>.stateless, for {', '.join(restartable)}: only you can say a service is safe "
                 "to restart without losing data; until then its restart action stops at ask")
    for s in found.services.values():
        if not s.health_url:
            n += 1
            L.append(f"  {n}. services.{s.name}.health: not found ({s.health_note or 'no health URL found'}); "
                     "write the URL the ops API would use on the app's network")
    for s, sid, env in found.alert_tools:
        n += 1
        L.append(f"  {n}. alerts.sources: {s.kind.replace('_', ' ')} (service {s.name}) is a commented entry; "
                 f"remove the # and set {env} to switch it on")
        if s.kind == "alertmanager" and sid == "am":
            secs, clamp = resolve_after(found)
            if secs is not None:
                L.append(f"     resolve_after_s is {secs} (its repeat_interval + {RESOLVE_PAD_S} s)"
                         + (f"; {clamp}" if clamp else ""))
            else:
                L.append(f"     resolve_after_s is left out: {found.am_note or 'no repeat_interval found'}")
    n += 1
    L.append(f"  {n}. page: a file page is written; to be paged on your phone or in Slack, uncomment ntfy or slack")
    L.append("")
    L += snippets(found)
    L.append(wrote)
    if note:
        L.append(note)
    L.append("Next: python tools/setup.py check   (the check command arrives in a later build; until then "
             f"`python -m clockbot.profile {out_path}` proves the file loads)")
    return L


# ---- the command -------------------------------------------------------------------------------------
def main(argv: list, run: Run = default_run, fetch: Fetch = default_fetch, read_file: ReadFile = default_read_file,
         say: Callable[[str], None] = print) -> int:
    ap = argparse.ArgumentParser(prog="setup.py init", description="Draft clockbot.yaml from a running Docker "
                                 "Compose app. Reads only; changes nothing.")
    ap.add_argument("--app", help="the Compose project name (needed when several are running)")
    ap.add_argument("--out", default="clockbot.yaml", help="where to write the draft (default ./clockbot.yaml)")
    ap.add_argument("--force", action="store_true", help="overwrite --out if it exists")
    try:
        args = ap.parse_args(argv)
    except SystemExit as e:
        return int(e.code) if isinstance(e.code, int) else 2
    try:
        found = discover(run, fetch, read_file, args.app)
        text = render(found)
    except Refusal as e:
        say(f"init: {e}")
        return 2
    out = Path(args.out)
    target, note = out, ""
    if out.exists() and not args.force:
        target = out.with_name(out.name + ".new")
        note = (f"{out} already exists and was left alone; the draft is in {target} "
                "(use --force to overwrite the existing file).")
    try:
        replaced = target.exists()
        target.write_text(text, encoding="utf-8", newline="\n")
    except OSError as e:
        say(f"init: could not write {target}: {e.strerror or 'error'}")
        return 2
    wrote = f"Wrote {target}" + (" (replacing the earlier file of that name)." if replaced else ".")
    for line in summary(found, str(target), wrote, note):
        say(line)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
