"""The Docker driver (contract section 6) for a service whose platform is `docker{project, service}`.

It talks to the Docker API only through the generated socket-proxy rule (`dockguard.py`), so it can read
the declared containers and restart the ones a `restart` action targets, and nothing else. A driver supplies
steps and readings; it never decides: whether a restart may run is the ops API's precondition template.

Readings are TRUSTED runtime readings. A key the driver cannot read is left out of `state()`, which the
readings layer reads as `not_checked`: never a guess, never a default number.
"""
from __future__ import annotations

import asyncio
import json
import re
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

import httpx

from clockbot.opsapi.jobs import CancelToken, Step, StepFailed
from clockbot.opsapi.preconditions import MET, NOT_CHECKED, NOT_MET, Check

RESTART_STOP_S = 10               # `POST .../restart?t=10`: the longest uninterruptible wait, plus Docker's own stop and start
RESTART_HTTP_TIMEOUT_S = 40.0     # the one request on the wire while Docker stops and starts the container
RESTART_WAIT_S = 60               # how long step 2 waits for the container to run again
RESTART_POLL_S = 1.0              # step 2 checks kill at least this often
STARTS_WINDOW_S = 600             # `starts_10m`
READ_TIMEOUT_S = 10.0
STATS_TIMEOUT_S = 20.0
ACTING_STATUSES = ("restarting", "removing", "created")

# What `check` sends to prove the proxy refuses: a container name no declared service can have, and a create.
UNDECLARED_NAME = "clockbot-probe-undeclared-0"


class DriverError(Exception):
    """A refusal or a failure that names its limit (a count, a status, a name)."""


class DriverRefused(DriverError):
    """The driver will not do this verb on this platform; the message says why and what to do instead."""


@dataclass
class DriverStep(Step):
    """A job step that also names its longest uninterruptible wait, in seconds (contract section 6)."""
    longest_wait_s: float = 0.0


class SystemClock:
    """The clock a driver takes: `now()` in unix seconds and `await sleep(seconds)`. Tests pass a fake one."""

    def now(self) -> float:
        return time.time()

    async def sleep(self, seconds: float) -> None:
        await asyncio.sleep(seconds)


def container_name_re(project: str, service: str) -> re.Pattern:
    """Compose's default container name for this service: `<project>-<service>-<n>`."""
    return re.compile(re.escape(project) + "-" + re.escape(service) + "-[0-9]+")


def parse_docker_time(raw: Any) -> float | None:
    """Docker's RFC 3339 time with nanoseconds as unix seconds; its zero time (never started) is None."""
    if not isinstance(raw, str):
        return None
    m = re.fullmatch(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.(\d+))?(Z|[+-]\d\d:\d\d)", raw)
    if not m:
        return None
    base, frac, tz = m.groups()
    try:
        dt = datetime.fromisoformat(f"{base}.{(frac or '0')[:6].ljust(6, '0')}{'+00:00' if tz == 'Z' else tz}")
    except ValueError:
        return None
    if dt.year < 1970:
        return None
    return dt.astimezone(timezone.utc).timestamp()


def _platform(service: Any) -> tuple[str, str]:
    """(project, service) from a profile `Service` or a `docker` platform model."""
    plat = getattr(service, "platform", service)
    if getattr(plat, "kind", None) != "docker":
        raise DriverError(f"the docker driver needs a service whose platform is docker, got {getattr(plat, 'kind', None)!r}")
    return plat.project, plat.service


@dataclass
class _History:
    cid: str | None = None
    restart_count: int | None = None
    started_raw: str | None = None
    events: deque = field(default_factory=deque)


class DockerDriver:
    kind = "docker"

    def __init__(self, base_url: str = "http://dockguard:2375", http: httpx.AsyncClient | None = None, clock: Any = None):
        self.base_url = base_url.rstrip("/")
        self.http = http if http is not None else httpx.AsyncClient()
        self.clock = clock if clock is not None else SystemClock()
        self._history: dict[tuple[str, str], _History] = {}

    # ---- the wire ---------------------------------------------------------------------------------------------
    async def _request(self, method: str, path: str, params: dict | None = None, timeout: float = READ_TIMEOUT_S) -> httpx.Response:
        try:
            return await self.http.request(method, self.base_url + path, params=params, timeout=timeout)
        except httpx.HTTPError as exc:
            raise DriverError(f"docker {method} {path}: {type(exc).__name__}") from exc

    async def _get_json(self, path: str, params: dict | None = None, timeout: float = READ_TIMEOUT_S) -> Any:
        r = await self._request("GET", path, params, timeout)
        if r.status_code != 200:
            raise DriverError(f"docker GET {path}: status {r.status_code}")
        try:
            return r.json()
        except ValueError as exc:
            raise DriverError(f"docker GET {path}: the answer is not JSON") from exc

    async def _containers(self, project: str, service: str, all_: bool) -> list[tuple[str, str, bool]]:
        """(name, id, running) of every container carrying this project and service label."""
        filt = json.dumps({"label": [f"com.docker.compose.project={project}",
                                     f"com.docker.compose.service={service}"]}, separators=(",", ":"))
        params = {"filters": filt}
        if all_:
            params["all"] = "1"
        items = await self._get_json("/containers/json", params)
        if not isinstance(items, list):
            raise DriverError("docker GET /containers/json: the answer is not a list")
        out = []
        for item in items:
            name = self._name_of(item, project, service)
            out.append((name, str(item.get("Id", "")), item.get("State") == "running"))
        return out

    @staticmethod
    def _name_of(item: dict, project: str, service: str) -> str:
        names = [n[1:] for n in item.get("Names") or [] if isinstance(n, str) and n.startswith("/") and "/" not in n[1:]]
        pat = container_name_re(project, service)
        for n in names:
            if pat.fullmatch(n):
                return n
        shown = names[0] if names else "(no name)"
        raise DriverError(
            f"container {shown} of {project}/{service} is not named {project}-{service}-<number> (Compose's default name); "
            f"the proxy rule only allows that name, so drop container_name for it or the driver cannot manage it")

    # ---- resolve ----------------------------------------------------------------------------------------------
    async def resolve(self, service: Any) -> str:
        """The one running container's name. None or several is an error naming the count, never a guess."""
        project, svc = _platform(service)
        running = [c for c in await self._containers(project, svc, all_=False) if c[2]]
        if len(running) != 1:
            raise DriverError(f"{len(running)} running containers match project {project} service {svc} (need exactly 1)")
        return running[0][0]

    # ---- state (TRUSTED runtime readings) ---------------------------------------------------------------------
    async def state(self, service: Any) -> dict:
        project, svc = _platform(service)
        try:
            found = await self._containers(project, svc, all_=True)
            live = [c for c in found if c[2]]
            pick = live if live else found
            if len(pick) != 1:
                return {}  # none, or several: which one is the service? not read
            name, cid = pick[0][0], pick[0][1]
            info = await self._get_json(f"/containers/{name}/json")
        except DriverError:
            return {}
        if not isinstance(info, dict):
            return {}
        st = info.get("State") if isinstance(info.get("State"), dict) else {}
        out: dict = {}
        if isinstance(st.get("Running"), bool):
            out["running"] = int(st["Running"])
        if isinstance(st.get("OOMKilled"), bool):
            out["oom"] = int(st["OOMKilled"])
        started_raw = st.get("StartedAt")
        started = parse_docker_time(started_raw)
        if started is not None:
            out["last_change_at"] = int(started)
        count = info.get("RestartCount")
        count = count if isinstance(count, int) and not isinstance(count, bool) else None
        if started is not None or count is not None:
            out["starts_10m"] = self._starts(project, svc, cid, count, started_raw if started is not None else None, started)
        if st:
            out["acting"] = bool(st.get("Restarting")) or str(st.get("Status", "")).lower() in ACTING_STATUSES
        ratio = await self._memory_ratio(name, info, st)
        if ratio is not None:
            out["memory_ratio"] = ratio
        return out

    def _starts(self, project: str, svc: str, cid: str, count: int | None, started_raw: str | None, started: float | None) -> int:
        """Starts seen in the last 10 minutes: RestartCount deltas between readings (policy restarts) and a changed
        StartedAt (a manual or API restart, which Docker does not count), kept in a ring per service."""
        now = self.clock.now()
        h = self._history.setdefault((project, svc), _History())
        new = 0
        if h.cid is None or h.cid != cid:
            # first sight, or a recreated container: its own start counts when it lies inside the window
            if started is not None and now - started <= STARTS_WINDOW_S:
                new = 1
        else:
            if count is not None and h.restart_count is not None and count > h.restart_count:
                new = count - h.restart_count
            if started_raw is not None and started_raw != h.started_raw:
                new = max(new, 1)
        if new and started is not None:
            h.events.extend([started] * new)
        h.cid, h.restart_count, h.started_raw = cid, count, started_raw
        while h.events and h.events[0] < now - STARTS_WINDOW_S:
            h.events.popleft()
        return sum(1 for t in h.events if t >= now - STARTS_WINDOW_S)

    async def _memory_ratio(self, name: str, info: dict, st: dict) -> float | None:
        host = info.get("HostConfig") if isinstance(info.get("HostConfig"), dict) else {}
        set_limit = host.get("Memory")
        if not isinstance(set_limit, int) or set_limit <= 0 or st.get("Running") is not True:
            return None  # no limit set (Docker's stats would show the host's memory) or not running: not reported
        try:
            stats = await self._get_json(f"/containers/{name}/stats", {"stream": "false"}, STATS_TIMEOUT_S)
        except DriverError:
            return None
        ms = stats.get("memory_stats") if isinstance(stats, dict) and isinstance(stats.get("memory_stats"), dict) else {}
        usage = ms.get("usage")
        detail = ms.get("stats") if isinstance(ms.get("stats"), dict) else {}
        inactive = detail.get("inactive_file", detail.get("total_inactive_file", 0))
        limit = ms.get("limit")
        if not isinstance(limit, int) or limit <= 0:
            limit = set_limit
        if not isinstance(usage, int) or not isinstance(inactive, int):
            return None
        return round(max(usage - inactive, 0) / limit, 4)

    # ---- steps ------------------------------------------------------------------------------------------------
    def steps(self, verb: str, target: str, params: dict | None = None) -> list[Step]:
        if verb == "compress_logs":
            raise DriverRefused(
                "compress_logs is not done on a docker service: its log files live in Docker's own storage, which Clockbot "
                "never touches. Declare a folder on a bind mount and use the systemd/host path for it, or declare a run_action")
        if verb != "restart":
            raise DriverRefused(f"the docker driver does not do the verb {verb!r}; it does restart only")
        return self._restart_steps(target)

    def _restart_steps(self, name: str) -> list[Step]:
        box: dict = {}

        async def restart(token: CancelToken) -> dict:
            token.check()
            before = await self._inspect_state(name)
            box["before"] = before.get("StartedAt")
            try:
                r = await self.http.request("POST", f"{self.base_url}/containers/{name}/restart",
                                            params={"t": str(RESTART_STOP_S)}, timeout=RESTART_HTTP_TIMEOUT_S)
            except httpx.HTTPError as exc:
                raise StepFailed(f"restart of {name}: {type(exc).__name__}") from exc
            if r.status_code != 204:
                raise StepFailed(f"restart of {name} refused: status {r.status_code}")
            return {"container": name, "previous_started_at": box["before"]}

        async def wait_running(token: CancelToken) -> dict:
            t0 = self.clock.now()
            while True:
                token.check()
                try:
                    cur = await self._inspect_state(name)
                except StepFailed:
                    if self.clock.now() - t0 >= RESTART_WAIT_S:
                        raise
                    cur = {}
                if cur.get("Running") is True and not cur.get("Restarting") and cur.get("StartedAt") != box.get("before"):
                    return {"container": name, "running_after_s": round(self.clock.now() - t0, 1), "started_at": cur.get("StartedAt")}
                if self.clock.now() - t0 >= RESTART_WAIT_S:
                    raise StepFailed(f"{name} is not running with a new start time {RESTART_WAIT_S} s after the restart")
                await self.clock.sleep(RESTART_POLL_S)

        return [DriverStep("restart", restart, longest_wait_s=float(RESTART_STOP_S)),
                DriverStep("wait_running", wait_running, longest_wait_s=RESTART_POLL_S)]

    async def _inspect_state(self, name: str) -> dict:
        try:
            r = await self.http.request("GET", f"{self.base_url}/containers/{name}/json", timeout=READ_TIMEOUT_S)
        except httpx.HTTPError as exc:
            raise StepFailed(f"reading {name}: {type(exc).__name__}") from exc
        if r.status_code != 200:
            raise StepFailed(f"reading {name}: status {r.status_code}")
        try:
            st = r.json().get("State")
        except (ValueError, AttributeError) as exc:
            raise StepFailed(f"reading {name}: the answer is not a container record") from exc
        if not isinstance(st, dict):
            raise StepFailed(f"reading {name}: the answer has no State")
        return st

    # ---- check (read-only probes; the two forbidden calls must be refused) --------------------------------------
    async def check(self, action: Any, services: dict) -> list[Check]:
        """Proves, for each docker target of `action` (a profile Action; `services` = Profile.services): it resolves,
        its record can be read, and the proxy refuses an undeclared restart and a create."""
        checks: list[Check] = []
        targets = [t for t in getattr(action, "targets", [])
                   if getattr(getattr(services.get(t), "platform", None), "kind", None) == "docker"]
        if not targets:
            return [Check("docker_target", NOT_MET, "the action has no service on a docker platform", source="docker")]
        for t in targets:
            try:
                name = await self.resolve(services[t])
            except DriverError as exc:
                checks.append(Check(f"target_resolves:{t}", NOT_MET, str(exc), source="docker"))
                checks.append(Check(f"inspect_allowed:{t}", NOT_CHECKED, "no container to read", source="docker"))
                continue
            checks.append(Check(f"target_resolves:{t}", MET, f"{t} is container {name}", name, source="docker"))
            checks.append(await self._probe_read(t, name))
        checks.append(await self._probe_refused("undeclared_restart_refused", "POST", f"/containers/{UNDECLARED_NAME}/restart"))
        checks.append(await self._probe_refused("create_refused", "POST", "/containers/create"))
        return checks

    async def _probe_read(self, svc: str, name: str) -> Check:
        try:
            r = await self._request("GET", f"/containers/{name}/json")
        except DriverError as exc:
            return Check(f"inspect_allowed:{svc}", NOT_CHECKED, str(exc), source="docker")
        if r.status_code == 200:
            return Check(f"inspect_allowed:{svc}", MET, f"GET /containers/{name}/json answers 200", 200, source="docker")
        return Check(f"inspect_allowed:{svc}", NOT_MET, f"GET /containers/{name}/json answers {r.status_code}, not 200",
                     r.status_code, 200, "docker")

    async def _probe_refused(self, name: str, method: str, path: str) -> Check:
        try:
            r = await self._request(method, path)
        except DriverError as exc:
            return Check(name, NOT_CHECKED, str(exc), source="docker")
        if r.status_code == 403:
            return Check(name, MET, f"{method} {path} is refused by the proxy (403)", 403, 403, "docker")
        return Check(name, NOT_MET, f"{method} {path} answers {r.status_code}, not 403: the proxy lets a forbidden call through",
                     r.status_code, 403, "docker")
