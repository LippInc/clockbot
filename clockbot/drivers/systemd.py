"""The systemd driver: restart one declared unit through one sudoers line, and gzip rotated logs.

For a service whose platform is `systemd{unit}` (contract section 6). It supplies readings and steps and
never decides: the verb templates, modes and budgets stay in the ops API.

Host boundary: the only privileged command this driver ever runs is
`sudo -n /usr/bin/systemctl restart <unit>`, and `clockbot.drivers.sudoers` generates exactly that line, one per
declared unit. Everything else (`show`, `sudo -n -l ...` probes) is read-only and needs no privilege.

`run(argv, timeout_s) -> (rc, stdout, stderr)` is injected and executes an argv with no shell. `clock` has
`now()` (unix seconds) and `async sleep(seconds)`; a wait loop checks the cancel token after every sleep.
`http` is an httpx.AsyncClient, used only to ask a declared `health` URL whether the service serves again.

Waits. A step never blocks past a kill: the blocking calls (`systemctl show`, the restart child, a health request)
run in a worker and the step looks at the cancel token every `POLL_S` (1 s) while it waits, so `longest_wait_s` of the
restart steps is that slice. A restart already requested is not recalled by a kill: systemd finishes it. compress_logs
looks at the token on every chunk (256 KiB) and once more before it deletes anything (see hostfiles.py).
"""
from __future__ import annotations

import asyncio
import collections
import json
import os
import re
import secrets
import threading
from datetime import datetime, timezone
from typing import Mapping
from urllib.parse import urlsplit

import httpx

from clockbot.opsapi.jobs import CancelToken, Cancelled, StepFailed
from clockbot.opsapi.preconditions import MET, NOT_CHECKED, NOT_MET

from . import hostfiles, logshape
from .base import Check, DriverError, DriverRefused, DriverStep, SystemClock
from .dockerlogs import Keeper, precap
from .proc import RC_TIMEOUT, Run, default_run

SYSTEMCTL = "/usr/bin/systemctl"
SUDO = "/usr/bin/sudo"
JOURNALCTL = "/usr/bin/journalctl"

UNIT_RE = re.compile(r"^[A-Za-z0-9@._-]+\.service$")
UNIT_RULE = r"a unit name must match ^[A-Za-z0-9@._-]+\.service$ and must not start with '-'"
PATH_RE = re.compile(r"/[A-Za-z0-9._+/-]+")

SHOW_TIMEOUT_S = 10.0
RESTART_TIMEOUT_S = 100.0     # the restart step's total limit: the unit's own stop timeout (90 s by default) plus a start
SERVES_TIMEOUT_S = 60.0       # the wait step's total limit
HEALTH_TIMEOUT_S = 5.0        # one health request
POLL_S = 1.0                  # how often a waiting step looks at the cancel token (the contract's "at least once a second")
WINDOW_S = 600.0              # starts_10m
ACTING_STATES = ("activating", "deactivating", "reloading")
OLD_SYSTEMD = ("`systemctl show --timestamp=unix` needs systemd 248 or newer; this host's systemctl does not "
               "know it (Clockbot never parses a local-time string)")
OLD_SYSTEMD_TEXTS = ("timestamp", "unrecognized option", "unknown option", "invalid value: unix")

STATE_PROPS = ("LoadState,ActiveState,SubState,Type,RemainAfterExit,NRestarts,Result,MemoryCurrent,MemoryMax,"
               "ActiveEnterTimestamp,InactiveExitTimestamp,InactiveExitTimestampMonotonic,OOMKills,ControlGroup")
EXEC_PROPS = "ActiveState,SubState,Type,RemainAfterExit,ExecMainStartTimestamp,ExecMainStartTimestampMonotonic"
START_LIMIT_RESULTS = ("start-limit-hit",)
START_PROPS = ("LoadState,ActiveState,SubState,Type,RemainAfterExit,Result,ExecMainCode,ExecMainStatus,"
               "InactiveEnterTimestamp")   # a start's exit record
START_STEP_PROPS = ("ActiveState,SubState,Type,RemainAfterExit,Result,ExecMainCode,ExecMainStatus,InactiveEnterTimestamp,"
                    "ExecMainStartTimestamp,ExecMainStartTimestampMonotonic")   # what the start step re-reads just before the call
START_BUSY_STATES = ("active", "activating", "deactivating", "reloading")   # systemd is running or changing the unit
START_TIMEOUT_S = 100.0       # `systemctl start`: the start job's own limit (a unit with a slow start)
START_VERIFY_S = 60.0         # a start: the unit serves (running, and healthy with a declared `health`) within this
JOURNAL_LINES = 50            # most oom-kill entries one journal question brings back
JOURNAL_GROUP = "systemd-journal"
# `journalctl -o json` shows a message over 4096 bytes as null unless `--all`; the parser reads these two fields and nothing else
JOURNAL_FIELDS = "--output-fields=MESSAGE,__REALTIME_TIMESTAMP"
# what journalctl says when the user may not read the system journal (rc 1 on systemd 259; some versions exit 0 and hint)
JOURNAL_DENIED = ("insufficient permissions", "not seeing messages from other users")

FORBIDDEN_UNITS = ("ssh.service", "sshd.service")
UINT64_MAX = (1 << 64) - 1    # systemd's "not set" / "infinity" as a number
MEMINFO = "/proc/meminfo"
CGROUP_ROOT = "/sys/fs/cgroup"          # cgroup v2: one tree, `memory.stat` in each group's folder
CGROUP_RE = re.compile(r"/[A-Za-z0-9@._:\\/-]*")      # systemd writes a `-` in a unit name as `\x2d`


def host_mem_total() -> int | None:
    """The host's MemTotal in bytes (`/proc/meminfo`, in kB), or None when it cannot be read."""
    try:
        with open(MEMINFO, encoding="ascii") as f:
            for line in f:
                m = re.fullmatch(r"MemTotal:\s+([0-9]+) kB\s*", line)
                if m:
                    return int(m.group(1)) * 1024
    except (OSError, UnicodeDecodeError):
        return None
    return None


def read_inactive_file(cgroup: str | None, root: str = CGROUP_ROOT) -> int | None:
    """`inactive_file` in bytes from the cgroup's `memory.stat` (cgroup v2), or None when it cannot be read: no group
    name, a name that is not a plain path, no such file (cgroup v1, or the unit is gone), or no such line."""
    if (not cgroup or not CGROUP_RE.fullmatch(cgroup)
            or any(part in (".", "..") for part in cgroup.split("/"))):
        return None
    try:
        with open(f"{root}{cgroup}/memory.stat", encoding="ascii") as f:
            for line in f:
                m = re.fullmatch(r"inactive_file ([0-9]+)\s*", line)
                if m:
                    return int(m.group(1))
    except (OSError, UnicodeDecodeError):
        return None
    return None


_KILLED = object()


def check_command_path(path, what: str, program: str) -> str:
    """An absolute path of letters, digits and `. _ + - /` only (no wildcard, no space, no `..`, no list separator) whose
    last part is exactly `program`: a setting that names the systemctl (or sudo) program cannot name a shell or an
    interpreter, which sudo would then run as root."""
    if (not isinstance(path, str) or not PATH_RE.fullmatch(path) or "//" in path
            or any(part in (".", "..") for part in path.split("/"))):
        shown = path if isinstance(path, str) and len(path) <= 80 else "(not text or too long)"
        raise DriverError(f"{what} {shown!r} refused: it must be an absolute path made of letters, digits and "
                          f". _ + - / only (no wildcard, no space, no `..`)")
    if path.rsplit("/", 1)[1] != program:
        raise DriverError(f"{what} {path!r} refused: the program must be named exactly `{program}` "
                          f"(any other program would run as root through the sudoers line)")
    return path


def unit_of(service) -> str:
    """The unit name of a profile Service (or of its platform), checked against the unit rule."""
    platform = getattr(service, "platform", service)
    if getattr(platform, "kind", None) != "systemd":
        raise DriverError(f"the systemd driver runs `systemd{{unit}}` services; got platform kind "
                          f"{getattr(platform, 'kind', None)!r}")
    return _checked_unit(getattr(platform, "unit", None), "unit")


def _checked_unit(unit, what: str) -> str:
    if not isinstance(unit, str) or not UNIT_RE.fullmatch(unit) or unit.startswith("-"):
        shown = unit if isinstance(unit, str) and len(unit) <= 80 else "(too long or not text)"
        raise DriverError(f"{what} {shown!r} refused: {UNIT_RULE}")
    return unit


def _props(out: str) -> dict[str, str]:
    found: dict[str, str] = {}
    for line in out.splitlines():
        key, sep, value = line.partition("=")
        if sep:
            found[key.strip()] = value.strip()
    return found


def _uint(value: str | None) -> int | None:
    return int(value) if value is not None and re.fullmatch(r"[0-9]{1,20}", value) else None


def _unix(value: str | None) -> float | None:
    """`@<seconds>` (what `--timestamp=unix` prints); anything else, an empty value included, is not a time."""
    m = re.fullmatch(r"@([0-9]{1,15})(?:\.[0-9]+)?", value or "")
    return float(m.group(1)) if m else None


def _short(text: str, n: int = 200) -> str:
    text = " ".join(text.split())
    return text if len(text) <= n else text[:n] + "..."


def _swallow(fut: asyncio.Future) -> None:
    """Mark a future we stopped waiting for as looked at (its result or error is not wanted any more)."""
    if not fut.cancelled():
        fut.exception()


class _History:
    """What the driver has seen of one unit's automatic restarts."""

    def __init__(self) -> None:
        self.seen = False
        self.first_seen = 0.0
        self.unknown = False                  # first seen with restarts behind it and a start inside the window
        self.restarts: int | None = None
        self.events: collections.deque[float] = collections.deque()
        self.oom_seen_at: float | None = None  # when a reading showed Result=oom-kill and no start has followed yet
        self.oom_until = 0.0                   # the latch: oom stays 1 until then
        self.oom_unknown_until = 0.0           # NRestarts rose, no Result seen, journal unreadable: oom not known until then
        self.last_read_at: float | None = None  # the clock time of the last reading of this unit
        self.oom_kills: int | None = None      # OOMKills at the last reading that had it (OOMPolicy=continue: no restart)
        self.oom_kills_start: float | None = None  # the unit's start time (whole seconds) at that same reading
        self.oom_kills_mono: int | None = None     # and its monotonic start stamp (microseconds), which tells starts apart
        self.oomkills_unknown_until = 0.0      # first sight: kills behind an old start, so whether one is recent is not known
        self.running_seen = False              # the unit was read running since this driver started (the `start` verb's G3)


class SystemdDriver:
    def __init__(self, *, run: Run | None = None, http: httpx.AsyncClient | None = None, clock=None,
                 systemctl: str = SYSTEMCTL, sudo: str = SUDO, journalctl: str = JOURNALCTL, meminfo=None,
                 inactive_file=None):
        self._run = run or default_run
        self._meminfo = meminfo or host_mem_total
        self._inactive_file = inactive_file or read_inactive_file
        self._http = http
        self._clock = clock or SystemClock()
        self._systemctl = check_command_path(systemctl, "systemctl path", "systemctl")
        self._sudo = check_command_path(sudo, "sudo path", "sudo")
        self._journalctl = check_command_path(journalctl, "journalctl path", "journalctl")
        self._left_out: dict[str, dict[str, str]] = {}
        self._history: dict[str, _History] = {}
        self._declared: set[str] = set()
        self._lock = threading.Lock()

    def _unit(self, service) -> str:
        unit = unit_of(service)
        self._declared.add(unit)
        return unit

    # ---- resolve ------------------------------------------------------------------------------
    async def resolve(self, service) -> str:
        unit = self._unit(service)
        rc, out, err = await asyncio.to_thread(self._run, [self._systemctl, "show", unit, "--property=LoadState"],
                                               SHOW_TIMEOUT_S)
        if rc != 0:
            raise DriverError(f"`systemctl show {unit}` failed (rc {rc}): {_short(err or out)}")
        load = _props(out).get("LoadState")
        if load != "loaded":
            raise DriverError(f"unit {unit}: systemd says LoadState is {load!r}, it must be 'loaded'")
        return unit

    # ---- the start verb's record (read only when a start is checked, never by state()) --------------
    async def start_record(self, service) -> dict:
        """What systemd's own record says about the unit's last end: `{source, running, active, sub, result, exec_code,
        exec_status, finished_at, seen_running}`. `result` is the unit's `Result` (success, exit-code, signal, core-dump,
        watchdog, oom-kill, ...); `exec_code` and `exec_status` are the main process's `ExecMainCode` (1 exited, 2 killed, 3
        dumped) and `ExecMainStatus` (its exit code, or the signal number), None when unreadable;
        `finished_at` is when it last went inactive (unix seconds, or None), the id of the exit that was judged; `seen_running`
        is this driver's own memory of the unit running since it started (`state()` notes it). One `systemctl show`. A unit
        that is not loaded raises `DriverError`. The ops API judges the record (`opsapi/crash.py`); this only reads it."""
        unit = self._unit(service)
        p = await asyncio.to_thread(self._show, unit, START_PROPS)
        if p.get("LoadState") != "loaded":
            raise DriverError(f"unit {unit}: systemd says LoadState is {p.get('LoadState')!r}, it must be 'loaded'")
        active, sub = p.get("ActiveState") or None, p.get("SubState") or None
        running = _running(active, sub, p.get("Type"), p.get("RemainAfterExit"))
        if running == 0 and active in START_BUSY_STATES:
            running = 1          # coming up, going down or reloading: not stopped, so nothing to start
        with self._lock:
            h = self._history.get(unit)
            seen = bool(h and h.running_seen)
        return {"source": "systemd", "running": None if running is None else bool(running), "active": active, "sub": sub,
                "result": p.get("Result") or None, "exec_code": _uint(p.get("ExecMainCode")),
                "exec_status": _uint(p.get("ExecMainStatus")), "finished_at": _unix(p.get("InactiveEnterTimestamp")),
                "seen_running": seen}

    # ---- logs (read-only; UNTRUSTED text) -----------------------------------------------------
    async def logs(self, service, tail: int = 200) -> list[str]:
        """The last `tail` journal lines (1 to 500) of the declared unit, oldest first, as `<UTC time> <message>`, each cut at
        2,000 characters with secret-shaped words masked. A journal this user may not read raises `DriverError` (the
        `journal_unreadable` path, `why_left_out(unit)["logs"]`), never an empty list."""
        want = logshape.clamp_tail(tail)
        lines, cut = await self.logs_window(service, tail=want, max_lines=want)
        if cut and not lines:
            raise DriverError(f"the journal of {self._unit(service)} answered, but no entry of it had a text message to show")
        return lines

    async def logs_window(self, service, *, tail: int, max_lines: int, since: float | None = None,
                          max_bytes: int = logshape.WINDOW_MAX_BYTES) -> tuple[list[str], bool]:
        """(lines, cut): `journalctl -u <unit> -n <tail> --no-pager -o json --all --output-fields=MESSAGE,__REALTIME_TIMESTAMP` (and
        `--since=@<unix seconds>`) as one argv
        through the driver's runner, never a shell. The unit comes only from the setup file's `platform.unit` (`_unit`
        checks it against the unit rule); no request ever supplies one. `cut` is true when older lines were dropped to
        stay inside `max_lines` and `max_bytes`, and when an entry had to be left out (its MESSAGE null, not text, or
        missing, or the line not a journal entry): a window with a hole in it is not whole."""
        unit = self._unit(service)
        if unit.endswith("@.service"):
            raise DriverError(f"{unit} is a template with no instance name, so no journal entry belongs to it; declare an "
                              f"instance such as {unit[:-len('.service')]}name.service for its logs")
        argv = [self._journalctl, "-u", unit, "-n", str(int(tail)), "--no-pager", "-o", "json",
                "--all", JOURNAL_FIELDS]
        if since is not None:
            argv.append(f"--since=@{max(0, int(since))}")
        rc, out, err = await asyncio.to_thread(self._run, argv, SHOW_TIMEOUT_S)
        hint = err.lower()
        if any(t in hint for t in JOURNAL_DENIED):
            with self._lock:
                self._left_out.setdefault(unit, {})["logs"] = "journal_unreadable"
            raise DriverError(f"journal_unreadable: this user cannot read the journal of {unit} ({_short(err, 120)}); "
                              f"read access to the system journal is what the group `{JOURNAL_GROUP}` gives")
        if rc != 0:
            raise DriverError(f"`journalctl -u {unit}` failed (rc {rc}): {_short(err or out, 120)}")
        with self._lock:
            self._left_out.get(unit, {}).pop("logs", None)
        if not out.strip():
            # journalctl says nothing for a unit that does not exist just as for one that has logged nothing: ask once
            await self.resolve(service)     # DriverError unless the unit is loaded
        keeper = Keeper(max_lines, max_bytes)
        left_out = bad = 0
        for raw in out.splitlines():
            if not raw.strip():
                continue
            entry = _journal_entry(raw)
            if entry is False:
                bad += 1
                left_out += 1
                continue
            if entry is None:
                left_out += 1
                continue
            for line in entry:
                keeper.add(line)
        if bad and bad == left_out and not keeper.lines and not keeper.dropped:
            raise DriverError(f"`journalctl -u {unit}`: none of its {bad} lines is a journal entry in JSON")
        return logshape.shape_lines(list(keeper.lines)), keeper.dropped > 0 or left_out > 0

    # ---- state: TRUSTED runtime readings ------------------------------------------------------
    def _show(self, unit: str, props: str) -> dict[str, str]:
        rc, out, err = self._run([self._systemctl, "show", unit, "--timestamp=unix", f"--property={props}"],
                                 SHOW_TIMEOUT_S)
        if rc != 0:
            text = (err or out).lower()
            if any(t in text for t in OLD_SYSTEMD_TEXTS):
                raise DriverError(f"{OLD_SYSTEMD}: {_short(err or out)}")
            raise DriverError(f"`systemctl show {unit}` failed (rc {rc}): {_short(err or out)}")
        return _props(out)

    async def state(self, service) -> dict[str, float | int]:
        """The readings this driver can read now. A property it cannot read is left out (the readings layer
        reads a missing key as not_checked). A `systemctl show` that fails altogether, and a unit that is not
        loaded (masked, not found), raise DriverError: no zeros for a unit systemd does not run."""
        unit = self._unit(service)
        p = await asyncio.to_thread(self._show, unit, STATE_PROPS)
        load = p.get("LoadState")
        if load != "loaded":
            with self._lock:
                self._history.pop(unit, None)     # what it knew of an earlier unit of this name is no longer true
                self._left_out.pop(unit, None)
            raise DriverError(f"unit not loaded: {unit} has LoadState {load!r} (masked, not found or in error), "
                              f"so none of its readings are known")
        out: dict[str, float | int] = {}
        active, sub = p.get("ActiveState") or None, p.get("SubState") or None
        running = _running(active, sub, p.get("Type"), p.get("RemainAfterExit"))
        if running is not None:
            out["running"] = running
        if active is not None:
            out["acting"] = 1 if active in ACTING_STATES else 0
        out.update(await asyncio.to_thread(self._memory, p.get("MemoryCurrent"), p.get("MemoryMax"),
                                         p.get("ControlGroup")))
        entered, exited = _unix(p.get("ActiveEnterTimestamp")), _unix(p.get("InactiveExitTimestamp"))
        if entered is not None:
            out["last_change_at"] = entered
        last = max((t for t in (entered, exited) if t is not None), default=None)
        result, nrestarts = p.get("Result") or None, _uint(p.get("NRestarts"))
        since = self._journal_question(unit, result, nrestarts, last)
        found = await asyncio.to_thread(self._journal_oom, unit, since) if since is not None else False
        oom = self._oom(unit, result, last, asked=since is not None, found=found, kills=_uint(p.get("OOMKills")),
                        start_mono=_uint(p.get("InactiveExitTimestampMonotonic")) or None)  # 0 = never started
        if oom is not None:
            out["oom"] = oom
        starts = self._starts(unit, nrestarts, last, p.get("Result") in START_LIMIT_RESULTS,
                              failed=active == "failed")
        if starts is not None:
            out["starts_10m"] = starts
        if running == 1:
            with self._lock:
                self._history.setdefault(unit, _History()).running_seen = True   # memory only: the `start` verb's G3
        return out

    def _memory(self, current: str | None, max_: str | None, cgroup: str | None = None) -> dict:
        """`memory_ratio`: the unit's memory over MemoryMax, its own limit. The memory is MemoryCurrent less the cgroup's
        `inactive_file` (page cache the kernel gives back when it needs the room; the Docker driver leaves it out too).
        A unit with no limit (MemoryMax=infinity) is read against the host's MemTotal, and the answer says so
        (`memory_ratio_of: "host"`); a unit with a limit carries no such key. With no honest number (every path that
        leaves it out), `memory_ratio` is left out and `memory_ratio_why` says why."""
        if current is None:
            return {"memory_ratio_why": "`systemctl show` did not report MemoryCurrent, so the unit's memory is not known"}
        if max_ is None:
            return {"memory_ratio_why": "`systemctl show` did not report MemoryMax, so there is no limit to divide by "
                                        "and no way to tell whether there is none"}
        cur, limit = _uint(current), _uint(max_)
        if cur is None or cur == UINT64_MAX:
            return {"memory_ratio_why": f"MemoryCurrent is {current!r}: systemd does not count this unit's memory "
                                        f"(memory accounting is off for it)"}
        host = max_ == "infinity" or limit == UINT64_MAX
        if host:
            total = self._meminfo()
            if total is None or total <= 0:
                return {"memory_ratio_why": "MemoryMax is infinity (no limit) and the host's MemTotal cannot be read, "
                                            "so there is nothing to divide by"}
            divisor = total
        elif limit is None or limit == 0:
            return {"memory_ratio_why": f"MemoryMax is {max_!r}: not a limit to divide by"}
        else:
            divisor = limit
        inactive = self._inactive_file(cgroup)
        if inactive is None:
            return {"memory_ratio_why": f"memory.stat of the cgroup {cgroup or '(ControlGroup not reported)'} cannot be "
                                        f"read (cgroup v2 only), and MemoryCurrent counts page cache"}
        used = max(cur - inactive, 0)
        if host:
            return {"memory_ratio": round(used / divisor, 6), "memory_ratio_of": "host"}
        return {"memory_ratio": used / divisor}

    def _starts(self, unit: str, restarts: int | None, last: float | None, limit_hit: bool,
                failed: bool = False) -> int | None:
        """Restarts the platform made after an exit in the last 10 minutes (NRestarts rising), or None when that is not
        known (never a guess). A start Clockbot or an operator made (`systemctl restart`, a deploy) never counts: systemd
        does not raise NRestarts for it (VERIFIED on systemd 259: a restart by hand leaves it at 0 or resets it to 0,
        a killed process with Restart=always raises it).

        NRestarts goes back to 0 when the unit is stopped or restarted by hand (also stop + reset-failed, and remove + add). So a reading
        lower than the one before means the counter was reset in between: every restart it now shows is new, whatever the
        old value was (a new release that crash-loops into its start limit between two readings is counted, not hidden
        behind the old unit's bigger number).

        A unit seen for the first time with NRestarts 0 has made no restart: 0. With NRestarts above 0 (or missing, or
        a start limit hit) and a last start inside the window it may be in a crash loop this driver did not watch: its
        count is None until the driver has watched it for the whole window, or until its last start is older than the
        window. A unit that hit its start limit never grows NRestarts again, so it stays unknown by the same rule.

        A reading with no count keeps the last count. A unit in `failed` state with restarts behind it and a last start
        inside the window has given up after a crash loop whose restarts are all recent (the counter starts at 0 when the
        unit is started afresh): it reads max(ring count, NRestarts), also on first sight. That covers a reset the
        driver could not see (last read 5, a deploy reset it, the new release looped 5 times into its start limit: 5 is
        not lower than 5). Erring high only blocks a restart, it never lets one through. The driver's own restart step
        sets the remembered count to 0 when it ends (`_own_restart`), because systemd resets it then."""
        now = self._clock.now()
        inside = last is not None and now - last <= WINDOW_S
        with self._lock:
            h = self._history.setdefault(unit, _History())
            if not h.seen:
                h.seen, h.first_seen = True, now
                h.unknown = (restarts is None or restarts > 0 or limit_hit) and (last is None or inside)
            elif restarts is not None and h.restarts is not None:
                new = restarts - h.restarts if restarts > h.restarts else restarts if restarts < h.restarts else 0
                if new:
                    h.events.extend([now] * new)
            if restarts is not None:
                h.restarts = restarts            # a reading with no count keeps the last one
            while h.events and h.events[0] < now - WINDOW_S:
                h.events.popleft()
            if h.unknown and (now - h.first_seen >= WINDOW_S or (last is not None and not inside)):
                h.unknown = False
            if failed and inside and restarts is not None and restarts > 0:
                return max(len(h.events), restarts)
            return None if h.unknown else len(h.events)

    def _journal_question(self, unit: str, result: str | None, nrestarts: int | None, last: float | None) -> int | None:
        """When the journal must be asked whether the unit was OOM-killed, the unix second to ask from, else None.

        MEASURED on systemd 259 with the default RestartSec (100 ms): the unit is back `active` with `Result=success`
        well inside a polling interval, and OOMKills, ExecMainStatus and the cgroup's oom_kill counter are all 0 again; only
        the journal keeps the unit's own `Failed with result 'oom-kill'` (field UNIT_RESULT). So the question is asked when
        a restart happened since the last reading (NRestarts rose, or fell and is above 0: a reset, then a new loop) and
        Result does not already say oom-kill, and on the first reading of a unit that has restarted and started inside the
        window (looking back over the whole window)."""
        if result == "oom-kill":
            return None
        now = self._clock.now()
        with self._lock:
            h = self._history.get(unit)
            if h is None or h.last_read_at is None:
                if (nrestarts is None or nrestarts > 0) and last is not None and now - last <= WINDOW_S:
                    return int(now - WINDOW_S)
                return None
            if nrestarts is not None and h.restarts is not None and (nrestarts > h.restarts or 0 < nrestarts < h.restarts):
                return int(h.last_read_at) - 1
            return None

    def _journal_oom(self, unit: str, since: int) -> list[float] | None:
        """The times (unix seconds) of the unit's `Failed with result 'oom-kill'` entries since `since`, or None when the
        journal could not answer (the ops user may not read it, journalctl is missing or timed out)."""
        rc, out, err = self._run([self._journalctl, "-u", unit, "UNIT_RESULT=oom-kill", "-o", "json", "--no-pager",
                                  "--since", f"@{since}", "-n", str(JOURNAL_LINES)], SHOW_TIMEOUT_S)
        text = (out + chr(10) + err).lower()
        if rc != 0 or any(t in text for t in JOURNAL_DENIED):
            return None
        times: list[float] = []
        for line in out.splitlines():
            try:
                e = json.loads(line)
                if isinstance(e, dict) and e.get("UNIT_RESULT") == "oom-kill":
                    times.append(int(e["__REALTIME_TIMESTAMP"]) / 1_000_000)
            except (ValueError, KeyError, TypeError):
                continue
        return times

    def _oom(self, unit: str, result: str | None, last: float | None, asked: bool = False,
             found: list[float] | None | bool = False, kills: int | None = None,
             start_mono: int | None = None) -> int | None:
        """`oom` 1 while Result is oom-kill, and for 600 s from the start that followed an oom-kill this driver saw, or
        from the time of a kill entry the journal shows (`found`, when `asked`), or from the reading in which the unit's
        `OOMKills` counter was higher than at the last reading.

        MEASURED on systemd 259 with OOMPolicy=continue: a child killed for memory leaves the unit `active`, Result
        `success`, NRestarts 0 and no UNIT_RESULT journal entry, and only `OOMKills` (1) shows it. So a rise of that count
        latches like the journal path does (the kill is not dated better than "since the last reading"); the first reading
        of a unit with OOMKills above 0 and a start inside the window latches too (a kill since that start). The counter
        falling (the unit was started again) latches nothing; a property systemd does not give changes nothing. The count
        is remembered with the start time of the same reading: a newer start means the counter began again, so the count is
        compared with 0 (a restart and a new kill between two readings still read 1). "Newer" is read from the monotonic
        start stamp (microseconds), so a restart inside the same wall-clock second is seen too; the whole-second start
        is the fallback when that stamp is missing, and the only one used for the window rules. A first reading of a unit with
        OOMKills above 0 and a start older than the window cannot say when the kill was, so `oom` is left out (why
        `oomkills_before_first_reading`) for 600 s, by when any kill from before that reading is out of the window; a restart
        seen earlier ends it.

        MEASURED on systemd 259: Result stays `oom-kill` while the unit waits in `activating (auto-restart)` and goes back
        to `success` as soon as the restarted unit is `active`, so a reading alone would show 0 seconds after the kill.
        The driver remembers the kill (Result seen as oom-kill); the first reading after it that shows a start later than
        that reading begins the window (`last`, the later of ActiveEnter and InactiveExit; whole seconds). A Result that
        went back to `success` with no start after it (reset-failed) is no start, so it latches nothing. With the default
        RestartSec the kill is over before any reading: then the journal's entry latches from its own time, and when the
        journal cannot be read the key is left out (why: journal_unreadable) for 600 s, never read as 0. The latch
        survives the driver's own restart step and is dropped when the unit is not loaded. With no Result and no latch
        the key is left out."""
        now = self._clock.now()
        with self._lock:
            h = self._history.setdefault(unit, _History())
            h.last_read_at = now
            if asked:
                if found is None:
                    h.oom_unknown_until = now + WINDOW_S
                else:
                    for t in found or []:
                        h.oom_until = max(h.oom_until, t + WINDOW_S)
            if kills is not None:
                if h.oom_kills is None:
                    if kills > 0:
                        if last is not None and now - last <= WINDOW_S:
                            h.oom_until = max(h.oom_until, now + WINDOW_S)      # a kill since a start inside the window
                        else:
                            h.oomkills_unknown_until = now + WINDOW_S           # a kill at any time since an older start
                else:
                    # a newer start (or a count that fell) means the counter began again: whatever it shows now was killed
                    # since then, so compare with 0, not with the count remembered from before the restart
                    restarted = kills < h.oom_kills or (
                        start_mono is not None and h.oom_kills_mono is not None and start_mono > h.oom_kills_mono) or (
                        last is not None and h.oom_kills_start is not None and last > h.oom_kills_start)
                    if kills > (0 if restarted else h.oom_kills):
                        h.oom_until = max(h.oom_until, now + WINDOW_S)
                    if restarted:
                        h.oomkills_unknown_until = 0.0
                h.oom_kills, h.oom_kills_start, h.oom_kills_mono = kills, last, start_mono
            if result == "oom-kill":
                h.oom_seen_at = now
                return self._oom_reason(unit, None, 1)
            if h.oom_seen_at is not None:
                if last is not None and last >= h.oom_seen_at - 1:
                    h.oom_until = last + WINDOW_S      # the start that followed the kill
                    h.oom_seen_at = None
                elif result is not None:
                    h.oom_seen_at = None               # Result reset with no start after it: nothing followed the kill
            if now < h.oom_until:
                return self._oom_reason(unit, None, 1)
            if now < h.oom_unknown_until:
                return self._oom_reason(unit, "journal_unreadable", None)
            if now < h.oomkills_unknown_until:
                return self._oom_reason(unit, "oomkills_before_first_reading", None)
            return self._oom_reason(unit, None, 0 if result is not None else None)

    def _oom_reason(self, unit: str, why: str | None, value: int | None) -> int | None:
        if why:
            self._left_out.setdefault(unit, {})["oom"] = why
        else:
            self._left_out.get(unit, {}).pop("oom", None)
        return value

    def why_left_out(self, unit: str) -> dict[str, str]:
        """Why the last `state()` of this unit left a key out, where it is not just "systemd did not say": `oom` is
        `journal_unreadable` for 600 s after a restart when the ops user cannot read the journal, and
        `oomkills_before_first_reading` for 600 s after a first reading of a unit with kills behind an old start."""
        with self._lock:
            return dict(self._left_out.get(unit, {}))

    async def _after_failed_restart(self, unit: str) -> None:
        """The restart command exited non-zero. If sudo refused it, nothing ran and NRestarts is as it was; if sudo allowed
        it and the start job then failed, systemd did reset it. Tell them apart by reading NRestarts once: lower than what is
        remembered means it was reset (remember 0); not lower, leave it. If it cannot be read, remember 0: counting from 0
        can only err high, and a high count blocks a restart, it never lets one through."""
        try:
            p = await asyncio.to_thread(self._show, unit, "ActiveState,NRestarts")
            now_count = _uint(p.get("NRestarts"))
        except DriverError:
            now_count = None
        with self._lock:
            h = self._history.get(unit)
            if h is not None and h.seen and (now_count is None or h.restarts is None or now_count < h.restarts):
                h.restarts = 0

    def _own_restart(self, unit: str) -> None:
        """This driver's restart step ended: systemd has reset (or is resetting) NRestarts, so what is remembered is 0.
        Crash restarts after Clockbot's own restart then count from 0. A unit this driver never read has nothing to set."""
        with self._lock:
            h = self._history.get(unit)
            if h is not None and h.seen:
                h.restarts = 0

    # ---- steps --------------------------------------------------------------------------------
    def steps(self, verb: str, target: str, params: Mapping[str, str] | None = None,
              folder: str | None = None, health: str | None = None) -> list[DriverStep]:
        """`folder` is the action's declared folder (Action.folder) and `health` the service's declared health URL
        (Service.health), both passed by the caller: a request param can never name either."""
        if verb not in ("restart", "start", "compress_logs"):
            raise DriverRefused(f"the systemd driver runs `restart`, `start` and `compress_logs`; `{verb}` is not one of them "
                                f"(declare a run_action for anything else)")
        unit = self._target(target)
        if verb == "start":
            return self._start_steps(unit, health, (params or {}).get("expect_finished_at"),
                                     bool((params or {}).get("stateful")))
        if verb == "restart":
            return self._restart_steps(unit, health)
        if not folder:
            raise DriverError("compress_logs needs the action's declared folder (Action.folder); none was given")
        return hostfiles.compress_steps(folder)

    def _target(self, target) -> str:
        """The last stop before argv: the target is checked again, whatever the caller did with it."""
        unit = _checked_unit(target, "target")
        if "@" in unit and unit not in self._declared:
            raise DriverError(f"target {unit!r} names a template instance that no service of the setup file declares "
                              f"(resolve the declared service first); an `@` unit is run only when it was declared")
        return unit

    def _exec_stamp(self, unit: str):
        p = self._show(unit, EXEC_PROPS)
        mono = _uint(p.get("ExecMainStartTimestampMonotonic")) or None  # 0 = never started
        return (p.get("ActiveState"), p.get("SubState"), p.get("Type"), p.get("RemainAfterExit"),
                _unix(p.get("ExecMainStartTimestamp")), mono)

    async def _poll(self, aw, token: CancelToken):
        """Await `aw` (a worker) while looking at the cancel token every POLL_S. `_KILLED` when the token fired first:
        a coroutine is cancelled, a thread cannot be, so the step stops waiting for it and goes on without its answer."""
        fut = asyncio.ensure_future(aw)
        try:
            while True:
                done, _ = await asyncio.wait({fut}, timeout=POLL_S)
                if done:
                    return fut.result()
                if token.cancelled:
                    fut.cancel()
                    fut.add_done_callback(_swallow)
                    return _KILLED
        except asyncio.CancelledError:
            fut.cancel()
            fut.add_done_callback(_swallow)
            raise

    def _restart_steps(self, unit: str, health: str | None) -> list[DriverStep]:
        box: dict = {}
        sent = {"restart": "restart requested before the kill; systemd finishes it", "unit": unit,
                "limit_s": RESTART_TIMEOUT_S}

        async def restart(token: CancelToken) -> dict:
            token.check()
            try:
                got = await self._poll(asyncio.to_thread(self._exec_stamp, unit), token)
            except DriverError as exc:
                raise StepFailed(f"not restarting {unit}: cannot read its start time first ({exc})") from None
            if got is _KILLED:
                raise Cancelled()
            _, _, kind, remain, ts, mono = got
            if kind == "oneshot" and remain != "yes":
                raise StepFailed(f"not restarting {unit}: it is Type=oneshot without RemainAfterExit=yes, so it is never "
                                 f"active after it ran and Clockbot cannot tell that it serves; declare a run_action")
            box["before"] = (ts, mono)
            token.check()
            argv = [self._sudo, "-n", self._systemctl, "restart", unit]
            try:
                reply = await self._poll(asyncio.to_thread(self._run, argv, RESTART_TIMEOUT_S), token)
            except asyncio.CancelledError:
                if not token.cancelled:
                    raise                        # cancelled for another reason (shutdown): not a kill, pass it on
                task = asyncio.current_task()
                if task is not None:
                    task.uncancel()              # the next step's token check ends the job; this result is kept
                self._own_restart(unit)
                return dict(sent)
            if reply is _KILLED:
                self._own_restart(unit)
                return dict(sent)
            rc, out, err = reply
            if rc == RC_TIMEOUT:
                self._own_restart(unit)
                raise StepFailed(f"`systemctl restart {unit}` did not return within {RESTART_TIMEOUT_S:g} s; "
                                 f"systemd may still be restarting it")
            if rc != 0:
                await self._after_failed_restart(unit)
                raise StepFailed(f"`sudo systemctl restart {unit}` refused or failed (rc {rc}): {_short(err or out)}")
            self._own_restart(unit)
            return {"unit": unit, "limit_s": RESTART_TIMEOUT_S}

        async def wait_serves(token: CancelToken) -> dict:
            started = self._clock.now()
            while True:
                token.check()
                got = await self._poll(self._serves(unit, health, box.get("before")), token)
                if got is _KILLED:
                    raise Cancelled()
                ok, how = got
                now = self._clock.now()
                if ok:
                    return {"unit": unit, "served_after_s": round(now - started, 1), "limit_s": SERVES_TIMEOUT_S,
                            "how": how}
                if now - started >= SERVES_TIMEOUT_S:
                    raise StepFailed(f"{unit} does not serve {SERVES_TIMEOUT_S:g} s after the restart ({how})")
                await self._clock.sleep(POLL_S)
                token.check()

        return [DriverStep("restart", restart, longest_wait_s=POLL_S),
                DriverStep("wait_running", wait_serves, longest_wait_s=POLL_S)]

    def _start_steps(self, unit: str, health: str | None, expect_finished_at: float | None,
                     stateful: bool = False) -> list[DriverStep]:
        """A start: `sudo -n systemctl start <unit>` (never `restart`, never `stop`), then wait until the unit serves,
        inside START_VERIFY_S. The unit is read just before the call: one that is running or changing (systemd's own restart
        policy has it), one whose `Result` and exit status are no longer a crash (judged with the same rule as the check; `stateful`
        is the service's own flag, set by the ops API's template, never by a request), and one that went inactive again after the exit the ops API
        judged, get no call at all."""
        from clockbot.opsapi.crash import crash_verdict
        box: dict = {}

        async def start(token: CancelToken) -> dict:
            token.check()
            try:
                got = await self._poll(asyncio.to_thread(self._show, unit, START_STEP_PROPS), token)
            except DriverError as exc:
                raise StepFailed(f"not starting {unit}: cannot read its state first ({exc})") from None
            if got is _KILLED:
                raise Cancelled()
            active, sub, kind, remain = (got.get(k) or None for k in ("ActiveState", "SubState", "Type", "RemainAfterExit"))
            if active in START_BUSY_STATES:
                raise StepFailed(f"{unit} is {active} again (SubState {sub}), so no start was sent")
            if kind == "oneshot" and remain != "yes":
                raise StepFailed(f"not starting {unit}: it is Type=oneshot without RemainAfterExit=yes, so it is never "
                                 f"active after it ran and Clockbot cannot tell that it serves; declare a run_action")
            verdict, words = crash_verdict(
                {"source": "systemd", "result": got.get("Result") or None, "exec_code": _uint(got.get("ExecMainCode")),
                 "exec_status": _uint(got.get("ExecMainStatus"))}, stateful)
            if verdict != MET:
                raise StepFailed(f"not starting {unit}: its Result is no longer a crash ({words})")
            if expect_finished_at is not None and _unix(got.get("InactiveEnterTimestamp")) != expect_finished_at:
                raise StepFailed(f"{unit} stopped again after the exit that was checked, so it is not started: the new "
                                 f"stop is not known to be a crash")
            box["before"] = (_unix(got.get("ExecMainStartTimestamp")),
                             _uint(got.get("ExecMainStartTimestampMonotonic")) or None)
            token.check()
            argv = [self._sudo, "-n", self._systemctl, "start", unit]
            try:
                reply = await self._poll(asyncio.to_thread(self._run, argv, START_TIMEOUT_S), token)
            except asyncio.CancelledError:
                if not token.cancelled:
                    raise
                task = asyncio.current_task()
                if task is not None:
                    task.uncancel()
                self._own_restart(unit)
                return {"start": "start requested before the kill; systemd finishes it", "unit": unit}
            if reply is _KILLED:
                self._own_restart(unit)
                return {"start": "start requested before the kill; systemd finishes it", "unit": unit}
            rc, out, err = reply
            box["t0"] = self._clock.now()
            self._own_restart(unit)      # a start by hand resets NRestarts
            if rc == RC_TIMEOUT:
                raise StepFailed(f"`systemctl start {unit}` did not return within {START_TIMEOUT_S:g} s; systemd may still be "
                                 f"starting it")
            if rc != 0:
                raise StepFailed(f"`sudo systemctl start {unit}` refused or failed (rc {rc}): {_short(err or out)}")
            return {"unit": unit, "limit_s": START_TIMEOUT_S}

        async def wait_serves(token: CancelToken) -> dict:
            started = box.get("t0", self._clock.now())
            while True:
                token.check()
                got = await self._poll(self._serves(unit, health, box.get("before")), token)
                if got is _KILLED:
                    raise Cancelled()
                ok, how = got
                now = self._clock.now()
                if ok:
                    return {"unit": unit, "served_after_s": round(now - started, 1), "limit_s": START_VERIFY_S, "how": how}
                if now - started >= START_VERIFY_S:
                    raise StepFailed(f"{unit} does not serve {START_VERIFY_S:g} s after the start ({how})")
                await self._clock.sleep(POLL_S)
                token.check()

        return [DriverStep("start", start, longest_wait_s=POLL_S),
                DriverStep("wait_running", wait_serves, longest_wait_s=POLL_S)]

    async def _serves(self, unit: str, health: str | None, before) -> tuple[bool, str]:
        """Does the service serve again? Its declared health answers 2xx, or (no health) ActiveState active and
        SubState running (a oneshot with RemainAfterExit: active) with an ExecMainStartTimestamp that is not the old one."""
        if health:
            return await self._health(health)
        try:
            active, sub, kind, remain, ts, mono = await asyncio.to_thread(self._exec_stamp, unit)
        except DriverError as exc:
            return False, _short(str(exc))
        seen = f"ActiveState {active}, SubState {sub}"
        new = (ts, mono) != before and (ts is not None or mono is not None)
        up = active == "active" and (sub == "running" or (kind == "oneshot" and remain == "yes"))
        if up and new:
            return True, f"{seen}, new ExecMainStartTimestamp"
        return False, seen + ("" if new else ", ExecMainStartTimestamp not new")

    async def _health(self, url: str) -> tuple[bool, str]:
        """One health request. The answer never names the URL (it may carry a token in its query)."""
        try:
            parts = urlsplit(url)
            if parts.scheme == "tcp":
                if not parts.hostname or parts.port is None:
                    return False, "the declared tcp health address is not host:port"
                _, writer = await asyncio.wait_for(asyncio.open_connection(parts.hostname, parts.port),
                                                   HEALTH_TIMEOUT_S)
                writer.close()
                return True, "health: a tcp connection was accepted"
            if parts.scheme not in ("http", "https"):
                return False, "the declared health address is not http, https or tcp"
            if self._http is not None:
                r = await self._http.get(url, timeout=HEALTH_TIMEOUT_S)
            else:
                async with httpx.AsyncClient() as client:
                    r = await client.get(url, timeout=HEALTH_TIMEOUT_S)
        except (httpx.HTTPError, httpx.InvalidURL, OSError, asyncio.TimeoutError, ValueError) as exc:
            return False, f"health probe failed ({type(exc).__name__})"
        return 200 <= r.status_code < 300, f"health answered {r.status_code}"

    # ---- check: read-only probes --------------------------------------------------------------
    async def check(self, action, services: Mapping[str, object]) -> list[Check]:
        """Proves, for every systemd target of the action: the unit resolves, the ops user may do the verb, and the
        forbidden calls are refused (sudo's own policy answers `sudo -n -l`; nothing is run). For compress_logs it
        proves the folder exists, that this process can create a file in it (as the user it runs as, named in the
        detail) and that a symlink out of the folder is refused. `services` is the profile's `services`."""
        checks: list[Check] = []
        declared = set()
        for svc in services.values():
            try:
                declared.add(self._unit(svc))
            except DriverError:
                pass
        for sid in action.targets:
            svc = services.get(sid)
            if svc is None or getattr(getattr(svc, "platform", None), "kind", None) != "systemd":
                continue
            try:
                unit = unit_of(svc)
            except DriverError as exc:
                checks.append(Check(f"target_resolves:{sid}", NOT_MET, str(exc), source="systemd"))
                continue
            checks.append(await self._check_resolves(sid, svc))
            if action.verb == "restart":
                checks.extend(await self._check_restart(sid, unit, declared))
            elif action.verb == "start":
                checks.extend(await self._check_start(sid, unit, declared))
            elif action.verb == "compress_logs":
                checks.extend(await asyncio.to_thread(hostfiles.check_folder, sid, action.folder, "systemd"))
            checks.append(await self._check_journal(sid, unit))
        return checks

    async def _check_resolves(self, sid: str, svc) -> Check:
        try:
            unit = await self.resolve(svc)
        except DriverError as exc:
            return Check(f"target_resolves:{sid}", NOT_MET, str(exc), source="systemd")
        return Check(f"target_resolves:{sid}", MET, f"{unit} is loaded", source="systemd")

    async def _check_journal(self, sid: str, unit: str) -> Check:
        """Can the ops user read this unit's journal? It is how the driver finds an OOM kill that is over before any
        reading (MEASURED, default RestartSec). Not readable is `not_checked`, not a failure: oom is then left out for 600 s
        after a restart instead of read as 0."""
        name = f"journal_readable:{sid}"
        rc, out, err = await asyncio.to_thread(
            self._run, [self._journalctl, "-u", unit, "-o", "json", "--no-pager", "-n", "1"], SHOW_TIMEOUT_S)
        text = (out + chr(10) + err).lower()
        if rc != 0 or any(t in text for t in JOURNAL_DENIED):
            return Check(name, NOT_CHECKED,
                         f"this user cannot read the journal ({_short(err or out, 100)}); `oom` will read not_checked for "
                         f"600 s after an automatic restart. Read access to the whole system journal is what the group "
                         f"`{JOURNAL_GROUP}` gives (`usermod -aG {JOURNAL_GROUP} <ops user>`); Clockbot only asks "
                         f"`journalctl -u <unit> UNIT_RESULT=oom-kill`", source="systemd")
        if not any(line.startswith("{") for line in out.splitlines()):
            return Check(name, NOT_CHECKED, "journalctl answers but holds no entry for this unit, so access cannot be "
                                            "told from an empty journal", source="systemd")
        uid = os.geteuid() if hasattr(os, "geteuid") else "?"
        return Check(name, MET, f"journalctl -u {unit} answers as uid {uid}", source="systemd")

    async def _sudo_l(self, *args: str) -> tuple[int, str]:
        rc, out, err = await asyncio.to_thread(self._run, [self._sudo, "-n", "-l", self._systemctl, *args],
                                               SHOW_TIMEOUT_S)
        return rc, _short(err or out, 120)

    async def _check_restart(self, sid: str, unit: str, declared: set[str]) -> list[Check]:
        """sudo exits 1 for a command its policy does not allow. Any other code (124 a timeout, 127 no sudo) means the
        probe could not judge: not_checked, never read as a refusal."""
        rc, seen = await self._sudo_l("restart", unit)
        cmd = f"sudo -n -l {self._systemctl} restart {unit}"
        state = MET if rc == 0 else NOT_MET if rc == 1 else NOT_CHECKED
        checks = [Check(f"restart_allowed:{sid}", state,
                        f"`{cmd}` exited {rc}" + ("" if rc == 0 else f": {seen}"), source="systemd")]
        other = next((u for u in FORBIDDEN_UNITS if u not in declared), None)
        while other is None:
            guess = f"clockbot-probe-{secrets.token_hex(4)}.service"
            other = guess if guess not in declared else None
        for name, args in ((f"undeclared_restart_refused:{sid}", ("restart", other)),
                           (f"stop_refused:{sid}", ("stop", unit))):
            rc, seen = await self._sudo_l(*args)
            if rc == 1:
                checks.append(Check(name, MET, f"refused: sudo -n -l {self._systemctl} {' '.join(args)} exited 1",
                                    source="systemd"))
            elif rc == 0:
                checks.append(Check(name, NOT_MET, f"FORBIDDEN CALL ALLOWED: sudo -n -l {self._systemctl} "
                                                   f"{' '.join(args)} exited 0", source="systemd"))
            else:
                checks.append(Check(name, NOT_CHECKED, f"the probe could not judge: sudo -n -l {self._systemctl} "
                                                       f"{' '.join(args)} exited {rc}: {seen}", source="systemd"))
        return checks


    async def _check_start(self, sid: str, unit: str, declared: set[str]) -> list[Check]:
        """The start verb's grant: sudo allows `systemctl start <unit>` for this unit, and refuses a start of any
        undeclared unit and a stop or restart of this one (a start grant is no more than a start)."""
        rc, seen = await self._sudo_l("start", unit)
        cmd = f"sudo -n -l {self._systemctl} start {unit}"
        state = MET if rc == 0 else NOT_MET if rc == 1 else NOT_CHECKED
        checks = [Check(f"start_allowed:{sid}", state, f"`{cmd}` exited {rc}" + ("" if rc == 0 else f": {seen}"),
                        source="systemd")]
        other = next((u for u in FORBIDDEN_UNITS if u not in declared), None)
        while other is None:
            guess = f"clockbot-probe-{secrets.token_hex(4)}.service"
            other = guess if guess not in declared else None
        for name, args in ((f"undeclared_start_refused:{sid}", ("start", other)), (f"stop_refused:{sid}", ("stop", unit))):
            rc, seen = await self._sudo_l(*args)
            if rc == 1:
                checks.append(Check(name, MET, f"refused: sudo -n -l {self._systemctl} {' '.join(args)} exited 1",
                                    source="systemd"))
            elif rc == 0:
                checks.append(Check(name, NOT_MET, f"FORBIDDEN CALL ALLOWED: sudo -n -l {self._systemctl} "
                                                   f"{' '.join(args)} exited 0", source="systemd"))
            else:
                checks.append(Check(name, NOT_CHECKED, f"the probe could not judge: sudo -n -l {self._systemctl} "
                                                       f"{' '.join(args)} exited {rc}: {seen}", source="systemd"))
        return checks


def _journal_entry(raw: str) -> list[str] | None | bool:
    """One `journalctl -o json` line as `<UTC time> <message>` lines (a multi-line message is one per line), None when
    it is a journal entry with no text message (null, a number, an object, missing), False when it is no journal entry
    at all; the caller counts either as a cut. A MESSAGE that journald stores as bytes (not valid UTF-8, or binary) arrives as a list of
    numbers 0 to 255: it is decoded with replacement."""
    try:
        e = json.loads(raw)
        stamp = int(e["__REALTIME_TIMESTAMP"])
    except (ValueError, KeyError, TypeError):
        return False
    if not isinstance(e, dict) or stamp < 0:
        return False
    msg = e.get("MESSAGE")
    if isinstance(msg, list):
        if not all(isinstance(b, int) and not isinstance(b, bool) and 0 <= b <= 255 for b in msg):
            return None
        msg = bytes(msg).decode("utf-8", "replace")
    if not isinstance(msg, str):
        return None             # null (journald's answer for a message it was not asked to show whole), a number, an object
    try:
        when = datetime.fromtimestamp(stamp / 1_000_000, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    except (OverflowError, OSError, ValueError):
        return False
    return [f"{when} {precap(part)}" for part in msg.splitlines() or [""]]


def _running(active: str | None, sub: str | None, kind: str | None, remain: str | None) -> int | None:
    """1 when the unit is running now. A oneshot unit has no running state of its own: with RemainAfterExit=yes it is
    `active` after it ran; without it, it is not a state a reading can name, so the reading is left out."""
    if kind == "oneshot":
        if remain != "yes" or active is None:
            return None
        return 1 if active == "active" else 0
    if active is None or sub is None:
        return None
    return 1 if (active == "active" and sub == "running") else 0
