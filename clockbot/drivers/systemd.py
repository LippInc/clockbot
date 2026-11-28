"""The systemd driver: restart one declared unit through one sudoers line, and gzip rotated logs.

For a service whose platform is `systemd{unit}` (contract section 6). It supplies readings and steps and
never decides: the verb templates, modes and budgets stay in the ops API.

Host boundary: the only privileged command this driver ever runs is
`sudo -n /usr/bin/systemctl restart <unit>`, and `clockbot.drivers.sudoers` generates exactly that line, one per
declared unit. Everything else (`show`, `sudo -n -l ...` probes) is read-only and needs no privilege.

`run(argv, timeout_s) -> (rc, stdout, stderr)` is injected and executes an argv with no shell. `clock` has
`now()` (unix seconds) and `async sleep(seconds)`; a wait loop checks the cancel token after every sleep.
"""
from __future__ import annotations

import asyncio
import collections
import gzip
import os
import re
import stat
import threading
from typing import Mapping

from clockbot.opsapi.jobs import CancelToken, StepFailed
from clockbot.opsapi.preconditions import MET, NOT_MET

from .base import Check, DriverError, DriverRefused, DriverStep, SystemClock
from .proc import RC_TIMEOUT, Run, default_run

SYSTEMCTL = "/usr/bin/systemctl"
SUDO = "/usr/bin/sudo"

UNIT_RE = re.compile(r"^[A-Za-z0-9@._-]+\.service$")
UNIT_RULE = r"a unit name must match ^[A-Za-z0-9@._-]+\.service$ and must not start with '-'"

SHOW_TIMEOUT_S = 10.0
RESTART_TIMEOUT_S = 100.0     # the longest uninterruptible wait: the unit's own stop timeout (90 s by default) plus a start
WAIT_RUNNING_S = 60.0
WINDOW_S = 600.0              # starts_10m
ACTING_STATES = ("activating", "deactivating", "reloading")
OLD_SYSTEMD = ("`systemctl show --timestamp=unix` needs systemd 248 or newer; this host's systemctl does not "
               "know it (Clockbot never parses a local-time string)")

STATE_PROPS = "ActiveState,SubState,NRestarts,Result,MemoryCurrent,MemoryMax,ActiveEnterTimestamp"
STAMP_PROPS = "ActiveState,SubState,ActiveEnterTimestamp,ActiveEnterTimestampMonotonic"

# Rotated logs: `<name>.1` to `<name>.9`, or `<name>.log.<n>`. A `.gz` name and a live `<name>.log` never match.
ROTATED_RE = re.compile(r"^(?:.+\.log\.[0-9]{1,6}|.+\.[1-9])$")
CHUNK = 256 * 1024
_O_FLAGS = getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)

FORBIDDEN_UNITS = ("ssh.service", "sshd.service", "clockbot-forbidden-probe.service")


def unit_of(service) -> str:
    """The unit name of a profile Service (or of its platform), checked against the unit rule."""
    platform = getattr(service, "platform", service)
    if getattr(platform, "kind", None) != "systemd":
        raise DriverError(f"the systemd driver runs `systemd{{unit}}` services; got platform kind "
                          f"{getattr(platform, 'kind', None)!r}")
    unit = getattr(platform, "unit", None)
    if not isinstance(unit, str) or not UNIT_RE.fullmatch(unit) or unit.startswith("-"):
        shown = unit if isinstance(unit, str) and len(unit) <= 80 else "(too long or not text)"
        raise DriverError(f"unit {shown!r} refused: {UNIT_RULE}")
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


class _Ring:
    """Starts of one unit seen in the last 10 minutes."""

    def __init__(self) -> None:
        self.events: collections.deque[float] = collections.deque()
        self.last: tuple[int | None, float | None] | None = None


class SystemdDriver:
    def __init__(self, *, run: Run | None = None, clock=None, systemctl: str = SYSTEMCTL, sudo: str = SUDO):
        self._run = run or default_run
        self._clock = clock or SystemClock()
        self._systemctl = systemctl
        self._sudo = sudo
        self._rings: dict[str, _Ring] = {}
        self._lock = threading.Lock()

    # ---- resolve ------------------------------------------------------------------------------
    async def resolve(self, service) -> str:
        unit = unit_of(service)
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
            if "timestamp" in text or "unrecognized option" in text or "unknown option" in text:
                raise DriverError(f"{OLD_SYSTEMD}: {_short(err or out)}")
            raise DriverError(f"`systemctl show {unit}` failed (rc {rc}): {_short(err or out)}")
        return _props(out)

    async def state(self, service) -> dict[str, float | int]:
        """The readings this driver can read now. A property it cannot read is left out (the readings layer
        reads a missing key as not_checked). A `systemctl show` that fails altogether raises DriverError."""
        unit = unit_of(service)
        p = await asyncio.to_thread(self._show, unit, STATE_PROPS)
        out: dict[str, float | int] = {}
        active, sub = p.get("ActiveState") or None, p.get("SubState") or None
        if active is not None and sub is not None:
            out["running"] = 1 if (active == "active" and sub == "running") else 0
        if active is not None:
            out["acting"] = 1 if active in ACTING_STATES else 0
        if p.get("Result"):
            out["oom"] = 1 if p["Result"] == "oom-kill" else 0
        cur, limit = _uint(p.get("MemoryCurrent")), _uint(p.get("MemoryMax"))
        unset = (1 << 64) - 1  # systemd's "not set" / "infinity" as a number
        if cur is not None and limit is not None and cur != unset and limit not in (0, unset):
            out["memory_ratio"] = cur / limit
        entered = _unix(p.get("ActiveEnterTimestamp"))
        if entered is not None:
            out["last_change_at"] = entered
        starts = self._starts(unit, _uint(p.get("NRestarts")), entered)
        if starts is not None:
            out["starts_10m"] = starts
        return out

    def _starts(self, unit: str, restarts: int | None, entered: float | None) -> int | None:
        """Starts in the last 10 minutes, from what this driver has seen: the NRestarts that grew between two
        readings (automatic restarts), plus a new ActiveEnterTimestamp that no NRestarts growth explains (a
        manual start or restart). The first reading of a unit has no earlier one: it counts one start when
        ActiveEnterTimestamp is inside the window, and cannot know about earlier restarts in the window."""
        if restarts is None and entered is None:
            return None
        now = self._clock.now()
        with self._lock:
            ring = self._rings.setdefault(unit, _Ring())
            if ring.last is None:
                if entered is not None and entered >= now - WINDOW_S:
                    ring.events.append(entered)
            else:
                before_n, before_enter = ring.last
                grew = restarts - before_n if restarts is not None and before_n is not None and restarts > before_n else 0
                if grew:
                    ring.events.extend([entered if entered is not None else now] * grew)
                elif entered is not None and entered != before_enter:
                    ring.events.append(entered)
            ring.last = (restarts, entered)
            while ring.events and ring.events[0] < now - WINDOW_S:
                ring.events.popleft()
            return len(ring.events)

    # ---- steps --------------------------------------------------------------------------------
    def steps(self, verb: str, target: str, params: Mapping[str, str] | None = None,
              folder: str | None = None) -> list[DriverStep]:
        """`folder` is the action's declared folder (Action.folder), passed by the caller for compress_logs only;
        a request param can never name it."""
        if verb == "restart":
            return self._restart_steps(target)
        if verb == "compress_logs":
            if not folder:
                raise DriverError("compress_logs needs the action's declared folder (Action.folder); none was given")
            return self._compress_steps(folder)
        raise DriverRefused(f"the systemd driver runs `restart` and `compress_logs`; `{verb}` is not one of them "
                            f"(declare a run_action for anything else)")

    def _stamp(self, unit: str) -> tuple[str | None, str | None, float | None, int | None]:
        p = self._show(unit, STAMP_PROPS)
        mono = _uint(p.get("ActiveEnterTimestampMonotonic")) or None  # 0 = never active
        return p.get("ActiveState"), p.get("SubState"), _unix(p.get("ActiveEnterTimestamp")), mono

    def _restart_steps(self, unit: str) -> list[DriverStep]:
        box: dict = {}

        async def restart(token: CancelToken) -> dict:
            token.check()
            try:
                _, _, ts, mono = await asyncio.to_thread(self._stamp, unit)
            except DriverError as exc:
                raise StepFailed(f"not restarting {unit}: cannot read its start time first ({exc})")
            box["before"] = (ts, mono)
            token.check()
            rc, out, err = await asyncio.to_thread(
                self._run, [self._sudo, "-n", self._systemctl, "restart", unit], RESTART_TIMEOUT_S)
            if rc == RC_TIMEOUT:
                raise StepFailed(f"`systemctl restart {unit}` did not return within {RESTART_TIMEOUT_S:g} s")
            if rc != 0:
                raise StepFailed(f"`sudo systemctl restart {unit}` refused or failed (rc {rc}): {_short(err or out)}")
            return {"unit": unit}

        async def wait_running(token: CancelToken) -> dict:
            started = self._clock.now()
            seen = "no reading yet"
            while True:
                token.check()
                try:
                    active, sub, ts, mono = await asyncio.to_thread(self._stamp, unit)
                except DriverError as exc:
                    seen = _short(str(exc))
                else:
                    seen = f"ActiveState {active}, SubState {sub}"
                    new = (ts, mono) != box["before"] and (ts is not None or mono is not None)
                    if active == "active" and sub == "running" and new:
                        return {"running_after_s": round(self._clock.now() - started, 1)}
                waited = self._clock.now() - started
                if waited >= WAIT_RUNNING_S:
                    raise StepFailed(f"{unit} is not running with a new start time {WAIT_RUNNING_S:g} s "
                                     f"after the restart ({seen})")
                await self._clock.sleep(1.0)
                token.check()

        return [DriverStep("restart", restart, longest_wait_s=SHOW_TIMEOUT_S + RESTART_TIMEOUT_S),
                DriverStep("wait_running", wait_running, longest_wait_s=SHOW_TIMEOUT_S)]

    def _compress_steps(self, folder: str) -> list[DriverStep]:
        root = os.path.realpath(folder)
        if not os.path.isdir(root):
            raise DriverError(f"compress_logs: the declared folder {folder!r} is not a directory")
        names = sorted(e.name for e in os.scandir(root)
                       if ROTATED_RE.fullmatch(e.name) and (e.is_symlink() or e.is_file(follow_symlinks=False)))

        def one(name: str) -> DriverStep:
            async def fn(token: CancelToken) -> dict:
                token.check()
                return await asyncio.to_thread(_compress_one, root, name)
            return DriverStep(f"compress:{name}", fn, longest_wait_s=5.0)

        return [one(n) for n in names]

    # ---- check: read-only probes --------------------------------------------------------------
    async def check(self, action, services: Mapping[str, object]) -> list[Check]:
        """Proves, for every systemd target of the action, with read-only probes: the unit resolves, the ops user
        may do the verb, and one forbidden call is refused. `services` is the profile's `services` (an action
        names service ids; the platform names live there). A verb this driver does not run gets only the
        unit-resolves proof."""
        checks: list[Check] = []
        declared = set()
        for svc in services.values():
            try:
                declared.add(unit_of(svc))
            except DriverError:
                pass
        for sid in action.targets:
            svc = services.get(sid)
            if svc is None or getattr(getattr(svc, "platform", None), "kind", None) != "systemd":
                continue
            try:
                unit = unit_of(svc)
            except DriverError as exc:
                checks.append(Check(f"{sid}: unit name", NOT_MET, str(exc), source="systemd"))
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
            return Check(f"{sid}: unit resolves", NOT_MET, str(exc), source="systemd")
        return Check(f"{sid}: unit resolves", MET, f"{unit} is loaded", source="systemd")

    async def _sudo_l(self, *args: str) -> tuple[int, str]:
        rc, out, err = await asyncio.to_thread(self._run, [self._sudo, "-n", "-l", self._systemctl, *args],
                                               SHOW_TIMEOUT_S)
        return rc, _short(err or out, 120)

    async def _check_restart(self, sid: str, unit: str, declared: set[str]) -> list[Check]:
        cmd = f"sudo -n -l {self._systemctl} restart {unit}"
        rc, seen = await self._sudo_l("restart", unit)
        checks = [Check(f"{sid}: the ops user may restart the unit", MET if rc == 0 else NOT_MET,
                        f"`{cmd}` exited {rc}" + ("" if rc == 0 else f": {seen}"), source="systemd")]
        other = next((u for u in FORBIDDEN_UNITS if u not in declared), FORBIDDEN_UNITS[-1])
        for label, args in ((f"restart of {other}", ("restart", other)), (f"stop of {unit}", ("stop", unit))):
            rc, seen = await self._sudo_l(*args)
            checks.append(Check(f"{sid}: sudo refuses {label}", MET if rc != 0 else NOT_MET,
                                "refused" if rc != 0 else f"FORBIDDEN CALL ALLOWED: sudo -n -l {self._systemctl} "
                                                          f"{' '.join(args)} exited 0", source="systemd"))
        return checks


def _check_folder(sid: str, folder: str | None) -> list[Check]:
    if not folder:
        return [Check(f"{sid}: declared folder", NOT_MET, "the action declares no folder", source="systemd")]
    root = os.path.realpath(folder)
    if not os.path.isdir(root):
        return [Check(f"{sid}: declared folder exists", NOT_MET, f"{folder} is not a directory", source="systemd")]
    checks = [Check(f"{sid}: declared folder exists", MET, root, source="systemd")]
    writable = os.access(root, os.W_OK | os.X_OK)
    checks.append(Check(f"{sid}: the ops user can write the folder", MET if writable else NOT_MET,
                        "writable" if writable else f"{root} is not writable by this user", source="systemd"))
    outside = _inside(root, os.path.join(root + "-outside", "x.log.1"))
    checks.append(Check(f"{sid}: a file outside the folder is refused", MET if not outside else NOT_MET,
                        "refused" if not outside else "a path outside the folder was accepted", source="systemd"))
    return checks


def _inside(root: str, real: str) -> bool:
    return os.path.normcase(os.path.dirname(real)) == os.path.normcase(root)


# ---- compress_logs: one file ----------------------------------------------------------------------
def _refused(name: str, why: str) -> dict:
    return {"file": name, "refused": why}


def _compress_one(root: str, name: str) -> dict:
    """gzip one rotated file in `root` (already a real path). Deletes nothing but the original, and only after
    its `.gz` is written, fsynced and its size checked. Refuses a symlink and a real path outside `root`."""
    path = os.path.join(root, name)
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return {"file": name, "skipped": "the file is gone"}
    if stat.S_ISLNK(st.st_mode):
        return _refused(name, "is a symlink")
    if not stat.S_ISREG(st.st_mode):
        return _refused(name, "is not a regular file")
    real = os.path.realpath(path)
    if not _inside(root, real) or os.path.basename(real) != name:
        return _refused(name, "its real path is outside the declared folder")
    dst, tmp = path + ".gz", path + ".gz.tmp"
    if os.path.lexists(dst):
        return {"file": name, "skipped": "a .gz copy already exists"}

    made = _write_copy(path, tmp, dst, st, name)
    if isinstance(made, dict):
        return made
    n_in = made
    _fsync_dir(root)
    if not os.path.samestat(st, os.lstat(path)):
        return {"file": name, "skipped": "the file was replaced; original left alone"}
    os.unlink(path)  # the one thing this driver deletes: the original, after its .gz is written, fsynced and checked
    return {"file": name, "bytes_before": n_in, "bytes_after": os.lstat(dst).st_size}


def _write_copy(path: str, tmp: str, dst: str, st: os.stat_result, name: str) -> int | dict:
    """Write `dst` (a gzip of `path`) through `tmp`: fsynced, read back and size-checked before it gets its name.
    Returns the original's size, or a result dict when the file is to be left alone."""
    src_fd = os.open(path, os.O_RDONLY | _O_FLAGS)
    try:
        fst = os.fstat(src_fd)
        if not os.path.samestat(st, fst):
            return _refused(name, "changed while being opened")
        try:
            tmp_fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _O_FLAGS, 0o600)
        except FileExistsError:
            raise StepFailed(f"{name}: a leftover {name}.gz.tmp is in the way; remove it by hand") from None
        try:
            with os.fdopen(tmp_fd, "wb") as fout, os.fdopen(src_fd, "rb", closefd=False) as fin:
                n_in = 0
                with gzip.GzipFile(filename="", mode="wb", fileobj=fout, compresslevel=6,
                                   mtime=int(fst.st_mtime)) as gz:
                    while chunk := fin.read(CHUNK):
                        n_in += len(chunk)
                        gz.write(chunk)
                fout.flush()
                os.fsync(fout.fileno())
            n_back = 0
            with gzip.open(tmp, "rb") as check:
                while chunk := check.read(CHUNK):
                    n_back += len(chunk)
            after = os.fstat(src_fd)
            if n_back != n_in or n_in != fst.st_size or after.st_size != fst.st_size                     or after.st_mtime_ns != fst.st_mtime_ns:
                raise StepFailed(f"{name}: changed while being compressed, or the compressed copy does not match "
                                 f"(read {n_in}, copy holds {n_back}, file is {after.st_size}); nothing deleted")
            os.chmod(tmp, stat.S_IMODE(fst.st_mode))
            os.utime(tmp, ns=(fst.st_atime_ns, fst.st_mtime_ns))
            linked = False
            try:
                os.link(tmp, dst)
                linked = True
            except FileExistsError:
                return {"file": name, "skipped": "a .gz copy appeared meanwhile"}
            except OSError:
                if os.path.lexists(dst):
                    return {"file": name, "skipped": "a .gz copy appeared meanwhile"}
            if not linked:  # a filesystem without hard links: rename, never over an existing copy
                os.rename(tmp, dst)
            return n_in
        finally:
            try:
                os.unlink(tmp)
            except FileNotFoundError:
                pass
    finally:
        os.close(src_fd)  # closed before the caller deletes the original (Windows refuses to delete an open file)


def _fsync_dir(root: str) -> None:
    if not hasattr(os, "O_DIRECTORY"):
        return
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
