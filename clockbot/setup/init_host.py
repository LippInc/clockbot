"""`init` for an app that runs as plain systemd services: read the running units, write a first draft of the setup file.

STANDARD LIBRARY ONLY (it imports `init_docker`, which is too): the host may have a bare Python 3.10+ without Clockbot's
own packages.

`init` only reads. What it asks the host (one command each, no shell, no write):
    systemctl list-units --type=service --state=running --no-legend --plain --no-pager
    systemctl show --property=<a fixed list> <units>      (at most 50 units a call)
    ss -Hltnp                                             (the listening TCP sockets)
    stat and a folder listing of a unit's own folders     (its data folders: see "data folders" below; nothing is written)
    /proc/<pid>/cgroup                                    (which unit a process belongs to)
    dpkg-query -S <unit file> | rpm -qf <unit file>       (is the unit file from an OS package)
The fixed property list never holds `Environment`, `EnvironmentFiles` or the description. It does hold `User`, `Group`,
`DynamicUser`, `WorkingDirectory`, `StateDirectory` and `ReadWritePaths`: they are read to find a unit's data folders (and to
say whether its user can still write them: the `writable` reading). Of them only the data folder paths, and the user and
group names inside a `writable` reading, are written to the file; none is printed in the summary or sent anywhere (init sends
nothing). Of `ExecStart` only the program's file name is kept (the first `path=`, when it is id-shaped); the argv is dropped the
moment the line is read, because an argv may hold a secret. A unit's description and argv are never printed, written or sent
anywhere.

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
import stat as stat_mod
import subprocess
import time
from dataclasses import dataclass, field
from typing import Callable, Optional
from urllib.parse import urlsplit

import clockbot.folderwrite as FW
from clockbot.secretshape import secret_rule
from clockbot.setup import init_docker as D

UNIT_RE = re.compile(r"[A-Za-z0-9@._-]+\.service")                # the systemd driver's unit rule (drivers/systemd.py)
UNIT_RULE = "a unit name is letters, digits, `@`, `.`, `_` and `-`, ending in .service"
SHOW_CHUNK = 50
SHOW_PROPS = ("Id", "LoadState", "ActiveState", "FragmentPath", "MainPID", "ExecStart", "MemoryMax", "Restart",
              "Requires", "BindsTo", "Wants", "After", "LogsDirectory",
              "User", "Group", "DynamicUser", "WorkingDirectory", "StateDirectory", "ReadWritePaths")
# `systemctl show` prints these as `Name=value`; nothing outside this tuple is ever read into memory from a block.
LIST_UNITS = ["systemctl", "list-units", "--type=service", "--state=running", "--no-legend", "--plain", "--no-pager"]
SS = ["ss", "-Hltnp"]
PROC_MAX_PIDS = 2000

PLAIN_PATH = re.compile(r"/[A-Za-z0-9._@:+-]+(?:/[A-Za-z0-9._@:+-]+)*")
TRANSIENT_DIRS = ("/run/systemd/transient/",)
GENERATED_DIRS = ("/run/systemd/generator",)           # generator, generator.early, generator.late (a SysV script's unit)



class NoHostApp(Exception):
    """The systemd read found no unit to write (or could not run). `short` is the plain reason a skeleton prints."""

    def __init__(self, short: str):
        super().__init__(short)
        self.short = short


# ---- the real seams (the same limits as init_docker's, plus stderr and an IPv6 fetch) ----------------------
C_LOCALE = {"LC_ALL": "C", "LANG": "C", "LANGUAGE": "C"}      # every host command speaks English: no text of a tool is read


def host_run(argv: list) -> tuple:
    try:
        p = subprocess.run(argv, capture_output=True, text=True, encoding="utf-8", errors="replace",
                           timeout=D.RUN_TIMEOUT_S, shell=False, env={**os.environ, **C_LOCALE})
    except FileNotFoundError:
        return 127, "", ""
    except subprocess.TimeoutExpired:
        return 124, "", ""
    except OSError:
        return 126, "", ""
    return p.returncode, p.stdout, p.stderr


def _fetch_v6(url: str, timeout_s: float):
    """`default_fetch` for a bracketed IPv6 literal (`http://[::1]:8001/health`), which it does not read. The same
    exchange: one GET, one deadline, no redirect, no body, the status code from the first line and the `Location` of
    the header block (8 KB at most) -> `Answer((status, elapsed_s), location)`, so a redirect is followed as for IPv4."""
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
            while b"\r\n\r\n" not in buf and len(buf) < D.HEADER_MAX_BYTES:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                sock.settimeout(remaining)
                try:
                    chunk = sock.recv(D.HEADER_MAX_BYTES - len(buf))
                except socket.timeout:
                    break
                if not chunk:
                    break
                buf += chunk
    except OSError:
        return None
    return D.answer_from(buf, t0)


def host_fetch(url: str, timeout_s: float):
    return _fetch_v6(url, timeout_s) if url.startswith("http://[") else D.default_fetch(url, timeout_s)


def seams(run: Callable, fetch: Callable):
    """The real `run` and `fetch` of init_docker are swapped for the ones above (stderr; IPv6). An injected one is kept."""
    def is_real(fn, name):                             # also when init_docker runs as a script (a second copy of it)
        return getattr(fn, "__name__", "") == name and getattr(fn, "__module__", "").endswith("init_docker")
    return (host_run if is_real(run, "default_run") else run), (host_fetch if is_real(fetch, "default_fetch") else fetch)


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
    user: str = ""                         # User= (empty: the unit runs as root); read for the `writable` reading only
    group: str = ""
    dynamic_user: bool = False
    work_dir: str = ""
    state_dirs: list = field(default_factory=list)     # StateDirectory= names (folders under /var/lib)
    rw_paths: list = field(default_factory=list)       # ReadWritePaths= entries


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
            elif key == "User":
                u.user = value
            elif key == "Group":
                u.group = value
            elif key == "DynamicUser":
                u.dynamic_user = value.lower() in ("yes", "true", "1", "on")
            elif key == "WorkingDirectory":
                u.work_dir = value
            elif key == "StateDirectory":
                u.state_dirs = value.split()
            elif key == "ReadWritePaths":
                u.rw_paths = value.split()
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
    answer) is skipped for good; a tool that ran and said "no owner" decides. The words a tool prints are never read (a
    host may print them in its own language): dpkg answers by exit code and a `<package>: <path>` line on stdout, rpm by
    exit code and a package name on stdout."""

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
                code, out, _err = call(self.run, ["dpkg-query", "-S", p])
                if code not in (0, 1):
                    return None
                if any(ln.endswith(": " + p) and not ln.startswith("diversion by") for ln in out.splitlines()):
                    return True
                continue                                    # exit 0 or 1 and no `<package>: <path>` line: not owned
            code, out, _err = call(self.run, ["rpm", "-qf", p])
            if code == 0 and out.strip():
                return True
            if code == 1 and not out.strip():
                continue                                    # exit 1 and no package name: not owned
            return None
        return False


# ---- reading the whole host -----------------------------------------------------------------------------
WEB_FRONT_WORDS = D.WEB_FRONT_WORDS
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
    if units is not None:
        for n, p in by_name.items():
            if p.load != "loaded":
                state = p.load if D.ID_RE.fullmatch(p.load or "") else "unknown"
                raise D.Refusal(f"--unit {shown_name(n)}: systemd has no loaded unit of that name "
                                f"(LoadState={state}); `systemctl list-units --type=service --all` lists the names")
    hr = HostRead(units=[], owners=Owners(run))
    for n in names:
        p = by_name.get(n)
        if p is None:
            hr.units.append(HostUnit(name=n, props=UnitProps(id=n), running=False))     # never read: not counted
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
R_NOT_FOUND = "listed as running, but systemd has no unit loaded under that name (not-found)"
R_GENERATED = "generated from an old init script; name it with --unit if it is yours"
R_SNAP = "a snap package; name it with --unit if it is yours"
R_PATH = "its unit file path is not plain text init could use to find its package"
R_PKG = "from an OS package, and neither a datastore nor a web front"
R_PKG_QUIET = "a packaged datastore or web front that listens on no TCP port"
R_ID = "no legal service id for it in the setup file (a service id is at most 64 characters)"
R_ID_SECRET = "the service id it would get looks like a secret to the setup file"

WHY_APP = "an app unit (its unit file is not from an OS package)"
WHY_DB = "a datastore from an OS package (no restart action)"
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
    props: Optional[UnitProps] = None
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
    auto_front: Optional[D.Front] = None
    data: dict = field(default_factory=dict)             # service id -> DataFolders (the `writable` readings)
    data_disks: list = field(default_factory=list)       # [(folder, [service id])]: a commented disk line each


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
        if u.stem.startswith("snap."):
            _skip(skip, R_SNAP, name)
            continue
        if u.props.load == "not-found":
            _skip(skip, R_NOT_FOUND, name)
            continue
        frag = u.props.fragment
        if frag.startswith(GENERATED_DIRS):
            _skip(skip, R_GENERATED, name)
            continue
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
        info[fid] = HostInfo(unit=u.name, why=why, props=u.props, program=u.props.program,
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


# ---- data folders: the `writable` reading (lane detect-write) -------------------------------------------
# A unit's data folders are found from what systemd says it may write (StateDirectory, ReadWritePaths, WorkingDirectory)
# and the first level below its working folder. One line per folder says "this goes to 0 if the unit's user can no longer
# write here" (the owner changed to root, the disk full, the mount read-only). A line is written ON only for a folder that
# worked when init looked: a folder that did not work before Clockbot came is named in a note, never drafted.
OPS_USER = "clockbot-ops"                                           # the account the ops API runs as (deploy/host/clockbot-opsapi.service)
DATA_PARENT_NAMES = ("content", "data", "storage", "uploads", "media")   # a child of the working folder whose own children are looked at too
MAX_FOLDERS_PER_UNIT = 8                                            # a unit drafts at most this many, the most specific first
# The depth rule (the working folder, its children, and the children of DATA_PARENT_NAMES, nothing deeper) was chosen after
# reading the faults a one-page health check missed: an uploads folder two levels under the app (content/images) that
# stopped taking writes while the app kept answering its health page. Deeper than that is the app's own tree, not its data.
LIST_MAX = 200                                                      # names read from one folder
SKIP_TREES = ("/proc", "/sys", "/dev", "/run", "/tmp")              # never a data folder
NO_OPS_TREES = ("/home", "/root", "/run/user", "/tmp")              # the ops API has ProtectHome=yes and PrivateTmp=yes: it cannot see these
BROAD_FOLDERS = frozenset({"/", "/var", "/usr", "/etc", "/boot", "/bin", "/sbin", "/lib", "/lib64", "/opt", "/srv", "/home",
                           "/root", "/mnt", "/media", "/var/lib", "/var/log", "/var/cache", "/var/tmp", "/usr/local"})
# Folders under a working folder that hold code, packages or version history, never the app's data: a deploy may re-own
# them, and that must not page. A name starting with `.` is skipped too.
SKIP_SUBFOLDERS = frozenset({"node_modules", "venv", "env", "__pycache__", "site-packages", "src", "lib", "bin", "dist", "build",
                             "vendor", "include", "tests", "test", "docs", "scripts", "migrations", "target", "cache", "tmp",
                             "log", "logs", "run", "sessions", "thumbnails"})
USER_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.@-]{0,63}")


class HostFs:
    """What init reads of the file system for data folders; each one a seam the tests replace."""

    def stat(self, path):
        return os.stat(path)

    def lstat(self, path):
        return os.lstat(path)

    def listdir(self, path):
        return sorted(os.listdir(path))[:LIST_MAX]

    def statvfs(self, path):
        return os.statvfs(path)

    def realpath(self, path):
        return FW.real_path(path)

    def mountinfo(self):
        return FW.read_mountinfo()

    def account(self, user, group=None):
        return FW.lookup_account(user, group)

    def names(self, uid, gid):
        return FW.lookup_names(uid, gid)


@dataclass
class DataFolders:
    """What init found for one unit: the folders to draft (they worked when init looked), and the words for its notes."""
    user: str = ""
    group: str = ""
    paths: list = field(default_factory=list)          # drafted ON, the most specific first
    maybe: list = field(default_factory=list)          # writable too, but may be code, not data: drafted commented
    not_writable: list = field(default_factory=list)   # named for a line, but the user cannot write them now
    not_reachable: list = field(default_factory=list)  # writable, but the ops API's user could not read them
    cut: int = 0                                       # folders left out by the cap
    why_none: str = ""                                 # a reason nothing was looked at (the whole unit)


def safe_folder(path: str) -> bool:
    """The same checks `_log_dirs` makes of a folder, so a drafted line always loads: the folder pattern, the length
    limit, the normal form, no `..` and no secret shape."""
    return (len(path) <= D.FOLDER_MAX and bool(D.SAFE_FOLDER.fullmatch(path)) and posixpath.normpath(path) == path
            and ".." not in path.split("/") and not secret_rule(path))


def _under(path: str, trees) -> bool:
    return any(path == t or path.startswith(t + "/") for t in trees)


def _clean_path(raw: str) -> Optional[str]:
    """One path of a unit property: the leading `-`, `+`, `!` of systemd's own spellings dropped; absolute only."""
    p = raw.strip().lstrip("-+!")
    if not p.startswith("/"):
        return None
    p = posixpath.normpath(p)
    return p if p.startswith("/") else None


def named_paths(p: UnitProps) -> tuple:
    """(the folders the unit itself names, the names that make a folder data). The folders in the order that wins ties:
    StateDirectory (under /var/lib), ReadWritePaths, then the working folder. The working folder is in the paths but not
    in the data names: a unit's working folder may be its code, so a line for it starts commented. Paths only: nothing
    else of these properties is kept."""
    data: list = []
    for name in p.state_dirs:
        name = name.split(":", 1)[0].strip("/")
        if name and ".." not in name.split("/"):
            data.append("/var/lib/" + name)
    for raw in p.rw_paths:
        c = _clean_path(raw)
        if c:
            data.append(c)
    wd = _clean_path(p.work_dir) if p.work_dir else None
    paths = list(dict.fromkeys(data + ([wd] if wd else [])))
    return paths, set(data)


def ops_can_reach(path: str, fs, ops) -> bool:
    """The ops API's user can stat the folder: it is in no tree the ops unit hides (/home, /root, /run/user, /tmp), and
    every folder above it — of the path as written and of its real path when a link leads there — may be searched by that
    user (computed from the modes; init runs as root, so access(2) would say yes to everything)."""
    if _under(path, NO_OPS_TREES):
        return False
    try:
        real = fs.realpath(path)
    except OSError:
        return False
    if _under(real, NO_OPS_TREES):   # a link into a hidden tree: the kernel follows it, the ops unit cannot
        return False
    for target in {path, real}:
        parts = target.strip("/").split("/")
        here = "/"
        for part in ["", *parts[:-1]]:
            here = posixpath.join(here, part) if part else "/"
            try:
                st = fs.stat(here)
            except OSError:
                return False
            if not FW.may_search(st, ops):
                return False
    return True


def _fits(path: str) -> bool:
    return path not in BROAD_FOLDERS and not _under(path, SKIP_TREES) and safe_folder(path)


def find_data_folders(p: UnitProps, fs, ops) -> DataFolders:
    """The folders of one unit to draft a `writable` line for. Every candidate passes the path checks, is not under a
    skipped tree, can be reached by the ops API's user, and (the test that matters) the unit's own user can write it NOW.
    A folder the unit itself names that the user cannot write now is listed in `not_writable`, with no line. The working
    folder and its plain children may be code, not data: unwritable ones just get no line (never a note — "make your
    code writable" is never the advice), writable ones come back in `maybe` (drafted commented). A data parent
    (DATA_PARENT_NAMES) and its writable children are data and are drafted ON; a deeper subfolder that is not writable is
    just not a data folder of this unit."""
    out = DataFolders(user=p.user or "root", group=p.group or "")
    paths, data_named = named_paths(p)
    if not paths:                          # the unit names no folder at all: nothing to look at, nothing to say
        return out
    if p.dynamic_user:
        out.why_none = "it has DynamicUser=yes (its account changes between starts, so init cannot name it)"
        return out
    if p.user and not (USER_RE.fullmatch(p.user) and not secret_rule(p.user)):
        out.why_none = "its User= is not a name the setup file takes"
        return out
    if p.group and not (USER_RE.fullmatch(p.group) and not secret_rule(p.group)):
        out.why_none = "its Group= is not a name the setup file takes"
        return out
    acct = fs.account(out.user, out.group or None)
    if acct is None:
        out.why_none = "init found no such user on this machine"
        return out
    found: list = []
    ons: set = set()                       # the folders a line is drafted for (unit-named, or a data folder's child)
    mtimes: dict = {}                      # the cap keeps the most recently changed folder of a level

    def take(path: str, on: bool) -> None:
        if not _fits(path) or path in found:
            return
        v = FW.judge(path, acct, out.user, stat=fs.stat, statvfs=fs.statvfs, realpath=fs.realpath,
                     mountinfo=fs.mountinfo, names=fs.names)
        if v.state != FW.YES:
            # a folder the unit itself names that it cannot write now (owner changed to root, disk full, read-only mount)
            # says so, with the fix-the-folder words; a guessed folder (the working folder, a plain or data-parent child)
            # never notes: it may be code, and "make your code writable" is never the advice
            if (path in data_named and v.state == FW.NO and v.detail not in (FW.GONE, FW.UNREACHABLE, FW.NOT_A_FOLDER)
                    and path not in out.not_writable):
                out.not_writable.append(path)
            return
        if not ops_can_reach(path, fs, ops):
            if path not in out.not_reachable:
                out.not_reachable.append(path)
            return
        found.append(path)
        if on:
            ons.add(path)
        try:
            mtimes[path] = fs.stat(path).st_mtime
        except (OSError, AttributeError):
            mtimes[path] = 0.0

    def children(folder: str) -> list:
        try:
            names = fs.listdir(folder)
        except OSError:
            return []
        kept = []
        for n in names:
            sub = folder.rstrip("/") + "/" + n
            if n.startswith(".") or n in SKIP_SUBFOLDERS or not _fits(sub):
                continue
            try:
                if not stat_mod.S_ISDIR(fs.lstat(sub).st_mode):          # a link is not followed: it may lead anywhere
                    continue
            except OSError:
                continue
            kept.append((n, sub))
        return kept

    for path in paths:
        take(path, path in data_named)
    wd = _clean_path(p.work_dir) if p.work_dir else None
    if wd and _fits(wd):
        for n, sub in children(wd):
            take(sub, n in DATA_PARENT_NAMES)
            if n in DATA_PARENT_NAMES:
                for _n2, sub2 in children(sub):
                    take(sub2, True)
    key = lambda f: (-f.count("/"), -mtimes.get(f, 0.0), f)   # most specific first; a level: newest change, then name
    on_found = sorted((f for f in found if f in ons), key=key)
    maybe_found = sorted((f for f in found if f not in ons), key=key)
    out.paths = on_found[:MAX_FOLDERS_PER_UNIT]
    out.maybe = maybe_found[:max(0, MAX_FOLDERS_PER_UNIT - len(out.paths))]
    out.cut = (len(on_found) - len(out.paths)) + (len(maybe_found) - len(out.maybe))
    return out


def _mount_point(mountinfo_text: str, real: str) -> Optional[str]:
    """The mount point of the filesystem that serves `real`: the last mount listed that holds it."""
    best = None
    for line in mountinfo_text.splitlines():
        parts = line.split()
        if len(parts) < 10 or "-" not in parts[6:]:
            continue
        mp = re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), parts[4])
        if mp == "/" or real == mp or real.startswith(mp.rstrip("/") + "/"):
            best = mp
    return best


def find_all_data_folders(d: "Draft", fs=None) -> None:
    """Fill `d.data` (service id -> DataFolders) for every running app unit, and `d.data_disks` (the folders that also get a
    commented disk line: one per filesystem, none for a filesystem another disk line of the file already covers). Adds the
    notes. A datastore or web front from an OS package is not an app unit: nothing is read for it."""
    fs = fs or HostFs()
    ops = fs.account(OPS_USER) or FW.Account(-1, frozenset())          # not installed yet: judged as nobody (the `other` bits)
    text = fs.mountinfo()
    covered: set = set()
    for path, _fids, _aid in D.log_folders(d.found):
        mp = _mount_point(text, fs.realpath(path))
        if mp:
            covered.add(mp)
    for s in d.found.services.values():
        info = d.info[s.fid]
        if info.why not in (WHY_APP, WHY_NAMED) or s.kind == "database" or not s.running:
            continue
        got = find_data_folders(info.props, fs, ops)
        d.data[s.fid] = got
        who = f"unit {s.name}"
        one = len(got.not_writable) == 1
        if got.why_none:
            d.found.notes.append(f"{who}: no data folder lines are drafted: {got.why_none}")
            continue
        if got.not_writable:
            d.found.notes.append(f"{who}: its user cannot write {', '.join(got.not_writable[:5])} now, so no writable "
                                 f"line is drafted for {'it' if one else 'them'} (a line that starts at 0 would page at once; "
                                 "fix the folder, then run init again)")
        if got.not_reachable:
            one = len(got.not_reachable) == 1
            d.found.notes.append(f"{who}: {', '.join(got.not_reachable[:5])} {'is' if one else 'are'} writable, "
                                 f"but the ops API's user ({OPS_USER}) cannot reach {'it' if one else 'them'} (under /home, "
                                 "/root or /tmp, or a folder above does not let that user in), so no line is drafted")
        if got.cut:
            d.found.notes.append(f"{who}: {got.cut} more folder(s) were left out; at most {MAX_FOLDERS_PER_UNIT} a unit "
                                 "are drafted, the most specific first (the most recently changed first at one level); to "
                                 "add one, copy the two lines of a drafted folder in the file and change the folder and "
                                 "the reading name")
        for path in got.paths:
            mp = _mount_point(text, fs.realpath(path)) if text else None
            if mp and mp not in covered:
                covered.add(mp)
                d.data_disks.append((path, [s.fid]))


def writable_id(fid: str, path: str, taken: set) -> str:
    """The reading id of a folder: `<service>.writable_<last parts of the path>`. The service prefix says whose folder it is."""
    slug = re.sub(r"[^A-Za-z0-9]+", "_", "_".join(path.strip("/").split("/")[-3:])).strip("_").lower() or "folder"
    base = f"{fid}.writable_{slug}"[:100]
    rid, i = base, 1
    while rid in taken or secret_rule(rid):
        i += 1
        rid = f"{base[:90]}_{i}"
    taken.add(rid)
    return rid


@dataclass
class WritablePlan:
    impact: list = field(default_factory=list)      # impact lines as the file needs them (`  - {...}   # note`), no `#`
    entries: list = field(default_factory=list)     # `readings:` entries as the file needs them, no `#`
    disks: list = field(default_factory=list)       # disk lines for the filesystems no other disk line covers, no `#`
    folders: int = 0
    ids: list = field(default_factory=list)         # the reading ids of the ON entries, in file order (writable_on_ids)
    maybe_impact: list = field(default_factory=list)   # the maybe folders' impact lines: raw, with their own switch-on words
    maybe_entries: list = field(default_factory=list)  # their `readings:` entries, drafted commented
    maybe_folders: int = 0


def writable_plan(d: "Draft", for_s: Optional[int]) -> WritablePlan:
    """The lines for the writable readings of every unit. Whether they are ON or commented is the caller's call."""
    plan = WritablePlan()
    taken: set = set()
    tail = "" if for_s is None else f", for_s: {for_s}"
    q = D.q
    for s in d.found.services.values():
        got = d.data.get(s.fid)
        if not got:
            continue
        for path in got.paths:
            rid = writable_id(s.fid, path, taken)
            grp = f", group: {q(got.group)}" if got.group else ""
            plan.entries.append(f"  {q(rid)}: {{writable: {q(path)}, user: {q(got.user)}{grp}}}")
            plan.impact.append(f"  - {{reading: {q(rid)}, op: \"==\", value: 1{tail}}}   # <- {s.name} writes here as "
                               f"{got.user}; this goes to 0 if it can no longer write")
            plan.ids.append(rid)
            plan.folders += 1
        for path in got.maybe:
            rid = writable_id(s.fid, path, taken)
            grp = f", group: {q(got.group)}" if got.group else ""
            plan.maybe_entries.append(f"  {q(rid)}: {{writable: {q(path)}, user: {q(got.user)}{grp}}}")
            plan.maybe_impact.append(f"  - {{reading: {q(rid)}, op: \"==\", value: 1{tail}}}   # <- {s.name} writes here "
                                     f"as {got.user}; it may be code, not data, so it starts off: to watch it, delete the "
                                     "first character of this line (the #) and of its reading under readings:")
            plan.maybe_folders += 1
    for path, fids in d.data_disks:
        plan.disks += D.disk_impact_lines([(path, fids, "")], lambda p, f: f"the disk under data folder {p}", for_s=for_s)
    return plan


WEAVE_COUNT = re.compile(r"each of the (\d+) lines directly below this one")


def weave_readings(lines: list, plan: WritablePlan, has_impact: bool) -> tuple:
    """-> (the `readings:` lines with the writable entries in them, whether the front door's commented `#readings:` line was
    taken by the real one). With a real `impact:` list the entries are ON (a line goes into a list that exists, so a stopped
    service is never silenced) and always get a real `readings:` key: the front door's own (--front-door), else the place of
    its commented `#readings:` line (the file never has the key twice; the note then counts one commented line less and says
    the real `readings:` between them stays), else a key of their own at the end. With no real list every entry is commented,
    a line that switches on by deleting its first character."""
    if not plan.entries and not plan.maybe_entries:
        return list(lines), False
    if has_impact:
        maybes = [D.off(e) for e in plan.maybe_entries]
        if lines and lines[0] == "readings:":
            return [lines[0], *plan.entries, *maybes, *lines[1:]], False
        if "#readings:" in lines:
            i = lines.index("#readings:")
            new = list(lines)
            for j in range(max(0, i - 8), i):
                m = WEAVE_COUNT.search(lines[j])
                if m:
                    new[j] = (lines[j][:m.start()] + f"each of the {int(m.group(1)) - 1} commented lines below this one (the "
                              "`readings:` line between them and the folder lines init put under it are init's: leave them)"
                              + lines[j][m.end():])
                    break
            new[i:i + 1] = ["readings:", *plan.entries, *maybes]
            return new, True
        return [*lines, "readings:", *plan.entries, *maybes], False
    note = ["# Data folders: the readings below say whether each unit's user can still write its data folders. They are off: "
            "switch one on together with the impact line of the same name (delete the first character, the #, of both, and "
            "of the `readings:` line above them if it is still off)."]
    out = list(lines)
    both = [*plan.entries, *plan.maybe_entries]
    if lines and lines[0] == "readings:":
        return [*out, *note, *[D.off(e) for e in both]], False
    return [*out, *note, *([] if "#readings:" in lines else [D.off("readings:")]), *[D.off(e) for e in both]], False


SWITCH_ON_LISTLESS = ("; to switch it on, delete the first character of this line (the #), of the `impact:` line above and of "
                      "its reading under readings:")
DISK_ON_LISTLESS = "; to watch its disk use, delete the first character of this line (the #) and of the `impact:` line above"
DISK_ON = "; to watch its disk use, delete the first character of this line (the #)"


def writable_impact_lines(d: "Draft", for_s: Optional[int] = None, has_impact: bool = False) -> list:
    """THE HOOK for the `impact:` block (detect-front's `extra_impact_lines(d, for_s, has_impact)` returns this): the data
    folders' impact lines and the commented disk lines of their filesystems. With a real list (`has_impact`) the folder lines
    are ON and the disk lines commented (`off(...)`); with none they are raw lines with their switch-on words, for the caller
    to comment under the example `impact:` line. Never assembles the block."""
    plan = writable_plan(d, for_s)
    if has_impact:
        return [*plan.impact, *[D.off(ln) for ln in plan.maybe_impact], *[D.off(ln + DISK_ON) for ln in plan.disks]]
    return ([*[ln + SWITCH_ON_LISTLESS for ln in plan.impact], *plan.maybe_impact,
             *[ln + DISK_ON_LISTLESS for ln in plan.disks]])


def writable_readings_lines(d: "Draft", lines: list, front, has_impact: bool) -> list:
    """THE HOOK for the `readings:` block: `lines` is what the front door writes (`front_readings`); the data folders'
    readings are woven into it. Leaves what it did in `d.writable_state` for the summary."""
    plan = writable_plan(d, D.front_for_s(list(d.found.services.values())))
    out, took_header = weave_readings(lines, plan, has_impact)
    d.writable_state = (plan, has_impact, took_header)
    return out


def writable_summary_items(plan: WritablePlan, on: bool) -> list:
    """The numbered lines of 'You decide these' for the data folders (none when none were drafted)."""
    if not plan.folders and not plan.maybe_folders:
        return []
    if on:
        items = [f"data folders: {plan.folders} `writable` reading(s) are ON, one per folder a unit's user could write when "
                 "init looked; each goes to 0 when that user can no longer write there (owner changed, disk full, read-only "
                 "mount), and customers then count as affected. Delete the lines you do not want"]
        if plan.maybe_folders:
            items.append(f"data folders: {plan.maybe_folders} more folder(s) the unit's user could write are commented in "
                         "the file: they may be code, not data, and a deploy that drops or re-owns code must not page. "
                         "Switch one on if you know it is data")
        return items
    return [f"data folders: {plan.folders + plan.maybe_folders} `writable` reading(s) are commented, because the file has "
            "no real impact: list yet (no service has a health URL). Once it has one, delete the first character (the #) "
            "of the folder's readings line and of its impact line"]


def writable_on_ids(d: "Draft") -> tuple:
    """The ids of the `writable` readings that are ON in the drafted file (`render` leaves the plan and whether the impact
    list is real in `d.writable_state`; the merge train's not-watched list keeps quiet about them). Empty when the file has
    no real impact list: there every writable line is commented, so nothing is ON."""
    state = getattr(d, "writable_state", None)
    if state is None or not state[1]:
        return ()
    return tuple(state[0].ids)


def writable_summary(L: list, n: int, d: "Draft", front) -> int:
    """The data folder items of 'You decide these' (`render` leaves what it wrote in `d.writable_state`)."""
    state = getattr(d, "writable_state", None)
    if state is None:
        real = front is not None or any(s.health_url for s in d.found.services.values())
        plan = writable_plan(d, D.front_for_s(list(d.found.services.values())))
        state = (plan, real, False)
    return number_items(L, n, writable_summary_items(state[0], state[1]))


def writable_front_words(d: "Draft", text: str) -> str:
    """The summary's line about the front door's commented block counts its lines: one fewer when the real `readings:` of
    the data folders took the place of the block's own commented `readings:` line."""
    state = getattr(d, "writable_state", None)
    if state is None or not state[2]:
        return text
    return re.sub(r"a commented block of (\d+) lines", lambda m: f"a commented block of {int(m.group(1)) - 1} lines", text, count=1)


def number_items(L: list, n: int, items: list) -> int:
    """Append each item as the next numbered line of 'You decide these'; -> the last number used."""
    for item in items:
        n += 1
        L.append(f"  {n}. " + item)
    return n


# ---- health ---------------------------------------------------------------------------------------------
PROBE_NAME = "unit-probe"       # a host name `probe_health` accepts; it never reaches the file (see rewrite_health_url)
HOST_PAGE_FILE = "/var/lib/clockbot-ops/pages-sent.jsonl"


def rewrite_health_url(url: str, address_by_port: dict) -> str:
    """`probe_health` writes `http://<name>:<port><path>`. On a host that name is nothing a machine can reach, so the
    URL is rewritten to the address the port listens on (`http://127.0.0.1:3000/healthz`, `http://[::1]:8001/`).
    ValueError when the URL is not one `probe_health` wrote or the port has no address: a name never survives."""
    m = re.fullmatch(r"http://" + re.escape(PROBE_NAME) + r":([0-9]{1,5})(/[A-Za-z0-9_./-]*)", url)
    if not m:
        raise ValueError("not a URL the health probe wrote")
    port = int(m.group(1))
    addr = address_by_port.get(port)
    if not addr:
        raise ValueError(f"no address for port {port}")
    return f"http://{addr}:{port}{m.group(2)}"


def _ask_health(s: D.Svc, info: HostInfo, d: Draft, fetch, clock, deadline, progress) -> bool:
    """Fill `s.health_url`, `health_elapsed_s` and `health_note`. -> False when the run's probing budget ended."""
    askable = {p: a for p, a in info.addr.items() if a}
    if s.kind == "database":
        s.health_note = "a database or cache does not answer HTTP; init did not poke it"
        return True
    if not s.running:
        s.health_note = "it is not running now, so init could not ask it"
        return True
    if not askable:
        if d.partial:
            s.health_note = ("init could not match ports to units without root, so it asked nothing: run init with "
                             "sudo (it only reads)")
        elif not d.ss_ok:
            s.health_note = "`ss` could not run, so init did not know its ports"
        elif info.ports:
            s.health_note = "it listens only on an address init cannot reach without a scope id, so init did not ask it"
        else:
            s.health_note = "no listening TCP port found for it, so init could not ask it"
        return True
    probe = D.Svc(name=PROBE_NAME, running=True, kind=s.kind,
                  published=[(a, p, p) for p, a in sorted(askable.items())])
    shown = s.name if UNIT_RE.fullmatch(s.name) and not secret_rule(s.name) else "a unit"
    ok = D.probe_health(probe, fetch, clock, deadline, lambda m: progress(m.replace(PROBE_NAME, shown, 1)))
    s.health_note = probe.health_note
    s.health_elapsed_s = probe.health_elapsed_s
    s.path_notes = probe.path_notes                  # what the usual paths answered that is not 2xx (the summary keeps them)
    if probe.health_url:
        s.health_url = rewrite_health_url(probe.health_url, askable)
    return ok


def _break_cycles(found: D.Found, fid_of: dict) -> None:
    """A unit file may say two units need each other; the setup file refuses a depends_on cycle. Keep each edge unless
    it would close a cycle with the edges kept so far (units in file order), and say which one was left out."""
    kept: dict = {n: [] for n in found.services}

    def reaches(a: str, b: str) -> bool:
        seen, stack = set(), [a]
        while stack:
            n = stack.pop()
            if n == b:
                return True
            if n not in seen:
                seen.add(n)
                stack += kept.get(n, [])
        return False

    for n, s in found.services.items():
        for dep in s.depends_on:
            if reaches(dep, n):
                found.notes.append(f"unit {n} and unit {dep} need each other; depends_on of {fid_of[n]} on "
                                   f"{fid_of[dep]} is left out (the setup file refuses a cycle)")
            else:
                kept[n].append(dep)
        s.depends_on = kept[n]


# ---- web-front config parsing and front-door discovery --------------------------------------------------
NGINX_SITES_DIR = "/etc/nginx/sites-enabled"
NGINX_CONFD_DIR = "/etc/nginx/conf.d"
CADDYFILE_PATH = "/etc/caddy/Caddyfile"
APACHE_SITES_DIR = "/etc/apache2/sites-enabled"
HTTPD_CONFD_DIR = "/etc/httpd/conf.d"


class ConfigParseError(Exception):
    """Raised when a web-front config file is malformed and should be skipped with a note."""


def _usable_server_name(name: str) -> bool:
    if not name or name in ("_", "localhost"):
        return False
    if "*" in name or name.startswith((".", "~")):
        return False
    return D.usable_host(name) and not secret_rule(name)


def _extract_port_token(tok: str, default_http: bool = False) -> Optional[int]:
    t = tok.strip().strip(";")
    if not t:
        return None
    if "://" in t:
        try:
            u = urlsplit(t)
            if u.port is not None:
                return u.port
            if default_http and u.scheme.lower() in ("http", "ws"):
                return 80
            if default_http and u.scheme.lower() in ("https", "wss"):
                return 443
            return None
        except ValueError:
            return None
    if t.startswith("["):
        _h, sep, rest = t.partition("]:")
        p_str = rest if sep else ""
    elif ":" in t:
        p_str = t.rpartition(":")[2]
    else:
        p_str = t
    if p_str.isdigit():
        p = int(p_str)
        return p if 1 <= p <= 65535 else None
    return None


def _nginx_tokenize(text: str) -> list:
    tokens: list = []
    i, n = 0, len(text)
    while i < n:
        ch = text[i]
        if ch.isspace():
            i += 1
        elif ch == "#":
            nl = text.find("\n", i)
            i = n if nl == -1 else nl + 1
        elif ch in ("{", "}", ";"):
            tokens.append(ch)
            i += 1
        elif ch in ('"', "'"):
            q = ch
            i += 1
            start = i
            while i < n and text[i] != q:
                if text[i] == "\\" and i + 1 < n:
                    i += 2
                else:
                    i += 1
            if i >= n:
                raise ConfigParseError("unterminated quote")
            tokens.append(text[start:i])
            i += 1
        else:
            start = i
            while i < n and not text[i].isspace() and text[i] not in ("{", "}", ";", "#"):
                i += 1
            tokens.append(text[start:i])
    return tokens


def _nginx_parse_block(tokens: list, idx: int, top: bool = False) -> tuple:
    stmts: list = []
    cur: list = []
    n = len(tokens)
    while idx < n:
        tok = tokens[idx]
        idx += 1
        if tok == ";":
            if cur:
                stmts.append((cur, None))
                cur = []
        elif tok == "{":
            body, idx = _nginx_parse_block(tokens, idx, top=False)
            stmts.append((cur, body))
            cur = []
        elif tok == "}":
            if top:
                raise ConfigParseError("unexpected closing brace")
            if cur:
                stmts.append((cur, None))
            return stmts, idx
        else:
            cur.append(tok)
    if not top:
        raise ConfigParseError("unclosed brace")
    if cur:
        raise ConfigParseError("trailing statement without semicolon")
    return stmts, idx


def _nginx_collect_servers(stmts: list, upstreams: dict, servers: list) -> None:
    for head, body in stmts:
        if body is None or not head:
            continue
        kw = head[0].lower()
        if kw == "upstream" and len(head) >= 2:
            ports = []
            for sub_h, sub_b in body:
                if sub_b is None and sub_h and sub_h[0].lower() == "server" and len(sub_h) >= 2:
                    p = _extract_port_token(sub_h[1])
                    if p:
                        ports.append(p)
            upstreams[head[1]] = ports
        elif kw == "server" and len(head) == 1:
            servers.append(body)
        else:
            _nginx_collect_servers(body, upstreams, servers)


def _nginx_proxy_ports(stmts: list, upstreams: dict) -> tuple:
    """-> (ports, skipped): ports named in proxy_pass targets, and how many targets have no readable port at all (a
    `$variable`, a unix socket, an upstream defined elsewhere, a broken URL). A hostile target never raises and never
    falls back to port 80; it is counted in `skipped` instead."""
    ports: list = []
    skipped = 0
    for head, body in stmts:
        if body is not None:
            sub_ports, sub_skipped = _nginx_proxy_ports(body, upstreams)
            ports.extend(sub_ports)
            skipped += sub_skipped
        elif head and head[0].lower() == "proxy_pass" and len(head) >= 2:
            target = head[1]
            u = None
            if "://" in target:
                target = target.split("$", 1)[0]             # `http://127.0.0.1:3000$request_uri;`: the variable is not the port
                try:
                    u = urlsplit(target)
                    _ = u.port                    # raises ValueError for a bad or out-of-range port
                except ValueError:
                    skipped += 1
                    continue
            if u and u.hostname and u.port is None and u.hostname in upstreams:
                ports.extend(upstreams[u.hostname])
            elif u and u.hostname and u.port is None:
                skipped += 1                      # no port and no upstream by that name: no candidate, never port 80
            elif u and not u.hostname:
                skipped += 1                      # a URL with no host at all names no front door
            else:
                p = _extract_port_token(target, default_http=True)
                if p:
                    ports.append(p)
    return ports, skipped


def _front_url_for(listens: list, usable: Optional[str]) -> str:
    """The public address a server block serves: https for a 443 or an `ssl` listen, keeping a non-default port. A
    block with no `listen` is served on 80 (the server's own default), written without the port."""
    host = usable or "127.0.0.1"
    listens = listens or [(80, False)]
    ports = [p for p, _ssl in listens]
    if 443 in ports:
        return f"https://{host}/"
    ssl_port = next((p for p, ssl in listens if ssl), None)
    if ssl_port is not None:
        return f"https://{host}:{ssl_port}/"
    if 80 in ports:
        return f"http://{host}/"
    first = listens[0][0] if listens else 80
    return f"http://{host}:{first}/"


def parse_nginx_config(text: str, app_ports: dict, notes: Optional[list] = None, shown_path: str = "") -> list:
    """-> [(candidate_url, upstream_port)]. Raises ConfigParseError if the file is malformed. `notes` gets one line
    for a file with a proxy_pass target that names no readable port; `shown_path` (the file's name as it may be shown)
    goes into that line so the owner knows which file it is about."""
    tokens = _nginx_tokenize(text)
    if not tokens:
        return []
    stmts, _ = _nginx_parse_block(tokens, 0, top=True)
    upstreams: dict = {}
    servers: list = []
    _nginx_collect_servers(stmts, upstreams, servers)
    out: list = []
    skipped = 0
    for body in servers:
        listens: list = []                        # (port, ssl_flag) pairs
        names: list = []
        for head, sub in body:
            if sub is not None or not head:
                continue
            kw = head[0].lower()
            if kw == "listen" and len(head) >= 2:
                p = _extract_port_token(head[1])
                if p:
                    listens.append((p, any(t.lower() == "ssl" for t in head[2:])))
            elif kw == "server_name":
                names.extend(head[1:])
        ports, block_skipped = _nginx_proxy_ports(body, upstreams)
        skipped += block_skipped
        proxy_ports = [p for p in ports if p in app_ports]
        if not proxy_ports:
            continue
        usable = next((nm for nm in names if _usable_server_name(nm)), None)
        url = _front_url_for(listens, usable)
        for up in proxy_ports:
            out.append((url, up))
    if skipped and notes is not None:
        notes.append("a proxy_pass target with no readable port gives no front-door candidate from "
                     + (shown_path or "this file"))
    return out


def _caddy_strip_comments_and_check_braces(text: str) -> list:
    """Split a Caddyfile into logical lines while validating quotes and balanced `{}`."""
    depth = 0
    in_quote = None
    lines: list = []
    buf: list = []
    i, n = 0, len(text)
    while i < n:
        ch = text[i]
        if in_quote:
            if ch == "\\" and i + 1 < n:
                buf.append(text[i:i + 2])
                i += 2
                continue
            if ch == in_quote:
                in_quote = None
            buf.append(ch)
            i += 1
        elif ch in ('"', "'"):
            in_quote = ch
            buf.append(ch)
            i += 1
        elif ch == "#":
            nl = text.find("\n", i)
            i = n if nl == -1 else nl
        elif ch == "{":
            depth += 1
            buf.append(" { ")
            i += 1
        elif ch == "}":
            depth -= 1
            if depth < 0:
                raise ConfigParseError("unexpected closing brace")
            buf.append(" } ")
            i += 1
        elif ch == "\n":
            line = "".join(buf).strip()
            if line:
                lines.append(line)
            buf = []
            i += 1
        else:
            buf.append(ch)
            i += 1
    if in_quote is not None:
        raise ConfigParseError("unterminated quote")
    if depth != 0:
        raise ConfigParseError("unclosed brace")
    tail = "".join(buf).strip()
    if tail:
        lines.append(tail)
    return lines


def _caddy_site_url(addr: str) -> Optional[str]:
    a = addr.strip().rstrip(",")
    if not a or a.startswith("(") or "*" in a:
        return None
    if a.startswith(("http://", "https://")):
        try:
            u = urlsplit(a)
            port = u.port                    # raises ValueError for a bad or out-of-range port
        except ValueError:
            return None
        scheme = u.scheme.lower()
        host = u.hostname or ""
        if not host:
            return f"http://127.0.0.1:{port}/" if port else None
        if not _usable_server_name(host):
            return f"http://127.0.0.1:{port or (443 if scheme == 'https' else 80)}/"
        if port and port != (443 if scheme == "https" else 80):
            return f"{scheme}://{host}:{port}/"
        return f"{scheme}://{host}/"
    if a.startswith(":") and a[1:].isdigit():
        p = int(a[1:])
        return f"http://127.0.0.1:{p}/" if 1 <= p <= 65535 else None
    if ":" in a:
        host, _, p_str = a.rpartition(":")
        if not p_str.isdigit():
            return None
        p = int(p_str)
        if not (1 <= p <= 65535):
            return None
        if not _usable_server_name(host):
            return f"http://127.0.0.1:{p}/"
        if p == 80:
            return f"http://{host}/"
        return f"https://{host}/" if p == 443 else f"https://{host}:{p}/"
    if _usable_server_name(a):
        return f"https://{a}/"
    return None


def parse_caddy_config(text: str, app_ports: dict) -> list:
    """-> [(candidate_url, upstream_port)]. Raises ConfigParseError if malformed."""
    lines = _caddy_strip_comments_and_check_braces(text)
    if not lines:
        return []
    out: list = []
    depth = 0
    site_addrs: list = []
    site_ports: list = []
    for line in lines:
        toks = line.split()
        if depth == 0:
            if "{" in toks:
                before = toks[:toks.index("{")]
                site_addrs = [a.rstrip(",") for a in before if a.rstrip(",")]
                site_ports = []
                depth += toks.count("{") - toks.count("}")
                if depth == 0 and site_addrs:
                    # single-line block: addr { reverse_proxy ... }
                    inner = toks[toks.index("{") + 1:toks.index("}")]
                    if inner and inner[0] == "reverse_proxy":
                        for t in inner[1:]:
                            if not t.startswith("-"):
                                p = _extract_port_token(t, default_http=True)
                                if p and p in app_ports:
                                    site_ports.append(p)
                    for a in site_addrs:
                        u = _caddy_site_url(a)
                        if u and site_ports:
                            for p in site_ports:
                                out.append((u, p))
                            break
            continue
        if toks and toks[0] == "reverse_proxy":
            for t in toks[1:]:
                if t in ("{", "}") or t.startswith("-"):
                    if t == "{":
                        break
                    continue
                p = _extract_port_token(t, default_http=True)
                if p and p in app_ports:
                    site_ports.append(p)
        depth += toks.count("{") - toks.count("}")
        if depth == 0 and site_addrs and site_ports:
            for a in site_addrs:
                u = _caddy_site_url(a)
                if u:
                    for p in site_ports:
                        out.append((u, p))
                    break
            site_addrs = []
            site_ports = []
    return out


def parse_apache_config(text: str, app_ports: dict) -> list:
    """-> [(candidate_url, upstream_port)]. Raises ConfigParseError if malformed."""
    out: list = []
    in_vhost = False
    listens: list = []
    server_name: Optional[str] = None
    ssl_on = False
    proxy_ports: list = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("<"):
            if ">" not in line:
                raise ConfigParseError("unclosed directive tag")
            low = line.lower()
            if low.startswith("<virtualhost"):
                if in_vhost:
                    raise ConfigParseError("nested VirtualHost")
                in_vhost = True
                listens = []
                server_name = None
                ssl_on = False
                proxy_ports = []
                inner = line[len("<virtualhost"):line.index(">")].strip()
                for tok in inner.split():
                    p = _extract_port_token(tok)
                    if p:
                        listens.append(p)
            elif low.startswith("</virtualhost"):
                if not in_vhost:
                    raise ConfigParseError("unexpected </VirtualHost>")
                in_vhost = False
                matched = [p for p in proxy_ports if p in app_ports]
                if matched:
                    usable = server_name if (server_name and _usable_server_name(server_name)) else None
                    url = _front_url_for([(p, p == 443 or ssl_on) for p in listens], usable)   # keeps a non-default port
                    for p in matched:
                        out.append((url, p))
            continue
        if not in_vhost:
            continue
        toks = line.split()
        kw = toks[0].lower()
        if kw == "servername" and len(toks) >= 2:
            host = toks[1].strip("\"'").split(":", 1)[0]
            server_name = host
        elif kw == "sslengine" and len(toks) >= 2 and toks[1].lower() == "on":
            ssl_on = True
        elif kw == "proxypass" and len(toks) >= 3 and toks[-1] != "!":
            for t in toks[1:]:
                t = t.strip("\"'")               # `ProxyPass "/" "http://..."` quotes every token
                if "://" in t:
                    p = _extract_port_token(t, default_http=True)
                    if p:
                        proxy_ports.append(p)
    if in_vhost:
        raise ConfigParseError("unclosed <VirtualHost>")
    return out


def find_front_candidates(app_ports: dict, read_file: Callable, list_dir: Optional[Callable] = None,
                          notes: Optional[list] = None) -> list:
    """-> [(candidate_url, config_path, upstream_port)], capped at D.MAX_FRONT_CANDIDATES."""
    if not app_ports:
        return []
    is_real_read = getattr(read_file, "__name__", "") == "default_read_file" and getattr(
        read_file, "__module__", "").endswith("init_docker")
    if list_dir is None:
        list_dir = D.default_list_dir if is_real_read else (lambda _d: [])
    sources: list = []
    for name in list_dir(NGINX_SITES_DIR):
        if not name.startswith("."):
            sources.append((f"{NGINX_SITES_DIR}/{name}", parse_nginx_config))
    for name in list_dir(NGINX_CONFD_DIR):
        if name.endswith(".conf") and not name.startswith("."):
            sources.append((f"{NGINX_CONFD_DIR}/{name}", parse_nginx_config))
    sources.append((CADDYFILE_PATH, parse_caddy_config))
    for name in list_dir(APACHE_SITES_DIR):
        if not name.startswith("."):
            sources.append((f"{APACHE_SITES_DIR}/{name}", parse_apache_config))
    for name in list_dir(HTTPD_CONFD_DIR):
        if not name.startswith("."):
            sources.append((f"{HTTPD_CONFD_DIR}/{name}", parse_apache_config))
    out: list = []
    seen: set = set()
    for path, parser in sources:
        text = read_file(path)
        if text is None:
            continue
        shown = D._front_shown(path) if not secret_rule(path) else "a web-front config file"
        try:
            items = (parser(text, app_ports, notes, shown) if parser is parse_nginx_config
                     else parser(text, app_ports))
        except (ConfigParseError, ValueError):      # last net: a hostile file must never crash init
            if notes is not None:
                notes.append(f"could not parse {shown}; skipped")
            continue
        for url, port in items:
            try:
                D.front_door_url(url)
            except D.Refusal:
                continue
            if url not in seen:
                seen.add(url)
                out.append((url, path, port))
            if len(out) >= D.MAX_FRONT_CANDIDATES:
                return out
    return out


def _host_app_targets(d: Draft) -> tuple:
    """-> (port_to_svc, svc_root_url_by_fid)."""
    port_to_svc: dict = {}
    url_by_fid: dict = {}
    for s in d.found.services.values():
        info = d.info[s.fid]
        if info.why == WHY_FRONT or s.kind == "database" or not s.running:
            continue
        for p in info.ports:
            addr = info.addr.get(p)
            if addr and p not in port_to_svc:
                port_to_svc[p] = s
                url_by_fid.setdefault(s.fid, f"http://{addr}:{p}/")
    return port_to_svc, url_by_fid


def _host_app_page_for_flag(d: Draft) -> tuple:
    for s in d.found.services.values():
        info = d.info[s.fid]
        if info.why == WHY_FRONT or s.kind == "database" or not s.running:
            continue
        if s.health_url:
            try:
                u = urlsplit(s.health_url)
                if u.hostname and u.port:
                    return s, f"http://{u.hostname}:{u.port}/"
            except ValueError:
                pass
        for p in info.ports:
            addr = info.addr.get(p)
            if addr:
                return s, f"http://{addr}:{p}/"
    return None, None


def check_front_door_flag(d: Draft, front_url: str, fetch: Callable, ask_front: Callable,
                          page_ask: Optional[Callable], front: Optional[D.Front]) -> None:
    app_svc, app_url = _host_app_page_for_flag(d)
    d.found.front_check_note = D.check_front_door_same_app(
        front_url, app_svc, app_url,
        D.resolve_page_ask(fetch, page_ask, ask_front, for_flag=True), front)


def probe_host_front_door(d: Draft, read_file: Callable, list_dir: Optional[Callable],
                          page_ask: Optional[Callable], progress: Callable[[str], None]) -> None:
    if page_ask is None:
        return
    port_to_svc, _ = _host_app_targets(d)
    cands = find_front_candidates(port_to_svc, read_file, list_dir=list_dir, notes=d.found.notes)
    if not cands:
        return
    app_cache: dict = {}
    rejections: list = []
    for cand_url, cfg_path, up_port in cands:
        svc = port_to_svc[up_port]
        addr = d.info[svc.fid].addr.get(up_port)
        if not addr:
            continue
        app_url = f"http://{addr}:{up_port}/"
        shown_cfg = D._front_shown(cfg_path) if not secret_rule(cfg_path) else "web-front config"
        progress(f"checking front-door candidate {cand_url} from {shown_cfg} ...")
        cand_res = page_ask(cand_url, D.FRONT_TIMEOUT_S)
        if not cand_res.ok:                      # a candidate that already failed never asks the app's page
            rejections.append((cand_url, f"no 2xx: {cand_res.cause}"))
            continue
        if D.is_default_page(cand_res.title, cand_res.body):
            rejections.append((cand_url, "default web-server page"))
            continue
        if app_url not in app_cache:
            app_cache[app_url] = page_ask(app_url, D.FRONT_TIMEOUT_S)
        app_res = app_cache[app_url]
        shown_to = D._front_shown(app_res.redirect_to) if app_res.redirect_to else ""
        cmp_res, via_redirect = D.app_page_for(cand_res, app_res, page_ask)
        ok, why = D.same_app_pages(cand_res, cmp_res, svc.fid, app_url, via_redirect=via_redirect)
        if ok:
            d.auto_front = D.Front(cand_url, True, cand_res.result)
            if via_redirect:                     # accepted through the page the app's own redirect points to
                where = (f", the address found in {shown_cfg}" if shown_to == cand_url
                         else f", on the address found in {shown_cfg}")
                d.found.front_note = (f"found {cand_url} in {shown_cfg}; it answered {cand_res.status} and "
                                      f"{svc.fid}'s own page redirects to {shown_to}{where}")
            else:
                d.found.front_note = (f"found {cand_url} in {shown_cfg}; it answered {cand_res.status} and shows the "
                                      f"same app as {svc.fid}'s own page")
            d.found.front_outcome = (f"Front door: {d.found.front_note}; written as the reading front_door "
                                     "with an impact line.")
            return
        rejections.append((cand_url, why))
    if rejections:
        details = "; ".join(f"{u} ({why})" for u, why in rejections)
        if len(rejections) == 1:
            u, why = rejections[0]
            d.found.front_note = f"Front door candidate {u}: not used ({why})."
        else:
            d.found.front_note = f"Front door candidates not used: {details}."
        d.found.front_outcome = f"Front door: none written; tried {details}."


def discover_host(run: Callable, fetch: Callable, read_file: Callable, units: Optional[list] = None,
                  clock: Callable[[], float] = time.monotonic, progress: Callable[[str], None] = lambda _m: None,
                  euid="auto", list_dir: Optional[Callable] = None, page_ask: Optional[Callable] = None,
                  disk_usage: Optional[Callable] = None, check_front: bool = True) -> Draft:
    """Read the host and build the draft. `units`: the names given with `--unit` (exactly those). Raises D.Refusal
    (exit 2) for a named unit that is refused, NoHostApp when a whole-host read finds nothing to write."""
    run, fetch = seams(run, fetch)
    if units is not None:
        checked: list = []
        for n in units:
            shown = shown_name(n)
            if not (isinstance(n, str) and UNIT_RE.fullmatch(n) and not n.startswith("-")):
                raise D.Refusal(f"--unit {shown}: not a unit name; {UNIT_RULE}")
            if n.startswith(OWN_PREFIX):
                raise D.Refusal(f"--unit {shown}: that is one of Clockbot's own units; it is never written to the "
                                "setup file")
            if secret_rule(n):
                raise D.Refusal(f"--unit {shown}: that name looks like a secret to the setup file "
                                f"({secret_rule(n)}); rename the unit to include it")
            if n[0] in "@._":
                raise D.Refusal(f"--unit {shown}: the setup file takes a unit name that starts with a letter or digit")
            if n not in checked:
                checked.append(n)
        units = checked
    try:
        hr = read_host(run, read_file, units, euid=euid)
        d = choose(hr, named=units is not None)
    except NoHostApp as e:
        if units is None:
            raise
        raise D.Refusal(e.short) from None             # the owner named units: nothing to fall back to
    found = d.found
    deadline = clock() + D.PROBE_BUDGET_S
    not_asked: list = []
    for s in found.services.values():
        if not _ask_health(s, d.info[s.fid], d, fetch, clock, deadline, progress):
            not_asked.append(s.name)
    if not_asked:
        found.notes.append(f"health probing stopped at the {D.PROBE_BUDGET_S} s limit; not asked (or not finished): "
                           + ", ".join(not_asked))
    for s in found.services.values():
        for line in s.path_notes:
            found.notes.append(f"unit {s.name}: {line}")
    fid_of = {n: s.fid for n, s in found.services.items()}
    for s in found.services.values():
        s.dropped_deps = [fid_of[x] for x in s.depends_on if not found.services[x].health_url]
        s.depends_on = [x for x in s.depends_on if found.services[x].health_url]
    _break_cycles(found, fid_of)
    counts: dict = {}
    for s in found.services.values():
        if s.kind in ("alertmanager", "grafana", "uptime_kuma"):
            short = {"alertmanager": "am", "grafana": "grafana", "uptime_kuma": "kuma"}[s.kind]
            n = counts[s.kind] = counts.get(s.kind, 0) + 1
            sid = short if n == 1 else f"{short}{n}"
            found.alert_tools.append((s, sid, f"CLOCKBOT_{sid.upper()}_TOKEN"))
    for s, sid, _env in found.alert_tools:
        if s.kind == "alertmanager" and sid == "am":
            found.repeat_interval_s = D.AM_DEFAULT_REPEAT_S
            found.am_guessed = True
            found.am_note = "init does not read an Alertmanager config on a host (its command line is never read)"
    for s in found.services.values():
        if s.kind == "database":
            continue
        if len(f"restart_{s.fid}") > D.ACTION_ID_MAX:
            found.skipped.append(f"unit {s.name}: no restart action: skipped: its action id would be over "
                                 f"{D.ACTION_ID_MAX} characters")
            continue
        why = secret_rule(f"restart_{s.fid}")
        if why:
            found.skipped.append(f"unit {s.name}: no restart action: skipped: its action id (restart_ plus the "
                                 f"service id) looks like a secret to the setup file ({why})")
            continue
        found.restartable.append(s)
    D.plan_starts(found, found.services, found.skipped, "unit")
    D.measure_host_disks(found, disk_usage)
    if check_front:
        probe_host_front_door(d, read_file, list_dir, D.resolve_page_ask(fetch, page_ask), progress)
    try:
        find_all_data_folders(d)                         # the data folders: one `writable` reading each (a note, never a stop)
    except Exception as exc:                             # a broken discovery never stops init: one note, no lines drafted
        d.found.notes.append(f"data-folder discovery failed ({type(exc).__name__}): no writable lines drafted")
    return d


def shown_name(n) -> str:
    """A name the owner typed, as a refusal may show it: itself when it is short, printable and not secret-shaped."""
    if isinstance(n, str) and 0 < len(n) <= 64 and n.isprintable() and not secret_rule(n):
        return repr(n)
    return "(that name)"


# ---- the draft ------------------------------------------------------------------------------------------
def _found_line(s: D.Svc, i: HostInfo) -> str:
    facts = []
    if i.program:
        facts.append(f"program {i.program}")
    if i.ports:
        facts.append("ports " + ", ".join(str(p) for p in i.ports))
    if i.restart:
        facts.append(f"Restart={i.restart}")
    if i.memory == "infinity":
        facts.append("no memory limit")
    elif i.memory:
        facts.append(f"MemoryMax={i.memory}")
    if not s.running:
        facts.append("NOT RUNNING when init looked")
    return "    # found: " + "; ".join(facts) if facts else ""


def log_where(path: str, fids: list) -> str:
    return D.host_log_where(path, f"LogsDirectory= of {', '.join(fids)}")


def disk_extra(withhealth: list, front, logs: list, for_s: Optional[int] = None) -> tuple:
    return D.disk_extra(withhealth, front, logs, log_where, for_s=for_s)


def extra_impact_lines(d: Draft, for_s: Optional[int] = None, has_impact: bool = False) -> list:
    """Hook for detect-write to add extra lines to the `impact:` block (or `#impact:` when `has_impact` is False)."""
    return writable_impact_lines(d, for_s, has_impact)


def render(d: Draft, front: Optional[D.Front] = None) -> str:
    if front is None:
        front = d.auto_front
    found = d.found
    L: list = []
    add = L.append
    restart_ids = {s.name for s in found.restartable}
    fid = {s.name: s.fid for s in found.services.values()}
    q = D.q
    add("# clockbot.yaml: a first draft written by `python tools/setup.py init`, from the running systemd units.")
    add("# init only read. A line starting with # is something it could not read: you decide it.")
    add("# Every restart is written in watch mode (Clockbot looks and pages; it changes nothing). A start action runs on its own,")
    add("# but only after a crash or OOM kill; a clean stop pages you. A log compression line is written auto but stays")
    add("# commented until you allow writes to its folder.")
    add("version: 1")
    add("app:")
    if d.app_guessed:
        add(f"  name: {q(d.app_name)}   # <- init's guess from the unit names; change it to your app's name")
    else:
        add(f"  name: {q(d.app_name)}   # <- the name of your app")
    add("  # You write the description. It is shown to the model: say what the app is for, 300 characters at most.")
    add('  description: ""')
    add("services:")
    for s in found.services.values():
        i = d.info[s.fid]
        add(f"  {q(s.fid)}:")
        line = _found_line(s, i)
        if line:
            add(line)
        add(f"    platform: {{kind: \"systemd\", unit: {q(s.name)}}}")
        if s.health_url:
            add(f"    health: {q(s.health_url)}")
        elif s.kind == "database":
            port = D.preferred_store_port(s)
            addr = i.addr.get(port) if port else None
            if port and addr:
                add(D.off(f"    health: {q(f'tcp://{addr}:{port}')}   # <- a database does not answer HTTP; when you want it "
                          "probed, delete the first character of this line (the #)"))
            else:
                add("    # No health URL: a database does not answer HTTP, and init saw no address it listens on. To "
                    "have it probed, write a line  health: \"tcp://<address>:<port>\"  here.")
        else:
            why = s.health_note or "no health URL found"
            port = str(s.exposed[0]) if s.exposed else "<port>"
            add(f"    # No health URL found ({why}). To add one, write a line  health: \"http://127.0.0.1:{port}/<your "
                "path>\"  here (the address the unit listens on).")
        if s.depends_on:
            add("    depends_on: [" + ", ".join(q(fid[x]) for x in s.depends_on) + "]")
        if s.dropped_deps:
            many = len(s.dropped_deps) > 1
            names = ", ".join(q(x) for x in s.dropped_deps)
            tail = ("add it to the depends_on line above." if not many and s.depends_on else
                    "add them to the depends_on line above." if s.depends_on else
                    f"write  depends_on: [{names}]  here.")
            add(f"    # The unit file says this service needs {names}, which {'have' if many else 'has'} no health line "
                f"yet, so depends_on is not written for {'them' if many else 'it'}. Once {'they have' if many else 'it has'}"
                f" one, {tail}")
        if s.kind == "database":
            add(D.database_comment(found, s, "unit name or ports"))
            add("    stateful: true")
        elif s.name in restart_ids:
            add(D.off("    stateless: true   # <- lets a restart of this service run on its own (mode auto) instead of "
                      "stopping at ask; say it only if a restart loses nothing, then delete the first character of this "
                      "line (the #)"))
        add('    logs: "systemd"')
    withhealth = [s for s in found.services.values() if s.health_url]
    logs = D.log_folders(found)
    services = list(found.services.values())
    for_s = D.front_for_s(services)
    has_impact = bool(withhealth) or front is not None
    disk_on, disk_off = D.split_disk_lines(logs, log_where, "host", found.disk_ratios, has_impact=has_impact, for_s=for_s)
    extra_imp = extra_impact_lines(d, for_s=for_s, has_impact=has_impact)
    if has_impact:                    # a real `impact:` list: safe disk lines are ON, others commented inside it
        add("impact:     # \"customers are fine\" when these hold; a missing value is unknown, never fine")
        for line in D.up_impact_lines(withhealth):
            add(line)
        if front is not None:
            add("  - " + D.front_impact(for_s))
        for line in disk_on:
            add(line)
        for line in disk_off:
            add(D.off(line))
        for line in extra_imp:
            add(line)
    for ln in writable_readings_lines(d, D.front_readings(front, for_s, has_impact,
                                                          D.disk_extra_lines(has_impact, disk_off, extra_imp),
                                                          front_note=found.front_note),
                                      front, has_impact):         # the data folders' readings (detect-write)
        add(ln)
    if d.prom is not None:
        unit, addr, port = d.prom
        if port is not None and addr:
            add("prometheus:")
            add(f"  url: {q(f'http://{addr}:{port}')}   # from the unit {unit}")
            for x in d.prom_extra:
                add(f"  # another Prometheus is also running (unit {x}); init used {unit}")
        else:
            add(f"# Prometheus found as unit {unit}, but init saw no address it listens on. To use it, write a block  "
                "prometheus:  with  url: \"http://<address>:<port>\"  here.")
    add("alerts:")
    add("  sources:")
    add('    - {id: "builtin", kind: "builtin", rules: "on"}')
    secs, _ = D.resolve_after(found)
    for s, sid, env in found.alert_tools:
        label = s.kind.replace("_", " ")
        add(f"    # {label} found as unit {s.name}. To receive its alerts: delete the first character (the #) of the next "
            "line, set the env var to a secret you choose, and follow the steps init printed for its settings.")
        if s.kind == "alertmanager":
            extra = f", resolve_after_s: {secs}" if (secs is not None and sid == "am") else ""
            add(D.off(f"    - {{id: {q(sid)}, kind: \"alertmanager\", secret_env: {q(env)}, "
                      f"service_label: \"service\"{extra}}}   # <- service_label: the label your alert rules use "
                      "for the service name; resolve_after_s is Alertmanager's own 4 h default + 900 s, NOT read from "
                      "your config: raise it if your repeat_interval is longer"))
        elif s.kind == "grafana":
            add(D.off(f"    - {{id: {q(sid)}, kind: \"grafana\", secret_env: {q(env)}, auth: \"bearer\"}}   "
                      "# <- auth: bearer, or signature if you set a signing key in Grafana; service_label defaults to "
                      "service"))
        else:
            add(D.off(f"    - {{id: {q(sid)}, kind: \"uptime_kuma\", secret_env: {q(env)}}}"))
    if found.restartable or found.startable:
        add("actions:")
        for s in found.restartable:
            add(f"  # restart stops at ask until service {s.fid} says stateless: true (the commented line above)")
            add(f"  {q('restart_' + s.fid)}: {{verb: \"restart\", targets: [{q(s.fid)}], mode: \"watch\", "
                "budget: \"2/h\"}")
        for ln in D.start_lines(found):
            add(ln)
    elif logs:
        for ln in D.start_lines(found):      # only the notes of a clustered store: no start action is written
            add(ln.lstrip())
        add(D.actions_off_header(len(logs), D.HOST_WRITE_FIRST))
    else:
        for ln in D.start_lines(found):
            add(ln.lstrip())
        add("actions: {}   # no service here may be restarted by a draft; add actions by hand")
    for ln in D.compress_lines(logs, bool(found.restartable or found.startable), D.HOST_WRITE_FIRST):
        add(ln)
    for ln in D.page_block("host"):                          # the same page block as the Docker drafts', host form
        add(ln)
    return "\n".join(L) + "\n"


# ---- the summary the owner reads --------------------------------------------------------------------------
def skipped_lines(d: Draft) -> list:
    out: list = []
    total = sum(len(v) for v in d.skip.values())
    if not total:
        return out
    out.append(f"Skipped ({total} unit(s)):")
    for reason, names in d.skip.items():
        shown = [n for n in names if n]
        text = f"  {reason} ({len(names)})"
        if shown:
            more = len(names) - min(len(shown), 5)
            text += ": " + ", ".join(shown[:5]) + (f" and {more} more" if more > 0 else "")
        else:
            text += " (names not shown)"
        out.append(text)
    return out


def summary(d: Draft, out_path: str, wrote: str, note: str = "", front: Optional[D.Front] = None) -> list:
    if front is None:
        front = d.auto_front
    found = d.found
    kind = "the units you named" if d.named else "the running systemd units"
    L: list = [f"Read {kind}: {d.n_running} running, {len(found.services)} written to the draft."]
    for s in found.services.values():
        i = d.info[s.fid]
        bits = [i.why]
        if i.program:
            bits.append(f"program {i.program}")
        bits.append("ports " + (", ".join(str(p) for p in i.ports) if i.ports else "none found"))
        if s.kind == "database":
            bits.append(D.database_summary(found, s))
        elif s.kind:
            bits.append(f"looks like {s.kind.replace('_', ' ')}")
        if s.health_url:
            took = f" ({s.health_elapsed_s * 1000:.0f} ms)" if s.health_elapsed_s is not None else ""
            bits.append(f"health {s.health_url}{took}")
        else:
            bits.append("health: not found")
        if s.restart_policy:
            bits.append(f"Restart={s.restart_policy}")
        suffix = "" if s.fid == s.name[:-len('.service')] else f" (service {s.fid})"
        L.append(f"  {s.name}{suffix}: " + "; ".join(bits))
    if found.notes:
        L.append("Notes:")
        L += [f"  {x}" for x in found.notes]
    if found.skipped:
        L.append("Skipped (no restart action):")
        L += [f"  {x}" for x in found.skipped]
    L += skipped_lines(d)
    if d.prom is not None:
        unit, addr, port = d.prom
        L.append(f"Prometheus: unit {unit}" + (f" at http://{addr}:{port}, written as the prometheus: block."
                                                if port and addr else ", no address known, so no prometheus: block."))
    L += D.front_summary_lines(found, front)
    L += D.disk_summary_lines(found, "host", front)
    L.append("")
    L.append("You decide these (each is a commented line, or an empty value, in the file):")
    n = 1
    L.append(f"  {n}. app.description: write what the app is for (shown to the model, 300 characters at most)")
    if d.app_guessed:
        n += 1
        L.append(f"  {n}. app.name: {d.app_name} is init's guess from the unit names; write your app's name")
    if found.restartable:
        n += 1
        L.append(f"  {n}. services.<name>.stateless, for {', '.join(s.fid for s in found.restartable)}: only you can "
                 "say a service is safe to restart without losing data; until then its restart action stops at ask")
    for s in found.services.values():
        if s.dropped_deps:
            n += 1
            many = len(s.dropped_deps) > 1
            L.append(f"  {n}. services.{s.fid}.depends_on: its unit file says it needs {', '.join(s.dropped_deps)}, "
                     f"which {'have' if many else 'has'} no health line, so {'they are' if many else 'it is'} not "
                     "written (the setup file refuses a dependency that can never be seen healthy); give "
                     f"{'them' if many else 'it'} a health line, then add {'them' if many else 'it'}")
    for s in found.services.values():
        if not s.health_url:
            n += 1
            L.append(f"  {n}. services.{s.fid}.health: not found ({s.health_note or 'no health URL found'}); "
                     "write the address Clockbot should ask")
    for s, sid, env in found.alert_tools:
        n += 1
        L.append(f"  {n}. alerts.sources: {s.kind.replace('_', ' ')} (unit {s.name}) is a commented entry; "
                 f"delete the first character (the #) of that line and set {env} to switch it on")
        if s.kind == "alertmanager" and sid == "am":
            secs, clamp = D.resolve_after(found)
            L.append(f"     resolve_after_s is {secs}: {found.am_note}; {secs} = Alertmanager's own default of 4 h "
                     f"+ {D.RESOLVE_PAD_S} s, written out so it does not depend on the loader's default; raise it "
                     "if your repeat_interval is longer")
    withhealth = [s for s in found.services.values() if s.health_url]
    has_impact = bool(withhealth) or front is not None
    for path, fids, aid in D.log_folders(found):
        n += 1
        ratio = found.disk_ratios.get(path)
        is_on = D.disk_line_on("host", ratio, has_impact, path)
        L.append(f"  {n}. " + D.host_log_summary(path, f"unit {', '.join(fids)}", disk_on=is_on))
    n = writable_summary(L, n, d, front)
    n += 1
    L.append(f"  {n}. " + writable_front_words(d, D.front_decision(front, has_impact,
                                                                 auto_found=bool(found.front_note and front is not None))))
    n += 1
    L.append(f"  {n}. page: a file page is written ({HOST_PAGE_FILE}); to be paged on your phone, in Slack or by a "
             "webhook, delete the page line, then the first character (the #) of one of the page lines above it (the "
             "comment above them gives the env var to set, where its value goes, how to apply it and the one-line test page)")
    L.append("")
    L += D.snippets(found, "host")
    L.append(wrote)
    if note:
        L.append(note)
    L += D.next_steps(found, out_path, "host")
    L += D.unwatched.init_lines(d.found, front, writable_on=writable_on_ids(d))   # Not watched ends the summary
    return L
