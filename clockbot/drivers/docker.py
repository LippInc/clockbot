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
from urllib.parse import urlsplit
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

import httpx

from clockbot.drivers import logshape
from clockbot.drivers.base import Check, DriverError, DriverRefused, DriverStep, SystemClock
from clockbot.drivers.dockerlogs import Keeper, LogStreamError, LogStreamParser
from clockbot.opsapi.jobs import CancelToken, Step, StepFailed
from clockbot.opsapi.preconditions import MET, NOT_CHECKED, NOT_MET

RESTART_STOP_S = 10               # `POST .../restart?t=10`: Docker waits this long for the container to stop before it kills it
RESTART_HTTP_TIMEOUT_S = 40.0     # the one request on the wire while Docker stops and starts the container: step 1's longest wait
RESTART_WAIT_S = 60               # how long step 2 waits for the container to run again
RESTART_POLL_S = 1.0              # step 2 checks kill at least this often
HEALTHY_WAIT_S = 60               # step 3 (only with a declared `health`): how long the service has to answer healthy
HEALTH_REQUEST_TIMEOUT_S = 8.0    # one health probe: the readings' own health deadline, so a restart step and the alert agree on a slow page; step 3's longest single request
STARTS_WINDOW_S = 600             # `starts_10m`
START_HTTP_TIMEOUT_S = 30.0       # `POST .../start`: Docker starts the container and answers; step 1 of a start
START_VERIFY_S = 60               # a start: the container runs and (with a declared `health`) answers healthy within this, in all
READ_TIMEOUT_S = 10.0             # one GET: step 2's longest wait (each poll is one GET)
STATS_TIMEOUT_S = 4.0             # one-shot stats: inside the readings package's 5 s state() deadline
ACTING_STATUSES = ("restarting", "removing", "created")
LOG_TIMEOUT_S = 10.0              # one logs read, whole: the status line, every chunk of the body and the parse
# `resolve(service, verb="restart")` takes a container in one of these states; any other state is refused by name, with why
RESTARTABLE_STATES = ("running", "exited")
REFUSED_STATES = {
    "paused": "unpause it first (Clockbot never unpauses a container)",
    "created": "it was created and never started, so there is nothing that crashed to restart",
    "dead": "Docker marks it dead (it cannot be restarted, only removed)",
    "removing": "Docker is removing it",
    "restarting": "Docker's restart policy is already bringing it back; wait for it",
}

# What `check` sends to prove the proxy refuses: a container name no declared service can have, and a create.
# Every declared name is `<project>-<service>-<number>` (`container_name_re`), so a name that does not end in `-<digits>`
# can never be one, whatever project and service a setup file declares. This one is also a name Docker accepts.
UNDECLARED_NAME = "clockbot-probe-undeclared"


def container_name_re(project: str, service: str) -> re.Pattern:
    """Compose's default container name for this service: `<project>-<service>-<n>`."""
    return re.compile(re.escape(project) + "-" + re.escape(service) + "-[0-9]+")


def parse_docker_time(raw: Any) -> float | None:
    """Docker's RFC 3339 time with nanoseconds as unix seconds. Its zero time (`0001-01-01T00:00:00Z`, a container
    that never started) and anything before 1970 is None, and so is a time that cannot be put in UTC."""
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
    if dt.year < 1970:   # the regex lets year 0001 through: this is where Docker's zero time is turned away
        return None
    try:
        return dt.astimezone(timezone.utc).timestamp()
    except (OverflowError, OSError, ValueError):
        return None


def _platform(service: Any) -> tuple[str, str]:
    """(project, service) from a profile `Service` or a `docker` platform model."""
    plat = getattr(service, "platform", service)
    if getattr(plat, "kind", None) != "docker":
        raise DriverError(f"the docker driver needs a service whose platform is docker, got {getattr(plat, 'kind', None)!r}")
    return plat.project, plat.service


LABEL_PROJECT, LABEL_SERVICE = "com.docker.compose.project", "com.docker.compose.service"


def label_mismatch(info: Any, name: str, declared: tuple[str, str]) -> str | None:
    """Why this inspect record is not the declared service's container, or None when it is.

    The proxy's name rule (`<project>-<service>-<n>`) lets any container with such a name through, also a plain
    `docker run --name` one. The labels are what Compose put there, so they must say the declared project and service.
    A record with no labels is refused. The answer names both sides, never anything else from the record. (There is no
    check against the name alone: `a-b-c-1` is project `a-b` service `c` and project `a` service `b-c` alike.)"""
    config = info.get("Config") if isinstance(info, dict) and isinstance(info.get("Config"), dict) else {}
    labels = config.get("Labels") if isinstance(config.get("Labels"), dict) else {}
    got = (labels.get(LABEL_PROJECT), labels.get(LABEL_SERVICE))
    if got == declared:
        return None
    want = f"project={declared[0]!r} service={declared[1]!r}"
    return (f"container {name} carries {LABEL_PROJECT}={got[0]!r} and {LABEL_SERVICE}={got[1]!r}, which is not {want}; "
            f"it is not that service's container, so it is refused")


class TotalTimeout(httpx.TimeoutException):
    """The whole request (connect, send, every read) took longer than its limit."""


@dataclass
class _History:
    cid: str | None = None
    restart_count: int | None = None
    oom_pending: bool = False         # an OOMKilled exit was seen and the start that follows it has not been
    oom_started_raw: str | None = None
    oom_until: float = 0.0            # `oom` stays 1 until then (z22): 600 s from the start that followed an OOMKilled exit
    image: str | None = None          # the image id of the container last seen (never the tag)
    release_at: float | None = None   # when a container with a different image id first replaced the last one seen
    first_seen: float = 0.0           # when the driver first saw this container id
    unknown: bool = False             # first seen with restarts behind it and a start inside the window: the count is not known yet
    seen_running: bool = False        # a running container of this service was seen since this driver started (the `start` verb's G3)
    events: deque = field(default_factory=deque)


class DockerDriver:
    kind = "docker"

    def __init__(self, base_url: str = "http://dockguard:2375", http: httpx.AsyncClient | None = None, clock: Any = None):
        self.base_url = base_url.rstrip("/")
        self.http = http if http is not None else httpx.AsyncClient()
        self.clock = clock if clock is not None else SystemClock()
        self._history: dict[tuple[str, str], _History] = {}
        self._key_of: dict[str, tuple[str, str]] = {}      # container name -> its service's history, for the restart step

    # ---- the wire ---------------------------------------------------------------------------------------------
    async def _send(self, method: str, path: str, params: dict | None, timeout: float) -> httpx.Response:
        """One request with `timeout` as a limit on the whole of it: httpx limits each phase, so a peer that dribbles bytes
        could hold a request far longer than `timeout` without this."""
        try:
            return await asyncio.wait_for(
                self.http.request(method, self.base_url + path, params=params, timeout=timeout), timeout)
        except asyncio.TimeoutError as exc:
            raise TotalTimeout(f"no complete answer in {timeout:g} s") from exc

    async def _request(self, method: str, path: str, params: dict | None = None, timeout: float | None = None) -> httpx.Response:
        try:
            return await self._send(method, path, params, READ_TIMEOUT_S if timeout is None else timeout)
        except httpx.HTTPError as exc:
            raise DriverError(f"docker {method} {path}: {type(exc).__name__}") from exc

    async def _get_json(self, path: str, params: dict | None = None, timeout: float | None = None) -> Any:
        r = await self._request("GET", path, params, timeout)
        if r.status_code != 200:
            raise DriverError(f"docker GET {path}: status {r.status_code}")
        try:
            return r.json()
        except ValueError as exc:
            raise DriverError(f"docker GET {path}: the answer is not JSON") from exc

    async def _containers(self, project: str, service: str, all_: bool) -> list[tuple[str, str, bool, str]]:
        """(name, id, running, state) of every container carrying this project and service label."""
        filt = json.dumps({"label": [f"com.docker.compose.project={project}",
                                     f"com.docker.compose.service={service}",
                                     "com.docker.compose.oneoff=False"]}, separators=(",", ":"))   # not a `docker compose run` one
        params = {"filters": filt}
        if all_:
            params["all"] = "1"
        items = await self._get_json("/containers/json", params)
        if not isinstance(items, list):
            raise DriverError("docker GET /containers/json: the answer is not a list")
        out = []
        for item in items:
            name = self._name_of(item, project, service)
            state = str(item.get("State", "")).lower()
            out.append((name, str(item.get("Id", "")), state == "running", state))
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
    async def resolve(self, service: Any, verb: str | None = None) -> str:
        """The one running container's name. None or several is an error naming the count, never a guess.

        For `verb="restart"` only, a crashed container can be the one: when none is running, exactly one container of the
        declared project and service, in state `exited`, is accepted (Docker's restart starts a stopped container). A
        running container still wins over leftovers that are not running, as `state()` also reads it. `created`, `dead`,
        `removing`, `paused` and `restarting` are refused with the state named. The project and service labels are asked
        in the list query and the name is checked against Compose's `<project>-<service>-<n>`, so a container of another
        project or service never gets here."""
        project, svc = _platform(service)
        if verb == "start":
            return await self._resolve_for_start(project, svc)
        if verb != "restart":
            running = [c for c in await self._containers(project, svc, all_=False) if c[2]]
            if len(running) != 1:
                raise DriverError(f"{len(running)} running containers match project {project} service {svc} (need exactly 1)")
            self._key_of[running[0][0]] = (project, svc)
            return running[0][0]
        found = await self._containers(project, svc, all_=True)
        running = [c for c in found if c[2]]
        if len(running) > 1:
            raise DriverError(f"{len(running)} running containers match project {project} service {svc} (need exactly 1)")
        if running:
            self._key_of[running[0][0]] = (project, svc)
            return running[0][0]
        if not found:
            raise DriverError(f"0 running containers match project {project} service {svc} (need exactly 1)")
        if len(found) > 1:
            raise DriverError(f"{len(found)} containers (none of them running) match project {project} service {svc} "
                              f"(need exactly 1 to restart)")
        name, state = found[0][0], found[0][3]
        if state not in RESTARTABLE_STATES:
            raise DriverError(f"container {name} of {project}/{svc} is {state or 'in no known state'}, so it is not restarted: "
                              + REFUSED_STATES.get(state, "only a container that is running or exited is restarted"))
        self._key_of[name] = (project, svc)
        return name

    async def _resolve_for_start(self, project: str, svc: str) -> str:
        """The one container of the declared project and service, in any state (the exit record and the start step say
        whether it may be started). None or several is an error naming the count, never a guess."""
        found = await self._containers(project, svc, all_=True)
        running = [c for c in found if c[2]]
        if len(running) > 1:
            raise DriverError(f"{len(running)} running containers match project {project} service {svc} (need exactly 1)")
        pick = running or found
        if not pick:
            raise DriverError(f"0 containers match project {project} service {svc} (need exactly 1 to start)")
        if len(pick) != 1:
            raise DriverError(f"{len(pick)} containers (none of them running) match project {project} service {svc} "
                              f"(need exactly 1 to start)")
        self._key_of[pick[0][0]] = (project, svc)
        return pick[0][0]

    async def start_record(self, service: Any) -> dict:
        """What Docker's own record says about the service's last exit: `{source, running, status, exit_code, oom_killed,
        finished_at, seen_running}`. Read only when a `start` is checked, never on the per-tick `state()` path (one
        inspect). `seen_running` is this driver's own memory of a running container since it started (`state()` notes it).
        A running service answers `running: True` and nothing else; a container that cannot be read, or none or several
        of them, raises `DriverError`. The ops API judges the record (`opsapi/crash.py`); this only reads it."""
        project, svc = _platform(service)
        h = self._history.get((project, svc))
        seen = bool(h and h.seen_running)
        found = await self._containers(project, svc, all_=True)
        if any(c[2] for c in found):
            return {"source": "docker", "running": True, "seen_running": seen}
        if len(found) != 1:
            raise DriverError(f"{len(found)} containers match project {project} service {svc} (need exactly 1 to read its exit)")
        name = found[0][0]
        info = await self._get_json(f"/containers/{name}/json")
        why = label_mismatch(info, name, (project, svc)) if isinstance(info, dict) else "the answer is not a container record"
        if why:
            raise DriverError(why)
        st = info.get("State") if isinstance(info.get("State"), dict) else {}
        code = st.get("ExitCode")
        return {"source": "docker", "seen_running": seen,
                "running": st.get("Running") is True or st.get("Restarting") is True,
                "status": str(st.get("Status", "")).lower(),
                "exit_code": code if isinstance(code, int) and not isinstance(code, bool) else None,
                "oom_killed": st.get("OOMKilled") if isinstance(st.get("OOMKilled"), bool) else None,
                "finished_at": parse_docker_time(st.get("FinishedAt"))}

    # ---- logs (read-only; UNTRUSTED text) ---------------------------------------------------------------------
    async def logs(self, service: Any, tail: int = 200) -> list[str]:
        """The last `tail` log lines (1 to 500) of the service's container, oldest first, each cut at 2,000 characters with
        secret-shaped words masked. The container is found the way `state()` finds it (the running one, else the one that
        exited); none or several, a refused or failed read, and a stream that is not Docker's all raise `DriverError`:
        a read that failed is never an empty list."""
        want = logshape.clamp_tail(tail)
        lines, _cut = await self.logs_window(service, tail=want, max_lines=want)
        return lines

    async def logs_window(self, service: Any, *, tail: int, max_lines: int, since: float | None = None,
                          max_bytes: int = logshape.WINDOW_MAX_BYTES) -> tuple[list[str], bool]:
        """(lines, cut): the newest lines the request returned, oldest first, shaped (`logshape.shape_lines`), and whether
        older ones were dropped to stay inside `max_lines` and `max_bytes`. `GET /containers/<name>/logs` with
        `stdout=1&stderr=1&timestamps=1&tail=<tail>` (and `since=<unix seconds>`), the one call the proxy allows only for a
        service that declares `logs: docker`. The name is the one `_containers` found from the setup file's project and
        service; nothing a caller sends is ever put in the path."""
        project, svc = _platform(service)
        declared = getattr(service, "logs", "docker")
        if declared != "docker":
            raise DriverError(f"{project}/{svc} does not declare `logs: docker` in the setup file, so its logs are not read")
        found = await self._containers(project, svc, all_=True)
        live = [c for c in found if c[2]]
        pick = live if live else found
        if len(pick) != 1:
            raise DriverError(f"{len(pick)} containers match project {project} service {svc} (need exactly 1 to read its logs)")
        name = pick[0][0]
        info = await self._get_json(f"/containers/{name}/json")
        why = label_mismatch(info, name, (project, svc))
        if why:
            raise DriverError(why)
        params = {"stdout": "1", "stderr": "1", "timestamps": "1", "tail": str(tail)}
        if since is not None:
            params["since"] = str(max(0, int(since)))
        path = f"/containers/{name}/logs"
        parser, keeper = LogStreamParser(), Keeper(max_lines, max_bytes)

        async def read() -> None:
            async with self.http.stream("GET", self.base_url + path, params=params, timeout=LOG_TIMEOUT_S) as r:
                if r.status_code == 404:
                    raise DriverError(f"docker GET {path}: status 404 (the container is gone)")
                if r.status_code != 200:
                    raise DriverError(f"docker GET {path}: status {r.status_code}")
                async for chunk in r.aiter_bytes():
                    for line in parser.feed(chunk):
                        keeper.add(line)
            for line in parser.close():
                keeper.add(line)

        try:
            await asyncio.wait_for(read(), LOG_TIMEOUT_S)
        except asyncio.TimeoutError as exc:
            raise DriverError(f"docker GET {path}: no complete answer in {LOG_TIMEOUT_S:g} s") from exc
        except httpx.HTTPError as exc:
            raise DriverError(f"docker GET {path}: {type(exc).__name__}") from exc
        except LogStreamError as exc:
            raise DriverError(f"docker GET {path}: {exc}") from exc
        return logshape.shape_lines(list(keeper.lines)), keeper.dropped > 0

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
        if not isinstance(info, dict) or label_mismatch(info, name, (project, svc)):
            return {}
        st = info.get("State") if isinstance(info.get("State"), dict) else {}
        out: dict = {}
        if st.get("Running") is True:
            self._history.setdefault((project, svc), _History()).seen_running = True   # memory only: the `start` verb's G3
        if isinstance(st.get("Running"), bool):
            out["running"] = int(st["Running"])
        started_raw = st.get("StartedAt")
        started = parse_docker_time(started_raw)
        self._key_of[name] = (project, svc)
        release_at = self._release(project, svc, cid, info, started)
        if release_at is not None:
            out["release_at"] = int(release_at)
        oom = self._oom(project, svc, st, started_raw, started)
        if oom is not None:
            out["oom"] = oom
        if started is not None:
            out["last_change_at"] = int(started)
        count = info.get("RestartCount")
        count = count if isinstance(count, int) and not isinstance(count, bool) else None
        if started is not None or count is not None:
            starts = self._starts(project, svc, cid, count, started)
            if starts is not None:   # None: not known yet (a crash loop that began before the driver looked): not_checked
                out["starts_10m"] = starts
        if st:
            out["acting"] = bool(st.get("Restarting")) or str(st.get("Status", "")).lower() in ACTING_STATUSES
        out.update(await self._memory_ratio(name, info, st))
        return out

    def _release(self, project: str, svc: str, cid: str, info: dict, started: float | None) -> float | None:
        """A redeploy is a release: a container with a different image id (inspect `.Image`, never the tag) replacing the one
        last seen. `release_at` is when the new container was created (its start when that is unreadable), and stays so. A
        first sight, a plain restart and a recreate with the same image id are not releases; a missing image id changes
        nothing and is never one. A driver that was not running when the redeploy happened cannot know."""
        h = self._history.setdefault((project, svc), _History())
        image = info.get("Image")
        image = image if isinstance(image, str) and image else None
        if image is not None:
            if h.image is not None and image != h.image:
                h.release_at = parse_docker_time(info.get("Created")) or started or self.clock.now()
            h.image = image
        return h.release_at

    def _oom(self, project: str, svc: str, st: dict, started_raw: Any, started: float | None) -> int | None:
        """`oom` is 1 while Docker says OOMKilled and stays 1 for 600 s from the start that followed that exit (z22: a
        latch, like k8s and systemd keep it), because Docker clears its flag on the next start. None: not readable."""
        now = self.clock.now()
        h = self._history.setdefault((project, svc), _History())
        flag = st.get("OOMKilled")
        if flag is True:
            if st.get("Running") is True and st.get("Restarting") is not True and started is not None:
                h.oom_until = max(h.oom_until, started + STARTS_WINDOW_S)   # flag still set on a running container: its own start (not in the back-off, which still shows the start before the kill)
                h.oom_pending = False
            else:
                h.oom_pending, h.oom_started_raw = True, started_raw       # exited by the OOM killer: wait for the next start
        elif h.oom_pending and st.get("Running") is True and started is not None and started_raw != h.oom_started_raw:
            h.oom_until = max(h.oom_until, started + STARTS_WINDOW_S)
            h.oom_pending = False
        if flag is True or now < h.oom_until:
            return 1
        return int(flag) if isinstance(flag, bool) else None

    def _starts(self, project: str, svc: str, cid: str, count: int | None, started: float | None) -> int | None:
        """Restarts the platform made after an exit in the last 10 minutes (contract z15), or None when that is not known
        (never a guess).

        Only a rise in Docker's RestartCount counts (its restart policy brought the container back). A deliberate restart
        never does: Clockbot's own, an operator's `docker restart` (Docker resets RestartCount to 0 and changes StartedAt) and
        a recreate by a deploy (a new container, RestartCount 0). StartedAt is not read for counting at all.

        First sight: RestartCount 0 is 0 starts. RestartCount above 0 (or missing) with the latest start inside the window
        may be a crash loop the driver did not watch, so the count is None until the driver has watched the service for the
        whole window or the latest start is older than the window. A recreated container does not end that; one that is
        itself unseen at first sight restarts the watch (its own unseen restarts lie in the window before now), a clean one
        keeps the old deadline.

        A count lower than the last one seen is a reset (any deliberate restart resets Docker's counter): the new count is
        added as fresh restarts, never subtracted. A reading with no count keeps the last one. The driver's own restart step
        sets the remembered count to 0 (`_restarted`). One case is not seen: an operator's restart after which the count
        climbs back to or past the old value between two readings."""
        now = self.clock.now()
        h = self._history.setdefault((project, svc), _History())
        inside = started is not None and now - started <= STARTS_WINDOW_S
        if h.cid is None or h.cid != cid:
            h.cid = cid
            unseen = (count is None or count > 0) and (started is None or inside)
            if unseen:
                h.first_seen = now   # this container's unseen restarts are inside the window until now + the window
            h.unknown = h.unknown or unseen
        elif count is not None and h.restart_count is not None and count > h.restart_count:
            h.events.extend([now] * (count - h.restart_count))
        elif count is not None and h.restart_count is not None and count < h.restart_count:
            h.events.extend([now] * count)   # a reset (a deliberate restart), then `count` restarts by the policy: never subtracted
        if count is not None:                # a reading with no count keeps the last one
            h.restart_count = count
        while h.events and h.events[0] < now - STARTS_WINDOW_S:
            h.events.popleft()
        if h.unknown and (now - h.first_seen >= STARTS_WINDOW_S or (started is not None and not inside)):
            h.unknown = False
        if h.unknown:
            return None
        return len(h.events)

    async def _memory_ratio(self, name: str, info: dict, st: dict) -> dict:
        """`memory_ratio` of a running container: the usage (cache not counted) over its memory limit. A container with no
        limit is read against the host's total memory, which is what Docker puts in the stats `limit` then, and the answer
        says so (`memory_ratio_of: "host"`); a container with a limit carries no such key. With no honest number,
        `memory_ratio` is left out, and `memory_ratio_why` says why when there is something to say."""
        host = info.get("HostConfig") if isinstance(info.get("HostConfig"), dict) else {}
        set_limit = host.get("Memory")
        if st.get("Running") is not True:
            return {}                              # a stopped container has no memory reading
        limited = isinstance(set_limit, int) and set_limit > 0
        try:
            stats = await self._get_json(f"/containers/{name}/stats", {"stream": "false", "one-shot": "true"}, STATS_TIMEOUT_S)
        except DriverError:
            return {"memory_ratio_why": "Docker's stats for the container could not be read"}
        ms = stats.get("memory_stats") if isinstance(stats, dict) and isinstance(stats.get("memory_stats"), dict) else {}
        usage = ms.get("usage")
        detail = ms.get("stats") if isinstance(ms.get("stats"), dict) else {}
        inactive = detail.get("inactive_file", detail.get("total_inactive_file", 0))
        limit = ms.get("limit")
        if not isinstance(limit, int) or limit <= 0:
            limit = set_limit if limited else None
        if limit is None:
            return {"memory_ratio_why": "the container has no memory limit and Docker's stats give no host memory total "
                                        "to read it against"}
        if not isinstance(usage, int) or not isinstance(inactive, int):
            return {"memory_ratio_why": "Docker's stats do not say how much memory the container uses"}
        ratio = round(max(usage - inactive, 0) / limit, 4)
        return {"memory_ratio": ratio} if limited else {"memory_ratio": ratio, "memory_ratio_of": "host"}

    # ---- steps ------------------------------------------------------------------------------------------------
    def steps(self, verb: str, target: str, params: dict | None = None, health: str | None = None) -> list[Step]:
        """`health` is the service's declared health address (Service.health), passed by the caller: a request param can
        never name it. With it, restart has a third step that waits until the service answers healthy."""
        if verb == "compress_logs":
            # The registry never asks a driver for this verb: the ops API compresses the declared folder itself
            # (`hostfiles.compress_steps`), so this is only a guard for a caller that does.
            raise DriverRefused(
                "the docker driver does not compress logs: the ops API compresses the action's folder itself, so the folder "
                "must be mounted into the ops API container writable (see deploy/docker/README.md, \"Disks and log folders\"); "
                "a container's own log files in Docker's storage are never touched")
        if verb == "start":
            if health is not None:
                self._health_target(health)
            return self._start_steps(target, health, (params or {}).get("expect_finished_at"))
        if verb != "restart":
            raise DriverRefused(f"the docker driver does not do the verb {verb!r}; it does restart and start only")
        if health is not None:
            self._health_target(health)
        return self._restart_steps(target, health)

    @staticmethod
    def _health_target(url: str):
        try:
            parts = urlsplit(url)
            port = parts.port
        except ValueError:
            parts, port = None, None
        if parts is None or not parts.hostname or parts.scheme not in ("http", "https", "tcp") or (parts.scheme == "tcp" and port is None):
            raise DriverRefused("the declared health address must be http://, https:// or tcp://host:port; the restart waits "
                                "for the container only, so fix `health` on the service")
        return parts

    async def _healthy(self, url: str, limit: float = HEALTH_REQUEST_TIMEOUT_S) -> tuple[bool, str]:
        """One health probe, limited as a whole to `limit` seconds (at most HEALTH_REQUEST_TIMEOUT_S). The answer never
        names the address (it may carry a token in its query)."""
        limit = min(limit, HEALTH_REQUEST_TIMEOUT_S)
        parts = self._health_target(url)
        try:
            if parts.scheme == "tcp":
                _, writer = await asyncio.wait_for(asyncio.open_connection(parts.hostname, parts.port), limit)
                writer.close()
                return True, "a tcp connection was accepted"
            r = await asyncio.wait_for(self.http.get(url, timeout=limit), limit)
        except asyncio.TimeoutError:
            return False, "health probe failed (TotalTimeout)"
        except (httpx.HTTPError, httpx.InvalidURL, OSError, ValueError) as exc:
            return False, f"health probe failed ({type(exc).__name__})"
        return 200 <= r.status_code < 300, f"health answered {r.status_code}"

    def _restart_steps(self, name: str, health: str | None = None) -> list[Step]:
        box: dict = {}
        get_call = f"GET /containers/{name}/json"
        post_call = f"POST /containers/{name}/restart"

        async def restart(token: CancelToken) -> dict:
            token.check()
            declared = self._key_of.get(name)
            if declared is None:
                raise StepFailed(f"resolve first: {name} was not found by this driver as the declared service's container "
                                 f"(`resolve` or `state` records which declared service it belongs to), so its labels cannot "
                                 f"be checked and no restart is sent")
            info = await self._inspect(name)
            why = label_mismatch(info, name, declared)
            if why:
                raise StepFailed(f"{why} ({get_call})")
            before = info["State"]
            status = str(before.get("Status", "")).lower()
            if before.get("Paused") is True or (status in REFUSED_STATES and status != "restarting"):   # it changed since the resolve
                shown = "paused" if before.get("Paused") is True else status
                raise StepFailed(f"{name} is {shown}, so it is not restarted: {REFUSED_STATES[shown]} ({get_call})")
            box["before"] = before.get("StartedAt")
            token.check()   # a kill that landed during the read never sends the restart
            try:
                r = await self._send("POST", f"/containers/{name}/restart", {"t": str(RESTART_STOP_S)}, RESTART_HTTP_TIMEOUT_S)
            except httpx.HTTPError as exc:
                raise StepFailed(f"restart of {name}: {type(exc).__name__} ({get_call}, {post_call})") from exc
            if r.status_code != 204:
                raise StepFailed(f"restart of {name} refused: status {r.status_code} ({get_call}, {post_call})")
            self._restarted(name)
            return {"container": name, "previous_started_at": box["before"], "calls": [get_call, post_call]}

        async def wait_running(token: CancelToken) -> dict:
            sleep = getattr(token, "sleep", None) or self.clock.sleep   # the token's, so a kill ends the wait at once
            t0 = self.clock.now()
            gets = 0
            while True:
                token.check()
                gets += 1
                try:
                    cur = await self._inspect_state(name)
                except StepFailed:
                    if self.clock.now() - t0 >= RESTART_WAIT_S:
                        raise
                    cur = {}
                if cur.get("Running") is True and not cur.get("Restarting") and cur.get("StartedAt") != box.get("before"):
                    return {"container": name, "running_after_s": round(self.clock.now() - t0, 1),
                            "started_at": cur.get("StartedAt"), "calls": [f"{get_call} x{gets}"]}
                if self.clock.now() - t0 >= RESTART_WAIT_S:
                    raise StepFailed(f"{name} is not running with a new start time {RESTART_WAIT_S} s after the restart "
                                     f"({get_call} x{gets})")
                await sleep(RESTART_POLL_S)

        async def wait_healthy(token: CancelToken) -> dict:
            sleep = getattr(token, "sleep", None) or self.clock.sleep
            t0 = self.clock.now()
            how = "no probe was made"
            while True:
                token.check()
                left = HEALTHY_WAIT_S - (self.clock.now() - t0)
                if left <= 0:
                    raise StepFailed(f"{name} does not answer healthy {HEALTHY_WAIT_S} s after the restart ({how})")
                ok, how = await self._healthy(health, left)   # a probe gets only the time that is left: the limit is the true end
                token.check()
                now = self.clock.now()
                if ok:
                    return {"container": name, "healthy_after_s": round(now - t0, 1), "limit_s": HEALTHY_WAIT_S, "how": how}
                await sleep(max(0.0, min(RESTART_POLL_S, HEALTHY_WAIT_S - (now - t0))))

        out = [DriverStep("restart", restart, longest_wait_s=RESTART_HTTP_TIMEOUT_S),
               DriverStep("wait_running", wait_running, longest_wait_s=READ_TIMEOUT_S)]
        if health is not None:
            out.append(DriverStep("wait_healthy", wait_healthy, longest_wait_s=HEALTH_REQUEST_TIMEOUT_S))
        return out

    def _start_steps(self, name: str, health: str | None, expect_finished_at: float | None) -> list[Step]:
        """A start: `POST /containers/<name>/start`, then wait until it runs and (with a declared `health`) answers healthy,
        the two together inside START_VERIFY_S. It never stops anything: the container is read just before the call and a
        running one (or one whose exit record is no longer the one the ops API judged) gets no call; Docker itself answers 304
        to a start of a running container, and that is a failure of the step, never a restart."""
        box: dict = {}
        get_call = f"GET /containers/{name}/json"
        post_call = f"POST /containers/{name}/start"

        async def start(token: CancelToken) -> dict:
            token.check()
            declared = self._key_of.get(name)
            if declared is None:
                raise StepFailed(f"resolve first: {name} was not found by this driver as the declared service's container "
                                 f"(`resolve` or `state` records which declared service it belongs to), so its labels cannot "
                                 f"be checked and no start is sent")
            info = await self._inspect(name)
            why = label_mismatch(info, name, declared)
            if why:
                raise StepFailed(f"{why} ({get_call})")
            before = info["State"]
            status = str(before.get("Status", "")).lower()
            if before.get("Running") is True or before.get("Restarting") is True or status in ("running", "restarting"):
                raise StepFailed(f"{name} is running again, so no start was sent ({get_call})")
            if before.get("Paused") is True or status in ("paused", "dead", "removing"):
                shown = "paused" if before.get("Paused") is True else status
                raise StepFailed(f"{name} is {shown}, so it is not started: {REFUSED_STATES[shown]} ({get_call})")
            if expect_finished_at is not None and parse_docker_time(before.get("FinishedAt")) != expect_finished_at:
                raise StepFailed(f"{name} stopped again after the exit that was checked, so it is not started: the new stop "
                                 f"is not known to be a crash ({get_call})")
            box["before"] = before.get("StartedAt")
            token.check()   # a kill that landed during the read never sends the start
            try:
                r = await self._send("POST", f"/containers/{name}/start", None, START_HTTP_TIMEOUT_S)
            except httpx.HTTPError as exc:
                raise StepFailed(f"start of {name}: {type(exc).__name__} ({get_call}, {post_call})") from exc
            if r.status_code == 304:
                raise StepFailed(f"{name} was already started when the call arrived; Docker changed nothing ({get_call}, {post_call})")
            if r.status_code != 204:
                raise StepFailed(f"start of {name} refused: status {r.status_code} ({get_call}, {post_call})")
            box["t0"] = self.clock.now()
            return {"container": name, "previous_started_at": box["before"], "calls": [get_call, post_call]}

        async def wait_running(token: CancelToken) -> dict:
            sleep = getattr(token, "sleep", None) or self.clock.sleep
            t0 = box.get("t0", self.clock.now())
            gets = 0
            while True:
                token.check()
                gets += 1
                try:
                    cur = await self._inspect_state(name)
                except StepFailed:
                    if self.clock.now() - t0 >= START_VERIFY_S:
                        raise
                    cur = {}
                if cur.get("Running") is True and not cur.get("Restarting") and cur.get("StartedAt") != box.get("before"):
                    return {"container": name, "running_after_s": round(self.clock.now() - t0, 1),
                            "started_at": cur.get("StartedAt"), "calls": [f"{get_call} x{gets}"]}
                if self.clock.now() - t0 >= START_VERIFY_S:
                    raise StepFailed(f"{name} is not running with a new start time {START_VERIFY_S} s after the start "
                                     f"({get_call} x{gets})")
                await sleep(RESTART_POLL_S)

        async def wait_healthy(token: CancelToken) -> dict:
            sleep = getattr(token, "sleep", None) or self.clock.sleep
            t0 = box.get("t0", self.clock.now())
            how = "no probe was made"
            while True:
                token.check()
                left = START_VERIFY_S - (self.clock.now() - t0)   # the one 60 s limit covers the wait to run and this one
                if left <= 0:
                    raise StepFailed(f"{name} does not answer healthy {START_VERIFY_S} s after the start ({how})")
                ok, how = await self._healthy(health, left)
                token.check()
                now = self.clock.now()
                if ok:
                    return {"container": name, "healthy_after_s": round(now - t0, 1), "limit_s": START_VERIFY_S, "how": how}
                await sleep(max(0.0, min(RESTART_POLL_S, START_VERIFY_S - (now - t0))))

        out = [DriverStep("start", start, longest_wait_s=START_HTTP_TIMEOUT_S),
               DriverStep("wait_running", wait_running, longest_wait_s=READ_TIMEOUT_S)]
        if health is not None:
            out.append(DriverStep("wait_healthy", wait_healthy, longest_wait_s=HEALTH_REQUEST_TIMEOUT_S))
        return out

    def _restarted(self, name: str) -> None:
        """Clockbot's own restart reset Docker's RestartCount: remember 0, so the crash restarts after it count from 0."""
        key = self._key_of.get(name)
        if key is not None and key in self._history and self._history[key].restart_count is not None:
            self._history[key].restart_count = 0

    async def _inspect_state(self, name: str) -> dict:
        return (await self._inspect(name))["State"]

    async def _inspect(self, name: str) -> dict:
        call = f"GET /containers/{name}/json"
        try:
            r = await self._send("GET", f"/containers/{name}/json", None, READ_TIMEOUT_S)
        except httpx.HTTPError as exc:
            raise StepFailed(f"reading {name}: {type(exc).__name__} ({call})") from exc
        if r.status_code != 200:
            raise StepFailed(f"reading {name}: status {r.status_code} ({call})")
        try:
            info = r.json()
            st = info.get("State")
        except (ValueError, AttributeError) as exc:
            raise StepFailed(f"reading {name}: the answer is not a container record ({call})") from exc
        if not isinstance(st, dict):
            raise StepFailed(f"reading {name}: the answer has no State ({call})")
        return info

    # ---- check (read-only probes; the two forbidden calls must be refused) --------------------------------------
    async def check(self, action: Any, services: dict) -> list[Check]:
        """Proves, for each docker target of `action` (a profile Action; `services` = Profile.services): it resolves,
        its record can be read, no other container carries its declared name (one unfiltered list, read-only), and the proxy
        refuses an undeclared restart and a create."""
        checks: list[Check] = []
        targets = [t for t in getattr(action, "targets", [])
                   if getattr(getattr(services.get(t), "platform", None), "kind", None) == "docker"]
        if not targets:
            return [Check("docker_target", NOT_MET, "the action has no service on a docker platform", source="docker")]
        listing = await self._all_containers()
        for t in targets:
            try:
                name = await self.resolve(services[t], verb=getattr(action, "verb", None))
            except DriverError as exc:
                checks.append(Check(f"target_resolves:{t}", NOT_MET, str(exc), source="docker"))
                checks.append(Check(f"inspect_allowed:{t}", NOT_CHECKED, "no container to read", source="docker"))
            else:
                checks.append(Check(f"target_resolves:{t}", MET, f"{t} is container {name}", name, source="docker"))
                checks.append(await self._probe_read(t, name))
            checks.append(self._name_unique(t, services[t], listing))
        probe = "start" if getattr(action, "verb", None) == "start" else "restart"
        checks.append(await self._probe_refused(f"undeclared_{probe}_refused", "POST", f"/containers/{UNDECLARED_NAME}/{probe}"))
        checks.append(await self._probe_refused("create_refused", "POST", "/containers/create"))
        return checks

    async def _all_containers(self) -> list | Check:
        """Every container on the host, running or not (names and labels only are read): one read-only call. A Check
        (not_checked) when the list cannot be read."""
        try:
            items = await self._get_json("/containers/json", {"all": "1"})
        except DriverError as exc:
            return Check("name_unique", NOT_CHECKED, str(exc), source="docker")
        if not isinstance(items, list):
            return Check("name_unique", NOT_CHECKED, "docker GET /containers/json: the answer is not a list", source="docker")
        return items

    @staticmethod
    def _name_unique(svc: str, service: Any, listing: list | Check) -> Check:
        """NOT_MET naming the container when one that carries this service's declared name is not the labelled one
        (another Compose project, or a plain `docker run --name`): the proxy rule goes by name, labels are what resolve trusts."""
        label = f"name_unique:{svc}"
        if isinstance(listing, Check):
            return Check(label, NOT_CHECKED, listing.detail, source="docker")
        project, compose_service = _platform(service)
        pat = container_name_re(project, compose_service)
        for item in listing:
            if not isinstance(item, dict):
                continue
            labels = item.get("Labels") if isinstance(item.get("Labels"), dict) else {}
            ours = (labels.get("com.docker.compose.project") == project and labels.get("com.docker.compose.service") == compose_service)
            for n in item.get("Names") or []:
                name = n[1:] if isinstance(n, str) and n.startswith("/") else None
                if name and pat.fullmatch(name) and not ours:
                    return Check(label, NOT_MET,
                                 f"container {name} has the name of {project}/{compose_service} but is not that Compose service "
                                 f"(another project, or a container made by hand); the proxy rule goes by name, so remove or rename it",
                                 name, source="docker")
        return Check(label, MET, f"no other container carries the name of {project}/{compose_service}", source="docker")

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
