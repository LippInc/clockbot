"""`init` for an app that runs as plain systemd services: read the running units, write a first draft of the setup file.

STANDARD LIBRARY ONLY (it imports `init_docker`, which is too): the host may have a bare Python 3.10+ without Clockbot's
own packages.

`init` only reads. What it asks the host (one command each, no shell, no write):
    systemctl list-units --type=service --state=running --no-legend --plain --no-pager
    systemctl show --property=<a fixed list> <units>      (at most 50 units a call)
    ss -Hltnp                                             (the listening TCP sockets)
    /proc/<pid>/cgroup                                    (which unit a process belongs to)
    dpkg-query -S <unit file> | rpm -qf <unit file>       (is the unit file from an OS package)
The fixed property list never holds `Environment`, `EnvironmentFiles`, the description, the user or the working folder.
Of `ExecStart` only the program's file name is kept (the first `path=`, when it is id-shaped); the argv is dropped the
moment the line is read, because an argv may hold a secret. A unit's description, working folder, user and argv are never
printed, written or sent anywhere.

Seams (all injectable, like `init_docker.py`):
    run(argv) -> (exit_code, stdout) or (exit_code, stdout, stderr)
    fetch(url, timeout_s) -> (status, elapsed_s) | None
    read_file(path) -> str | None
"""
from __future__ import annotations

import ipaddress
import os
import posixpath
import re
import socket
import subprocess
import time
from dataclasses import dataclass, field
from typing import Callable, Optional

from clockbot.secretshape import secret_rule
from clockbot.setup import init_docker as D

UNIT_RE = re.compile(r"[A-Za-z0-9@._-]+\.service")                # the systemd driver's unit rule (drivers/systemd.py)
UNIT_RULE = "a unit name is letters, digits, `@`, `.`, `_` and `-`, ending in .service"
SHOW_CHUNK = 50
SHOW_PROPS = ("Id", "LoadState", "ActiveState", "FragmentPath", "MainPID", "ExecStart", "MemoryMax", "Restart",
              "Requires", "BindsTo", "Wants", "After", "LogsDirectory")
# `systemctl show` prints these as `Name=value`; nothing outside this tuple is ever read into memory from a block.
LIST_UNITS = ["systemctl", "list-units", "--type=service", "--state=running", "--no-legend", "--plain", "--no-pager"]
SS = ["ss", "-Hltnp"]
PROC_MAX_PIDS = 2000

PLAIN_PATH = re.compile(r"/[A-Za-z0-9._@:+-]+(?:/[A-Za-z0-9._@:+-]+)*")
TRANSIENT_DIRS = ("/run/systemd/transient/",)

Run3 = Callable[[list], tuple]


class NoHostApp(Exception):
    """The systemd read found no unit to write (or could not run). `short` is the plain reason a skeleton prints."""

    def __init__(self, short: str):
        super().__init__(short)
        self.short = short


# ---- the real seams (the same limits as init_docker's, plus stderr and an IPv6 fetch) ----------------------
def host_run(argv: list) -> tuple:
    try:
        p = subprocess.run(argv, capture_output=True, text=True, encoding="utf-8", errors="replace",
                           timeout=D.RUN_TIMEOUT_S, shell=False)
    except FileNotFoundError:
        return 127, "", ""
    except subprocess.TimeoutExpired:
        return 124, "", ""
    except OSError:
        return 126, "", ""
    return p.returncode, p.stdout, p.stderr


def _fetch_v6(url: str, timeout_s: float):
    """`default_fetch` for a bracketed IPv6 literal (`http://[::1]:8001/health`), which it does not read. The same
    exchange: one GET, one deadline, no redirect, no body, the status code from the first line."""
    m = re.fullmatch(r"http://\[([0-9A-Fa-f:.]+)\]:([0-9]{1,5})(/[A-Za-z0-9_./-]*)", url)
    if not m:
        return None
    host, port, path = m.group(1), int(m.group(2)), m.group(3)
    t0 = time.monotonic()
    deadline = t0 + timeout_s
    buf = b""
    try:
        with socket.create_connection((host, port), timeout=timeout_s) as sock:
            sock.settimeout(max(deadline - time.monotonic(), 0.001))
            sock.sendall(f"GET {path} HTTP/1.1\r\nHost: [{host}]:{port}\r\nUser-Agent: clockbot-init\r\n"
                         "Connection: close\r\n\r\n".encode("ascii"))
            while b"\r\n" not in buf and len(buf) < 1024:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                sock.settimeout(remaining)
                chunk = sock.recv(1024 - len(buf))
                if not chunk:
                    break
                buf += chunk
    except OSError:
        return None
    sm = re.fullmatch(rb"HTTP/1\.[01] ([0-9]{3})(?: [^\r\n]*)?", buf.split(b"\r\n", 1)[0])
    return None if not sm else (int(sm.group(1)), time.monotonic() - t0)


def host_fetch(url: str, timeout_s: float):
    return _fetch_v6(url, timeout_s) if url.startswith("http://[") else D.default_fetch(url, timeout_s)


def seams(run: Callable, fetch: Callable):
    """The real `run` and `fetch` of init_docker are swapped for the ones above (stderr; IPv6). An injected one is kept."""
    return (host_run if run is D.default_run else run), (host_fetch if fetch is D.default_fetch else fetch)


def call(run: Callable, argv: list) -> tuple:
    """-> (code, stdout, stderr). A missing program is code 127; a program that could not start is 126."""
    try:
        r = run(list(argv))
    except FileNotFoundError:
        return 127, "", ""
    except PermissionError:
        return 126, "", ""
    code, out = r[0], r[1]
    err = r[2] if len(r) > 2 else ""
    return code, (out if isinstance(out, str) else ""), (err if isinstance(err, str) else "")


# ---- parsers --------------------------------------------------------------------------------------------
def parse_list_units(text: str) -> list:
    """Unit names from `systemctl list-units --type=service --no-legend --plain`. Only the first column is read: the
    description, which follows it, is never looked at."""
    out: list = []
    for line in text.splitlines():
        toks = line.split()
        while toks and toks[0] in ("●", "○", "*", "x"):       # a state mark some systemd versions still print
            toks = toks[1:]
        if toks and toks[0].endswith(".service") and toks[0] not in out:
            out.append(toks[0])
    return out


_EXEC_PATH = re.compile(r"\{ path=(.*?) ; ")


def exec_program(line_value: str) -> Optional[str]:
    """The program's file name from the value of an `ExecStart=` line (`{ path=/usr/bin/node ; argv[]=... ; ... }`), when
    it is id-shaped and not secret-shaped; else None. Nothing else of the line is kept."""
    m = _EXEC_PATH.match(line_value)
    if not m:
        return None
    base = posixpath.basename(m.group(1).strip())
    if D.ID_RE.fullmatch(base) and not secret_rule(base) and base not in (".", ".."):
        return base
    return None


@dataclass
class UnitProps:
    """What `systemctl show` said of one unit, reduced to what the draft may use."""
    id: str = ""
    load: str = ""
    active: str = ""
    fragment: str = ""
    main_pid: int = 0
    program: Optional[str] = None          # the first ExecStart's file name; the argv is gone
    memory_max: str = ""
    restart: str = ""
    requires: list = field(default_factory=list)
    binds_to: list = field(default_factory=list)
    wants: list = field(default_factory=list)
    after: list = field(default_factory=list)
    logs_dirs: list = field(default_factory=list)


def _names(value: str) -> list:
    return [t for t in value.split() if UNIT_RE.fullmatch(t)]


def parse_show(text: str) -> list:
    """`systemctl show` output for several units: one block per unit, blocks split on blank lines. A line counts only when
    it starts with one of SHOW_PROPS and `=` (the first such line of a key wins); anything else is dropped. `ExecStart` is
    reduced to the program's file name on the spot."""
    blocks: list = []
    for raw_block in re.split(r"\n\s*\n", text.replace("\r\n", "\n")):
        seen: set = set()
        u = UnitProps()
        any_line = False
        for line in raw_block.split("\n"):
            key, eq, value = line.partition("=")
            if not eq or key not in SHOW_PROPS or key in seen:
                continue
            seen.add(key)
            any_line = True
            if key == "ExecStart":
                u.program = exec_program(value)
                continue
            value = value.strip()
            if key == "Id":
                u.id = value
            elif key == "LoadState":
                u.load = value
            elif key == "ActiveState":
                u.active = value
            elif key == "FragmentPath":
                u.fragment = value
            elif key == "MainPID":
                u.main_pid = int(value) if value.isdigit() else 0
            elif key == "MemoryMax":
                u.memory_max = value
            elif key == "Restart":
                u.restart = value
            elif key == "Requires":
                u.requires = _names(value)
            elif key == "BindsTo":
                u.binds_to = _names(value)
            elif key == "Wants":
                u.wants = _names(value)
            elif key == "After":
                u.after = _names(value)
            elif key == "LogsDirectory":
                u.logs_dirs = value.split()
        if any_line:
            blocks.append(u)
    return blocks


def show_units(run: Callable, units: list) -> list:
    """-> [UnitProps], one per unit asked, in the order asked (matched by position when systemctl answered every unit,
    else by Id). The asked names are checked against the unit rule by the caller."""
    out: list = []
    for i in range(0, len(units), SHOW_CHUNK):
        chunk = units[i:i + SHOW_CHUNK]
        code, text, _err = call(run, ["systemctl", "show", "--property=" + ",".join(SHOW_PROPS), *chunk])
        if code != 0:
            raise D.Refusal(f"could not run `systemctl show` (exit {code})")
        blocks = parse_show(text)
        if len(blocks) == len(chunk):
            out.extend(blocks)
        else:
            by_id = {b.id: b for b in blocks}
            out.extend(by_id.get(name) or UnitProps(id=name, load="not-found") for name in chunk)
    return out


@dataclass
class Listener:
    address: str            # as ss printed it, without brackets and without a scope id
    port: int
    pids: list = field(default_factory=list)
    scoped: bool = False    # an IPv6 address that needs a scope id to be reached (link-local)
    has_users: bool = False


_SS_USERS = re.compile(r'\("(?:[^"\\]|\\.)*",pid=([0-9]+),fd=[0-9]+\)')


def parse_ss(text: str) -> list:
    """`ss -Hltnp` rows -> [Listener]. LISTEN rows only; the local address and port, and every `pid=N` of the
    `users:(...)` column (a row without it, as ss prints to a user who may not see the process, has no pids)."""
    out: list = []
    for line in text.splitlines():
        toks = line.split(None, 5)
        if len(toks) < 5 or toks[0] != "LISTEN":
            continue
        local = toks[3]
        addr, colon, port_s = local.rpartition(":")
        if not colon or not port_s.isdigit() or not (1 <= int(port_s) <= 65535):
            continue
        scoped = False
        if addr.startswith("[") and addr.endswith("]"):
            addr = addr[1:-1]
        if "%" in addr:                                          # `127.0.0.53%lo` and `fe80::1%eth0`: a scope id
            scoped = True
            addr = addr.split("%", 1)[0]
        rest = toks[5] if len(toks) > 5 else ""
        um = re.search(r"users:\((.*)\)", rest)
        pids = [int(p) for p in _SS_USERS.findall(um.group(1))] if um else []
        out.append(Listener(address=addr, port=int(port_s), pids=pids, scoped=scoped, has_users=bool(um)))
    return out


def unit_of_cgroup(text: str) -> Optional[str]:
    """The system unit a `/proc/<pid>/cgroup` file puts the process in: the first path part that ends in `.service`, from
    the cgroup v1 `name=systemd:` line or the v2 `0::` line. None when the process sits in no service."""
    paths: list = []
    for line in text.splitlines():
        parts = line.split(":", 2)
        if len(parts) != 3:
            continue
        if parts[1] == "name=systemd":
            paths.insert(0, parts[2])
        elif parts[0] == "0" and parts[1] == "":
            paths.append(parts[2])
    for path in paths:
        for part in path.split("/"):
            if part.endswith(".service") and UNIT_RE.fullmatch(part):
                return part
    return None


# ---- the package owner ----------------------------------------------------------------------------------
def twins(path: str) -> list:
    """The path as given, then its usrmerge twin: `/lib/x` <-> `/usr/lib/x`."""
    if path.startswith("/usr/lib/"):
        return [path, path[len("/usr"):]]
    if path.startswith("/lib/"):
        return [path, "/usr" + path]
    return [path]


class Owners:
    """Is a unit file from an OS package? `dpkg-query -S`, else `rpm -qf` (each tried on both spellings of the path); with
    neither tool, the path rule: a file under /etc/systemd/system/ is the app's, any other path is a package's.
    A tool that is missing (not found, exit 127, could not start, timed out, or answered with something that is not an
    answer) is skipped for good; a tool that ran and said "no owner" decides."""

    def __init__(self, run: Callable):
        self.run = run
        self.missing: set = set()
        self.cache: dict = {}
        self.tool_used: Optional[str] = None

    def packaged(self, path: str) -> bool:
        if path in self.cache:
            return self.cache[path]
        r = self._ask(path)
        self.cache[path] = r
        return r

    def _ask(self, path: str) -> bool:
        for tool in ("dpkg", "rpm"):
            if tool in self.missing:
                continue
            verdict = self._tool(tool, path)
            if verdict is None:
                self.missing.add(tool)
                continue
            self.tool_used = tool
            return verdict
        return not path.startswith("/etc/systemd/system/")

    def _tool(self, tool: str, path: str) -> Optional[bool]:
        for p in twins(path):
            if tool == "dpkg":
                code, out, err = call(self.run, ["dpkg-query", "-S", p])
                if code == 0 and any(ln.endswith(": " + p) and not ln.startswith("diversion by")
                                     for ln in out.splitlines()):
                    return True
                if code in (0, 1) and (code == 0 or "no path found" in err or not err):
                    continue
                return None
            code, out, err = call(self.run, ["rpm", "-qf", p])
            if code == 0 and out.strip():
                return True
            if code == 1 and ("not owned" in err or (not err and not out.strip())):
                continue
            return None
        return False


# ---- reading the whole host -----------------------------------------------------------------------------
WEB_FRONT_WORDS = frozenset({"nginx", "apache2", "httpd", "caddy", "haproxy", "traefik", "envoy", "varnish"})
KIT_PREFIX = "clockbot-kit-"
OWN_PREFIX = "clockbot-"
ANY_ADDRESSES = ("*", "0.0.0.0", "::")


@dataclass
class HostUnit:
    name: str                                  # `notes-web.service`
    props: UnitProps
    running: bool = True
    ports: list = field(default_factory=list)             # TCP ports it listens on, ascending
    addr: dict = field(default_factory=dict)              # port -> the address to ask (`127.0.0.1`, `[::1]`), or None
    visible: bool = True                       # False: ss may not have shown all of its sockets (init was not root)

    @property
    def stem(self) -> str:
        return self.name[:-len(".service")]


@dataclass
class HostRead:
    units: list                                # [HostUnit], in the order read
    notes: list = field(default_factory=list)
    partial: bool = False                      # ss rows without a process were seen and init is not root
    ss_ok: bool = True
    owners: Optional[Owners] = None


def _euid() -> Optional[int]:
    return os.geteuid() if hasattr(os, "geteuid") else None


def listen_address(entries: list) -> Optional[str]:
    """The address to ask for a port, from the rows that listen on it: `127.0.0.1` for any address or the loopback one,
    another loopback IPv4 address as it is, `[::1]` for loopback IPv6 only, else the address itself (IPv6 in brackets).
    A link-local IPv6 address needs a scope id to reach, so a port that has only that gives None."""
    best = None
    for e in entries:
        a = e.address
        if e.scoped:
            continue
        if a in ANY_ADDRESSES:
            cand = (0, "127.0.0.1")
        else:
            try:
                ip = ipaddress.ip_address(a)
            except ValueError:
                continue
            if ip.version == 6 and ip.ipv4_mapped is not None:
                ip = ip.ipv4_mapped
            if ip.version == 4:
                cand = (0, "127.0.0.1") if str(ip) == "127.0.0.1" else (1 if ip.is_loopback else 3, str(ip))
            else:
                cand = (2, "[::1]") if ip.is_loopback else (3, f"[{ip.compressed}]")
        if best is None or cand < best:
            best = cand
    return best[1] if best else None


def read_host(run: Callable, read_file: Callable, units: Optional[list] = None, euid="auto") -> HostRead:
    """Ask the host. `units` are checked names (`--unit`): only those. Else every running service.
    Raises NoHostApp when systemd cannot be read (no named units), D.Refusal when a named read fails."""
    if units is None:
        code, text, _e = call(run, LIST_UNITS)
        if code != 0:
            raise NoHostApp("`systemctl` could not run (exit " + str(code) + ")" if code != 127
                            else "`systemctl` is not on this machine")
        names = parse_list_units(text)
        if not names:
            raise NoHostApp("systemctl lists no running service")
    else:
        names = list(units)
    askable = [n for n in names if UNIT_RE.fullmatch(n) and not n.startswith("-")]
    props = show_units(run, askable)
    by_name = dict(zip(askable, props))
    hr = HostRead(units=[], owners=Owners(run))
    for n in names:
        p = by_name.get(n)
        if p is None:
            hr.units.append(HostUnit(name=n, props=UnitProps(id=n)))
            continue
        hr.units.append(HostUnit(name=n, props=p, running=p.active in ("active", "reloading")))
    # sockets and the units that own them
    code, text, _e = call(run, SS)
    listeners = parse_ss(text) if code == 0 else []
    hr.ss_ok = code == 0
    if code != 0:
        hr.notes.append("`ss` could not run" + (" (it is not on this machine)" if code == 127 else f" (exit {code})")
                        + ", so init could not match ports to units and asked no health URL")
    root = _euid() if euid == "auto" else euid
    hr.partial = bool(listeners) and any(not l.has_users for l in listeners) and root != 0
    pid_unit: dict = {}
    for u in hr.units:
        if u.props.main_pid:
            pid_unit[u.props.main_pid] = u.name
    pids = sorted({p for l in listeners for p in l.pids})[:PROC_MAX_PIDS]
    cg: dict = {}
    for pid in pids:
        txt = read_file(f"/proc/{pid}/cgroup")
        cg[pid] = unit_of_cgroup(txt) if isinstance(txt, str) else None
    rows: dict = {}                                       # unit -> port -> [Listener]
    for l in listeners:
        for pid in l.pids:
            unit = cg.get(pid) or pid_unit.get(pid)
            if unit:
                rows.setdefault(unit, {}).setdefault(l.port, []).append(l)
    for u in hr.units:
        ports = rows.get(u.name, {})
        u.ports = sorted(ports)
        u.addr = {p: listen_address(es) for p, es in ports.items()}
        u.visible = not hr.partial
    if hr.partial:
        hr.notes.append("run init with sudo to match ports to units; it only reads (ss shows no process for other "
                        "users' sockets, so a unit's ports may be missing here)")
    return hr


# ---- choosing the units ---------------------------------------------------------------------------------
R_NAME = ("its name is not one the setup file takes (letters, digits, `@`, `.`, `_` and `-`, starting with a letter or "
          "digit)")
R_SECRET = "its unit name looks like a secret to the setup file (rename the unit to include it)"
R_OWN = "Clockbot's own unit (clockbot-*)"
R_TRANSIENT = "transient unit: no unit file of its own"
R_PATH = "its unit file path is not plain text init could use to find its package"
R_PKG = "from an OS package, and neither a datastore nor a web front"
R_PKG_QUIET = "a packaged datastore or web front that listens on no TCP port"
R_ID = "no legal service id for it in the setup file (a service id is at most 64 characters)"
R_ID_SECRET = "the service id it would get looks like a secret to the setup file"

WHY_APP = "an app unit (its unit file is not from an OS package)"
WHY_DB = "a datastore from an OS package (watched only, no restart action)"
WHY_FRONT = "a web front from an OS package"
WHY_NAMED = "named with --unit"


def words_of(stem: str) -> list:
    """The lower-case words of a unit's name, template instance left out: `postgresql@16-main` -> postgresql."""
    return [w for w in re.split(r"[-_.]+", stem.split("@", 1)[0].lower()) if w]


def host_kind(stem: str, ports: list) -> Optional[str]:
    """database | prometheus | alertmanager | grafana | uptime_kuma | None, by the Docker draft's word and port rules
    (init_docker.classify), with the tools told apart by the words of the unit name."""
    words = words_of(stem)
    ws = set(words)
    if "exporter" in ws:
        return None
    if "alertmanager" in ws:
        return "alertmanager"
    if words[-1:] == ["prometheus"] or words[-2:] == ["prometheus", "server"]:
        return "prometheus"
    if "grafana" in ws and ws <= {"grafana", "server", "oss"}:
        return "grafana"
    if {"uptime", "kuma"} <= ws:
        return "uptime_kuma"
    return D.classify("-".join(words), ports) if words else None


def is_web_front(stem: str) -> bool:
    return bool(set(words_of(stem)) & WEB_FRONT_WORDS)


@dataclass
class HostInfo:
    unit: str
    why: str
    program: Optional[str] = None
    memory: str = ""
    restart: str = ""
    ports: list = field(default_factory=list)
    addr: dict = field(default_factory=dict)


@dataclass
class Draft:
    found: D.Found
    info: dict                                      # service id -> HostInfo
    skip: dict                                      # reason -> [unit name or None (not shown)], in the order met
    n_running: int = 0
    prom: Optional[tuple] = None                    # (unit, address, port | None)
    prom_extra: list = field(default_factory=list)
    app_name: str = ""
    app_guessed: bool = False
    partial: bool = False
    named: bool = False
    ss_ok: bool = True


def _skip(skip: dict, reason: str, name: Optional[str]) -> None:
    skip.setdefault(reason, []).append(name)


def _first_word_name(stems: list) -> Optional[str]:
    """One word every app unit's name starts with (3 letters or digits or more), or None."""
    firsts = {(words_of(s) or [""])[0] for s in stems}
    if len(firsts) == 1:
        w = next(iter(firsts))
        if re.fullmatch(r"[a-z][a-z0-9]{2,30}", w) and not secret_rule(w):
            return w
    return None


def prometheus_of(hr: HostRead) -> tuple:
    """-> ((unit, address, port | None) | None, [other prometheus units]). The kit's own Prometheus first."""
    cands = []
    for u in hr.units:
        if not (UNIT_RE.fullmatch(u.name) and u.running and not secret_rule(u.name)):
            continue
        if host_kind(u.stem, u.ports) != "prometheus":
            continue
        port = 9090 if 9090 in u.ports else (u.ports[0] if u.ports else None)
        cands.append((0 if u.stem.startswith(KIT_PREFIX) else 1, u.name, u.addr.get(port) if port else None, port))
    cands.sort(key=lambda c: (c[0], c[1]))
    if not cands:
        return None, []
    first = cands[0]
    return (first[1], first[2], first[3]), [c[1] for c in cands[1:]]


def choose(hr: HostRead, named: bool = False) -> Draft:
    """Pick the units to write, per contract amendment z34, and build the services. `named`: the units of `hr` are the
    ones given with `--unit`, and exactly those are written. Raises NoHostApp when a read of the whole host finds no
    app unit."""
    skip: dict = {}
    notes: list = list(hr.notes)
    picked: list = []                                # [(HostUnit, why)]
    for u in hr.units:
        name = u.name
        if not (UNIT_RE.fullmatch(name) and name[0].isalnum()):
            _skip(skip, R_NAME, None)
            continue
        if secret_rule(name):
            _skip(skip, R_SECRET, None)
            continue
        if named:
            picked.append((u, WHY_NAMED))
            continue
        if u.stem.startswith(OWN_PREFIX):
            _skip(skip, R_OWN, name)
            continue
        frag = u.props.fragment
        if not frag or frag.startswith(TRANSIENT_DIRS):
            _skip(skip, R_TRANSIENT, name)
            continue
        if not (PLAIN_PATH.fullmatch(frag) and len(frag) <= 300):
            _skip(skip, R_PATH, name)
            continue
        if not hr.owners.packaged(frag):
            picked.append((u, WHY_APP))
            continue
        kind = host_kind(u.stem, u.ports)
        if kind == "database" or is_web_front(u.stem):
            if u.ports or not u.visible:
                picked.append((u, WHY_DB if kind == "database" else WHY_FRONT))
            else:
                _skip(skip, R_PKG_QUIET, name)
        else:
            _skip(skip, R_PKG, name)
    prom, prom_extra = prometheus_of(hr)
    if not picked:
        if named:
            raise D.Refusal("none of the named units can be written")
        raise NoHostApp("every running service comes from an OS package; name yours with --unit")
    # service ids from the unit stems (`.` and `@` are not legal in an id)
    taken: set = set()
    cand: dict = {}
    for u, _w in picked:
        base = re.sub(r"[@.]", "_", u.stem)
        c, i = base, 1
        while c in taken:
            i += 1
            c = f"{base}_{i}"
        taken.add(c)
        cand[u.name] = c
    ids = D.assign_file_ids(list(cand.values()))
    services: dict = {}
    info: dict = {}
    for u, why in picked:
        fid = ids.get(cand[u.name])
        if fid is None:
            _skip(skip, R_ID, u.name)
            continue
        if secret_rule(fid):
            _skip(skip, R_ID_SECRET, None)
            continue
        kind = host_kind(u.stem, u.ports)
        rp = u.props.restart
        s = D.Svc(name=u.name, fid=fid, running=u.running, kind=kind, exposed=list(u.ports),
                  restart_policy=rp if D.ID_RE.fullmatch(rp or "") else None)
        s.containers = 1
        services[u.name] = s
        mem = u.props.memory_max
        info[fid] = HostInfo(unit=u.name, why=why, program=u.props.program,
                             memory=(mem if mem == "infinity" or mem.isdigit() else ""),
                             restart=s.restart_policy or "", ports=list(u.ports), addr=dict(u.addr))
        if fid != u.stem:
            notes.append(f"unit {u.name} is written as service {fid} (the setup file's service ids start with a "
                         "letter and have no `.` or `@`); its platform line keeps the real unit name")
        if not u.running:
            notes.append(f"unit {u.name} is not running now (kept in the draft, not asked for health)")
    if not services:
        if named:
            raise D.Refusal("no named unit could be given a legal service id; nothing to write")
        raise NoHostApp("no unit could be given a legal service id")
    by_unit = {u.name: u for u, _w in picked}
    for name, s in services.items():
        p = by_unit[name].props
        want = list(p.requires) + list(p.binds_to) + [d for d in p.wants if d in p.after]
        s.depends_on = [d for d in dict.fromkeys(want) if d in services and d != name]
        s.log_mounts, unsafe = _log_dirs(p.logs_dirs)
        if unsafe:
            notes.append(f"unit {name}: {unsafe} LogsDirectory= name(s) init cannot write safely, so no disk or "
                         "compress_logs lines are drafted for them")
    found = D.Found(project="", services=dict(sorted(services.items())), skipped=[], notes=notes)
    d = Draft(found=found, info=info, skip=skip, n_running=sum(1 for u in hr.units if u.running), prom=prom,
              prom_extra=prom_extra, partial=hr.partial, named=named, ss_ok=hr.ss_ok)
    guess = _first_word_name([u.stem for u, why in picked if why != WHY_DB and why != WHY_FRONT and u.name in services])
    d.app_name, d.app_guessed = (guess, True) if guess else ("myapp", False)
    found.project = d.app_name
    return d


def _log_dirs(names: list):
    found: list = []
    unsafe = 0
    for n in names:
        path = "/var/log/" + n
        if (not n or len(path) > D.FOLDER_MAX or not D.SAFE_FOLDER.fullmatch(path) or posixpath.normpath(path) != path
                or ".." in path.split("/") or secret_rule(path)):
            unsafe += 1
            continue
        if path not in found:
            found.append(path)
    return found, unsafe
