"""`init` for Docker apps: read the running containers, write a first draft of the setup file.

STANDARD LIBRARY ONLY: the host may have a bare Python 3.10+ without Clockbot's own packages.

`init` only reads. It never changes the app, never registers anything in the owner's tools, never starts or
runs anything inside a container. It copies identifiers only (project, service and image names, port numbers,
each matching `^[A-Za-z0-9_.-]{1,63}$`, and a plain path from its own healthcheck command or a same-host redirect,
when it answered 2xx); a label value, an env value, a command line or any other text an image
author wrote never reaches the file or the summary. It never writes the words only a human may write
(`stateless`, `rollback_safe`, `reversible`, `undo`) and never writes `mode: ask`. Every restart is written in
`mode: "watch"`. Two kinds of line get `mode: "auto"`: each service's `start` action, which runs only after a crash
(see `start_lines`), and a log folder's `compress_logs` line, which is a comment until the owner allows writes to the
folder (the verb's own ceiling is auto and the driver keeps the content). Whatever it cannot read from the app stays a
commented-out line that names what the human must decide.

Three injectable seams keep it testable without Docker or a network:
    run(argv) -> (exit_code, stdout)                          runs one command, no shell
    fetch(url, timeout_s) -> (status, elapsed_s) | None       one HTTP GET, no redirects, no body read
    read_file(path) -> str | None                             reads one small host file (the Alertmanager config)
"""
from __future__ import annotations

import argparse
import gzip
import http.client
import ipaddress
import json
import math
import os
import posixpath
import stat
import re
import shutil
import socket
import ssl
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from html.parser import HTMLParser
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import urlsplit

from clockbot.secretshape import secret_rule     # the loader's own rule, from its one home (standard library only)
from clockbot.setup import unwatched              # the Not watched list at the end of init's summary (stdlib only)

ID_RE = re.compile(r"[A-Za-z0-9_.-]{1,63}")
# The setup file's own limits are tighter than the shared identifier shape. A platform project or service name
# starts with a letter or digit. The file's service id (the key under `services:`) starts with a letter and has no
# dot (a reading id splits on the dot), so a Compose name like `api.v2` or `1web` is kept under a derived id.
NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,62}")
SERVICE_ID_RE = re.compile(r"[A-Za-z][A-Za-z0-9_-]{0,63}")
CONTAINER_ID_RE = re.compile(r"[0-9a-f]{12,64}")
PORT_RE = re.compile(r"[0-9]{1,5}")

HEALTH_PATHS = ("/health", "/healthz", "/livez", "/readyz", "/actuator/health", "/status", "/")
FETCH_TIMEOUT_S = 2.0
START_S_DEFAULT = 120        # the setup file's own default for a service's `start_s` (schema.py)
START_S_MAX = 600            # the setup file's limit for `start_s`
HEADER_MAX_BYTES = 8192      # the status line and header block a fetch reads (never a body)
RUN_TIMEOUT_S = 20
MAX_PORTS_TRIED = 6          # container ports asked per service (7 paths each)
REACH_TIMEOUT_S = 0.4        # one quick TCP connect per container IP before its ports are asked
MAX_NETS_TRIED = 3           # container IPs (one per network) connected to per service
PROBE_BUDGET_S = 60         # the whole health-probing phase; services not reached are listed as not asked
AM_DEFAULT_REPEAT_S = 14400  # Alertmanager's own repeat_interval default (4 h), inherited by routes that set none
MAX_CONFIG_BYTES = 256 * 1024
INSPECT_CHUNK = 50
ACTION_ID_MAX = 64           # the setup file's limit on an action id
RESOLVE_MAX_S = 86400        # the setup file's limit on resolve_after_s
RESOLVE_PAD_S = 900          # contract amendment z16: repeat_interval + 900 s

PROJECT_LABEL = "com.docker.compose.project"
SERVICE_LABEL = "com.docker.compose.service"
DEPENDS_LABEL = "com.docker.compose.depends_on"
ONEOFF_LABEL = "com.docker.compose.oneoff"

# Databases, caches and queues: an image counts when any `/`, `-`, `_` or `.` separated word of its repository path
# (registry host and tag left out) is one of these, or when it exposes one of the well-known store ports. Both
# lean to the safe side: a false positive only costs a restart action and an HTTP probe.
DATABASE_WORDS = frozenset({
    "postgres", "postgresql", "postgis", "timescale", "timescaledb", "pgvector", "mysql", "percona", "mariadb",
    "mssql", "mongo", "mongodb", "redis", "keydb", "dragonfly", "dragonflydb", "valkey", "memcache", "memcached",
    "rabbitmq", "kafka", "elasticsearch", "opensearch", "clickhouse", "cassandra", "scylla", "scylladb",
    "cockroach", "cockroachdb", "etcd", "zookeeper", "neo4j", "couchdb", "influxdb", "minio", "nats",
})
DATABASE_PORTS = (5432, 3306, 1433, 27017, 6379, 11211, 5672, 9092, 9200, 9042, 2379, 2181, 26257, 7687, 5984,
                  8086, 4222)
# Known tools, matched on the image's repository name (last path segment, no registry, no tag).
TOOL_IMAGES = {
    "prometheus": "prometheus",
    "alertmanager": "alertmanager",
    "grafana": "grafana", "grafana-oss": "grafana",
    "uptime-kuma": "uptime_kuma",
}
# A clustered or replicated store (G10): starting one member on its own can split or corrupt the cluster, so it gets no
# `start` action. A word of the image's repository path or of the service's name counts; the words under CLUSTER_QUALIFIERS
# count only on a service already read as a database (`redis-cluster`, `mongo-replica-1`, `redis-sentinel`).
CLUSTER_WORDS = frozenset({"patroni", "spilo", "repmgr", "galera", "cockroach", "cockroachdb", "cassandra", "scylla",
                           "scylladb", "etcd", "consul", "zookeeper"})
CLUSTER_QUALIFIERS = frozenset({"sentinel", "cluster", "replica", "replicas", "replicaset", "replset", "standby", "secondary"})
START_NOTE = ("starts it only after a crash or OOM kill; a clean stop (yours, a backup's) pages you instead")
TOOL_DEFAULT_PORT = {"prometheus": 9090, "alertmanager": 9093, "grafana": 3000, "uptime_kuma": 3001}
ALERTMANAGER_DEFAULT_CONFIG = "/etc/alertmanager/alertmanager.yml"
WEB_FRONT_WORDS = frozenset({"nginx", "apache2", "httpd", "caddy", "haproxy", "traefik", "envoy", "varnish"})
DEFAULT_PAGE_MARKERS = (
    "Welcome to nginx",
    "Apache2 Ubuntu Default Page",
    "Apache2 Debian Default Page",
    "It works!",
    "Test Page for the Apache",
    "Caddy works",
    "Congratulations! Your new site is live",
    "IIS Windows Server",
)
SAME_APP_JACCARD_MIN = 0.5
SAME_APP_MIN_WORDS = 20                      # the word rule needs this many words in the two pages together
SAME_APP_TITLE_JACCARD_MIN = 0.2             # equal non-generic titles accept from this overlap up
GENERIC_TITLES = frozenset((
    "sign in", "sign-in", "log in", "login", "home", "dashboard", "react app", "vite app", "loading",
    "welcome", "index", "app", "ok", "untitled",
))
PAGE_BODY_MAX_BYTES = 64 * 1024
DEFAULT_PAGE_HEAD_BYTES = 4 * 1024
MAX_FRONT_CANDIDATES = 3
DISK_AUTO_ON_MAX_RATIO = 0.8

Run = Callable[[list], tuple]
Fetch = Callable[[str, float], Optional[tuple]]
Reach = Callable[[str, int, float], bool]
ReadFile = Callable[[str], Optional[str]]


class Refusal(Exception):
    """A loud stop: the message names what was missing or over a limit. Exit code 2."""


class NoApp(Refusal):
    """Docker cannot be asked, or it holds no Compose app to read. A Docker install stops here (exit 2); a host install
    does not need Docker, so it writes a skeleton instead. `str(e)` is the Docker install's full refusal; `short` is the
    plain reason a host install prints (it must never say "init for systemd comes later")."""

    def __init__(self, message: str, short: str):
        super().__init__(message)
        self.short = short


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


class Answer(tuple):
    """What a fetch answers: `(status, elapsed_s)`, so a caller that unpacks two values still works, and `.location`, the
    `Location` header a 3xx answer carried (None when it carried none, or the fake gave none)."""

    def __new__(cls, pair, location=None):
        self = super().__new__(cls, pair)
        self.location = location
        return self


def location_of(answer) -> Optional[str]:
    """The `Location` of a fetch answer: the attribute of an `Answer`, or the third item of a plain 3-tuple."""
    loc = getattr(answer, "location", None)
    if loc is None and isinstance(answer, tuple) and len(answer) > 2:
        loc = answer[2]
    return loc if isinstance(loc, str) else None


def answer_from(buf: bytes, t0: float) -> Optional[Answer]:
    """The status line and the `Location` header of the bytes a fetch read (the first line, then the header block), as
    an `Answer`; None when the first line is not an HTTP/1.x status. Every real fetch uses it (IPv4 here, IPv6 in
    init_host), so both read a redirect the same way."""
    head = buf.split(b"\r\n", 1)
    sm = re.fullmatch(rb"HTTP/1\.[01] ([0-9]{3})(?: [^\r\n]*)?", head[0])
    if not sm:
        return None
    location = None
    for line in (head[1].split(b"\r\n") if len(head) == 2 else []):
        name, _, value = line.partition(b":")
        if name.strip().lower() == b"location":
            location = value.strip()[:1024].decode("latin-1")
            break
    return Answer((int(sm.group(1)), time.monotonic() - t0), location)


def default_fetch(url: str, timeout_s: float):
    """One GET with ONE deadline for the whole exchange (connect, send, the status line and the header block). No
    redirect is followed and no body is read: it takes the status code from the first line and, when the header block
    arrives within the deadline (8 KB at most), the `Location` header. -> Answer((status, elapsed_s), location) or None."""
    m = re.fullmatch(r"http://([0-9.]+):([0-9]{1,5})(/[A-Za-z0-9_./-]*)", url)
    if not m:
        return None
    host, port, path = m.group(1), int(m.group(2)), m.group(3)
    t0 = time.monotonic()
    deadline = t0 + timeout_s
    buf = b""
    try:
        with socket.create_connection((host, port), timeout=timeout_s) as sock:
            sock.settimeout(max(deadline - time.monotonic(), 0.001))
            sock.sendall(f"GET {path} HTTP/1.1\r\nHost: {host}:{port}\r\nUser-Agent: clockbot-init\r\n"
                         "Connection: close\r\n\r\n".encode("ascii"))
            while b"\r\n\r\n" not in buf and len(buf) < HEADER_MAX_BYTES:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                sock.settimeout(remaining)
                try:
                    chunk = sock.recv(HEADER_MAX_BYTES - len(buf))
                except socket.timeout:
                    break
                if not chunk:
                    break
                buf += chunk
    except OSError:
        return None
    return answer_from(buf, t0)


def default_reach(ip: str, port: int, timeout_s: float) -> bool:
    """One TCP connect, nothing sent. True when the address answered at all: the connection opened, or the port said
    no (refused: the network is reachable, nothing listens there). False on a timeout or no route (Docker Desktop, a
    network marked `internal: true`)."""
    try:
        with socket.create_connection((ip, port), timeout=timeout_s):
            return True
    except ConnectionRefusedError:
        return True
    except OSError:
        return False


def default_read_file(path: str) -> Optional[str]:
    try:
        with open(path, "rb") as f:
            data = f.read(MAX_CONFIG_BYTES + 1)
    except OSError:
        return None
    if len(data) > MAX_CONFIG_BYTES:
        return None
    return data.decode("utf-8", errors="replace")


def default_list_dir(path: str) -> list:
    try:
        with os.scandir(path) as it:
            return sorted(e.name for e in it if e.is_file())
    except OSError:
        return []


def default_disk_usage(path: str):
    """Read disk usage for an existing, readable directory; None when missing or unreadable by the setup user."""
    try:
        if not os.path.isdir(path) or not os.access(path, os.R_OK):
            return None
        return shutil.disk_usage(path)
    except OSError:
        return None


# ---- what was found ----------------------------------------------------------------------------------
@dataclass
class Svc:
    name: str                              # the Compose service name (an identifier, copied as read)
    fid: str = ""                          # the id under `services:` in the file (name, or a derived one)
    running: bool = False
    image_raw: str = ""                    # used to classify; never printed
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
    path_notes: list = field(default_factory=list)    # what the usual health paths answered that is not 2xx (init's own words)
    start_period_s: Optional[float] = None            # the largest Docker healthcheck StartPeriod of its containers, seconds
    dropped_deps: list = field(default_factory=list)  # Compose depends_on targets that have no health line (file ids)
    containers: int = 0
    inspect: list = field(default_factory=list)       # raw inspect dicts, used for the Alertmanager config only
    log_mounts: list = field(default_factory=list)    # host paths of its bind mounts that look like log folders
    net_ips: list = field(default_factory=list)       # its IPv4 address on each user-defined network (`docker inspect`)
    hc_paths: dict = field(default_factory=dict)      # container port -> the path its own Docker healthcheck asks on localhost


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
    am_used_default: bool = False
    networks: list = field(default_factory=list)      # the app's Compose network names (safe to print)
    am_guessed: bool = False                          # config unreadable: the 4 h default is written, not read
    notes: list = field(default_factory=list)         # renamed services, probing limits
    restartable: list = field(default_factory=list)   # services that get a restart action
    startable: list = field(default_factory=list)     # services that get a start action (every service but a clustered store)
    clustered: list = field(default_factory=list)     # services read as a clustered or replicated store: no start action
    memory: list = field(default_factory=list)        # one line per service: its memory ratio now (read_memory)
    front: Optional["Front"] = None                   # the owner's --front-door (or host-verified front) and what asking it gave
    front_note: str = ""                              # note written in the drafted file about the front-door check
    front_outcome: str = ""                           # one-line front-door summary when auto-probed
    front_check_note: str = ""                        # extra summary line when --front-door fails same-app check
    disk_ratios: dict = field(default_factory=dict)     # path -> float | None (host installs only)


def _is_id(v) -> bool:
    return isinstance(v, str) and ID_RE.fullmatch(v) is not None


PROJECT_FIX = ("The Compose project name comes from `name:` in the compose file, the folder name, "
               "`COMPOSE_PROJECT_NAME` or `docker compose -p <name>`: run the app under another name there, "
               "then run init again.")


_HOST_LABEL = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9_-]*[A-Za-z0-9])?")
_NUMERIC_LABEL = re.compile(r"[0-9]+|0[xX][0-9A-Fa-f]*")      # inet_aton reads these as parts of an IPv4 address


def usable_host(name: str) -> bool:
    """Can this Compose service name be the host in a URL? Every dot-separated label starts and ends with a letter
    or digit (letters, digits, `_` and `-` between), and the name does not read as an IPv4 address: a name whose
    labels are all decimal or `0x` hex numbers (`9`, `1.2`, `0x7f`) resolves as one."""
    labels = name.split(".")
    return all(_HOST_LABEL.fullmatch(lb) for lb in labels) and not all(_NUMERIC_LABEL.fullmatch(lb) for lb in labels)


def _is_name(v) -> bool:
    return isinstance(v, str) and NAME_RE.fullmatch(v) is not None


def assign_file_ids(names: list) -> dict:
    """Compose name -> id under `services:` (None when no legal id exists). A name that is already a legal id
    keeps it; `api.v2` becomes `api_v2`, `1web` becomes `s_1web`; a clash gets `_2`, `_3` ..."""
    out: dict = {}
    taken: set = set()
    for n in names:
        if SERVICE_ID_RE.fullmatch(n):
            out[n] = n
            taken.add(n)
    for n in names:
        if n in out:
            continue
        base = n.replace(".", "_")
        if not base[0].isalpha():
            base = "s_" + base
        cand, i = base, 1
        while cand in taken and i < 1000:
            i += 1
            cand = f"{base}_{i}"
        if SERVICE_ID_RE.fullmatch(cand) and cand not in taken:
            out[n] = cand
            taken.add(cand)
        else:
            out[n] = None
    return out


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


def _repo_words(raw: str) -> list:
    """The words of an image's repository path: `mcr.microsoft.com/mssql/server:2022` -> mssql, server."""
    parts = raw.split("@", 1)[0].split("/")
    if len(parts) > 1 and ("." in parts[0] or ":" in parts[0] or parts[0] == "localhost"):
        parts = parts[1:]
    parts[-1] = parts[-1].split(":", 1)[0]
    return [w for w in re.split(r"[/_.\-]+", "/".join(parts).lower()) if w]


def classify(raw: str, exposed: list) -> Optional[str]:
    """database | prometheus | alertmanager | grafana | uptime_kuma | None."""
    last = raw.split("@", 1)[0].rsplit("/", 1)[-1].split(":", 1)[0].lower()
    if last in TOOL_IMAGES:
        return TOOL_IMAGES[last]
    words = _repo_words(raw)
    if "exporter" in words:          # a metrics exporter for a database is a small web service, not the store
        return None
    if set(words) & DATABASE_WORDS or set(exposed) & set(DATABASE_PORTS):
        return "database"
    return None


def is_clustered(name: str, image_raw: str, kind: Optional[str]) -> bool:
    """G10: the image's repository words or the service name carry a cluster word (patroni, galera, cockroach, cassandra,
    etcd, consul, zookeeper ...), or a database's carry a qualifier (sentinel, cluster, replica ...)."""
    words = set(_repo_words(image_raw)) if image_raw else set()
    words |= {w for w in re.split(r"[/_.\-]+", name.lower()) if w}
    return bool(words & CLUSTER_WORDS) or (kind == "database" and bool(words & CLUSTER_QUALIFIERS))


def preferred_store_port(s) -> Optional[int]:
    """The port to suggest for a tcp:// check: a well-known store port when exposed, else the lowest exposed."""
    known = [p for p in s.exposed if p in DATABASE_PORTS]
    if known:
        return known[0]
    return s.exposed[0] if s.exposed else None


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


def list_containers(run: Run, app: Optional[str] = None) -> list:
    """`docker ps -a`; with `app`, only that Compose project's containers (so init never lists or inspects the rest of
    the host). `app` was checked by `discover` (`_is_project`) and goes in as one argument, never through a shell."""
    argv = ["docker", "ps", "-a"]
    if app is not None:
        argv += ["--filter", f"label={PROJECT_LABEL}={app}"]
    code, out = run(argv + ["--format", "{{json .}}"])
    if code != 0:
        raise NoApp(f"could not run `docker ps` (exit {code}); is Docker installed, running, and "
                    "is this user allowed to use it?", f"`docker ps` could not run (exit {code})")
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


MEM_PERC_RE = re.compile(r"([0-9]{1,3}(?:\.[0-9]{1,4})?)%")


def _mib(n: int) -> str:
    return f"{n / 1048576:.0f} MiB" if n < 10 * 1073741824 else f"{n / 1073741824:.1f} GiB"


def read_memory(run: Run, found: "Found") -> list:
    """Each service's memory ratio now, the way the Docker driver reads `memory_ratio`: memory in use (page cache left
    out, as `docker stats` shows it) over the container's own limit. A container with no limit is read by the driver
    against the host's total memory (`clockbot/drivers/docker.py` `_memory_ratio`, `memory_ratio_of: "host"`), and its
    line says so. One read-only `docker stats --no-stream` for the running containers that have a limit; a stats call
    that fails leaves the ratio unread, never a guess."""
    limits: dict = {}                       # container id -> (service, limit bytes)
    lines: list = []
    for s in found.services.values():
        limited = []
        for ins in s.inspect:
            lim = _get(ins, "HostConfig", "Memory")
            cid = ins.get("Id")
            running = _get(ins, "State", "Running") is True
            if running and isinstance(lim, int) and lim > 0 and isinstance(cid, str) and CONTAINER_ID_RE.fullmatch(cid):
                limited.append((cid, lim))
        if not s.running:
            lines.append((s, "not running: memory not read"))
        elif not limited:
            lines.append((s, "no memory limit set, so Clockbot reads its memory_ratio against the host's memory: it "
                             "stays small unless the container is eating the host (give it mem_limit, or "
                             "deploy.resources.limits.memory, in its compose file for a ratio of its own limit)"))
        else:
            for cid, lim in limited:
                limits[cid] = (s, lim)
    perc: dict = {}
    if limits:
        code, out = run(["docker", "stats", "--no-stream", "--format", "{{.ID}} {{.MemPerc}}", *[c[:12] for c in limits]])
        for line in (out.splitlines() if code == 0 else []):
            parts = line.split()
            m = MEM_PERC_RE.fullmatch(parts[1]) if len(parts) == 2 else None
            if m and CONTAINER_ID_RE.fullmatch(parts[0]):
                perc[parts[0][:12]] = float(m.group(1)) / 100
    by_svc: dict = {}
    for cid, (s, lim) in limits.items():
        by_svc.setdefault(s.name, (s, []))[1].append((perc.get(cid[:12]), lim))
    for s, rows in by_svc.values():
        words = [f"{r:.2f} of its {_mib(lim)} limit" if r is not None else f"not read (docker stats gave no answer; "
                 f"limit {_mib(lim)})" for r, lim in rows]
        lines.append((s, "memory_ratio now " + "; ".join(words)))
    order = list(found.services)
    return [f"  {s.name}: {text}" for s, text in sorted(lines, key=lambda x: order.index(x[0].name))]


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
        if _is_name(n) and n not in names:
            names.append(n)
    return names


def filter_depends_on(raw_deps: dict, has_health) -> dict:
    """Keep only drafted targets that have a health URL, deduplicated, and never propose a cycle."""
    drafted = set(raw_deps)
    healthy = set(has_health)
    out: dict = {sid: [] for sid in raw_deps}

    def reaches(src: str, goal: str) -> bool:
        seen, stack = set(), [src]
        while stack:
            cur = stack.pop()
            if cur == goal:
                return True
            if cur in seen:
                continue
            seen.add(cur)
            stack.extend(out.get(cur, ()))
        return False

    for sid, deps in raw_deps.items():
        for d in deps:
            if d == sid or d not in drafted or d not in healthy or d in out[sid]:
                continue
            if reaches(d, sid):
                continue
            out[sid].append(d)
    return out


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


def _network_ips(ins: dict) -> list:
    """The container's IPv4 address on each user-defined network (never the default `bridge`, `host` or `none`),
    in network-name order."""
    nets = _get(ins, "NetworkSettings", "Networks")
    out: list = []
    for name, n in sorted(nets.items(), key=lambda kv: str(kv[0])) if isinstance(nets, dict) else []:
        if name in ("bridge", "host", "none"):
            continue
        ip = _get(n, "IPAddress")
        if not isinstance(ip, str) or not ip:
            continue
        try:
            if ipaddress.ip_address(ip).version != 4:
                continue
        except ValueError:
            continue
        if ip not in out:
            out.append(ip)
    return out


HC_URL_RE = re.compile(r"http://(?:localhost|127\.0\.0\.1):([0-9]{1,5})(/[A-Za-z0-9_./-]*)(?![A-Za-z0-9_./?&=%#-])")


def _healthcheck_paths(test) -> dict:
    """container port -> path, from a Docker healthcheck command that asks `http://localhost:<port><path>` (or
    127.0.0.1). Only a plain path init may copy; the first URL per port wins."""
    if isinstance(test, str):
        text = test
    elif isinstance(test, list) and all(isinstance(t, str) for t in test):
        text = " ".join(test)
    else:
        return {}
    out: dict = {}
    for m in HC_URL_RE.finditer(text):
        cp, path = _port(m.group(1)), m.group(2)
        if cp is None or ".." in path or "//" in path or secret_rule(path) or cp in out:
            continue
        out[cp] = path
    return out


def group_projects(infos: list, skipped: list, refused: Optional[list] = None) -> dict:
    """project -> list of inspect dicts. Containers outside Compose, or with a name that is not id-shaped,
    go to `skipped` (never echoing author text). A project counts when at least one of its containers runs; its
    stopped ones are kept so a crashed service stays in the draft."""
    projects: dict = {}
    for ins in infos:
        labels = _get(ins, "Config", "Labels")
        labels = labels if isinstance(labels, dict) else {}
        cid = _short(ins.get("Id"))
        running = _get(ins, "State", "Running") is True
        proj = labels.get(PROJECT_LABEL)
        if proj is None:
            if running:
                nm = ins.get("Name")
                nm = nm.lstrip("/") if isinstance(nm, str) else None
                who = f"container {nm}" if _is_id(nm) else f"container {cid}"
                skipped.append(f"{who}: not part of a Compose app, skipped")
            continue
        if not _is_project(proj):
            skipped.append(f"container {cid}: skipped: not id-shaped (its Compose project name)")
            continue
        why = secret_rule(proj)
        if why:
            line = (f"container {cid}: skipped: its Compose project name looks like a secret to the setup file "
                    f"({why})")
            skipped.append(line + "; " + PROJECT_FIX)
            if refused is not None:
                refused.append((cid, why))
            continue
        if str(labels.get(ONEOFF_LABEL, "")).lower() == "true":
            skipped.append(f"container {cid}: a one-off `compose run` container, skipped")
            continue
        projects.setdefault(proj, []).append(ins)
    return {p: cs for p, cs in projects.items() if any(_get(c, "State", "Running") is True for c in cs)}


SAFE_FOLDER = re.compile(r"/[A-Za-z0-9_.@+-]+(?:/[A-Za-z0-9_.@+-]+)*")
FOLDER_MAX = 200


def log_mounts_of(inspects: list):
    """(host paths, number skipped) of the bind mounts of a service whose host path or target says `log`. A named
    volume is never one (its host path is Docker's). A path init could not write into the file as plain text (spaces,
    quotes, `..`, a secret-shaped name) is counted, never echoed."""
    found: list = []
    unsafe = 0
    for ins in inspects:
        ms = ins.get("Mounts")
        for m in (ms if isinstance(ms, list) else []):
            if not (isinstance(m, dict) and m.get("Type") == "bind"):
                continue
            src, dest = m.get("Source"), m.get("Destination")
            if not (isinstance(src, str) and isinstance(dest, str)):
                continue
            if "log" not in src.lower() and "log" not in dest.lower():
                continue
            if (len(src) > FOLDER_MAX or not SAFE_FOLDER.fullmatch(src) or posixpath.normpath(src) != src
                    or ".." in src.split("/") or secret_rule(src)):
                unsafe += 1
                continue
            if src not in found:
                found.append(src)
    return found, unsafe


def log_folders(found: "Found") -> list:
    """[(host path, [service ids], action id)] in service order, one row per folder."""
    rows: dict = {}
    for s in found.services.values():
        for path in s.log_mounts:
            rows.setdefault(path, []).append(s.fid)
    out: list = []
    taken: set = set()
    for i, (path, fids) in enumerate(rows.items(), 1):
        aid = f"compress_{fids[0]}"
        n = i
        while len(aid) > ACTION_ID_MAX or secret_rule(aid) or aid in taken:
            aid = f"compress_logs_{n}"
            n += 1
        taken.add(aid)
        out.append((path, fids, aid))
    return out


def build_services(infos: list, skipped: list, notes: list) -> dict:
    services: dict = {}
    for ins in infos:
        labels = _get(ins, "Config", "Labels")
        labels = labels if isinstance(labels, dict) else {}
        name = labels.get(SERVICE_LABEL)
        cid = _short(ins.get("Id"))
        if not _is_name(name):
            skipped.append(f"container {cid}: skipped: not id-shaped (its Compose service name: letters, digits, "
                           "`_`, `.` or `-`, starting with a letter or digit, 63 characters at most)")
            continue
        why = secret_rule(name)
        if why:
            skipped.append(f"container {cid}: skipped: its Compose service name looks like a secret to the setup "
                           f"file ({why}); rename the service in the compose file to include it")
            continue
        s = services.get(name)
        if s is None:
            s = services[name] = Svc(name=name)
        s.containers += 1
        s.inspect.append(ins)
        if _get(ins, "State", "Running") is True:
            s.running = True
        raw = _get(ins, "Config", "Image")
        if not s.image_raw and isinstance(raw, str):
            s.image_raw = raw
            repo = raw.split("@", 1)[0].rsplit("/", 1)[-1].split(":", 1)[0]
            s.image = repo if _is_id(repo) else None
        exposed, published = _ports_of(ins)
        s.exposed = sorted(set(s.exposed) | set(exposed))
        for p in published:
            if p not in s.published:
                s.published.append(p)
        hc = _get(ins, "Config", "Healthcheck")
        test = _get(hc, "Test")
        if isinstance(hc, dict) and not (isinstance(test, list) and test[:1] == ["NONE"]):
            s.has_healthcheck = True
            sp = hc.get("StartPeriod")            # nanoseconds, as `docker inspect` prints them
            if isinstance(sp, (int, float)) and not isinstance(sp, bool) and sp > 0:
                s.start_period_s = max(s.start_period_s or 0.0, sp / 1e9)
        for ip in _network_ips(ins):
            if ip not in s.net_ips:
                s.net_ips.append(ip)
        for cp, hpath in _healthcheck_paths(test).items():
            s.hc_paths.setdefault(cp, hpath)
        rp = _get(ins, "HostConfig", "RestartPolicy", "Name")
        if s.restart_policy is None and isinstance(rp, str) and _is_id(rp):
            s.restart_policy = rp
        for d in _depends(labels.get(DEPENDS_LABEL)):
            if d not in s.depends_on and d != name:
                s.depends_on.append(d)
    for s in services.values():
        s.kind = classify(s.image_raw, s.exposed) if s.image_raw else None
        s.log_mounts, unsafe = log_mounts_of(s.inspect)
        if unsafe:
            notes.append(f"service {s.name}: {unsafe} bind mount(s) that look like log folders have a path init cannot "
                         "write safely, so no disk or compress_logs lines are drafted for them")
    ids = assign_file_ids(sorted(services))
    for name in sorted(services):
        if ids[name] is None:
            skipped.append(f"service {name}: skipped: no legal id for it in the setup file (a service id is at "
                           "most 64 characters)")
            del services[name]
        elif secret_rule(ids[name]):
            skipped.append(f"service `{name}`: skipped: the id it would get in the setup file looks like a secret "
                           f"to the setup file ({secret_rule(ids[name])}); rename the service in the compose file")
            del services[name]
        elif ids[name] != name:
            services[name].fid = ids[name]
            notes.append(f"service {name} is written as {ids[name]} (the setup file's service ids start with a "
                         f"letter and have no dot); its platform line keeps the real name {name}")
        else:
            services[name].fid = name
    # a dependency must be a service that is in the file
    for s in services.values():
        s.depends_on = [d for d in s.depends_on if d in services]
    return dict(sorted(services.items()))


HEALTH_PATH_RE = re.compile(r"/[A-Za-z0-9_./-]*")     # the paths init copies into the file, from a Location too
MAX_PATH_NOTES = 4
LOGIN_CODES = (401, 403)


def same_host_path(location: str, svc: Svc, ip: str, hp: int, cp: int) -> Optional[str]:
    """The path (no query, no fragment) that a redirect from this service's published port asks for on the SAME host,
    else None. Taken: a path URL (one leading `/`), or an absolute http URL whose host is the address init asked or the
    service's own name, with the port that host is reached on: the address init asked with the host port it asked, the
    service's name with its container port (or the host port); no port means 80. Not taken: another host name, another
    scheme, another port (this host's other port too), and any path that is not plain (letters, digits, `_` `.` `/` `-`,
    no `..`, nothing that looks
    like a secret): such a path is app text and init copies only what it can name."""
    loc = location.strip()
    if loc.startswith("/") and not loc.startswith("//"):
        raw = loc
    else:
        try:
            u = urlsplit(loc)
            port = u.port
        except ValueError:
            return None
        if u.scheme.lower() != "http" or not u.hostname or "@" in u.netloc:
            return None
        eff = 80 if port is None else port              # an http URL with no port means port 80
        host = u.hostname.lower()                       # urlsplit gives an IPv6 host without its brackets; so must `ip`
        if not ((host == ip.strip("[]").lower() and eff == hp) or (host == svc.name.lower() and eff in (cp, hp))):
            return None
        raw = u.path or "/"
    path = urlsplit(raw).path
    if not HEALTH_PATH_RE.fullmatch(path) or ".." in path or "//" in path or secret_rule(path):
        return None
    return path


def probe_health(svc: Svc, fetch: Fetch, clock: Callable[[], float], deadline: float,
                 progress: Callable[[str], None], reach: Reach = default_reach, host_install: bool = False) -> bool:
    """Ask a service's published ports for a health URL. -> False when the run's probing budget ended it.

    A service with no published port (the usual Compose app publishes only its front proxy) is asked on its own
    network instead: its container ports at its IP on each user-defined network, after one quick TCP connect per IP
    (0.4 s; at most 3 IPs a service, so 1.2 s at worst, inside the 60 s budget) shows the network is reachable from
    this host. The file still gets the service NAME, never the IP. Not for `--install host`: Clockbot on the host cannot
    reach a service that publishes no port, so such a service gets no health line and is read through `running`.

    A usual path that answers 2xx is the health URL. Only when none does, a path that answered 3xx with a `Location` on
    the same host is followed ONCE: if the target answers 2xx it is the health URL (`/` answered 302 to `/login/`,
    which answered 200). A 401 or 403 is never taken (the runtime reads it as down); the path is named in the notes."""
    if svc.kind == "database":
        svc.health_note = "a database or cache does not answer HTTP; init did not poke it"
        return True
    if not usable_host(svc.name):
        svc.health_note = ("its name is not a usable host name on the network (letters, digits, `_` and `-` "
                           "between dots, not all digits), so init wrote no health URL for it")
        return True
    if not svc.running:
        svc.health_note = "it is not running now, so init could not ask it"
        return True
    by_port: dict = {}
    if svc.published:
        for ip, hp, cp in sorted(svc.published, key=lambda t: (t[2], t[1])):
            by_port.setdefault(cp, (ip, hp))        # one host port per container port: replicas are one port
    else:
        if host_install:
            svc.health_note = ("no published port; Clockbot on the host cannot reach a service that publishes none "
                               "(publish a port, or use the Docker install)")
            return True
        if not svc.net_ips or not svc.exposed:
            svc.health_note = "no published port, so init could not ask it"
            return True
        ip = None
        for cand in svc.net_ips[:MAX_NETS_TRIED]:
            if clock() >= deadline:
                svc.health_note = f"health probing stopped at the {PROBE_BUDGET_S} s limit before it was asked"
                return False
            if reach(cand, svc.exposed[0], REACH_TIMEOUT_S):
                ip = cand
                break
        if ip is None:
            svc.health_note = ("no published port, and init could not reach its network from this host (Docker "
                               "Desktop and `internal: true` networks cannot be reached from outside)")
            return True
        for cp in svc.exposed:
            by_port[cp] = (ip, cp)                   # inside the network a container port is asked as it is
    ports = sorted(by_port.items())
    tried = ports[:MAX_PORTS_TRIED]
    note = f"only the first {MAX_PORTS_TRIED} container ports were tried; " if len(ports) > len(tried) else ""
    said: list = []                                  # what the usual paths answered that is not 2xx, for the owner
    redirects: list = []                             # (container port, ip, host port, path, status, target path)

    def tell(text: str) -> None:
        text = (f"port {cp}: " if len(tried) > 1 else "") + text
        if text not in said:
            said.append(text)

    def stopped() -> bool:
        svc.health_note = note + f"health probing stopped at the {PROBE_BUDGET_S} s limit before it was asked"
        return False

    progress(f"asking {svc.name} for a health URL ({len(tried)} port(s), up to {len(HEALTH_PATHS)} paths each"
             + ("" if svc.published else ", on its own network") + ") ...")
    for cp, (ip, hp) in tried:
        own = svc.hc_paths.get(cp)                   # the path its own Docker healthcheck asks goes first
        for path in ((own,) if own else ()) + tuple(p for p in HEALTH_PATHS if p != own):
            if clock() >= deadline:
                return stopped()
            t0 = clock()
            r = fetch(f"http://{ip}:{hp}{path}", FETCH_TIMEOUT_S)
            if r is not None and 200 <= r[0] < 300:
                svc.health_url = f"http://{svc.name}:{cp}{path}"
                svc.health_elapsed_s = r[1]
                svc.health_note = ""
                svc.path_notes = said[:MAX_PATH_NOTES]
                return True
            if r is not None and r[0] in LOGIN_CODES:
                tell(f"{path} answered {r[0]}: it needs a login")
            elif r is not None and 300 <= r[0] < 400 and location_of(r):
                target = same_host_path(location_of(r), svc, ip, hp, cp)
                if target is None:
                    tell(f"{path} answered {r[0]} to another host, another port or a path init does not copy: "
                         "not followed")
                elif target != path:
                    redirects.append((cp, ip, hp, path, r[0], target))
            if r is None and clock() - t0 >= 0.9 * FETCH_TIMEOUT_S:
                break                                # it timed out: the port is not answering, skip its other paths
    asked: set = set()
    for cp, ip, hp, path, status, target in redirects:
        if (ip, hp, target) in asked:
            continue
        asked.add((ip, hp, target))
        if clock() >= deadline:
            return stopped()
        r = fetch(f"http://{ip}:{hp}{target}", FETCH_TIMEOUT_S)
        head = f"{path} answered {status} to {target}, which "
        if r is not None and 200 <= r[0] < 300:
            svc.health_url = f"http://{svc.name}:{cp}{target}"
            svc.health_elapsed_s = r[1]
            svc.health_note = ""
            svc.path_notes = [head + f"answered {r[0]}"] + said[:MAX_PATH_NOTES - 1]
            return True
        if r is None:
            tell(head + "did not answer")
        else:
            tell(head + f"answered {r[0]}" + (": it needs a login" if r[0] in LOGIN_CODES else ""))
    extra = f" ({'; '.join(said[:MAX_PATH_NOTES])}{'; and more' if len(said) > MAX_PATH_NOTES else ''})" if said else ""
    svc.health_note = note + ("none of the 7 usual paths (/health /healthz /livez /readyz /actuator/health /status /) "
                              "answered 2xx" + extra)
    return True


# ---- the front door ----------------------------------------------------------------------------------
FRONT_TIMEOUT_S = 3.0        # the reading's own default `timeout_s`: init asks the front door under the same deadline
FRONT_MAX_REDIRECTS = 5      # contract z33
FRONT_URL_MAX = 2000
FRONT_LABEL = "the site as a customer reaches it"
_DEFAULT_PORT = {"http": 80, "https": 443}


@dataclass
class Front:
    url: str
    ok: bool           # the one question init asked got a 2xx
    result: str        # `answered 200 after 1 redirect` / `did not answer: <cause>; check the URL`
    cause: str = ""    # the words of the failure, when there was one


def front_door_url(url: str) -> str:
    """The `--front-door` URL when it is usable, else a Refusal that names why. Usable: http or https, a host, no user
    info, no whitespace, at most 2000 characters, and no part the loader would refuse as a secret (`secret_rule`, the
    loader's one rule, from its one home)."""
    if not isinstance(url, str) or not url:
        raise Refusal("--front-door needs the public URL of the site, for example https://www.example.com/")
    if len(url) > FRONT_URL_MAX:
        raise Refusal(f"--front-door: the URL is {len(url)} characters; the limit is {FRONT_URL_MAX}")
    if re.search(r"[\s\x00-\x1f\x7f]", url):
        raise Refusal("--front-door: a URL holds no spaces or control characters")
    try:
        u = urlsplit(url)
        u.port
    except ValueError:
        raise Refusal("--front-door: not a valid URL (check the port)") from None
    if u.scheme.lower() not in ("http", "https"):
        raise Refusal("--front-door: the scheme must be http or https (a customer reaches the site by one of them)")
    if not u.hostname:
        raise Refusal("--front-door: the URL has no host name")
    if "@" in u.netloc:
        raise Refusal("--front-door: the URL carries user info (name:password@); a URL in the setup file never carries "
                      "a credential. Give the public address without it")
    for part in (url, u.hostname, u.path, u.query, u.fragment):
        why = secret_rule(part)
        if why:
            raise Refusal(f"--front-door: a part of the URL looks like a secret to the setup file ({why}); the front "
                          "door is a public address, so give it without the token")
    return url


def _front_shown(text: str, limit: int = 80) -> str:
    """A config path, redirect address or other network text safe to show in a note or summary line: every character
    that is not printable (control characters below 0x20 and 0x7f, the C1 controls, U+0085 / U+2028 / U+2029 that
    YAML reads as line breaks, lone surrogates of an undecodable file name) becomes `?`; a space and everything else
    printable stays readable."""
    clean = "".join(c if (c == " " or c.isprintable()) and c not in "\x85\u2028\u2029" else "?" for c in text)
    return clean if len(clean) <= limit else clean[:limit] + "..."


def front_next_hop(current: str, location: Optional[str]):
    """(next URL, None) when a redirect from `current` to `location` may be followed, else (None, why): the same rule as
    the reading's `follow` (clockbot/readings/probe.py `_next_hop`; init may not import it, it needs httpx). Same host name,
    an absolute http(s) URL or a path URL, no user info, http may go to https, a port that is the scheme's default or the
    one the hop had."""
    here = urlsplit(current)
    if location is None or not location.strip():
        return None, "a redirect with no Location"
    loc = location.strip()
    if any(c < " " or c == "\x7f" for c in loc):
        return None, "a Location that is not an absolute or path URL"
    try:
        if loc.startswith("/") and not loc.startswith("//"):
            target = urlsplit(f"{here.scheme}://{here.netloc}{loc}")
        else:
            target = urlsplit(loc)
            if target.scheme.lower() not in ("http", "https") or not target.netloc or target.hostname is None:
                return None, "a Location that is not an absolute or path URL"
        port = target.port
        here_port = here.port
    except ValueError:
        return None, "a Location that is not an absolute or path URL"
    scheme = target.scheme.lower()
    if "@" in target.netloc:
        return None, "a Location with user info"
    if target.hostname != here.hostname:
        return None, f"a redirect to another host name ({_front_shown(target.hostname, 60)})"
    if here.scheme == "https" and scheme == "http":
        return None, "a redirect from https down to http"
    effective = _DEFAULT_PORT[here.scheme] if here_port is None else here_port
    wanted = _DEFAULT_PORT[scheme] if port is None else port
    if wanted != _DEFAULT_PORT[scheme] and wanted != effective:
        return None, f"a redirect to another port ({wanted})"
    host = f"[{target.hostname}]" if ":" in target.hostname else target.hostname
    netloc = host + ("" if port is None else f":{port}")
    return f"{scheme}://{netloc}{target.path or '/'}" + (f"?{target.query}" if target.query else ""), None


def _front_failure(exc: BaseException):
    """Words for a hop that raised."""
    if isinstance(exc, (socket.timeout, TimeoutError)):
        return "timeout"
    chain, cur = [], exc
    while cur is not None and len(chain) < 10:
        chain.append(cur)
        cur = cur.__cause__ or cur.__context__
    if any(isinstance(e, ssl.SSLError) for e in chain):
        return "the certificate or TLS handshake failed"
    if any(isinstance(e, socket.gaierror) for e in chain):
        return "the name did not resolve"
    if any(isinstance(e, ConnectionRefusedError) for e in chain):
        return "connect refused"
    if isinstance(exc, OSError):
        return "connect failed"
    return type(exc).__name__


def _ask_front(url: str, deadline: float) -> tuple:
    """(ok, words): the front door under the `follow` rule (z33): at most 5 redirects to the same host name, one deadline for
    all hops, TLS verified, up only on a 2xx."""
    hops: list = []
    current = url

    def said(tail: str) -> str:
        return " then ".join(hops + [tail])

    for n in range(FRONT_MAX_REDIRECTS + 1):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False, said("timeout")
        u = urlsplit(current)
        conn = (http.client.HTTPSConnection(u.hostname, u.port, timeout=remaining, context=ssl.create_default_context())
                if u.scheme.lower() == "https" else http.client.HTTPConnection(u.hostname, u.port, timeout=remaining))
        try:
            conn.request("GET", (u.path or "/") + (f"?{u.query}" if u.query else ""),
                         headers={"User-Agent": "clockbot-init", "Connection": "close"})
            resp = conn.getresponse()
            status, location = resp.status, resp.getheader("Location")
        except (OSError, http.client.HTTPException) as exc:
            return False, said(_front_failure(exc))
        finally:
            conn.close()
        if 200 <= status < 300:
            return True, f"answered {status}" + (f" after {n} redirect{'s' if n != 1 else ''}" if n else "")
        if status in (301, 302, 303, 307, 308):
            if n == FRONT_MAX_REDIRECTS:
                return False, said(f"{status}: more than {FRONT_MAX_REDIRECTS} redirects are not followed")
            target, why = front_next_hop(current, location)
            if target is None:
                return False, said(f"{status} with {why}")
            tu = urlsplit(target)
            hops.append(f"{status} to " + _front_shown(f"{tu.scheme}://{tu.netloc}{tu.path or '/'}"))
            current = target
            continue
        if 300 <= status < 400:
            return False, said(f"ended on {status}")
        return False, said(f"http {status}")
    return False, said("too many redirects")


def ask_front_door(url: str, timeout_s: float = FRONT_TIMEOUT_S) -> Front:
    """Ask the front door once, from this machine, under one deadline. Never raises: a failure is the answer."""
    box: list = []

    def work():
        try:
            box.append(_ask_front(url, time.monotonic() + timeout_s))
        except Exception as exc:                                  # a note, never a stop
            box.append((False, type(exc).__name__))

    t = threading.Thread(target=work, daemon=True)
    t.start()
    t.join(timeout_s + 0.25)
    ok, words = box[0] if box else (False, "timeout")
    return Front(url, ok, words if ok else f"did not answer: {words}; check the URL", "" if ok else words)


@dataclass
class PageResult:
    """Result of asking a URL and reading up to PAGE_BODY_MAX_BYTES of its body (used for the same-app check).
    `redirect_to` is set only for a refused redirect whose Location is an absolute http(s) URL (`_absolute_location`)."""
    ok: bool
    status: Optional[int] = None
    final_url: str = ""
    title: str = ""
    body: str = ""
    result: str = ""
    cause: str = ""
    redirect_to: str = ""


class _TextExtractor(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self._in_title = False
        self._got_title = False
        self._skip_depth = 0
        self.title_parts: list = []
        self.text_parts: list = []

    def handle_starttag(self, tag, attrs):
        t = tag.lower()
        if t == "title" and not self._got_title:
            self._in_title = True
        elif t in ("script", "style", "noscript"):
            self._skip_depth += 1

    def handle_endtag(self, tag):
        t = tag.lower()
        if t == "title" and self._in_title:
            self._in_title = False
            self._got_title = True
        elif t in ("script", "style", "noscript") and self._skip_depth > 0:
            self._skip_depth -= 1

    def handle_data(self, data):
        if self._in_title:
            self.title_parts.append(data)
        if self._skip_depth == 0:
            self.text_parts.append(data)


def extract_page_info(body: str) -> tuple:
    """-> (normalized title, visible text). Tolerates truncated or malformed HTML."""
    p = _TextExtractor()
    try:
        p.feed(body)
        p.close()
        title = " ".join("".join(p.title_parts).split())
        visible = " ".join(" ".join(p.text_parts).split())
        return title, visible
    except Exception:
        m = re.search(r"<title[^>]*>(.*?)</title>", body, re.I | re.S)
        title = " ".join(m.group(1).split()) if m else ""
        stripped = re.sub(r"<(script|style|noscript)[^>]*>.*?</\1>", " ", body, flags=re.I | re.S)
        visible = " ".join(re.sub(r"<[^>]+>", " ", stripped).split())
        return title, visible


def visible_word_set(body: str) -> set:
    _title, visible = extract_page_info(body[:PAGE_BODY_MAX_BYTES])
    return set(re.findall(r"\w+", visible.lower()))


def is_default_page(title: str, body: str) -> bool:
    """True only for the web server's own placeholder: a marker is the page's whole trimmed title, or the start of its
    first line of visible text. An app page that merely says "How it works!" is not a default page."""
    title_n = " ".join(title.split()).casefold()
    first_line = ""
    for raw in body[:DEFAULT_PAGE_HEAD_BYTES].splitlines():
        _t, visible = extract_page_info(raw)
        visible = visible.strip()
        if visible:
            first_line = visible.casefold()
            break
    for marker in DEFAULT_PAGE_MARKERS:
        m = marker.casefold()
        if title_n == m or first_line.startswith(m):
            return True
    return False


def same_origin(a: str, b: str) -> bool:
    """True when `a` (a redirect's Location) and `b` (a page's URL) are both absolute http(s) URLs with no user info and
    the same scheme, host and port, the scheme's default port standing in where none is written. Anything else (a
    relative or unparsable value, another port, user info) is False."""
    try:
        ua, ub = urlsplit(a), urlsplit(b)
        pa, pb = ua.port, ub.port
    except ValueError:
        return False
    if ua.scheme.casefold() not in _DEFAULT_PORT or ub.scheme.casefold() not in _DEFAULT_PORT:
        return False
    if not ua.hostname or not ub.hostname or "@" in ua.netloc or "@" in ub.netloc:
        return False
    pa = _DEFAULT_PORT[ua.scheme] if pa is None else pa
    pb = _DEFAULT_PORT[ub.scheme] if pb is None else pb
    return (ua.scheme.casefold() == ub.scheme.casefold() and ua.hostname.casefold() == ub.hostname.casefold()
            and pa == pb)


def _absolute_location(location: Optional[str]) -> str:
    """A refused redirect's Location when it is an absolute http(s) URL with a host (the only kind that can name the
    candidate's own address); '' for none, empty, relative or unparsable."""
    if not location:
        return ""
    loc = location.strip()
    if not re.match(r"(?i)^https?://", loc) or any(c < " " or c == "\x7f" for c in loc):
        return ""
    try:
        u = urlsplit(loc)
        _ = u.port
    except ValueError:
        return ""
    return loc if u.hostname else ""


def _title_key(title: str) -> str:
    """A title as the generic-title lookup and the equal-title rule see it: whitespace folded, case-folded, and the
    punctuation and ellipses trimmed off both ends ("Loading..." and "Sign in." are "loading" and "sign in")."""
    return " ".join(title.split()).casefold().strip(" .!…?")


def same_app_pages(cand: PageResult, app: PageResult, service_name: str, app_url: str,
                   via_redirect: bool = False) -> tuple:
    """-> (ok, reason_if_not). The candidate must be 2xx and not a web server default page. It is the same app as the
    service's own page when the two pages share enough words (Jaccard >= SAME_APP_JACCARD_MIN over at least
    SAME_APP_MIN_WORDS words together), or when they carry the same title that is not a generic one and still overlap
    by SAME_APP_TITLE_JACCARD_MIN — tiny pages of the same app pass, two "Sign in" shells do not.

    A redirect on the service's own page never accepts anything here: the caller that found the redirect pointing at the
    candidate's own address (`app_page_for`) passes the page it asked there as `app`, with `via_redirect` True, and on
    that path a generic page title is not accepted by the word rule either (the page could be any app's shell)."""
    if not cand.ok:
        return False, f"no 2xx: {cand.cause}"
    if is_default_page(cand.title, cand.body):
        return False, "default web-server page"
    if not app.ok:
        return False, f"{service_name}'s own page ({app_url}) returned no 2xx: {app.cause}"
    ct = _title_key(cand.title)
    at = _title_key(app.title)
    cw = visible_word_set(cand.body)
    aw = visible_word_set(app.body)
    union = len(cw | aw) if cw and aw else 0
    if union >= SAME_APP_MIN_WORDS and len(cw & aw) / union >= SAME_APP_JACCARD_MIN:
        if via_redirect and (not ct or ct in GENERIC_TITLES):
            return False, "the page has a generic title (it could be any app)"
        return True, ""
    if ct and at and ct == at and ct not in GENERIC_TITLES:
        jaccard = len(cw & aw) / union if union else 0.0
        if jaccard >= SAME_APP_TITLE_JACCARD_MIN:
            return True, ""
    return False, "different app"


def app_page_for(cand: PageResult, app: PageResult, page_ask: Optional[Callable]) -> tuple:
    """-> (the service's page the candidate is compared with, True when it is the page the service's own redirect points
    to). A refused redirect on the service's own page counts only when its Location is exactly the candidate's address
    (`same_origin`); that page is then asked like any other and compared, so a redirect alone never accepts a candidate
    (no Location, another port, user info or a relative value leave the service's own answer as it was, cause and all)."""
    if app.ok or not app.redirect_to or page_ask is None or not same_origin(app.redirect_to, cand.final_url):
        return app, False
    target = page_ask(app.redirect_to, FRONT_TIMEOUT_S)
    return (target, True) if target.ok else (app, False)


def _ask_front_page(url: str, deadline: float) -> PageResult:
    """Follow up to FRONT_MAX_REDIRECTS same-host redirects under one deadline and read up to PAGE_BODY_MAX_BYTES."""
    hops: list = []
    current = url

    def said(tail: str) -> str:
        return " then ".join(hops + [tail])

    for n in range(FRONT_MAX_REDIRECTS + 1):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return PageResult(False, final_url=current, cause=said("timeout"))
        u = urlsplit(current)
        conn = (http.client.HTTPSConnection(u.hostname, u.port, timeout=remaining, context=ssl.create_default_context())
                if u.scheme.lower() == "https" else http.client.HTTPConnection(u.hostname, u.port, timeout=remaining))
        try:
            conn.request("GET", (u.path or "/") + (f"?{u.query}" if u.query else ""),
                         headers={"User-Agent": "clockbot-init", "Connection": "close",
                                  "Accept-Encoding": "identity"})
            resp = conn.getresponse()
            status, location = resp.status, resp.getheader("Location")
            raw = b""
            enc = (resp.getheader("Content-Encoding") or "").lower()
            charset = resp.headers.get_content_charset() or "utf-8"
            if 200 <= status < 300:
                rem2 = deadline - time.monotonic()
                if rem2 <= 0:
                    return PageResult(False, status=status, final_url=current, cause=said("timeout"))
                if conn.sock is not None:
                    conn.sock.settimeout(max(rem2, 0.001))
                raw = resp.read(PAGE_BODY_MAX_BYTES)
        except (OSError, http.client.HTTPException) as exc:
            return PageResult(False, final_url=current, cause=said(_front_failure(exc)))
        finally:
            conn.close()
        if 200 <= status < 300:
            if enc == "gzip" and raw:
                try:
                    raw = gzip.decompress(raw)[:PAGE_BODY_MAX_BYTES]
                except (OSError, EOFError):
                    pass
            try:
                body = raw.decode(charset, errors="replace")
            except LookupError:
                body = raw.decode("utf-8", errors="replace")
            title, _ = extract_page_info(body)
            words = f"answered {status}" + (f" after {n} redirect{'s' if n != 1 else ''}" if n else "")
            return PageResult(True, status=status, final_url=current, title=title, body=body, result=words)
        if status in (301, 302, 303, 307, 308):
            if n == FRONT_MAX_REDIRECTS:
                return PageResult(False, status=status, final_url=current,
                                  cause=said(f"{status}: more than {FRONT_MAX_REDIRECTS} redirects are not followed"))
            target, why = front_next_hop(current, location)
            if target is None:
                return PageResult(False, status=status, final_url=current, cause=said(f"{status} with {why}"),
                                  redirect_to=_absolute_location(location))
            tu = urlsplit(target)
            hops.append(f"{status} to " + _front_shown(f"{tu.scheme}://{tu.netloc}{tu.path or '/'}"))
            current = target
            continue
        if 300 <= status < 400:
            return PageResult(False, status=status, final_url=current, cause=said(f"ended on {status}"))
        return PageResult(False, status=status, final_url=current, cause=said(f"http {status}"))
    return PageResult(False, final_url=current, cause=said("too many redirects"))


def ask_page(url: str, timeout_s: float = FRONT_TIMEOUT_S) -> PageResult:
    """Ask a URL once with redirect following and body read under one deadline. Never raises."""
    box: list = []

    def work():
        try:
            box.append(_ask_front_page(url, time.monotonic() + timeout_s))
        except Exception as exc:
            box.append(PageResult(False, final_url=url, cause=type(exc).__name__))

    t = threading.Thread(target=work, daemon=True)
    t.start()
    t.join(timeout_s + 0.25)
    return box[0] if box else PageResult(False, final_url=url, cause="timeout")


def is_web_front_image(raw: str) -> bool:
    if not raw:
        return False
    words = set(_repo_words(raw))
    return "exporter" not in words and bool(words & WEB_FRONT_WORDS)


FRONT_IMPACT = '{reading: front_door, op: "==", value: 1}'          # contract z33, word for word


def front_impact(for_s: Optional[int] = None) -> str:
    """The front door's impact line. With 2 or more services nobody owns it, so it carries `for_s` (the longest
    `start_s` of the file); with one it belongs to that service and waits for nothing it does not need."""
    return FRONT_IMPACT if for_s is None else FRONT_IMPACT[:-1] + f", for_s: {for_s}}}"


def front_for_s(services: list) -> Optional[int]:
    """The `for_s` the front door's impact line gets: the longest `start_s` the file will have (a service with none
    written has the 120 s default) when there are 2 or more services, else None. `check` warns when an impact line that
    no one service owns waits less than that."""
    if len(services) < 2:
        return None
    return max(start_s_from_healthcheck(s.start_period_s) or START_S_DEFAULT for s in services)


def off(real_line: str) -> str:
    """A line init leaves for the owner to switch on: `#` in front of the line exactly as the file needs it, indent
    included. The one way to switch it on, for every such line init writes (health, stateless, logs, an alert source,
    the front-door block): delete the first character of the line, the `#`, and nothing else. The indent that is left
    is the one the loader wants. A note line (`# ` and a word) is never one of these."""
    return "#" + real_line


MONITORING_KINDS = ("prometheus", "alertmanager", "grafana", "uptime_kuma")
MONITORING_NOTE = "a monitoring tool: customers do not use it; delete the # if they do"


def up_impact_lines(withhealth: list) -> list:
    """The `<service>.up == 1` impact lines for every service with a health URL. A monitoring tool (Prometheus,
    Alertmanager, Grafana, Uptime Kuma) is not part of "customers are fine": its line is written commented with a note,
    so a down Grafana does not turn every no-fix incident into a hand-over. When EVERY service with a health URL is a
    monitoring tool, the app is a monitoring stack and the lines stay on."""
    stack = bool(withhealth) and all(s.kind in MONITORING_KINDS for s in withhealth)
    out: list = []
    for s in withhealth:
        line = f"  - {{reading: {q(s.fid + '.up')}, op: \"==\", value: 1}}"
        if s.kind in MONITORING_KINDS and not stack:
            out.append(off(line + f"   # {MONITORING_NOTE}"))
        else:
            out.append(line)
    return out


def front_probe_line(url: str) -> str:
    return (f"front_door: {{probe: {q(url)}, follow: true, samples: 2, fail_min: 2, "
            f"label: {q(FRONT_LABEL)}}}")


def front_block(for_s: Optional[int]) -> list:
    """The lines of the commented front-door block, each one `off(...)`: what the note counts and the summary names.
    The block's impact line goes under the file's `impact:` list: the real one, or the commented `impact:` line that
    `impact_example` writes above it (the one `impact:` key of the file, whoever switches on what)."""
    return [off(x) for x in ["  - " + front_impact(for_s), "readings:", "  " + front_probe_line("https://<your site>/")]]


def impact_example(disk_lines: tuple = ()) -> list:
    """The file has no `impact:` list (no service has a health URL, no --front-door): the one commented `impact:` line
    every commented impact entry of the file goes under, and the one entry an owner writes once a service has a health
    URL. Both are `off(...)`; deleting the first character of each leaves a file that loads once the service name is
    written (and the service has a `health:`). `disk_lines`: the log folders' impact entries, which sit right after it
    (they are not part of the front-door block: a Docker folder must be mounted first), each saying how to switch it on."""
    return ["# The impact list is off: no service has a health URL yet, so nothing here says \"customers are fine\". Once a service has a",
            "# health URL: write its name where it says <service>, then delete the first character (the #) of these two lines.",
            off("impact:"),
            off("  - {reading: \"<service>.up\", op: \"==\", value: 1}"),
            *[off(x) for x in disk_lines]]


def front_readings(front: Optional[Front], for_s: Optional[int] = None, impact_listed: bool = True,
                   disk_lines: tuple = (), front_note: str = "") -> list:
    """The `readings:` block of the front door: written when the owner gave a URL (or host auto-verified it),
    else the same block commented out with the note that only the services' own health URLs are watched.

    The commented block is made to be switched on by hand. The note's last line names how many lines come directly
    below it; each of them is YAML with one `#` in front (no space after it) and is at the indent the file needs, so
    deleting that one character from each leaves a file that loads (see `off`). `impact_listed` says the file already has an
    `impact:` list (the impact line then goes under it); when it has none, `impact_example` comes first: it is the one
    commented `impact:` line, and the note says to switch it on too."""
    if front is not None:
        note_line = (f"  # {front_note}" if front_note else
                     f"  # the front door, from --front-door. init asked it once from this machine: {front.result}")
        return ["readings:",
                note_line,
                "  " + front_probe_line(front.url)]
    block = front_block(for_s)
    extra_note = [f"# {front_note}"] if front_note else []
    return [*([] if impact_listed else impact_example(disk_lines)),
            *extra_note,
            "# Front door: nothing here watches the address your customers use; only the services' own health URLs above are",
            "# watched, and a service's own port can answer 200 while the public address redirects to a page that does not work.",
            "# To have init write all of it, run it again with --front-door <url>. To do it by hand: write your public URL where it",
            "# says https://<your site>/ below. Then delete the first character (the #, nothing else) of each of the "
            f"{len(block)} lines directly below this one"
            + ("." if impact_listed else ", and of the `impact:` line above if it is still off (the impact line below goes "
               "under it)."),
            *block]


# ---- the log folders: one disk line under impact:, one compress_logs line under actions: -----------------------
MOUNT_FIRST = "mount the folder into the ops API first (see \"You decide these\"), then "
HOST_WRITE_FIRST = ("first let the ops API write there (`sudo systemctl edit clockbot-opsapi`, add `[Service]` and "
                    "`ReadWritePaths={folder}`, then `sudo systemctl restart clockbot-opsapi`), then ")


HOST_DISK_NEEDS_NOTHING = "; reading disk use on the host needs nothing"


def host_log_where(path: str, source: str) -> str:
    return f"log folder {path} ({source}){HOST_DISK_NEEDS_NOTHING}"


def host_log_summary(path: str, who: str, disk_on: bool = False) -> str:
    if disk_on:
        return (f"log folder {path} ({who}): disk use is written ON under impact:; to trim its rotated logs, "
                "first let the ops API write there: run `sudo systemctl edit clockbot-opsapi`, add `[Service]` and "
                f"`ReadWritePaths={path}`, then `sudo systemctl restart clockbot-opsapi` (see deploy/host/README.md). "
                "Then delete the first character (the #) of its compress_logs line under actions:")
    return (f"log folder {path} ({who}): reading disk use on the host needs nothing; to trim its rotated logs, "
            "first let the ops API write there: run `sudo systemctl edit clockbot-opsapi`, add `[Service]` and "
            f"`ReadWritePaths={path}`, then `sudo systemctl restart clockbot-opsapi` (see deploy/host/README.md). "
            "Then delete the first character (the #) of its commented lines in the file (the ones under impact: and "
            "under actions:)")


def log_where(install: str) -> Callable[[str, list], str]:
    """What a log folder's disk line says about reaching the folder: the Docker install's ops API needs it mounted, the
    host install's reads disk use directly."""
    if install == "docker":
        return lambda path, fids: (f"log folder {path} (a bind mount of {', '.join(fids)}); the folder must be mounted into "
                                   "the ops API first, see \"You decide these\"")
    return lambda path, fids: host_log_where(path, f"a bind mount of {', '.join(fids)}")


def disk_impact_lines(logs: list, where: Callable[[str, list], str], header_off: bool = False,
                      for_s: Optional[int] = None) -> list:
    """The impact line of each log folder, as the file needs it (`  - {...}` with its note), to be written commented.
    `header_off`: the file's `impact:` line is itself a comment, so the line names it as the one to switch on too.
    `for_s`: when the file has 2 or more services, the longest `start_s` (`front_for_s`), so switching the line on does
    not trigger `check`'s app-wide `for_s` warning."""
    more = ("; to watch its disk use, delete the first character (the #) of this line and of the `impact:` line above"
            if header_off else "")
    tail = "" if for_s is None else f", for_s: {for_s}"
    return [f"  - {{reading: {q('disk.' + path + '.used_ratio')}, op: \"<\", value: 0.9{tail}}}   # <- {where(path, fids)}{more}"
            for path, fids, _aid in logs]


def disk_extra(withhealth: list, front: Optional[Front], logs: list, where: Callable[[str, list], str],
               for_s: Optional[int] = None) -> tuple:
    """The disk lines that go right after the commented `impact:` line: only when the file has no `impact:` list at all
    (no health URL, no --front-door), so there is one `#impact:` header and not one per writer."""
    return tuple(disk_impact_lines(logs, where, True, for_s=for_s)) if not withhealth and front is None else ()


def disk_used_ratio(path: str, disk_usage: Optional[Callable] = None) -> Optional[float]:
    """`1 - free/total` (matching `clockbot/readings/host.py`), or None when missing or unreadable."""
    fn = default_disk_usage if disk_usage is None else disk_usage
    try:
        usage = fn(path)
    except OSError:
        return None
    if usage is None:
        return None
    total = getattr(usage, "total", None)
    free = getattr(usage, "free", None)
    if total is None or free is None:
        total, _used, free = usage[0], usage[1], usage[2]
    if not total or total <= 0:
        return None
    return 1.0 - (free / total)


def measure_host_disks(found: Found, disk_usage: Optional[Callable] = None) -> None:
    for path, _fids, _aid in log_folders(found):
        found.disk_ratios[path] = disk_used_ratio(path, disk_usage)


def disk_path_ok(path: str, lstat: Optional[Callable] = None) -> bool:
    """True when the ops API's user (clockbot-opsapi, a DynamicUser) can reach `path` from / down: no component is a
    symbolic link, every component is world-executable, and the folder itself is world-readable and executable too
    (a /var/log/x symlink into a 0700 /var/log/private/x is a no). Deliberately stricter than systemd's own check;
    a false no only leaves a line commented with a note. `lstat` is injectable for tests (default os.lstat)."""
    fn = os.lstat if lstat is None else lstat
    parts = [x for x in posixpath.normpath(path).split("/") if x]
    chain = ["/"] + ["/" + "/".join(parts[:i + 1]) for i in range(len(parts))]
    for i, comp in enumerate(chain):
        try:
            mode = fn(comp).st_mode
        except OSError:
            return False
        if stat.S_ISLNK(mode):
            return False
        if i < len(chain) - 1:
            if not mode & stat.S_IXOTH:
                return False
        elif not (mode & stat.S_IROTH and mode & stat.S_IXOTH):
            return False
    return True


def disk_line_on(install: str, ratio: Optional[float], has_impact: bool, path: str) -> bool:
    """A host disk line is drafted ON only when there is already a real impact list (H1), the measured use is below
    DISK_AUTO_ON_MAX_RATIO, and the ops API's user can reach the folder (disk_path_ok)."""
    return (install == "host" and has_impact and ratio is not None and ratio < DISK_AUTO_ON_MAX_RATIO
            and disk_path_ok(path))


def split_disk_lines(logs: list, where: Callable[[str, list], str], install: str, disk_ratios: dict,
                     has_impact: bool, for_s: Optional[int] = None) -> tuple:
    """-> (on_lines, off_lines). On a host install with an existing real `impact:` list (H1), a readable log folder
    below DISK_AUTO_ON_MAX_RATIO is written ON; everything else stays commented (with the measured ratio if >= 0.8)."""
    on_lines: list = []
    off_lines: list = []
    for path, fids, aid in logs:
        base = disk_impact_lines([(path, fids, aid)], where, not has_impact, for_s=for_s)[0]
        ratio = disk_ratios.get(path) if install == "host" else None
        if disk_line_on(install, ratio, has_impact, path):
            on_lines.append(f"{base}; {ratio:.2f} used at setup")
        elif install == "host" and ratio is not None and ratio >= DISK_AUTO_ON_MAX_RATIO:
            note = f"already {ratio:.2f} used at setup: switch it on once there is room"
            if has_impact:
                off_lines.append(f"{base}; {note}; to watch its disk use, delete the first character of this line (the #)")
            else:
                off_lines.append(base.replace("; to watch its disk use", f"; {note}; to watch its disk use", 1))
        elif install == "host" and ratio is not None and ratio < DISK_AUTO_ON_MAX_RATIO and not disk_path_ok(path):
            note = "the ops API's user may not reach this folder: check it can, then switch the line on"
            if has_impact:
                # the base says reading disk use needs nothing, which this line then denies: drop that half here
                off_lines.append(f"{base.replace(HOST_DISK_NEEDS_NOTHING, '', 1)}; {note}; to watch its disk use, delete the "
                                 "first character of this line (the #)")
            else:
                off_lines.append(base.replace("; to watch its disk use", f"; {note}; to watch its disk use", 1))
        else:
            if has_impact:
                off_lines.append(base + "; to watch its disk use, delete the first character of this line (the #)")
            else:
                off_lines.append(base)
    return on_lines, off_lines


def extra_impact_lines(found: Found, install: str = "docker", for_s: Optional[int] = None,
                       has_impact: bool = False) -> list:
    """Hook for detect-write to add extra lines to the `impact:` block (or `#impact:` when `has_impact` is False)."""
    return []


def disk_extra_lines(has_impact: bool, disk_off: list, extra_imp: list) -> tuple:
    if has_impact:
        return ()
    return tuple(disk_off) + tuple(extra_imp)


def actions_off_header(n: int, mount: str = "") -> str:
    """No restart action is drafted but a log folder has one: the `actions:` line itself is off, with its n lines."""
    m = mount.replace("{folder}", "<folder>")
    return off("actions:   # <- to trim the rotated logs of a log folder (no service here may be restarted by a draft, so "
               f"this block holds only that), {m}delete the first character (the #, nothing else) of this line and of "
               f"the next {n} line(s)")


def compress_lines(logs: list, restartable: bool, mount: str = "") -> list:
    """Each log folder's compress_logs action, `off(...)`, ready to run on its own (`mode: "auto"`: the verb needs no
    word and the driver keeps the content). It stays a comment until the owner allows writes to the folder. When a real
    `actions:` block exists each line names its own switch-on; when the block's header is off, that header says it for
    all of them."""
    return [off(f"  {q(aid)}: {{verb: \"compress_logs\", targets: [{', '.join(q(f) for f in fids)}], folder: {q(path)}, "
                f"ratio: 0.85, mode: \"auto\", budget: \"2/h\"}}   # <- log folder {path}; "
                + (f"once you allow writes to this folder, delete the first character of this line (the #) and "
                   "Clockbot compresses rotated logs on its own. To allow writes: "
                   + mount.replace('{folder}', path).removesuffix(", then ").removesuffix(" then ")
                   if restartable else
                   "once you allow writes to this folder, delete the # (see the `actions:` line above) and Clockbot "
                   "compresses rotated logs on its own"))
            for path, fids, aid in logs]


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


def repeat_interval_info(config_text: str):
    """-> (seconds | None, used_default). The largest `repeat_interval` anywhere in an Alertmanager config (the top
    route and every nested route), in seconds: the largest, so an alert is never expired before its slowest
    re-notification. When the top `route:` block sets none of its own, every route that sets none inherits
    Alertmanager's 4 h default, so 14400 counts too. A config with no block-style `route:` gives what is written."""
    lines = config_text.splitlines()
    best = None
    for line in lines:
        m = re.match(r"\s*(?:-\s*)?repeat_interval:\s*([^#\s][^#]*?)\s*(?:#.*)?$", line)
        if not m:
            continue
        v = parse_duration_s(m.group(1))
        if v is not None and (best is None or v > best):
            best = v
    top_sets = None
    for i, line in enumerate(lines):
        if not re.fullmatch(r"route:\s*(?:#.*)?", line):
            continue
        top_sets, base = False, None
        for ln in lines[i + 1:]:
            if not ln.strip() or ln.lstrip().startswith("#"):
                continue
            indent = len(ln) - len(ln.lstrip())
            if indent == 0:
                break
            if base is None:
                base = indent
            if indent < base:
                break
            if indent == base and re.match(r"\s*repeat_interval:", ln):
                top_sets = True
                break
        break
    if top_sets is False:
        return max(best or 0, AM_DEFAULT_REPEAT_S), True
    return best, False


def repeat_interval_s(config_text: str) -> Optional[int]:
    return repeat_interval_info(config_text)[0]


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
    """-> (repeat_interval seconds | None, note for the summary, used the 4 h default)."""
    path = _config_host_path(svc)
    if path is None:
        return None, "the Alertmanager config is not a bind mount init can see", False
    text = read_file(path)
    if text is None:
        return None, "the Alertmanager config could not be read on this host", False
    v, used_default = repeat_interval_info(text)
    if v is None:
        return None, "the Alertmanager config has no block-style `route:` and no repeat_interval init can read", False
    return v, "", used_default


def _networks_of(services: dict) -> list:
    """The user-defined networks the app's containers are on (`p_default`), sorted; only names that are id-shaped and
    that the setup file would not read as a secret, since init prints them."""
    names = set()
    for svc in services.values():
        for ins in svc.inspect:
            nets = _get(ins, "NetworkSettings", "Networks")
            for n in (nets if isinstance(nets, dict) else {}):
                if isinstance(n, str) and n not in ("bridge", "host", "none") and _is_id(n) and not secret_rule(n):
                    names.add(n)
    return sorted(names)


def _service_networks(svc: "Svc") -> list:
    """The user-defined networks one service's containers are on, by the same rule as `_networks_of`."""
    names = set()
    for ins in svc.inspect:
        nets = _get(ins, "NetworkSettings", "Networks")
        for n in (nets if isinstance(nets, dict) else {}):
            if isinstance(n, str) and n not in ("bridge", "host", "none") and _is_id(n) and not secret_rule(n):
                names.add(n)
    return sorted(names)


def pick_network(found: Found) -> Optional[str]:
    """The one network to name in APP_NETWORK: the one that carries the most services that have a health URL (the ops
    API reads those), then the most services, then the first in alphabetical order. None when no name is readable."""
    probed = {s.name for s in found.services.values() if s.health_url}
    best = None
    for net in found.networks:
        on = [s for s in found.services.values() if net in _service_networks(s)]
        key = (-len([s for s in on if s.name in probed]), -len(on), net)
        if best is None or key < best[0]:
            best = (key, net)
    return best[1] if best else None


def _network_words(found: Found):
    """-> (names text, plural)."""
    if not found.networks:
        return "(init could not read its name)", False
    return ", ".join(f"`{n}`" for n in found.networks), len(found.networks) > 1


# ---- discovery ---------------------------------------------------------------------------------------
def discover(run: Run, fetch: Fetch, read_file: ReadFile, app: Optional[str] = None,
             clock: Callable[[], float] = time.monotonic, progress: Callable[[str], None] = lambda _m: None,
             units_hint: bool = False, reach: Reach = default_reach) -> Found:
    if app is not None and not _is_project(app):
        raise Refusal("--app names a Compose project: letters, digits, `_`, `.` or `-`, 63 characters at most, "
                      "starting with a letter or digit")
    if app is not None and secret_rule(app):
        raise Refusal(f"--app: that project name looks like a secret to the setup file ({secret_rule(app)}). "
                      + PROJECT_FIX)
    skipped: list = []
    ids = []
    for row in list_containers(run, app):
        cid = row.get("ID")
        if isinstance(cid, str) and CONTAINER_ID_RE.fullmatch(cid):
            ids.append(cid)
    infos = inspect_containers(run, ids) if ids else []
    refused: list = []
    projects = group_projects(infos, skipped, refused)
    listing = "".join("\n  " + s for s in skipped)
    if not projects and refused:
        ids_text = ", ".join(c for c, _w in refused)
        raise Refusal(f"found a Compose app (container {ids_text}), but its project name looks like a secret to the "
                      f"setup file ({refused[0][1]}), so init cannot draft it. " + PROJECT_FIX)
    if not projects and app is not None:
        # --app read only that project's containers: nothing else on the host was listed, so there is nothing to show
        raise Refusal(f"no container of the Compose project {app} found (running or stopped). `docker compose ls -a` "
                      "lists the projects Docker knows; --app takes the name in its first column" + listing)
    if not projects:
        raise NoApp("no Compose app found; init for systemd comes later, or name the app with --app "
                    "(containers started with plain `docker run` are not supported yet)" + listing,
                    "there is no Docker Compose app on this machine")
    if app is None:
        if len(projects) > 1:
            raise Refusal("several Compose apps are running; name one with --app <name>"
                          + (" or name your systemd units with --unit <name>.service" if units_hint else "") + ":\n"
                          + "\n".join(f"  {p}" for p in sorted(projects)))
        project = next(iter(projects))
    else:
        if app not in projects:
            raise Refusal(f"no running Compose app named {app}; found:\n"
                          + "\n".join(f"  {p}" for p in sorted(projects)))
        project = app
    notes: list = []
    services = build_services(projects[project], skipped, notes)
    if not services:
        raise Refusal("the Compose app has no service whose name is id-shaped; nothing to write"
                      + "".join("\n  " + s for s in skipped))
    found = Found(project=project, services=services, skipped=skipped, notes=notes)
    found.networks = _networks_of(services)
    deadline = clock() + PROBE_BUDGET_S
    not_asked: list = []
    for s in services.values():
        if not probe_health(s, fetch, clock, deadline, progress, reach, host_install=units_hint):
            not_asked.append(s.name)
    if not_asked:
        notes.append(f"health probing stopped at the {PROBE_BUDGET_S} s limit; not asked (or not finished): "
                     + ", ".join(not_asked))
    for s in services.values():
        s.dropped_deps = [services[d].fid for d in s.depends_on if not services[d].health_url]
    healthy = {s.name for s in services.values() if s.health_url}
    acyclic = filter_depends_on({name: s.depends_on for name, s in services.items()}, healthy)
    for name, s in services.items():
        s.depends_on = acyclic[name]
    for s in services.values():
        for line in s.path_notes:
            notes.append(f"service {s.name}: {line}")
        if s.start_period_s is not None and start_s_from_healthcheck(s.start_period_s) is None:
            notes.append(f"service {s.name}: its Docker healthcheck start_period is {s.start_period_s:g} s; the "
                         f"{START_S_DEFAULT} s default for start_s covers it, so no start_s is written")
    stopped = [s.name for s in services.values() if not s.running]
    if stopped:
        notes.append("not running now (kept in the draft, not asked for health): " + ", ".join(stopped))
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
            found.repeat_interval_s, found.am_note, found.am_used_default = read_alertmanager_interval(s, read_file)
            if found.repeat_interval_s is None:
                found.repeat_interval_s = AM_DEFAULT_REPEAT_S      # z16: Alertmanager's own 4 h, + 900 s later
                found.am_guessed = True
    for s in services.values():
        if s.kind == "database":
            continue
        if len(f"restart_{s.fid}") > ACTION_ID_MAX:
            skipped.append(f"service {s.name}: no restart action: skipped: its action id would be over "
                           f"{ACTION_ID_MAX} characters")
            continue
        why = secret_rule(f"restart_{s.fid}")
        if why:
            skipped.append(f"service `{s.name}`: no restart action: skipped: its action id (restart_ plus the "
                           f"service id) looks like a secret to the setup file ({why})")
            continue
        found.restartable.append(s)
    plan_starts(found, services, skipped, "service")
    return found


def plan_starts(found: Found, services: dict, skipped: list, noun: str) -> None:
    """Which services get a `start` action: every one (a database too) except a clustered or replicated store, an id that
    would be too long and an id that looks like a secret. Fills `found.startable` and `found.clustered`, and adds a line to
    `skipped` for each service left out. `noun` is "service" (Docker) or "unit" (host)."""
    for s in services.values():
        if is_clustered(s.name, s.image_raw, s.kind):
            found.clustered.append(s)
            skipped.append(f"{noun} `{s.name}`: no start action: it looks like a clustered or replicated store, and "
                           "starting one member on its own can split the cluster")
            continue
        if len(f"start_{s.fid}") > ACTION_ID_MAX:
            skipped.append(f"{noun} {s.name}: no start action: skipped: its action id would be over "
                           f"{ACTION_ID_MAX} characters")
            continue
        why = secret_rule(f"start_{s.fid}")
        if why:
            skipped.append(f"{noun} `{s.name}`: no start action: skipped: its action id (start_ plus the "
                           f"service id) looks like a secret to the setup file ({why})")
            continue
        found.startable.append(s)


def database_comment(found: Found, s, where: str) -> str:
    """The comment above `stateful: true`. `where` says what the guess came from ("image name or ports"). A database that
    has a `start_<id>` action is started after a crash or OOM kill and never restarted; one left without a start action (a
    clustered store, an id that cannot be used) has neither."""
    head = f"    # Looks like a database or cache (from its {where}): Clockbot never restarts it on its own"
    if s.name in {x.name for x in found.startable}:
        return (f"{head}; `start_<id>` below starts it only after a crash or OOM kill. Change this if it is wrong.")
    return f"{head}, and no start action is drafted for it. Change this if it is wrong."


def database_summary(found: Found, s) -> str:
    """init's summary words for a service read as a database or cache."""
    if s.name in {x.name for x in found.startable}:
        return "looks like a database or cache: no restart action; started only after a crash"
    return "looks like a database or cache: no restart action, no start action"


def start_lines(found: Found) -> list:
    """Each service's `start` action (a database too) and, for a clustered store, the note that it has none. A start runs
    on its own, but only after the platform's own record says the service crashed (an OOM kill, a crash exit code); a clean
    stop (yours, a backup's, a restore's) pages instead. One try an hour."""
    out = []
    if found.startable:
        out.append(f"  # Each start_<service> action below: {START_NOTE}.")   # one note for all: a big app's draft must stay under the loader's size limit
    for s in found.startable:
        out.append(f"  {q('start_' + s.fid)}: {{verb: \"start\", targets: [{q(s.fid)}], mode: \"auto\", budget: \"1/h\"}}")
    for s in found.clustered:
        out.append(f"  # no start action for {s.fid}: it looks like a clustered or replicated store, and starting one member on "
                   "its own can split the cluster; a person decides")
    return out


# ---- the draft ---------------------------------------------------------------------------------------
def q(value: str) -> str:
    """A YAML double-quoted scalar."""
    return json.dumps(value, ensure_ascii=True)


def start_s_from_healthcheck(start_period_s: Optional[float]) -> Optional[int]:
    """The `start_s` to write for a Docker healthcheck `start_period`, or None to leave the key out: nothing at or below
    the setup file's 120 s default; above it, the period rounded up to a multiple of 10 s, 600 s at most (the file's limit)."""
    if start_period_s is None or start_period_s <= START_S_DEFAULT:
        return None
    return min(START_S_MAX, int(math.ceil(start_period_s / 10.0)) * 10)


def resolve_after(found: Found):
    """-> (seconds | None, clamp note). Contract z16: repeat_interval + 900 s, or None to leave the key out."""
    if found.repeat_interval_s is None:
        return None, ""
    v = found.repeat_interval_s + RESOLVE_PAD_S
    if v > RESOLVE_MAX_S:
        return RESOLVE_MAX_S, (f"the file's limit is {RESOLVE_MAX_S} s; repeat_interval + {RESOLVE_PAD_S} s "
                               f"would be {v} s")
    return v, ""


def _container_port(s: Svc) -> Optional[int]:
    default = TOOL_DEFAULT_PORT.get(s.kind or "")
    if default in s.exposed:
        return default
    return s.exposed[0] if s.exposed else None


def render(found: Found, install: str = "docker") -> str:
    L: list = []
    add = L.append
    restart_ids = {s.name for s in found.restartable}
    fid = {s.name: s.fid for s in found.services.values()}
    add("# clockbot.yaml: a first draft written by `python tools/setup.py init`, from the running containers.")
    add("# init only read. A line starting with # is something it could not read: you decide it.")
    add("# Every restart is written in watch mode (Clockbot looks and pages; it changes nothing). A start action runs on its own,")
    add("# but only after a crash or OOM kill; a clean stop pages you. A log compression line is written auto but stays")
    add("# commented until you allow writes to its folder.")
    add("version: 1")
    add("app:")
    add(f"  name: {q(found.project)}")
    add("  # You write the description. It is shown to the model: say what the app is for, 300 characters at most.")
    add('  description: ""')
    add("services:")
    if any(s.health_url for s in found.services.values()):
        names, many = _network_words(found)
        if install == "host":
            add(f"  # The health URLs below are Compose service names: they resolve only on the app's Compose "
                f"network{'s' if many else ''} {names}. Clockbot on the host cannot resolve them: change each one to "
                "an address the host can reach.")
        else:
            add(f"  # The health URLs below are Compose service names: they resolve only on the app's Compose "
                f"network{'s' if many else ''} {names}; the ops API must join {'one of them' if many else 'it'}.")
    for s in found.services.values():
        add(f"  {q(s.fid)}:")
        facts = []
        if s.image:
            facts.append(f"image {s.image}")
        if s.exposed:
            facts.append("ports " + ", ".join(str(p) for p in s.exposed))
        if s.restart_policy:
            facts.append(f"restart policy {s.restart_policy}")
        if s.has_healthcheck:
            facts.append("has a Docker healthcheck")
        if not s.running:
            facts.append("NOT RUNNING when init looked")
        if facts:
            add("    # found: " + "; ".join(facts))
        add(f"    platform: {{kind: \"docker\", project: {q(found.project)}, service: {q(s.name)}}}")
        if s.health_url:
            add(f"    health: {q(s.health_url)}")
        elif s.kind == "database":
            port = preferred_store_port(s)
            port_text = str(port) if port else "<port>"
            if usable_host(s.name):
                add(off(f"    health: {q(f'tcp://{s.name}:{port_text}')}   # <- a database does not answer HTTP; write a "
                        "tcp:// address if you want it probed, then delete the first character of this line (the #)"))
            else:
                add("    # No health URL: a database does not answer HTTP, and its name is not a usable host name on "
                    f"the network. To have it probed, write a line  health: \"tcp://<a usable host name>:{port_text}\"  here.")
        else:
            why = s.health_note or "no health URL found"
            port = str(s.exposed[0]) if s.exposed else "<port>"
            host = s.name if usable_host(s.name) else "<a usable host name>"
            add(f"    # No health URL found ({why}). To add one, write a line  health: \"<the URL the ops API "
                f"would use on the app's network>\"  here, for example \"http://{host}:{port}/<your path>\".")
        if s.depends_on:
            add("    depends_on: [" + ", ".join(q(fid[d]) for d in s.depends_on) + "]")
        if s.dropped_deps:
            many = len(s.dropped_deps) > 1
            names = ", ".join(q(d) for d in s.dropped_deps)
            tail = ("add it to the depends_on line above." if not many and s.depends_on else
                    "add them to the depends_on line above." if s.depends_on else
                    f"write  depends_on: [{names}]  here.")
            add(f"    # Compose says this service depends on {names}, which {'have' if many else 'has'} no health "
                f"line yet, so depends_on is not written for {'them' if many else 'it'}. Once {'they have' if many else 'it has'}"
                f" one, {tail}")
        if s.kind == "database":
            add(database_comment(found, s, "image name or ports"))
            add("    stateful: true")
        elif s.name in restart_ids:
            add(off("    stateless: true   # <- lets a restart of this service run on its own (mode auto) instead of "
                    "stopping at ask; say it only if a restart loses nothing, then delete the first character of this "
                    "line (the #)"))
        add('    logs: "docker"')
        sv = start_s_from_healthcheck(s.start_period_s)
        if sv is not None:
            over = (f"; its start_period is {s.start_period_s:g} s, over the file's limit of {START_S_MAX} s"
                    if s.start_period_s > START_S_MAX else f" ({s.start_period_s:g} s)")
            add(f"    start_s: {sv}   # from its Docker healthcheck start_period{over}")
    withhealth = [s for s in found.services.values() if s.health_url]
    logs = log_folders(found)
    where = log_where(install)
    mount = MOUNT_FIRST if install == "docker" else HOST_WRITE_FIRST
    for_s = front_for_s(list(found.services.values()))
    has_impact = bool(withhealth) or found.front is not None
    disk_on, disk_off = split_disk_lines(logs, where, install, found.disk_ratios, has_impact=has_impact, for_s=for_s)
    extra_imp = extra_impact_lines(found, install=install, for_s=for_s, has_impact=has_impact)
    if has_impact:
        add("impact:     # \"customers are fine\" when these hold; a missing value is unknown, never fine")
        for line in up_impact_lines(withhealth):
            add(line)
        if found.front is not None:
            add("  - " + front_impact(for_s))
        for line in disk_on:
            add(line)
        for line in disk_off:
            add(off(line))
        for line in extra_imp:
            add(line)
    for ln in front_readings(found.front, for_s, has_impact,
                             disk_extra_lines(has_impact, disk_off, extra_imp),
                             front_note=found.front_note):
        add(ln)
    if found.prometheus is not None:
        p = found.prometheus
        port = _container_port(p)
        if port is not None and not usable_host(p.name):
            add(f"# Prometheus found as service {p.name}, but that is not a usable host name, so no prometheus: block "
                "is written. To use it, write one with  url: \"http://<a usable host name>:<its port>\"  here.")
        elif port is not None:
            add("prometheus:")
            add(f"  url: {q(f'http://{p.name}:{port}')}")
            for x in found.extra_prometheus:
                add(f"  # another Prometheus is also running (service {x.name}); init used {p.name}")
        else:
            add(f"# Prometheus found as service {p.name}, but no port is known. To use it, write a block  "
                f"prometheus: with  url: \"http://{p.name}:<its port>\"  here.")
    add("alerts:")
    add("  sources:")
    add('    - {id: "builtin", kind: "builtin", rules: "on"}')
    secs, _ = resolve_after(found)
    for s, sid, env in found.alert_tools:
        label = s.kind.replace("_", " ")
        add(f"    # {label} found as service {s.name}. To receive its alerts: delete the first character (the #) of the next line, "
            "set the env var to a secret you choose, and follow the steps init printed for its settings.")
        if s.kind == "alertmanager":
            extra = f", resolve_after_s: {secs}" if (secs is not None and sid == "am") else ""
            add(off(f"    - {{id: {q(sid)}, kind: \"alertmanager\", secret_env: {q(env)}, "
                    f"service_label: \"service\"{extra}}}   # <- service_label: the label your alert rules use "
                    "for the service name"))
        elif s.kind == "grafana":
            add(off(f"    - {{id: {q(sid)}, kind: \"grafana\", secret_env: {q(env)}, auth: \"bearer\"}}   "
                    "# <- auth: bearer, or signature if you set a signing key in Grafana; service_label defaults to "
                    "service"))
        else:
            add(off(f"    - {{id: {q(sid)}, kind: \"uptime_kuma\", secret_env: {q(env)}}}"))
    if found.restartable or found.startable:
        add("actions:")
        for s in found.restartable:
            add(f"  # restart stops at ask until service {s.fid} says stateless: true (the commented line above)")
            add(f"  {q('restart_' + s.fid)}: {{verb: \"restart\", targets: [{q(s.fid)}], mode: \"watch\", "
                "budget: \"2/h\"}")
        for ln in start_lines(found):
            add(ln)
    elif logs:
        for ln in start_lines(found):      # only the notes of a clustered store: no start action is written
            add(ln.lstrip())
        add(actions_off_header(len(logs), mount))
    else:
        for ln in start_lines(found):
            add(ln.lstrip())
        add("actions: {}   # no service here may be restarted by a draft; add actions by hand")
    for ln in compress_lines(logs, bool(found.restartable or found.startable), mount):
        add(ln)
    L += page_block(install)
    return "\n".join(L) + "\n"


# Where the ops API keeps its data, per install: the file page goes next to its own record of every page.
PAGE_FILE = {"docker": "/data/pages-sent.jsonl", "host": "/var/lib/clockbot-ops/pages-sent.jsonl"}


def page_block(install: str = "docker") -> list:
    """The `page:` line (a file page) and, above it, the three other ways to be paged, each a line to switch on (`off`):
    ntfy, Slack and a webhook. Above those, as notes: the env var each needs and where its value goes, how to apply it and
    the one-line test (clockbot.pages.testpage). The note right above the three lines says to delete the file's own page
    line first, so one of them is the file's only `page:` key (two on is the loader's duplicate-key refusal)."""
    if install == "host":
        where = "/etc/clockbot/ops.env (as root)"
        apply = "sudo bash deploy/host/install.sh <this file>"
        test = ("sudo env PYTHONPATH=/opt/clockbot/app /opt/clockbot/venv/bin/python -m clockbot.pages.testpage "
                "--env-file /etc/clockbot/ports.env --env-file /etc/clockbot/ops.env")
    else:
        where = DOCKER_DIR + "/ops.env"
        apply = f"docker compose -f {DOCKER_COMPOSE} up -d --force-recreate opsegressconf opsegress opsapi"
        test = f"docker compose -f {DOCKER_COMPOSE} exec opsapi python -m clockbot.pages.testpage"
    return [
        "# Where a page goes. Every page is in the dashboard; the page line says where a copy goes too. The page line at the",
        "# end of this block appends each page to a file next to the ops API's own record. To be paged on your phone, in Slack",
        f"# or by your own service, switch on one of the three lines below it and put its value in {where},",
        "# one NAME=value per line:",
        "# ntfy: NTFY_URL=https://ntfy.sh/<a long random topic>   (your server's topic URL if you run ntfy; ?auth=<token> rides along)",
        "# Slack: SLACK_WEBHOOK_URL=https://hooks.slack.com/services/...   (a Slack incoming webhook; the URL is the secret)",
        "# A webhook: PAGE_WEBHOOK_URL=https://...   PAGE_WEBHOOK_SECRET=<32 or more random characters>   (JSON, signed with",
        "# X-Clockbot-Signature: sha256=<HMAC-SHA256 of '<X-Clockbot-Timestamp>.<body>'>; leave secret_env out to send unsigned).",
        "# Your receiver compares the signature in constant time, refuses a timestamp over 300 s from now and drops a",
        "# signature it has seen (a retry resends it). The reference is clockbot/alerts/adapters/generic.py and replay.py.",
        "# https anywhere; plain http only to a private address or name. Then apply it and send one test page:",
        f"# 1. {apply}",
        f"# 2. {test}",
        "# To switch one on: delete the page line below, then the first character (the #) of one of these three lines",
        "# (switching on two of them is refused: a file has one page line):",
        off('page: {kind: "ntfy", url_env: "NTFY_URL"}'),
        off('page: {kind: "slack", url_env: "SLACK_WEBHOOK_URL"}'),
        off('page: {kind: "webhook", url_env: "PAGE_WEBHOOK_URL", secret_env: "PAGE_WEBHOOK_SECRET"}'),
        f'page: {{kind: "file", path: "{PAGE_FILE.get(install, PAGE_FILE["docker"])}"}}',
    ]


# ---- the summary the owner reads ---------------------------------------------------------------------
def snippets(found: Found, install: str = "docker") -> list:
    out: list = []
    for s, sid, env in found.alert_tools:
        # the Docker install's ops API is `opsapi` on the app's network (deploy/docker/compose.yml), port 7000
        url = (f"http://opsapi:7000/v1/alerts/in/{sid}" if install == "docker"
               else f"http://<ops API host>:<port>/v1/alerts/in/{sid}")
        if s.kind == "alertmanager":
            out += [
                f"Alertmanager (service {s.name}): merge these three steps into your existing config, then reload "
                f"it. Put the same secret in the file named in step 1 and in the env var {env} the ops API reads.",
                "  Do not paste a second `route:` or `receivers:` block: a config with two of them is refused.",
                '  1. Under your existing `receivers:` add:',
                '       - name: "clockbot"',
                "         webhook_configs:",
                f'           - url: "{url}"',
                "             send_resolved: true",
                "             http_config:",
                "               authorization:",
                "                 type: Bearer",
                '                 credentials_file: "/etc/alertmanager/clockbot-token"',
                "  2. Make this the FIRST entry of `route.routes:` (create `routes:` under `route:` if it is absent):",
                '       - receiver: "clockbot"',
                "         continue: true",
                "  3. Make this the LAST entry of `route.routes:`, using the receiver your `route:` has now, so an "
                "alert that no other route matches still reaches you:",
                '       - receiver: "<your current route receiver>"',
                "  The merged route looks like:",
                "       route:",
                '         receiver: "<your current route receiver>"',
                "         routes:",
                '           - receiver: "clockbot"',
                "             continue: true",
                "           - ... your own routes, unchanged ...",
                '           - receiver: "<your current route receiver>"',
            ]
        elif s.kind == "grafana":
            out += [
                f"Grafana (service {s.name}): Alerts & IRM, Alerting, Notification configuration, Contact points "
                "tab: add a Webhook contact point.",
                f"  URL: {url}",
                f"  Under Optional settings: Authentication Header Scheme = Bearer, Authentication Header "
                f"Credentials = the secret in the env var {env}.",
                "  Then route your alert rules to it in a notification policy (Notification policies tab).",
            ]
        else:
            out += [
                f"Uptime Kuma (service {s.name}): Settings, Notifications, Setup Notification, type Webhook:",
                f"  Post URL: {url}   (Uptime Kuma 2.x: keep HTTP Method on POST)",
                "  Request Body: Preset - application/json",
                f'  Turn on Additional Headers and enter: {{"Authorization": "Bearer <the secret in the env var '
                f'{env}>"}}',
                "  Then turn it on for the monitors you want paged.",
            ]
        out.append("")
    return out


def summary(found: Found, out_path: str, wrote: str, note: str = "", install: str = "docker") -> list:
    L: list = [f"Found Compose app {found.project}: {len(found.services)} service(s)."]
    for s in found.services.values():
        bits = [f"image {s.image}"] if s.image else []
        bits.append("ports " + (", ".join(str(p) for p in s.exposed) if s.exposed else "none exposed"))
        if s.published:
            bits.append("published " + ", ".join(sorted({str(hp) for _ip, hp, _cp in s.published}, key=int)))
        if s.kind == "database":
            bits.append(database_summary(found, s))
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
    if found.memory:
        L.append("Memory now (memory_ratio as Clockbot reads it; MemoryHigh fires at 0.90 and rising, or 0.97):")
        L += found.memory
    if found.notes:
        L.append("Notes:")
        L += [f"  {x}" for x in found.notes]
    if found.skipped:
        L.append("Skipped:")
        L += [f"  {x}" for x in found.skipped]
    L += front_summary_lines(found)
    L += disk_summary_lines(found, install)
    L += writable_docker_note(install)
    L.append("")
    L.append("You decide these (each is a commented line, or an empty value, in the file):")
    n = 1
    L.append(f"  {n}. app.description: write what the app is for (shown to the model, 300 characters at most)")
    if found.restartable:
        n += 1
        L.append(f"  {n}. services.<name>.stateless, for {', '.join(s.fid for s in found.restartable)}: only you can "
                 "say a service is safe to restart without losing data; until then its restart action stops at ask")
    for s in found.services.values():
        if s.dropped_deps:
            n += 1
            many = len(s.dropped_deps) > 1
            L.append(f"  {n}. services.{s.fid}.depends_on: Compose says it depends on {', '.join(s.dropped_deps)}, "
                     f"which {'have' if many else 'has'} no health line, so {'they are' if many else 'it is'} not "
                     "written (the setup file refuses a dependency that can never be seen healthy); give "
                     f"{'them' if many else 'it'} a health line, then add {'them' if many else 'it'}")
    for s in found.services.values():
        if not s.health_url:
            n += 1
            L.append(f"  {n}. services.{s.fid}.health: not found ({s.health_note or 'no health URL found'}); "
                     "write the URL the ops API would use on the app's network")
    for s, sid, env in found.alert_tools:
        n += 1
        L.append(f"  {n}. alerts.sources: {s.kind.replace('_', ' ')} (service {s.name}) is a commented entry; "
                 f"delete the first character (the #) of that line and set {env} to switch it on")
        if s.kind == "alertmanager" and sid == "am":
            secs, clamp = resolve_after(found)
            if secs is not None and clamp:
                L.append(f"     resolve_after_s is {secs} ({clamp})")
            elif found.am_guessed:
                L.append(f"     resolve_after_s is {secs}: {found.am_note}; {secs} = Alertmanager's own default of 4 h "
                         f"+ {RESOLVE_PAD_S} s, written out so it does not depend on the loader's default; raise it "
                         "if your repeat_interval is longer")
            elif found.am_used_default:
                L.append(f"     resolve_after_s is {secs}: the top route sets no repeat_interval, so Alertmanager's "
                         f"own {AM_DEFAULT_REPEAT_S} s (4 h) counts, + {RESOLVE_PAD_S} s")
            else:
                L.append(f"     resolve_after_s is {secs} (its largest repeat_interval + {RESOLVE_PAD_S} s)")
    for path, fids, aid in log_folders(found):
        n += 1
        names = ", ".join(fids)
        if install == "host":
            ratio = found.disk_ratios.get(path)
            has_impact = any(s.health_url for s in found.services.values()) or found.front is not None
            is_on = disk_line_on("host", ratio, has_impact, path)
            L.append(f"  {n}. " + host_log_summary(path, f"service {names}", disk_on=is_on))
        else:
            line = f"- {{type: bind, source: {path}, target: {path}, read_only: true, bind: {{create_host_path: false}}}}"
            L.append(f"  {n}. log folder {path} (service {names}): to read its disk use or trim its rotated logs, first "
                     f"mount it into the ops API: add this under `opsapi:` `volumes:` in deploy/docker/compose.yml:  "
                     f"{line}  (read-only is enough to read the disk; compress_logs needs the same line writable, "
                     "without read_only), then delete the first character (the #) of its commented lines in the file (the ones "
                     "under impact: and under actions:); until then the ops API "
                     "refuses to start on a disk it cannot see. See deploy/docker/README.md, \"Disks and log folders\"")
    n += 1
    L.append(f"  {n}. " + front_decision(found.front, any(s.health_url for s in found.services.values()) or found.front is not None,
                                          auto_found=bool(found.front_note and found.front is not None)))
    n += 1
    L.append(f"  {n}. page: a file page is written; to be paged on your phone, in Slack or by a webhook, delete the "
             "page line, then the first character (the #) of one of the page lines above it (the comment above them "
             "gives the env var to set, where its value goes, how to apply it and the one-line test page)")
    L.append("")
    L += network_lines(found, install)
    L += snippets(found, install)
    L.append(wrote)
    if note:
        L.append(note)
    L += next_steps(found, out_path, install)
    L += unwatched.init_lines(found, found.front, docker=True)   # the Not watched list ends the summary
    return L


def writable_docker_note(install: str) -> list:
    """A Docker app gets no `writable` readings: whether the app's user can write a folder is read inside the app's
    container, and that needs `docker exec` there, a new privilege Clockbot does not take. One note says so, and how to look by hand."""
    if install != "docker":
        return []
    return ["Data folders: no `writable` readings are written for a Docker app. Reading a folder inside the app's container "
            "needs `docker exec` in it, which is a new privilege Clockbot does not take. To watch a data folder by hand, run "
            "`docker exec <container> sh -c 'test -w <folder> && echo yes'` now and then (it prints yes while the app's user "
            "can write there), or mount the folder into the ops API to watch its disk use (see deploy/docker/README.md)."]


def front_summary(front: Optional[Front]) -> list:
    if front is None:
        return ["Front door: none written. Only the services' own health URLs are watched, and a service's own port can "
                "answer 200 while the address your customers use redirects somewhere that does not work."]
    return [f"Front door: {front.url} asked once from this machine ({front.result}); written as the reading front_door "
            "with an impact line."]


def front_summary_lines(found: Found, front: Optional[Front] = None) -> list:
    """The summary's front-door lines. `front` is the effective front door (an auto-found one the caller passes when
    `found.front` holds only the --front-door flag value), so a kept flag door is never reported as "none written"."""
    eff = found.front if front is None else front
    out = [found.front_outcome] if found.front_outcome else front_summary(eff)
    if found.front_check_note:
        out.append(found.front_check_note)
    return out


def disk_summary_lines(found: Found, install: str, front: Optional[Front] = None) -> list:
    """One line per host log folder under DISK_AUTO_ON_MAX_RATIO, saying what the file holds: `disk_line_on`, the
    predicate `render` wrote the line under, decides which ("written under impact:" only when the line is really ON;
    a folder the ops API's user may not reach is "kept commented")."""
    if install != "host":
        return []
    eff = found.front if front is None else front
    has_impact = any(s.health_url for s in found.services.values()) or eff is not None
    if not has_impact:
        return []
    out: list = []
    for path, _fids, _aid in log_folders(found):
        ratio = found.disk_ratios.get(path)
        if disk_line_on(install, ratio, has_impact, path):
            out.append(f"Disk {path}: {ratio:.2f} used at setup (below {DISK_AUTO_ON_MAX_RATIO}); written under "
                       f"impact: as disk.{path}.used_ratio < 0.9.")
        elif ratio is not None and ratio < DISK_AUTO_ON_MAX_RATIO and not disk_path_ok(path):
            out.append(f"Disk {path}: {ratio:.2f} used at setup (below {DISK_AUTO_ON_MAX_RATIO}); kept commented: the ops "
                       "API's user may not reach this folder.")
    return out


def front_decision(front: Optional[Front], impact_listed: bool = True, auto_found: bool = False) -> str:
    if front is None:
        return (f"readings.front_door: a commented block of {len(front_block(None))} lines; write your site's "
                "public URL in it and delete the first character (the #) of each of those lines"
                + ("" if impact_listed else " and of the `impact:` line above them")
                + " (or run init again with --front-door <url>) to watch the address customers use")
    if front.ok:
        src = "from the web-front config" if auto_found else "from your --front-door"
        return f"readings.front_door: written {src}; nothing to decide unless the URL is not the public one"
    return (f"readings.front_door.probe: init got no 2xx from {front.url} ({front.cause}); check the URL is the public "
            "one before you rely on it")


DOCKER_DIR = "deploy/docker"
DOCKER_FILE = DOCKER_DIR + "/clockbot.yaml"        # what deploy/docker/compose.yml reads (CLOCKBOT_FILE changes it)
DOCKER_ENV = DOCKER_DIR + "/.env"
DOCKER_COMPOSE = DOCKER_DIR + "/compose.yml"
HOST_CHECK = ("python3 -m venv .venv && .venv/bin/pip install -r requirements.txt && "
              ".venv/bin/python tools/setup.py check")
HOST_README = "deploy/host/README.md"      # the host install's page (its first line is the heading "Install on a host")
CHECK_NOTE = ("(run it in Clockbot's Python environment: it loads the file with the real loader, then lists each "
              "service's built-in alert rules and each action's mode)")


def network_lines(found: Found, install: str) -> list:
    """Which network each service is on, and which one to name. Wording only: nothing here is read or run."""
    if not any(s.health_url for s in found.services.values()):
        return []
    if install == "host":
        return ["The health URLs are written as Compose service names (for example http://web:8000/...). Clockbot on the "
                "host cannot resolve them: change each one to an address the host can reach.", ""]
    if not found.networks:
        return ["The ops API must join the app's Compose network so the health URLs resolve (init could not read its "
                "name; `docker network ls` lists the networks).", ""]
    if len(found.networks) == 1:
        return [f"The app's services sit on the network `{found.networks[0]}`; the ops API joins it so the health URLs "
                f"resolve (step 4 below names it in {DOCKER_ENV}).", ""]
    pick = pick_network(found)
    out = ["The app's services sit on more than one network. The ops API joins ONE, and reads a health URL only when "
           "it shares a network with that service:"]
    for s in found.services.values():
        nets = _service_networks(s)
        out.append(f"  {s.name}: " + (", ".join(f"`{n}`" for n in nets) if nets else "(init could not read its network)")
                   + ("" if s.health_url else "   (no health URL written)"))
    probed = [s for s in found.services.values() if s.health_url]
    on_pick = [s for s in probed if pick in _service_networks(s)]
    if len(on_pick) == len(probed):
        out.append(f"Name `{pick}` (step 4 below): it carries every service that has a health URL.")
    else:
        off = [s.name for s in probed if s not in on_pick]
        out.append(f"Name `{pick}` (step 4 below): it carries the most services that have a health URL "
                   f"({len(on_pick)} of {len(probed)}). {', '.join(off)} {'is' if len(off) == 1 else 'are'} not on it, "
                   "so the ops API cannot reach "
                   f"{'its' if len(off) == 1 else 'their'} health URL{'' if len(off) == 1 else 's'} until you put the "
                   "ops API on that service's network too (`docker network connect <network> <ops API container>`).")
    out.append("")
    return out


def next_steps(found: Found, out_path: str, install: str) -> list:
    if install == "host":
        return [f"Next (host install): follow {HOST_README}. Check the file first; this works before Clockbot is "
                "installed (run it from the Clockbot folder; it needs python3 with venv):",
                f"  {HOST_CHECK} {out_path}"]
    here = os.path.normcase(os.path.abspath(out_path)) == os.path.normcase(os.path.abspath(DOCKER_FILE))
    net = pick_network(found)
    L = ["Next steps (Docker install: the commands of deploy/docker/README.md, in order; run them all from the Clockbot "
         "folder, the repository's root):"]
    n = 1
    if not here:
        L.append(f"  {n}. Answer the lines above in {out_path}, then put it where compose.yml reads it:")
        L.append(f"       cp {out_path} {DOCKER_FILE}")
    else:
        L.append(f"  {n}. Answer the lines above in {DOCKER_FILE}.")
    n += 1
    L.append(f"  {n}. python tools/setup.py check {DOCKER_FILE}   {CHECK_NOTE}")
    L.append(f"       chmod 644 {DOCKER_FILE}      (the containers run as an unprivileged user)")
    n += 1
    L.append(f"  {n}. python tools/setup.py {DOCKER_ENV}      (random keys; existing values are kept)")
    n += 1
    L.append(f"  {n}. echo APP_NETWORK={net if net else '<the app network: docker network ls>'} >> {DOCKER_ENV}")
    n += 1
    L.append(f"  {n}. docker compose -f {DOCKER_COMPOSE} up -d --build")
    L.append(f"       docker compose -f {DOCKER_COMPOSE} ps      (opsapi, agent and dashboard healthy; proxyconf exited 0)")
    return L


SKELETON_APP = "myapp"


def render_skeleton(front: Optional[Front] = None) -> str:
    """The host install's file when there is no Compose app to read: one placeholder service, every word a human writes
    left as a comment. It loads with the real loader and every action is in watch."""
    return "\n".join([
        "# clockbot.yaml: a skeleton written by `python tools/setup.py init --install host`. There was no Docker Compose app",
        "# to read, so every service below is a placeholder that you fill in by hand. A line starting with # is yours to decide.",
        "# Every action is written in watch mode (Clockbot looks and pages; it changes nothing).",
        "version: 1",
        "app:",
        f'  name: "{SKELETON_APP}"   # <- the name of your app',
        "  # You write the description. It is shown to the model: say what the app is for, 300 characters at most.",
        '  description: ""',
        "services:",
        f"  # One entry per thing Clockbot watches. Copy the block for each; replace `{SKELETON_APP}` (letters, digits, - and _).",
        f'  "{SKELETON_APP}":',
        f'    platform: {{kind: "systemd", unit: "{SKELETON_APP}.service"}}   # <- the systemd unit that runs it',
        '    # For something that only listens on a local port, use  platform: {kind: "process", port: 9000}  instead.',
        off('    health: "http://127.0.0.1:8080/healthz"   # <- the address Clockbot asks (or tcp://127.0.0.1:<port>); when you know it, delete the first character of this line (the #)'),
        off("    stateless: true   # <- lets a restart of this service run on its own (mode auto) instead of stopping at ask; say it only if a restart loses nothing, then delete the first character of this line (the #)"),
        off('    logs: "systemd"   # <- where its logs are read from; to set it, delete the first character of this line (the #)'),
        "actions:",
        f'  # Restart `{SKELETON_APP}`: starts in watch. Rename it together with the service above.',
        f'  "restart_{SKELETON_APP}": {{verb: "restart", targets: ["{SKELETON_APP}"], mode: "watch", budget: "2/h"}}',
        *(["impact:     # \"customers are fine\" when these hold; a missing value is unknown, never fine",
           "  - " + FRONT_IMPACT] if front is not None else []),
        *front_readings(front, None, False),
        *page_block("host"),
        "",
    ])


def skeleton_summary(reason: str, out_path: str, wrote: str, note: str = "", front: Optional[Front] = None) -> list:
    L = [f"No Compose app was read: {reason}. A host install does not need one.",
         wrote, ]
    if note:
        L.append(note)
    L += front_summary(front)
    L += ["The file is a skeleton: the service, its systemd unit, health address and logs are placeholders that are "
          "filled in by hand.",
          "You fill in:",
          f"  1. app.name and app.description",
          f"  2. services: rename `{SKELETON_APP}` to your app's name, set platform.unit to its systemd unit "
          "(copy the block for each service)",
          "  3. health (a commented line): the address Clockbot asks; without it the service is not probed",
          "  4. stateless: only you can say a service is safe to restart without losing data; until then its restart "
          "action stops at ask",
          "  5. impact and alerts: add them when you want them (see the host section of the README)",
          "  6. page: a file page is written; to be paged on your phone, in Slack or by a webhook, delete the page "
          "line, then the first character (the #) of one of the page lines above it (the comment above them gives the "
          "env var to set, where its value goes, how to apply it and the one-line test page)",
          "  7. " + front_decision(front, False), ""]
    L += next_steps(None, out_path, "host")
    L += unwatched.init_lines(None, front)          # the Not watched list ends this summary too
    return L


# ---- the command -------------------------------------------------------------------------------------
def resolve_page_ask(fetch, page_ask: Optional[Callable], ask_front: Optional[Callable] = None,
                     for_flag: bool = False) -> Optional[Callable]:
    """Use injected `page_ask` when given; use real `ask_page` only when `fetch` (and `ask_front` for --front-door)
    are the real network seams so offline unit tests never hit the network."""
    if page_ask is not None:
        return page_ask
    fname = getattr(fetch, "__name__", "")
    fmod = getattr(fetch, "__module__", "")
    is_real_fetch = (fname == "default_fetch" and fmod.endswith("init_docker")) or (
        fname == "host_fetch" and fmod.endswith("init_host"))
    if not is_real_fetch:
        return None
    if for_flag and ask_front is not None and ask_front is not ask_front_door:
        return None
    return ask_page


def _svc_root_url(s: Svc) -> Optional[str]:
    if not s.running or not s.published:
        return None
    target_cp = None
    if s.health_url:
        try:
            target_cp = urlsplit(s.health_url).port
        except ValueError:
            target_cp = None
    for ip, hp, cp in s.published:
        if target_cp is None or cp == target_cp:
            return f"http://{ip}:{hp}/"
    ip, hp, _cp = s.published[0]
    return f"http://{ip}:{hp}/"


def docker_app_target(found: Found) -> tuple:
    """-> (service, root_url) for the service's own page on Docker, or (None, None)."""
    svcs = [s for s in found.services.values() if s.running and s.kind != "database" and not is_web_front_image(s.image_raw)]
    for s in [x for x in svcs if x.health_url] + [x for x in svcs if not x.health_url]:
        u = _svc_root_url(s)
        if u is not None:
            return s, u
    return None, None


def docker_front_candidates(found: Found) -> list:
    """-> [(cand_url, cand_svc)] capped at MAX_FRONT_CANDIDATES."""
    out: list = []
    seen: set = set()
    fronts = [s for s in found.services.values() if s.running and is_web_front_image(s.image_raw) and s.published]
    if fronts:
        for s in fronts:
            for _ip, hp, _cp in s.published:
                u = f"http://127.0.0.1:{hp}/"
                if u not in seen:
                    seen.add(u)
                    out.append((u, s))
                if len(out) >= MAX_FRONT_CANDIDATES:
                    return out
        return out
    for s in found.services.values():
        if s.running and s.health_url and s.published:
            u = _svc_root_url(s)
            if u is not None:
                hp = urlsplit(u).port
                cand = f"http://127.0.0.1:{hp}/"
                if cand not in seen:
                    seen.add(cand)
                    out.append((cand, s))
                if len(out) >= MAX_FRONT_CANDIDATES:
                    return out
    return out


def check_front_door_same_app(url: str, app_svc, app_url: Optional[str], page_ask: Optional[Callable],
                              front: Optional[Front]) -> str:
    """Run the same-app test for an explicit --front-door URL; returns one summary note on failure, else ''."""
    if page_ask is None or app_svc is None or app_url is None:
        return ""
    if front is not None and not front.ok:
        return ""
    cand_res = page_ask(url, FRONT_TIMEOUT_S)
    app_res = page_ask(app_url, FRONT_TIMEOUT_S)
    app_res, via_redirect = app_page_for(cand_res, app_res, page_ask)
    ok, why = same_app_pages(cand_res, app_res, app_svc.fid, app_url, via_redirect=via_redirect)
    if ok:
        return ""
    return f"Front door check: {url} failed the same-app test ({why}); kept because --front-door was given."


def probe_docker_front_door(found: Found, install: str, page_ask: Optional[Callable],
                            say: Callable[[str], None]) -> None:
    if page_ask is None:
        return
    cands = docker_front_candidates(found)
    if not cands:
        return
    app_svc, app_url = docker_app_target(found)
    app_res = None
    rejections: list = []
    for cand_url, cand_svc in cands:
        say(f"checking front-door candidate {cand_url} ...")
        cand_res = page_ask(cand_url, FRONT_TIMEOUT_S)
        if not cand_res.ok:
            rejections.append((cand_url, f"no 2xx: {cand_res.cause}"))
            continue
        if is_default_page(cand_res.title, cand_res.body):
            rejections.append((cand_url, "default web-server page"))
            continue
        if app_svc is None or app_url is None:
            rejections.append((cand_url, "no service page reachable from this host to compare against"))
            continue
        if app_res is None:
            app_res = page_ask(app_url, FRONT_TIMEOUT_S)
        cmp_res, via_redirect = app_page_for(cand_res, app_res, page_ask)
        ok, why = same_app_pages(cand_res, cmp_res, app_svc.fid, app_url, via_redirect=via_redirect)
        if not ok:
            rejections.append((cand_url, why))
            continue
        if install == "docker":
            found.front_note = (
                f"Front door candidate {cand_url} answered {cand_res.status} and shows the same app as "
                f"{app_svc.fid}'s own page, but Clockbot runs in its own container and cannot reach that address; "
                "write the public URL there (or run init again with --front-door <public url>)."
            )
            found.front_outcome = (
                f"Front door: found {cand_url} (answered {cand_res.status}, matches {app_svc.fid}), kept commented "
                "because Clockbot runs in its own container and cannot reach that address."
            )
        else:                                  # a host install reaches loopback fine; the wording says so, line stays off
            found.front_note = (
                f"Front door candidate {cand_url} answered {cand_res.status} and shows the same app as "
                f"{app_svc.fid}'s own page, but it is a loopback address; check it is the address your customers use, "
                "then switch it on (or run init again with --front-door <public url>)."
            )
            found.front_outcome = (
                f"Front door: found {cand_url} (answered {cand_res.status}, matches {app_svc.fid}), kept commented: "
                "it is a loopback address; check it is the address your customers use, then switch it on."
            )
        return
    if rejections:
        details = "; ".join(f"{u} ({why})" for u, why in rejections)
        if len(rejections) == 1:
            u, why = rejections[0]
            found.front_note = f"Front door candidate {u}: not used ({why})."
        else:
            found.front_note = f"Front door candidates not used: {details}."
        found.front_outcome = f"Front door: none written; tried {details}."


def asked(url: Optional[str], ask_front: Callable[[str], Front], say: Callable[[str], None]) -> Optional[Front]:
    """Ask the owner's front door once; a failure is a note in the file and the summary, never a stop."""
    if url is None:
        return None
    say(f"asking the front door {url} once, following its redirects ...")
    try:
        return ask_front(url)
    except Exception as exc:                       # the seam may be anything; init goes on
        return Front(url, False, f"did not answer: {type(exc).__name__}; check the URL", type(exc).__name__)


def main(argv: list, run: Run = default_run, fetch: Fetch = default_fetch, read_file: ReadFile = default_read_file,
         say: Callable[[str], None] = print, clock: Callable[[], float] = time.monotonic,
         ask_front: Callable[[str], Front] = ask_front_door, page_ask: Optional[Callable] = None,
         list_dir: Optional[Callable] = None, disk_usage: Optional[Callable] = None,
         reach: Reach = default_reach) -> int:
    ap = argparse.ArgumentParser(prog="setup.py init", description="Draft clockbot.yaml from a running Docker "
                                 "Compose app. Reads only; changes nothing.")
    ap.add_argument("--app", help="the Compose project name (needed when several are running)")
    ap.add_argument("--out", default=None, help="where to write the draft (default deploy/docker/clockbot.yaml when "
                    "this folder holds the Docker install, else ./clockbot.yaml)")
    ap.add_argument("--install", choices=("docker", "host"), default="docker",
                    help="which Clockbot install the printed next steps are for (default docker)")
    ap.add_argument("--unit", action="append", default=None, metavar="NAME.service",
                    help="with --install host: write exactly this systemd unit (repeat it for more); init then reads "
                    "the systemd host and does not look for a Compose app")
    ap.add_argument("--force", action="store_true", help="overwrite --out if it exists")
    ap.add_argument("--front-door", metavar="URL", default=None,
                    help="the public URL of the site, as a customer types it (http or https, no user info, no token): "
                    "init asks it once, follows its redirects, and writes a front_door reading and impact line")
    try:
        args = ap.parse_args(argv)
    except SystemExit as e:
        return int(e.code) if isinstance(e.code, int) else 2
    if args.unit and args.install != "host":
        say("init: --unit names a systemd unit; it belongs to --install host")
        return 2
    if args.unit and args.app:
        say("init: --app names a Compose project and --unit a systemd unit; use one of them")
        return 2
    found, skeleton_reason, draft, front = None, None, None, None
    try:
        front_url = front_door_url(args.front_door) if args.front_door is not None else None
        try:
            if args.unit:
                from clockbot.setup import init_host     # the systemd read (kept out of the Docker path's imports)
                draft = init_host.discover_host(run, fetch, read_file, args.unit, clock=clock, progress=say,
                                                list_dir=list_dir, page_ask=page_ask, disk_usage=disk_usage,
                                                check_front=(front_url is None))
                front = asked(front_url, ask_front, say)
                if front_url is not None:
                    init_host.check_front_door_flag(draft, front_url, fetch, ask_front, page_ask, front)
                text = init_host.render(draft, front)
            else:
                found = discover(run, fetch, read_file, args.app, clock=clock, progress=say,
                                 units_hint=args.install == "host", reach=reach)
                found.memory = read_memory(run, found)
                if args.install == "host":
                    measure_host_disks(found, disk_usage)
                if front_url is not None:
                    front = asked(front_url, ask_front, say)
                    found.front = front
                    app_svc, app_url = docker_app_target(found)
                    found.front_check_note = check_front_door_same_app(
                        front_url, app_svc, app_url,
                        resolve_page_ask(fetch, page_ask, ask_front, for_flag=True), front)
                else:
                    probe_docker_front_door(found, args.install, resolve_page_ask(fetch, page_ask), say)
                text = render(found, args.install)
        except NoApp as e:
            if args.install != "host":
                raise
            from clockbot.setup import init_host
            try:                                 # no Compose app: a host install reads the systemd host instead
                draft = init_host.discover_host(run, fetch, read_file, None, clock=clock, progress=say,
                                                list_dir=list_dir, page_ask=page_ask, disk_usage=disk_usage,
                                                check_front=(front_url is None))
                front = asked(front_url, ask_front, say)
                if front_url is not None:
                    init_host.check_front_door_flag(draft, front_url, fetch, ask_front, page_ask, front)
                text = init_host.render(draft, front)
            except init_host.NoHostApp as n:
                skeleton_reason = f"{e.short}; {n.short}"      # nothing to read there either: the skeleton, and why
                front = asked(front_url, ask_front, say)
                text = render_skeleton(front)
    except Refusal as e:
        say(f"init: {e}")
        return 2
    out = Path(args.out or (DOCKER_FILE if args.install == "docker" and Path(DOCKER_COMPOSE).is_file()
                            else "clockbot.yaml"))
    target, note = out, ""
    if out.is_symlink():
        say(f"init: {out} is a symbolic link; init will not write through it. Name a plain file with --out.")
        return 2
    if out.exists() and not args.force:
        target = out.with_name(out.name + ".new")
        note = (f"{out} already exists and was left alone; the draft is in {target} "
                "(use --force to overwrite the existing file).")
    if target.is_symlink():
        say(f"init: {target} is a symbolic link; init will not write through it.")
        return 2
    try:
        replaced = target.exists()
        if replaced and target != out:
            try:
                same = target.read_text(encoding="utf-8") == text
            except (OSError, UnicodeDecodeError):
                same = False
            if not same:
                say(f"init: {target} already holds a different earlier draft; init will not replace it without "
                    f"--force (which would overwrite {out} itself). Move or delete {target} and run it again.")
                return 2
        target.write_text(text, encoding="utf-8", newline="\n")
    except OSError as e:
        say(f"init: could not write {target}: {e.strerror or 'error'}")
        return 2
    wrote = f"Wrote {target}" + (" (identical to the draft already there)." if replaced and target != out else
                                 " (replacing the earlier file of that name)." if replaced else ".")
    if draft is not None:
        lines = init_host.summary(draft, str(target), wrote, note, front)
    elif found is None:
        lines = skeleton_summary(skeleton_reason, str(target), wrote, note, front)
    else:
        lines = summary(found, str(target), wrote, note, args.install)
    for line in lines:
        say(line)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
