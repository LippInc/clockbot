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
looks at the token on every chunk (at most 1 MiB) and once more before it deletes anything.
"""
from __future__ import annotations

import asyncio
import collections
import errno
import os
import re
import secrets
import stat
import struct
import threading
import zlib
from typing import Mapping
from urllib.parse import urlsplit

import httpx

from clockbot.opsapi.jobs import CancelToken, Cancelled, StepFailed
from clockbot.opsapi.preconditions import MET, NOT_CHECKED, NOT_MET

from .base import Check, DriverError, DriverRefused, DriverStep, SystemClock
from .proc import RC_TIMEOUT, Run, default_run

SYSTEMCTL = "/usr/bin/systemctl"
SUDO = "/usr/bin/sudo"

UNIT_RE = re.compile(r"^[A-Za-z0-9@._-]+\.service$")
UNIT_RULE = r"a unit name must match ^[A-Za-z0-9@._-]+\.service$ and must not start with '-'"
PATH_RE = re.compile(r"/[A-Za-z0-9._+/-]+")

SHOW_TIMEOUT_S = 10.0
RESTART_TIMEOUT_S = 100.0     # the restart step's total limit: the unit's own stop timeout (90 s by default) plus a start
SERVES_TIMEOUT_S = 60.0       # the wait step's total limit
HEALTH_TIMEOUT_S = 5.0        # one health request
POLL_S = 1.0                  # how often a waiting step looks at the cancel token (the contract's "at least once a second")
COMPRESS_WAIT_S = 5.0         # compress_logs: one chunk plus an fsync
COMPRESS_JOIN_S = 10.0        # after a task cancel: how long to let the worker put things back
WINDOW_S = 600.0              # starts_10m
ACTING_STATES = ("activating", "deactivating", "reloading")
OLD_SYSTEMD = ("`systemctl show --timestamp=unix` needs systemd 248 or newer; this host's systemctl does not "
               "know it (Clockbot never parses a local-time string)")
OLD_SYSTEMD_TEXTS = ("timestamp", "unrecognized option", "unknown option", "invalid value: unix")

STATE_PROPS = ("LoadState,ActiveState,SubState,Type,RemainAfterExit,NRestarts,Result,MemoryCurrent,MemoryMax,"
               "ActiveEnterTimestamp,InactiveExitTimestamp,InactiveExitTimestampMonotonic")
EXEC_PROPS = "ActiveState,SubState,Type,RemainAfterExit,ExecMainStartTimestamp,ExecMainStartTimestampMonotonic"
START_LIMIT_RESULTS = ("start-limit-hit",)

# Rotated logs: `<name>.1` to `<name>.9`, or `<name>.log.<n>`. A `.gz` name and a live `<name>.log` never match.
ROTATED_RE = re.compile(r"^(?:.+\.log\.[0-9]{1,6}|.+\.[1-9])$")
CHUNK = 256 * 1024
_O_CLOEXEC = getattr(os, "O_CLOEXEC", 0)
_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_O_DIRECTORY = getattr(os, "O_DIRECTORY", 0)
_O_NONBLOCK = getattr(os, "O_NONBLOCK", 0)
CHANGED = "the log changed during compress; nothing deleted"

FORBIDDEN_UNITS = ("ssh.service", "sshd.service")
_KILLED = object()


def check_command_path(path, what: str) -> str:
    """An absolute path of letters, digits and `. _ + - /` only: no wildcard, no space, no `..`, no list separator."""
    if (not isinstance(path, str) or not PATH_RE.fullmatch(path) or "//" in path
            or any(part in (".", "..") for part in path.split("/"))):
        shown = path if isinstance(path, str) and len(path) <= 80 else "(not text or too long)"
        raise DriverError(f"{what} {shown!r} refused: it must be an absolute path made of letters, digits and "
                          f". _ + - / only (no wildcard, no space, no `..`)")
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
    """What the driver has seen of one unit's starts."""

    def __init__(self) -> None:
        self.seen = False
        self.first_seen = 0.0
        self.unknown = False                  # first seen with restarts behind it and a start inside the window
        self.restarts: int | None = None
        self.key: int | None = None
        self.unmatched = 0                    # NRestarts bumps whose new start has not been seen yet
        self.events: collections.deque[float] = collections.deque()


class SystemdDriver:
    def __init__(self, *, run: Run | None = None, http: httpx.AsyncClient | None = None, clock=None,
                 systemctl: str = SYSTEMCTL, sudo: str = SUDO):
        self._run = run or default_run
        self._http = http
        self._clock = clock or SystemClock()
        self._systemctl = check_command_path(systemctl, "systemctl path")
        self._sudo = check_command_path(sudo, "sudo path")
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
            raise DriverError(f"unit not loaded: {unit} has LoadState {load!r} (masked, not found or in error), "
                              f"so none of its readings are known")
        out: dict[str, float | int] = {}
        active, sub = p.get("ActiveState") or None, p.get("SubState") or None
        running = _running(active, sub, p.get("Type"), p.get("RemainAfterExit"))
        if running is not None:
            out["running"] = running
        if active is not None:
            out["acting"] = 1 if active in ACTING_STATES else 0
        if p.get("Result"):
            out["oom"] = 1 if p["Result"] == "oom-kill" else 0
        cur, limit = _uint(p.get("MemoryCurrent")), _uint(p.get("MemoryMax"))
        unset = (1 << 64) - 1  # systemd's "not set" / "infinity" as a number
        if cur is not None and limit is not None and cur != unset and limit not in (0, unset):
            out["memory_ratio"] = cur / limit
        entered, exited = _unix(p.get("ActiveEnterTimestamp")), _unix(p.get("InactiveExitTimestamp"))
        if entered is not None:
            out["last_change_at"] = entered
        last = max((t for t in (entered, exited) if t is not None), default=None)
        starts = self._starts(unit, _uint(p.get("NRestarts")), last,
                              _uint(p.get("InactiveExitTimestampMonotonic")) or None,
                              p.get("Result") in START_LIMIT_RESULTS)
        if starts is not None:
            out["starts_10m"] = starts
        return out

    def _starts(self, unit: str, restarts: int | None, last: float | None, key: int | None,
                limit_hit: bool) -> int | None:
        """Starts in the last 10 minutes, or None when that is not known (never a guess).

        A start is one NRestarts bump (an automatic restart) or, with no bump waiting for it, a new start attempt
        (`key`, the monotonic time the unit last left inactive: a manual restart). A bump comes just before the start it
        announces, so the start that follows a bump is not counted again.

        A unit seen for the first time that has restarted before (or whose count is missing, or that hit its start limit)
        and whose last start is inside the window may be in a crash loop this driver did not watch: its count is None
        until the driver has watched it for the whole window, or until its last start is older than the window. A unit
        that hit its start limit never grows NRestarts again, so it stays unknown by the same rule, not read as 1."""
        now = self._clock.now()
        inside = last is not None and now - last <= WINDOW_S
        with self._lock:
            h = self._history.setdefault(unit, _History())
            if not h.seen:
                h.seen, h.first_seen, h.unmatched = True, now, 0
                h.unknown = (restarts is None or restarts > 0 or limit_hit) and (last is None or inside)
                if inside:
                    h.events.append(last)
            else:
                grew = restarts is not None and h.restarts is not None and restarts > h.restarts
                bumped = restarts - h.restarts if grew else 0
                changed = key is not None and key != h.key
                pending = h.unmatched + bumped
                new = bumped
                if changed:
                    if pending == 0:
                        new = 1                # a start nobody counted: a manual restart
                    pending = 0                # the start seen now is the latest: every bump before it is matched
                h.unmatched = pending
                if new:
                    h.events.extend([last if changed and last is not None else now] * new)
            h.restarts, h.key = restarts, key
            while h.events and h.events[0] < now - WINDOW_S:
                h.events.popleft()
            if h.unknown and (now - h.first_seen >= WINDOW_S or (last is not None and not inside)):
                h.unknown = False
            return None if h.unknown else len(h.events)

    # ---- steps --------------------------------------------------------------------------------
    def steps(self, verb: str, target: str, params: Mapping[str, str] | None = None,
              folder: str | None = None, health: str | None = None) -> list[DriverStep]:
        """`folder` is the action's declared folder (Action.folder) and `health` the service's declared health URL
        (Service.health), both passed by the caller: a request param can never name either."""
        if verb not in ("restart", "compress_logs"):
            raise DriverRefused(f"the systemd driver runs `restart` and `compress_logs`; `{verb}` is not one of them "
                                f"(declare a run_action for anything else)")
        unit = self._target(target)
        if verb == "restart":
            return self._restart_steps(unit, health)
        if not folder:
            raise DriverError("compress_logs needs the action's declared folder (Action.folder); none was given")
        return self._compress_steps(folder)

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
                task = asyncio.current_task()
                if task is not None:
                    task.uncancel()              # the next step's token check ends the job; this result is kept
                return dict(sent)
            if reply is _KILLED:
                return dict(sent)
            rc, out, err = reply
            if rc == RC_TIMEOUT:
                raise StepFailed(f"`systemctl restart {unit}` did not return within {RESTART_TIMEOUT_S:g} s; "
                                 f"systemd may still be restarting it")
            if rc != 0:
                raise StepFailed(f"`sudo systemctl restart {unit}` refused or failed (rc {rc}): {_short(err or out)}")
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
                await self._clock.sleep(1.0)
                token.check()

        return [DriverStep("restart", restart, longest_wait_s=POLL_S),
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

    # ---- compress_logs steps -------------------------------------------------------------------
    def _compress_steps(self, folder: str) -> list[DriverStep]:
        if not _fd_ops():
            raise DriverRefused("compress_logs needs directory file descriptors (a Linux host); this host has none")
        root = os.path.realpath(folder)
        try:
            dfd = os.open(root, os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW | _O_CLOEXEC)
        except OSError:
            raise DriverError(f"compress_logs: the declared folder {folder!r} is not a directory") from None
        try:
            st = os.fstat(dfd)
            ident = (st.st_dev, st.st_ino)
            names = sorted(e.name for e in os.scandir(dfd)
                           if ROTATED_RE.fullmatch(e.name) and (e.is_symlink() or e.is_file(follow_symlinks=False)))
        finally:
            os.close(dfd)

        def one(name: str) -> DriverStep:
            async def fn(token: CancelToken) -> dict:
                token.check()
                halt = threading.Event()
                fut = asyncio.ensure_future(
                    asyncio.to_thread(_compress_one, root, ident, name, lambda: halt.is_set() or token.cancelled))
                fut.add_done_callback(_swallow)
                try:
                    return await asyncio.shield(fut)
                except asyncio.CancelledError:
                    halt.set()                    # a kill that cancels the task: the worker puts things back first
                    await asyncio.wait({fut}, timeout=COMPRESS_JOIN_S)
                    raise
            return DriverStep(f"compress:{name}", fn, longest_wait_s=COMPRESS_WAIT_S)

        return [one(n) for n in names]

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
            elif action.verb == "compress_logs":
                checks.extend(await asyncio.to_thread(_check_folder, sid, action.folder))
        return checks

    async def _check_resolves(self, sid: str, svc) -> Check:
        try:
            unit = await self.resolve(svc)
        except DriverError as exc:
            return Check(f"target_resolves:{sid}", NOT_MET, str(exc), source="systemd")
        return Check(f"target_resolves:{sid}", MET, f"{unit} is loaded", source="systemd")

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


# ---- check: the folder -----------------------------------------------------------------------------
_FD_OPS = (bool(_O_DIRECTORY) and bool(_O_NOFOLLOW) and os.open in os.supports_dir_fd
           and os.link in os.supports_dir_fd and os.stat in os.supports_dir_fd and os.unlink in os.supports_dir_fd
           and hasattr(os, "fchmod"))


def _fd_ops() -> bool:
    """True on a host that can do everything compress_logs needs through descriptors (Linux). Decided at import, so a
    test that swaps `os.link` for a wrapper does not turn it off."""
    return _FD_OPS


def _check_folder(sid: str, folder: str | None) -> list[Check]:
    def check(name, state, detail):
        return Check(f"{name}:{sid}", state, detail, source="systemd")

    if not folder:
        return [check("folder_declared", NOT_MET, "the action declares no folder")]
    root = os.path.realpath(folder)
    if not os.path.isdir(root):
        return [check("folder_exists", NOT_MET, f"{folder} is not a directory")]
    checks = [check("folder_exists", MET, root)]
    if not _fd_ops():
        return checks + [check("folder_writable", NOT_CHECKED, "this host has no directory file descriptors, so "
                                                                 "compress_logs cannot run here")]
    try:
        dfd = os.open(root, os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW | _O_CLOEXEC)
    except OSError as exc:
        return checks + [check("folder_writable", NOT_MET, f"{root} cannot be opened ({exc.strerror})")]
    try:
        st = os.fstat(dfd)
        ident = (st.st_dev, st.st_ino)
        uid = os.geteuid() if hasattr(os, "geteuid") else "?"
        marker = f".clockbot-check-{secrets.token_hex(6)}"
        try:
            fd = os.open(marker, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _O_NOFOLLOW | _O_CLOEXEC, 0o600, dir_fd=dfd)
            os.close(fd)
            os.unlink(marker, dir_fd=dfd)
        except OSError as exc:
            checks.append(check("folder_writable", NOT_MET, f"this process (uid {uid}) cannot create a file in {root} "
                                                            f"({exc.strerror}); compress_logs would fail here"))
            return checks + [check("outside_symlink_refused", NOT_CHECKED, "needs a folder this process can write")]
        checks.append(check("folder_writable", MET, f"created and removed {marker} in {root} as uid {uid} "
                                                   f"(the check proves what this process can do, not another user)"))
        checks.append(_check_symlink_refused(sid, root, ident, dfd))
    finally:
        os.close(dfd)
    return checks


def _check_symlink_refused(sid: str, root: str, ident, dfd: int) -> Check:
    """Make a symlink named like a rotated log, pointing out of the folder, and run the real compress on it: it must
    be refused and leave no copy. The link is removed afterwards."""
    name = f".clockbot-check-{secrets.token_hex(6)}.1"
    label = f"outside_symlink_refused:{sid}"
    try:
        os.symlink(os.path.dirname(root) or "/", name, dir_fd=dfd)
    except OSError as exc:
        return Check(label, NOT_CHECKED, f"could not make the probe link ({exc.strerror})", source="systemd")
    try:
        result = _compress_one(root, ident, name, lambda: False)
        stray = [n for n in (name + ".gz", name + ".gz.tmp") if _present(dfd, n)]
    finally:
        _unlink_quiet(dfd, name)
        for n in (name + ".gz", name + ".gz.tmp"):
            _unlink_quiet(dfd, n)
    if "refused" in result and not stray:
        return Check(label, MET, f"a symlink out of the folder is refused ({result['refused']})", source="systemd")
    return Check(label, NOT_MET, f"a symlink out of the folder was NOT refused: {result}", source="systemd")


# ---- compress_logs: one file, through file descriptors -----------------------------------------------
class _Stop(Exception):
    """The kill was seen inside the worker."""


def _refused(name: str, why: str) -> dict:
    return {"file": name, "refused": why}


def _other_names(st: os.stat_result) -> str:
    return f"has other names (st_nlink {st.st_nlink}); a log with a second hard link is never compressed"


def _present(dfd: int, name: str) -> bool:
    try:
        os.stat(name, dir_fd=dfd, follow_symlinks=False)
    except FileNotFoundError:
        return False
    return True


def _unlink_quiet(dfd: int, name: str) -> None:
    try:
        os.unlink(name, dir_fd=dfd)
    except FileNotFoundError:
        pass


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        view = view[os.write(fd, view):]


def _fsync_dir(dfd: int) -> None:
    try:
        os.fsync(dfd)
    except OSError as exc:
        if exc.errno != errno.EINVAL:     # a filesystem that cannot fsync a directory
            raise


def _open_folder(root: str, ident: tuple[int, int]) -> int:
    try:
        dfd = os.open(root, os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW | _O_CLOEXEC)
    except OSError as exc:
        raise StepFailed(f"the declared folder cannot be opened ({exc.strerror}); nothing done") from None
    st = os.fstat(dfd)
    if (st.st_dev, st.st_ino) != ident:
        os.close(dfd)
        raise StepFailed("the declared folder was replaced since the steps were built; nothing done")
    return dfd


def _compress_one(root: str, ident: tuple[int, int], name: str, stop) -> dict:
    """gzip one rotated file of the declared folder. Everything goes through the folder's file descriptor and the file's
    own descriptors, never through a path that could be swapped: the log is opened `O_NOFOLLOW` by name, the temp copy
    is made `O_EXCL`, its mode, owner and times are set on its descriptor, it is published by a hard link that never
    overwrites, and the original is deleted only if the name still leads to the very file that was read."""
    dfd = _open_folder(root, ident)
    try:
        return _compress_in(dfd, name, stop)
    finally:
        os.close(dfd)


def _compress_in(dfd: int, name: str, stop) -> dict:
    gz, tmp = name + ".gz", name + ".gz.tmp"
    try:
        st = os.stat(name, dir_fd=dfd, follow_symlinks=False)
    except FileNotFoundError:
        return {"file": name, "skipped": "the file is gone"}
    if stat.S_ISLNK(st.st_mode):
        return _refused(name, "is a symlink")
    if not stat.S_ISREG(st.st_mode):
        return _refused(name, "is not a regular file")
    if st.st_nlink > 1:
        return _refused(name, _other_names(st))
    if _present(dfd, gz):
        return {"file": name, "skipped": "a .gz copy already exists"}
    try:
        src = os.open(name, os.O_RDONLY | _O_NOFOLLOW | _O_CLOEXEC | _O_NONBLOCK, dir_fd=dfd)
    except FileNotFoundError:
        return {"file": name, "skipped": "the file is gone"}
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            return _refused(name, "is a symlink")
        raise StepFailed(f"{name}: cannot be opened ({exc.strerror}); nothing done") from None
    try:
        fst = os.fstat(src)
        if not stat.S_ISREG(fst.st_mode):
            return _refused(name, "is not a regular file")
        if not os.path.samestat(st, fst):
            return _refused(name, "changed while being opened")
        if fst.st_nlink > 1:
            return _refused(name, _other_names(fst))
        try:
            tmp_fd = os.open(tmp, os.O_RDWR | os.O_CREAT | os.O_EXCL | _O_NOFOLLOW | _O_CLOEXEC, 0o600, dir_fd=dfd)
        except FileExistsError:
            raise StepFailed(f"{name}: a leftover {tmp} is in the way; remove it by hand") from None
        except OSError as exc:
            raise StepFailed(f"{name}: cannot make {tmp} ({exc.strerror}); nothing done") from None
        try:
            return _copy_and_publish(dfd, name, gz, tmp, src, fst, tmp_fd, stop)
        except _Stop:
            return {"file": name, "cancelled": "kill seen: original kept, temporary copy removed"}
        except OSError as exc:
            raise StepFailed(f"{name}: {exc.strerror} (errno {exc.errno}); original kept") from None
        finally:
            os.close(tmp_fd)
            _unlink_quiet(dfd, tmp)      # a name, never followed: whatever sits there goes, a published copy stays
    finally:
        os.close(src)


def _look(stop) -> None:
    if stop():
        raise _Stop()


def _copy_and_publish(dfd: int, name: str, gz: str, tmp: str, src: int, fst: os.stat_result, tmp_fd: int,
                      stop) -> dict:
    # 1. write: gzip header, deflate chunk by chunk (the token is looked at on every chunk), crc and length trailer
    mtime = min(max(int(fst.st_mtime), 0), 0xFFFFFFFF)
    _write_all(tmp_fd, b"\x1f\x8b\x08\x00" + struct.pack("<I", mtime) + b"\x00\x03")
    comp, crc_in, n_in = zlib.compressobj(6, zlib.DEFLATED, -15), 0, 0
    while True:
        _look(stop)
        chunk = os.read(src, CHUNK)
        if not chunk:
            break
        n_in += len(chunk)
        crc_in = zlib.crc32(chunk, crc_in)
        _write_all(tmp_fd, comp.compress(chunk))
    _write_all(tmp_fd, comp.flush() + struct.pack("<II", crc_in & 0xFFFFFFFF, n_in & 0xFFFFFFFF))
    os.fsync(tmp_fd)
    # 2. read the copy back through the same descriptor and compare it with what was read from the log
    os.lseek(tmp_fd, 0, os.SEEK_SET)
    inflate, n_back, crc_back = zlib.decompressobj(31), 0, 0
    try:
        while True:
            _look(stop)
            data = os.read(tmp_fd, CHUNK)
            if not data:
                break
            while data:
                part = inflate.decompress(data, CHUNK)
                n_back += len(part)
                crc_back = zlib.crc32(part, crc_back)
                data = inflate.unconsumed_tail
                if data:
                    _look(stop)
    except zlib.error as exc:
        raise StepFailed(f"{name}: the compressed copy does not read back ({exc}); nothing deleted") from None
    if not inflate.eof or inflate.unused_data:
        raise StepFailed(f"{name}: the compressed copy is cut short or has trailing bytes; nothing deleted")
    after = os.fstat(src)
    if (n_back != n_in or crc_back != crc_in or n_in != fst.st_size or after.st_size != fst.st_size
            or after.st_mtime_ns != fst.st_mtime_ns):
        raise StepFailed(f"{name}: changed while being compressed, or the compressed copy does not match "
                         f"(read {n_in}, copy holds {n_back}, file is {after.st_size}); nothing deleted")
    # 3. owner (only root may), mode and times, all on the descriptor of the file that was made here
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        os.fchown(tmp_fd, fst.st_uid, fst.st_gid)
    os.fchmod(tmp_fd, stat.S_IMODE(fst.st_mode))
    os.utime(tmp_fd, ns=(fst.st_atime_ns, fst.st_mtime_ns))
    os.fsync(tmp_fd)
    _look(stop)
    # 4. publish: a hard link that never overwrites and never follows a symlink at the temp name
    try:
        os.link(tmp, gz, src_dir_fd=dfd, dst_dir_fd=dfd, follow_symlinks=False)
    except FileExistsError:
        return _refused(name, f"{gz} appeared while compressing; it was not overwritten")
    except OSError as exc:
        raise StepFailed(f"{name}: cannot publish {gz} by hard link ({exc.strerror}); no copy is made without hard "
                         f"links, the original is kept") from None
    mine = os.fstat(tmp_fd)
    try:
        pub = os.stat(gz, dir_fd=dfd, follow_symlinks=False)
    except FileNotFoundError:
        pub = None
    if pub is None or not os.path.samestat(mine, pub):
        if pub is not None and stat.S_ISLNK(pub.st_mode):
            _unlink_quiet(dfd, gz)       # a link to the symlink that was swapped in: only the name goes
        return _refused(name, f"the temporary copy was replaced while compressing, so {gz} was not published; "
                              f"nothing deleted")
    _fsync_dir(dfd)
    # 5. one more look right before the delete, and the name must still lead to the file that was read
    if stop():
        _remove_published(dfd, gz, mine)
        return {"file": name, "cancelled": "kill seen: original kept, the published copy removed"}
    try:
        cur = os.stat(name, dir_fd=dfd, follow_symlinks=False)
    except FileNotFoundError:
        cur = None
    now_src = os.fstat(src)
    if cur is None or (cur.st_dev, cur.st_ino) != (now_src.st_dev, now_src.st_ino) or cur.st_nlink != 1:
        return {"file": name, "refused": CHANGED, "copy_kept": gz}
    try:
        os.unlink(name, dir_fd=dfd)    # the one thing this driver deletes
    except FileNotFoundError:
        return {"file": name, "refused": CHANGED, "copy_kept": gz}
    return {"file": name, "bytes_before": n_in, "bytes_after": mine.st_size}


def _remove_published(dfd: int, gz: str, mine: os.stat_result) -> None:
    try:
        cur = os.stat(gz, dir_fd=dfd, follow_symlinks=False)
    except FileNotFoundError:
        return
    if os.path.samestat(mine, cur):
        _unlink_quiet(dfd, gz)
