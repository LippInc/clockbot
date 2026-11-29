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
