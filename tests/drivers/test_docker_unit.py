"""The Docker driver against a fake Docker behind an httpx MockTransport: no real Docker, no real clock.

The fake answers the way the Docker API does for the calls the driver makes (list by label, inspect, one-shot stats,
restart) and, like the generated proxy, answers 403 to everything else, unless a test switches the proxy to leaky.
"""
from __future__ import annotations

import asyncio
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

import clockbot.drivers.base as base
import clockbot.drivers.docker as docker_mod
from clockbot.drivers.base import DriverError, DriverRefused, DriverStep
from clockbot.drivers.docker import RESTART_WAIT_S, UNDECLARED_NAME, DockerDriver, container_name_re, parse_docker_time
from clockbot.opsapi.jobs import Cancelled, CancelToken, JobRunner, Step, StepFailed
from clockbot.opsapi.oplog import Lockdown, OpsLog
from clockbot.opsapi.preconditions import MET, NOT_CHECKED, NOT_MET
from clockbot.profile import load

T0 = 1_800_000_000.0   # the fake clock's start, unix seconds
MB = 1024 * 1024
CANARY = "canary-7f3a9c-never-leave-the-driver"   # planted in the container's env and in every error body

PROFILE = """\
version: 1
app: {name: notes}
services:
  web: {platform: {kind: docker, project: notes, service: web}, health: "http://web:8000/healthz", stateless: true}
  db: {platform: {kind: docker, project: notes, service: db}, stateful: true}
  ab: {platform: {kind: docker, project: a, service: b-c}, stateless: true}
  job: {platform: {kind: systemd, unit: job.service}}
actions:
  restart_web: {verb: restart, targets: [web], mode: watch}
  restart_ab: {verb: restart, targets: [ab], mode: watch}
  restart_job: {verb: restart, targets: [job], mode: watch}
"""


def iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.") + "123456789Z"


# an inspect answer whose compose labels are the declared service's, for the tests that write their own handler
INSPECT_OK = {"State": {"StartedAt": iso(T0), "Running": True},
              "Config": {"Labels": {"com.docker.compose.project": "notes", "com.docker.compose.service": "web"}}}


class Declared(dict):
    """Stands in for `resolve` having run for each docker service of PROFILE: the driver's record of which declared service
    a container name belongs to (a restart step is refused without one)."""
    PAIRS = (("notes", "web"), ("notes", "db"), ("a", "b-c"))

    def get(self, name, default=None):
        if dict.__contains__(self, name):
            return dict.__getitem__(self, name)
        for project, service in self.PAIRS:
            if container_name_re(project, service).fullmatch(name):
                return (project, service)
        return default


def declared(driver):
    driver._key_of = Declared(driver._key_of)
    return driver


class FakeClock:
    def __init__(self, start: float = T0):
        self.t = start
        self.sleeps: list[float] = []
        self.on_sleep = None

    def now(self) -> float:
        return self.t

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.t += seconds
        if self.on_sleep:
            self.on_sleep(len(self.sleeps))


class FakeDocker:
    def __init__(self, clock: FakeClock):
        self.clock = clock
        self.containers: dict[str, dict] = {}
        self.calls: list[tuple[str, str]] = []
        self.queries: list[dict] = []
        self.stats_params: list[dict] = []   # the query of every stats call
        self.leaky = False           # a proxy that wrongly lets the forbidden calls through (Docker then answers itself)
        self.denied_prefix = ()      # paths the proxy refuses with 403
        self.fail_all = False
        self.restart_status = 204
        self.comes_back = True       # a restart brings the container up with a new StartedAt
        self.back_after_s = 0.0
        self._pending: dict[str, float] = {}
        self._ids = 0

    def _next_id(self) -> int:
        self._ids += 1        # never reused: a recreated container has a new id
        return self._ids

    def add(self, name: str, project="notes", service="web", running=True, memory=0, started_ago=3600.0, oneoff=False, created_before_start=1.0, image="sha256:aaa111", **state) -> dict:
        labels = {} if project is None else {"com.docker.compose.project": project, "com.docker.compose.service": service,
                                             "com.docker.compose.oneoff": "True" if oneoff else "False"}
        c = {
            "id": ("%064x" % self._next_id()), "project": project, "service": service, "labels": labels,
            "state": {"Status": "running" if running else "exited", "Running": running, "Restarting": False, "OOMKilled": False,
                      "StartedAt": iso(self.clock.t - started_ago), **state},
            "restart_count": 0, "image": image, "memory": memory, "created": iso(self.clock.t - started_ago - created_before_start),
            "stats": {"memory_stats": {"usage": 100 * MB, "limit": memory or 16 * 1024 * MB, "stats": {"inactive_file": 40 * MB}}},
        }
        self.containers[name] = c
        return c

    def _settle(self, name: str) -> dict:
        c = self.containers[name]
        due = self._pending.get(name)
        if due is not None and self.clock.t >= due:
            c["state"].update(Running=True, Status="running", StartedAt=iso(due))
            del self._pending[name]
        return c

    def handler(self, request: httpx.Request) -> httpx.Response:
        path, method = request.url.path, request.method
        self.calls.append((method, path))
        self.queries.append(dict(request.url.params))
        if self.fail_all:
            return httpx.Response(500, text="boom " + CANARY)
        if path.startswith(tuple(self.denied_prefix)) and self.denied_prefix:
            return httpx.Response(403, text="403 Forbidden " + CANARY)
        parts = path.strip("/").split("/")
        if method == "GET" and path == "/containers/json":
            raw = request.url.params.get("filters")
            want = {k: v for k, v in (x.split("=", 1) for x in json.loads(raw)["label"])} if raw else {}
            all_ = request.url.params.get("all") == "1"
            out = []
            for name, c in self.containers.items():
                c = self._settle(name)
                if any(c["labels"].get(k) != v for k, v in want.items()):
                    continue
                if not all_ and not c["state"]["Running"]:
                    continue
                out.append({"Id": c["id"], "Names": ["/" + name], "State": "running" if c["state"]["Running"] else "exited",
                            "Labels": c["labels"]})
            return httpx.Response(200, json=out)
        if len(parts) == 3 and parts[0] == "containers" and parts[1] in self.containers and method == "GET" and parts[2] == "json":
            c = self._settle(parts[1])
            body = {"Id": c["id"], "Image": c["image"], "Created": c["created"], "State": c["state"], "HostConfig": {"Memory": c["memory"]},
                    "Config": {"Env": [f"DB_PASSWORD={CANARY}"], "Labels": {**c.get("inspect_labels", c["labels"]), "note": CANARY}}}
            if c["restart_count"] is not None:
                body["RestartCount"] = c["restart_count"]
            return httpx.Response(200, json=body)
        if len(parts) == 3 and parts[0] == "containers" and parts[1] in self.containers and method == "GET" and parts[2] == "stats":
            assert request.url.params.get("stream") == "false"
            self.stats_params.append(dict(request.url.params))
            return httpx.Response(200, json=self.containers[parts[1]]["stats"])
        if len(parts) == 3 and parts[0] == "containers" and parts[1] in self.containers and method == "POST" and parts[2] == "restart":
            assert request.url.params.get("t") == "10"
            c = self.containers[parts[1]]
            if self.restart_status == 204 and self.comes_back:
                c["state"].update(Running=False, Status="restarting")
                if c["restart_count"] is not None:
                    c["restart_count"] = 0           # as Docker does: a restart through the API resets the restart manager
                self._pending[parts[1]] = self.clock.t + self.back_after_s
            return httpx.Response(self.restart_status, text=CANARY if self.restart_status != 204 else "")
        if self.leaky:   # no proxy in the way: Docker answers for itself
            if method == "POST" and parts[0] == "containers" and parts[-1] == "restart":
                return httpx.Response(404, json={"message": "No such container"})
            if method == "POST" and path == "/containers/create":
                return httpx.Response(400, json={"message": "invalid JSON: EOF"})
        return httpx.Response(403, text="403 Forbidden " + CANARY)


@pytest.fixture
def env(monkeypatch):
    clock = FakeClock()

    async def token_sleep(self, seconds):   # the real one waits on the wall clock: here it spends the fake clock, then honours a kill
        await clock.sleep(seconds)
        self.check()

    monkeypatch.setattr(CancelToken, "sleep", token_sleep)
    docker = FakeDocker(clock)
    http = httpx.AsyncClient(transport=httpx.MockTransport(docker.handler))
    driver = declared(DockerDriver("http://dockguard:2375", http, clock))
    profile = load(_write(PROFILE))
    return type("Env", (), {"clock": clock, "docker": docker, "driver": driver, "profile": profile,
                            "web": profile.services["web"], "db": profile.services["db"]})


_tmp = Path(__import__("tempfile").mkdtemp(prefix="docker-unit-"))


def _write(text: str) -> Path:
    p = _tmp / f"f{len(list(_tmp.iterdir()))}.yaml"
    p.write_text(text, encoding="utf-8")
    return p


# ---- resolve ---------------------------------------------------------------------------------------------------------
async def test_resolve_one_running_container_gives_its_name_and_asks_by_both_labels(env):
    env.docker.add("notes-web-1")
    env.docker.add("notes-db-1", service="db")
    env.docker.add("other-web-1", project="other")
    assert await env.driver.resolve(env.web) == "notes-web-1"
    q = env.docker.queries[0]
    assert json.loads(q["filters"]) == {
        "label": ["com.docker.compose.project=notes", "com.docker.compose.service=web", "com.docker.compose.oneoff=False"]}
    assert "all" not in q, "resolve asks for running containers only"


async def test_resolve_none_is_an_error_naming_the_count(env):
    with pytest.raises(DriverError, match=r"0 running containers match project notes service web \(need exactly 1\)"):
        await env.driver.resolve(env.web)


async def test_a_stopped_container_is_not_a_running_one(env):
    env.docker.add("notes-web-1", running=False)
    with pytest.raises(DriverError, match="0 running containers"):
        await env.driver.resolve(env.web)


async def test_resolve_two_is_an_error_naming_the_count_never_the_first(env):
    env.docker.add("notes-web-1")
    env.docker.add("notes-web-2")
    with pytest.raises(DriverError, match=r"2 running containers match project notes service web \(need exactly 1\)"):
        await env.driver.resolve(env.web)


async def test_a_stopped_leftover_next_to_one_running_container_still_resolves(env):
    env.docker.add("notes-web-1", running=False)
    env.docker.add("notes-web-2")
    assert await env.driver.resolve(env.web) == "notes-web-2"


async def test_a_container_with_a_custom_name_is_refused_with_the_limit_named(env):
    env.docker.add("my-own-name")
    with pytest.raises(DriverError, match=r"not named notes-web-<number> .*proxy rule only allows"):
        await env.driver.resolve(env.web)


async def test_resolve_takes_a_service_or_its_platform_and_refuses_another_kind(env):
    env.docker.add("notes-web-1")
    assert await env.driver.resolve(env.web.platform) == "notes-web-1"
    with pytest.raises(DriverError, match="platform is docker, got 'systemd'"):
        await env.driver.resolve(env.profile.services["job"])


async def test_resolve_names_the_docker_failure(env):
    env.docker.fail_all = True
    with pytest.raises(DriverError, match="status 500"):
        await env.driver.resolve(env.web)


def test_docker_times_read_with_nanoseconds_and_the_zero_time_is_none():
    assert parse_docker_time("2027-01-15T08:00:00.123456789Z") == pytest.approx(1800000000.123456)
    assert parse_docker_time("2027-01-15T08:00:00Z") == 1800000000.0
    assert parse_docker_time("0001-01-01T00:00:00Z") is None
    assert parse_docker_time("") is None and parse_docker_time(None) is None and parse_docker_time("yesterday") is None


# ---- state -----------------------------------------------------------------------------------------------------------
async def test_state_reads_every_key_from_the_container_and_one_shot_stats(env):
    env.docker.add("notes-web-1", memory=512 * MB, started_ago=3600)   # usage 100 MB, inactive 40 MB, limit 512 MB
    s = await env.driver.state(env.web)
    assert s == {"running": 1, "oom": 0, "memory_ratio": round(60 / 512, 4), "last_change_at": int(T0 - 3600),
                 "starts_10m": 0, "acting": False}
    assert ("GET", "/containers/notes-web-1/stats") in env.docker.calls


@pytest.mark.parametrize("memory", [0, 512 * MB])
async def test_the_stats_call_asks_for_one_shot_so_the_daemon_does_not_wait_for_a_cpu_sample(env, memory):
    """Without it `stats?stream=false` waits 1-2 s for a CPU sample, and every container with no limit now makes that call."""
    env.docker.add("notes-web-1", memory=memory)
    await env.driver.state(env.web)
    assert env.docker.stats_params == [{"stream": "false", "one-shot": "true"}]


async def test_memory_ratio_reads_the_old_cgroup_key_and_never_goes_below_zero(env):
    c = env.docker.add("notes-web-1", memory=100 * MB)
    c["stats"]["memory_stats"] = {"usage": 90 * MB, "limit": 100 * MB, "stats": {"total_inactive_file": 30 * MB}}
    assert (await env.driver.state(env.web))["memory_ratio"] == 0.6
    c["stats"]["memory_stats"] = {"usage": 10 * MB, "limit": 100 * MB, "stats": {"inactive_file": 30 * MB}}
    assert (await env.driver.state(env.web))["memory_ratio"] == 0.0


async def test_no_memory_limit_reads_the_ratio_against_the_hosts_memory_and_says_so(env):
    """Docker's stats `limit` of a container with no limit is the host's total memory: that is the denominator."""
    env.docker.add("notes-web-1", memory=0)          # usage 100 MB, inactive 40 MB, stats limit 16 GB (the fake host)
    s = await env.driver.state(env.web)
    assert s["memory_ratio"] == round(60 / (16 * 1024), 4) and s["memory_ratio_of"] == "host"
    assert "memory_ratio_why" not in s and s["running"] == 1
    assert ("GET", "/containers/notes-web-1/stats") in env.docker.calls


async def test_a_set_limit_carries_no_other_denominator(env):
    env.docker.add("notes-web-1", memory=512 * MB)
    assert "memory_ratio_of" not in await env.driver.state(env.web)


async def test_no_memory_limit_and_no_host_total_in_the_stats_leaves_the_ratio_out_with_a_reason(env):
    c = env.docker.add("notes-web-1", memory=0)
    c["stats"]["memory_stats"].pop("limit")
    s = await env.driver.state(env.web)
    assert "memory_ratio" not in s and "memory_ratio_of" not in s and s["running"] == 1
    assert "no memory limit" in s["memory_ratio_why"] and "host" in s["memory_ratio_why"]


async def test_stats_that_cannot_be_read_leave_only_memory_ratio_out(env):
    c = env.docker.add("notes-web-1", memory=512 * MB)
    c["stats"] = {"memory_stats": {}}
    s = await env.driver.state(env.web)
    assert "memory_ratio" not in s and s["running"] == 1 and s["oom"] == 0
    env.docker.denied_prefix = ("/containers/notes-web-1/stats",)
    assert "memory_ratio" not in await env.driver.state(env.web)


async def test_oom_killed_reads_one(env):
    env.docker.add("notes-web-1", running=False, OOMKilled=True)
    s = await env.driver.state(env.web)
    assert s["oom"] == 1 and s["running"] == 0
    assert "memory_ratio" not in s, "a stopped container has no memory reading"


async def test_a_stopped_container_reads_running_zero(env):
    env.docker.add("notes-web-1", running=False)
    assert (await env.driver.state(env.web))["running"] == 0


@pytest.mark.parametrize("state", [
    {"Restarting": True, "Status": "running"},
    {"Restarting": False, "Status": "restarting"},
    {"Restarting": False, "Status": "removing"},
    {"Restarting": False, "Status": "created"},
    {"Restarting": False, "Status": "Restarting"},
])
async def test_acting_is_true_while_the_platform_is_restarting_removing_or_creating(env, state):
    env.docker.add("notes-web-1", **state)
    assert (await env.driver.state(env.web))["acting"] is True


async def test_acting_is_false_for_running_exited_and_paused(env):
    for status, running in (("running", True), ("exited", False), ("paused", True)):
        env.docker.containers.clear()
        env.docker.add("notes-web-1", running=running, Status=status)
        assert (await env.driver.state(env.web))["acting"] is False, status


async def test_state_with_no_container_or_two_or_a_dead_proxy_reads_nothing(env):
    assert await env.driver.state(env.web) == {}
    env.docker.add("notes-web-1")
    env.docker.add("notes-web-2")
    assert await env.driver.state(env.web) == {}
    env.docker.containers.pop("notes-web-2")
    assert (await env.driver.state(env.web))["running"] == 1
    env.docker.fail_all = True
    assert await env.driver.state(env.web) == {}


async def test_a_zero_started_at_leaves_last_change_out_and_counts_no_start(env):
    env.docker.add("notes-web-1", running=False, Status="created", StartedAt="0001-01-01T00:00:00Z")
    s = await env.driver.state(env.web)
    assert "last_change_at" not in s and s["running"] == 0 and s["acting"] is True
    assert s["starts_10m"] == 0, "never started: zero starts, read from the restart count"
    env.docker.containers["notes-web-1"]["restart_count"] = None
    assert "starts_10m" not in await env.driver.state(env.web), "no start time and no restart count: not read, not zero"


async def test_missing_fields_are_left_out_not_defaulted(env):
    c = env.docker.add("notes-web-1")
    c["state"].pop("OOMKilled")
    c["state"].pop("StartedAt")
    s = await env.driver.state(env.web)
    assert "oom" not in s and "last_change_at" not in s and s["running"] == 1


async def test_a_start_inside_the_window_at_first_sight_with_count_zero_is_zero_starts(env):
    env.docker.add("notes-web-1", started_ago=120)
    assert (await env.driver.state(env.web))["starts_10m"] == 0, "a container that has started once and never restarted"
    assert (await env.driver.state(env.web))["starts_10m"] == 0


async def test_starts_10m_adds_restart_count_deltas_from_the_restart_policy(env):
    c = env.docker.add("notes-web-1", started_ago=3600)
    c["restart_count"] = 7                     # old history before the first reading is not counted
    assert (await env.driver.state(env.web))["starts_10m"] == 0
    for n in (8, 9):                           # two crash restarts between readings
        env.clock.t += 20
        c["restart_count"] = n
        c["state"]["StartedAt"] = iso(env.clock.t - 1)
        s = await env.driver.state(env.web)
    assert s["starts_10m"] == 2
    env.clock.t += 20                          # three restarts between two readings: a delta of 3
    c["restart_count"] = 12
    c["state"]["StartedAt"] = iso(env.clock.t - 1)
    assert (await env.driver.state(env.web))["starts_10m"] == 5
    env.clock.t += 601
    assert (await env.driver.state(env.web))["starts_10m"] == 0


async def test_a_recreated_container_does_not_count_as_a_restart(env):
    env.docker.add("notes-web-1", started_ago=3600)
    await env.driver.state(env.web)
    env.docker.containers.clear()
    env.docker.add("notes-web-1", started_ago=30)         # same name, new id, RestartCount back at 0
    assert (await env.driver.state(env.web))["starts_10m"] == 0


async def test_each_service_keeps_its_own_ring(env):
    w = env.docker.add("notes-web-1", started_ago=30)
    env.docker.add("notes-db-1", service="db", started_ago=3600)
    await env.driver.state(env.web)
    await env.driver.state(env.db)
    env.clock.t += 10
    _bump(env, w, 1)
    assert (await env.driver.state(env.web))["starts_10m"] == 1
    assert (await env.driver.state(env.db))["starts_10m"] == 0


# ---- steps -----------------------------------------------------------------------------------------------------------
def test_the_docker_driver_refuses_compress_and_says_the_ops_api_does_it_on_a_mounted_folder(env):
    with pytest.raises(DriverRefused) as e:
        env.driver.steps("compress_logs", "notes-web-1", {})
    msg = str(e.value)
    assert "ops API" in msg and "folder" in msg and "writable" in msg and "never touched" in msg


def test_a_verb_the_driver_does_not_do_is_refused_by_name(env):
    with pytest.raises(DriverRefused, match="does not do the verb 'scale'"):
        env.driver.steps("scale", "notes-web-1", {})


def test_restart_is_two_steps_and_each_names_its_longest_uninterruptible_wait(env):
    steps = env.driver.steps("restart", "notes-web-1", {})
    assert [s.name for s in steps] == ["restart", "wait_running"]
    assert all(isinstance(s, DriverStep) and isinstance(s, Step) for s in steps)
    assert [s.longest_wait_s for s in steps] == [40.0, 10.0], "the POST times out at 40 s, each poll's GET at 10 s"


async def run_steps(steps, token=None):
    token = token or CancelToken()
    return [await s.fn(token) for s in steps]


async def test_restart_posts_once_with_t_10_then_waits_for_a_new_start_time(env):
    env.docker.add("notes-web-1", started_ago=3600)
    env.docker.back_after_s = 4
    out = await run_steps(env.driver.steps("restart", "notes-web-1", {}))
    posts = [c for c in env.docker.calls if c[0] == "POST"]
    assert posts == [("POST", "/containers/notes-web-1/restart")]
    assert out[0]["container"] == "notes-web-1" and out[0]["previous_started_at"] == iso(T0 - 3600)
    assert out[1]["started_at"] == iso(T0 + 4) and out[1]["running_after_s"] == 4.0
    assert env.clock.sleeps == [1.0] * 4


async def test_restart_that_is_already_back_needs_no_wait(env):
    env.docker.add("notes-web-1")
    out = await run_steps(env.driver.steps("restart", "notes-web-1", {}))
    assert out[1]["running_after_s"] == 0.0 and env.clock.sleeps == []


async def test_a_container_that_never_comes_back_fails_after_60_s_on_the_fake_clock(env):
    env.docker.add("notes-web-1")
    env.docker.comes_back = False             # the restart is accepted (204) but the container stays down
    env.docker.containers["notes-web-1"]["state"].update(Running=False, Status="exited")
    steps = env.driver.steps("restart", "notes-web-1", {})
    token = CancelToken()
    await steps[0].fn(token)
    t0 = env.clock.t
    with pytest.raises(StepFailed, match=r"notes-web-1 is not running with a new start time 60 s after the restart"):
        await steps[1].fn(token)
    assert RESTART_WAIT_S == 60 and env.clock.t - t0 == 60
    assert set(env.clock.sleeps) == {1.0}


async def test_a_container_that_runs_again_with_the_old_start_time_is_not_a_restart(env):
    env.docker.add("notes-web-1")
    env.docker.comes_back = False             # still running, StartedAt unchanged: the restart never happened
    steps = env.driver.steps("restart", "notes-web-1", {})
    token = CancelToken()
    await steps[0].fn(token)
    with pytest.raises(StepFailed, match="not running with a new start time"):
        await steps[1].fn(token)


async def test_a_container_that_keeps_restarting_is_not_counted_as_back(env):
    env.docker.add("notes-web-1")
    c = env.docker.containers["notes-web-1"]
    steps = env.driver.steps("restart", "notes-web-1", {})
    token = CancelToken()
    await steps[0].fn(token)
    c["state"].update(Running=True, Restarting=True, Status="restarting", StartedAt=iso(env.clock.t + 1))
    with pytest.raises(StepFailed, match="not running with a new start time"):
        await steps[1].fn(token)


@pytest.mark.parametrize("status,words", [(403, "status 403"), (404, "status 404"), (500, "status 500")])
async def test_a_restart_that_the_proxy_or_docker_refuses_fails_step_one_and_never_waits(env, status, words):
    env.docker.add("notes-web-1")
    env.docker.restart_status = status
    steps = env.driver.steps("restart", "notes-web-1", {})
    with pytest.raises(StepFailed, match=f"restart of notes-web-1 refused: {words}"):
        await steps[0].fn(CancelToken())
    assert env.clock.sleeps == []


async def test_a_restart_that_times_out_on_the_wire_fails_loudly():
    clock = FakeClock()

    def hang(request):
        if request.method == "POST":
            raise httpx.ReadTimeout("slow", request=request)
        return httpx.Response(200, json=INSPECT_OK)

    driver = declared(DockerDriver("http://dockguard:2375", httpx.AsyncClient(transport=httpx.MockTransport(hang)), clock))
    with pytest.raises(StepFailed, match="restart of notes-web-1: ReadTimeout"):
        await driver.steps("restart", "notes-web-1", {})[0].fn(CancelToken())


async def test_the_container_is_read_before_the_post_so_a_failed_read_posts_nothing(env):
    env.docker.add("notes-web-1")
    env.docker.denied_prefix = ("/containers/notes-web-1/json",)
    with pytest.raises(StepFailed, match="reading notes-web-1: status 403"):
        await env.driver.steps("restart", "notes-web-1", {})[0].fn(CancelToken())
    assert [c for c in env.docker.calls if c[0] == "POST"] == []


async def test_a_kill_between_step_one_and_step_two_stops_before_the_wait(env):
    env.docker.add("notes-web-1")
    env.docker.back_after_s = 5
    steps = env.driver.steps("restart", "notes-web-1", {})
    token = CancelToken()
    await steps[0].fn(token)
    token.cancel()
    reads_before = len(env.docker.calls)
    with pytest.raises(Cancelled):
        await steps[1].fn(token)
    assert len(env.docker.calls) == reads_before and env.clock.sleeps == []


async def test_a_kill_during_the_wait_is_seen_within_one_second(env):
    env.docker.add("notes-web-1")
    env.docker.comes_back = False
    env.docker.containers["notes-web-1"]["state"].update(Running=False, Status="exited")
    steps = env.driver.steps("restart", "notes-web-1", {})
    token = CancelToken()
    await steps[0].fn(token)
    env.clock.on_sleep = lambda n: token.cancel() if n == 3 else None
    with pytest.raises(Cancelled):
        await steps[1].fn(token)
    assert env.clock.sleeps == [1.0, 1.0, 1.0]


async def test_the_job_runner_runs_the_steps_and_a_kill_between_them_cancels_the_second(env, tmp_path):
    env.docker.add("notes-web-1")
    runner = JobRunner(OpsLog(tmp_path), Lockdown(tmp_path))
    steps = env.driver.steps("restart", "notes-web-1", {})
    await runner.start("j1", "restart_web", {}, list(steps))
    assert runner.results["j1"]["status"] == "done" and runner.results["j1"]["pending"] == []

    env.docker.containers["notes-web-1"]["state"]["StartedAt"] = iso(env.clock.t - 100)
    killed = {}

    async def kill_here(token):
        token.cancel()
        killed["at"] = len(env.docker.calls)
        return {}

    steps = env.driver.steps("restart", "notes-web-1", {})
    await runner.start("j2", "restart_web", {}, [steps[0], Step("kill_here", kill_here), steps[1]])
    r = runner.results["j2"]
    assert r["status"] == "cancelled" and r["pending"] == ["wait_running"]
    assert len(env.docker.calls) == killed["at"], "nothing was sent after the kill"


async def test_the_job_runner_reports_a_container_that_never_returns_as_failed(env, tmp_path):
    env.docker.add("notes-web-1")
    env.docker.comes_back = False
    env.docker.containers["notes-web-1"]["state"].update(Running=False, Status="exited")
    runner = JobRunner(OpsLog(tmp_path), Lockdown(tmp_path))
    await runner.start("j3", "restart_web", {}, env.driver.steps("restart", "notes-web-1", {}))
    r = runner.results["j3"]
    assert r["status"] == "failed" and "60 s after the restart" in r["error"]


# ---- check -----------------------------------------------------------------------------------------------------------
def by_name(checks):
    return {c.name: c for c in checks}


async def test_check_passes_when_the_target_resolves_reads_and_the_proxy_refuses_the_forbidden_calls(env):
    env.docker.add("notes-web-1")
    checks = await env.driver.check(env.profile.actions["restart_web"], env.profile.services)
    assert [(c.name, c.state) for c in checks] == [
        ("target_resolves:web", MET), ("inspect_allowed:web", MET), ("name_unique:web", MET),
        ("undeclared_restart_refused", MET), ("create_refused", MET)]
    assert by_name(checks)["target_resolves:web"].value == "notes-web-1"


async def test_check_is_read_only_apart_from_the_two_calls_the_proxy_must_refuse(env):
    env.docker.add("notes-web-1")
    await env.driver.check(env.profile.actions["restart_web"], env.profile.services)
    assert set(env.docker.calls) == {
        ("GET", "/containers/json"), ("GET", "/containers/notes-web-1/json"),
        ("POST", f"/containers/{UNDECLARED_NAME}/restart"), ("POST", "/containers/create")}


async def test_check_reports_a_proxy_that_wrongly_allows_the_forbidden_calls_as_failed(env):
    env.docker.add("notes-web-1")
    env.docker.leaky = True
    checks = by_name(await env.driver.check(env.profile.actions["restart_web"], env.profile.services))
    bad = checks["undeclared_restart_refused"]
    assert bad.state == NOT_MET and bad.value == 404 and "lets a forbidden call through" in bad.detail
    assert checks["create_refused"].state == NOT_MET and checks["create_refused"].value == 400
    assert checks["target_resolves:web"].state == MET


async def test_a_proxy_that_allows_only_one_of_the_two_fails_that_one(env):
    env.docker.add("notes-web-1")
    env.docker.leaky = True
    orig = env.docker.handler

    def partly(request):
        if request.url.path == "/containers/create":
            return httpx.Response(403)
        return orig(request)

    env.driver.http = httpx.AsyncClient(transport=httpx.MockTransport(partly))
    checks = by_name(await env.driver.check(env.profile.actions["restart_web"], env.profile.services))
    assert checks["undeclared_restart_refused"].state == NOT_MET and checks["create_refused"].state == MET


async def test_check_fails_the_target_check_for_none_and_for_two_containers(env):
    checks = by_name(await env.driver.check(env.profile.actions["restart_web"], env.profile.services))
    assert checks["target_resolves:web"].state == NOT_MET and "0 running containers" in checks["target_resolves:web"].detail
    assert checks["inspect_allowed:web"].state == NOT_CHECKED
    env.docker.add("notes-web-1")
    env.docker.add("notes-web-2")
    checks = by_name(await env.driver.check(env.profile.actions["restart_web"], env.profile.services))
    assert checks["target_resolves:web"].state == NOT_MET and "2 running containers" in checks["target_resolves:web"].detail


async def test_check_fails_when_the_proxy_refuses_to_let_the_driver_read_the_target(env):
    env.docker.add("notes-web-1")
    env.docker.denied_prefix = ("/containers/notes-web-1/json",)
    checks = by_name(await env.driver.check(env.profile.actions["restart_web"], env.profile.services))
    assert checks["inspect_allowed:web"].state == NOT_MET and checks["inspect_allowed:web"].value == 403


async def test_a_dead_proxy_is_not_checked_never_met(env):
    env.docker.fail_all = True
    checks = await env.driver.check(env.profile.actions["restart_web"], env.profile.services)
    assert all(c.state != MET for c in checks)
    env.docker.fail_all = False
    env.docker.add("notes-web-1")

    def dead(request):
        if request.method == "POST":
            raise httpx.ConnectError("down", request=request)
        return env.docker.handler(request)

    env.driver.http = httpx.AsyncClient(transport=httpx.MockTransport(dead))
    checks = by_name(await env.driver.check(env.profile.actions["restart_web"], env.profile.services))
    assert checks["undeclared_restart_refused"].state == NOT_CHECKED and checks["create_refused"].state == NOT_CHECKED


async def test_check_of_an_action_with_no_docker_target_fails_and_names_it(env):
    checks = await env.driver.check(env.profile.actions["restart_job"], env.profile.services)
    assert len(checks) == 1 and checks[0].state == NOT_MET and "no service on a docker platform" in checks[0].detail
    assert env.docker.calls == []


# ======================================================================================================================
# Review fixes (p6a-fix): crash-loop count, shared names, named calls, honest waits, name collisions, canary, one-offs
# ======================================================================================================================
def _bump(env, c, count, started_ago=1.0):
    """What Docker does when the restart policy brings a crashed container back: RestartCount up, a new StartedAt."""
    c["restart_count"] = count
    c["state"]["StartedAt"] = iso(env.clock.t - started_ago)


# ---- M1 + L1: a crash loop is never read as one start ----------------------------------------------------------------
async def test_a_container_already_in_a_crash_loop_is_not_read_as_one_start_at_first_sight(env):
    c = env.docker.add("notes-web-1", started_ago=3)
    c["restart_count"] = 8
    s = await env.driver.state(env.web)
    assert "starts_10m" not in s, "8 restarts and a start 3 s ago: the count of starts in the window is not known, not 1"
    assert s["running"] == 1 and s["oom"] == 0 and s["acting"] is False, "every other key is still read"


async def test_the_count_stays_out_until_the_driver_has_watched_the_container_for_ten_minutes(env):
    c = env.docker.add("notes-web-1", started_ago=3)
    c["restart_count"] = 8
    await env.driver.state(env.web)                                  # first sight at T0
    env.clock.t += 100
    _bump(env, c, 9)                                                 # a policy restart while watched
    assert "starts_10m" not in await env.driver.state(env.web)
    env.clock.t += 499                                               # T0 + 599
    assert "starts_10m" not in await env.driver.state(env.web)
    env.clock.t += 1                                                 # T0 + 600: watched for the whole window
    assert (await env.driver.state(env.web))["starts_10m"] == 1, "the one restart watched at T0 + 100"
    env.clock.t += 101                                               # T0 + 701: that restart has left the window
    assert (await env.driver.state(env.web))["starts_10m"] == 0


async def test_the_count_comes_back_early_when_the_latest_start_is_older_than_the_window(env):
    c = env.docker.add("notes-web-1", started_ago=3)
    c["restart_count"] = 8
    await env.driver.state(env.web)
    env.clock.t += 598                                               # RestartCount and StartedAt unchanged; the start is now 601 s old
    assert (await env.driver.state(env.web))["starts_10m"] == 0


async def test_an_old_start_with_a_high_restart_count_is_known_at_first_sight(env):
    c = env.docker.add("notes-web-1", started_ago=3600)
    c["restart_count"] = 8
    assert (await env.driver.state(env.web))["starts_10m"] == 0


async def test_a_recreated_container_that_is_already_looping_is_unknown_again(env):
    env.docker.add("notes-web-1", started_ago=3600)
    assert (await env.driver.state(env.web))["starts_10m"] == 0
    env.docker.containers.clear()
    c = env.docker.add("notes-web-1", started_ago=3)                 # a new id
    c["restart_count"] = 5
    assert "starts_10m" not in await env.driver.state(env.web)


async def test_a_missing_restart_count_with_a_start_inside_the_window_is_not_read_as_one_start(env):
    c = env.docker.add("notes-web-1", started_ago=3)
    c["restart_count"] = None
    assert "starts_10m" not in await env.driver.state(env.web)


async def test_one_policy_restart_seen_on_both_sides_is_one_start_not_two(env):
    """Docker bumps RestartCount when the container exits and changes StartedAt only when the back-off ends."""
    c = env.docker.add("notes-web-1", started_ago=3600)
    c["restart_count"] = 8
    assert (await env.driver.state(env.web))["starts_10m"] == 0
    env.clock.t += 5
    c["restart_count"] = 9                                           # exited: the count is up, StartedAt is still the old one
    assert (await env.driver.state(env.web))["starts_10m"] == 1
    env.clock.t += 5
    c["state"]["StartedAt"] = iso(env.clock.t - 1)                   # the back-off ended: the same restart, a new StartedAt
    assert (await env.driver.state(env.web))["starts_10m"] == 1, "the same restart, counted once"
    env.clock.t += 5
    assert (await env.driver.state(env.web))["starts_10m"] == 1, "reading again changes nothing"
    env.clock.t += 5
    _bump(env, c, 10)                                                # the next crash, both fields moved between two readings
    assert (await env.driver.state(env.web))["starts_10m"] == 2


async def test_a_restart_through_the_api_after_a_policy_restart_adds_nothing(env):
    c = env.docker.add("notes-web-1", started_ago=3600)
    await env.driver.state(env.web)
    env.clock.t += 5
    _bump(env, c, 1)
    assert (await env.driver.state(env.web))["starts_10m"] == 1
    env.clock.t += 5
    c["restart_count"] = 0                                           # Docker resets it on an API restart
    c["state"]["StartedAt"] = iso(env.clock.t - 1)
    assert (await env.driver.state(env.web))["starts_10m"] == 1, "the earlier policy restart still counts; the API restart does not"


# ---- M2: the shared names ---------------------------------------------------------------------------------------------
def test_the_driver_uses_the_shared_names_not_its_own_copies():
    for name in ("DriverError", "DriverRefused", "DriverStep", "SystemClock", "Check"):
        assert getattr(docker_mod, name) is getattr(base, name), f"clockbot.drivers.docker.{name} is not clockbot.drivers.base.{name}"
    assert docker_mod.DriverError is base.DriverError


async def test_an_error_from_resolve_is_caught_as_the_shared_driver_error(env):
    with pytest.raises(base.DriverError):
        await env.driver.resolve(env.web)


async def test_check_returns_the_shared_check_records(env):
    env.docker.add("notes-web-1")
    checks = await env.driver.check(env.profile.actions["restart_web"], env.profile.services)
    assert checks and all(type(c) is base.Check for c in checks)
    assert isinstance(DockerDriver().clock, base.SystemClock)


# ---- M3: the step results name their calls ------------------------------------------------------------------------------
async def test_step_one_names_its_two_calls_and_never_a_query_string(env):
    env.docker.add("notes-web-1")
    out = await env.driver.steps("restart", "notes-web-1", {})[0].fn(CancelToken())
    assert out["calls"] == ["GET /containers/notes-web-1/json", "POST /containers/notes-web-1/restart"]
    assert out["container"] == "notes-web-1" and "previous_started_at" in out
    assert "?" not in json.dumps(out["calls"]) and "t=10" not in json.dumps(out)


async def test_step_two_names_its_get_once_with_the_number_of_times_it_was_made(env):
    env.docker.add("notes-web-1", started_ago=3600)
    env.docker.back_after_s = 3
    steps = env.driver.steps("restart", "notes-web-1", {})
    token = CancelToken()
    await steps[0].fn(token)
    gets_before = len([c for c in env.docker.calls if c == ("GET", "/containers/notes-web-1/json")])
    out = await steps[1].fn(token)
    gets = len([c for c in env.docker.calls if c == ("GET", "/containers/notes-web-1/json")]) - gets_before
    assert gets == 4 and out["calls"] == ["GET /containers/notes-web-1/json x4"], "one at once, then one after each of 3 sleeps"
    assert "?" not in json.dumps(out["calls"])


async def test_step_two_that_is_already_back_names_one_get(env):
    env.docker.add("notes-web-1")
    out = await run_steps(env.driver.steps("restart", "notes-web-1", {}))
    assert out[1]["calls"] == ["GET /containers/notes-web-1/json x1"]


# ---- L3: honest waits ----------------------------------------------------------------------------------------------------
async def test_the_wait_sleeps_with_the_cancel_tokens_sleep_when_it_has_one(env):
    env.docker.add("notes-web-1")
    env.docker.comes_back = False
    env.docker.containers["notes-web-1"]["state"].update(Running=False, Status="exited")
    steps = env.driver.steps("restart", "notes-web-1", {})
    slept = []

    class Token(CancelToken):
        async def sleep(self, seconds):
            slept.append(seconds)
            env.clock.t += seconds                   # the time passes, but not through the driver's clock
            if len(slept) == 2:
                self.cancel()
            self.check()

    token = Token()
    await steps[0].fn(token)
    with pytest.raises(Cancelled):
        await steps[1].fn(token)
    assert slept == [1.0, 1.0] and env.clock.sleeps == [], "the waits are the token's; the clock's sleep is not used"


async def test_the_wait_sleeps_with_the_clock_when_the_token_has_no_sleep(env):
    env.docker.add("notes-web-1")
    env.docker.comes_back = False
    env.docker.containers["notes-web-1"]["state"].update(Running=False, Status="exited")
    steps = env.driver.steps("restart", "notes-web-1", {})

    class BareToken:
        def check(self):
            pass

    await steps[0].fn(BareToken())
    with pytest.raises(StepFailed, match="60 s after the restart"):
        await steps[1].fn(BareToken())
    assert env.clock.sleeps == [1.0] * 60


# ---- L4 + open question 3: a name that belongs to someone else --------------------------------------------------------------
async def test_a_container_with_the_declared_name_but_no_compose_labels_is_named_in_a_failed_check(env):
    env.docker.add("notes-web-1", project=None)                      # `docker run --name notes-web-1`
    checks = by_name(await env.driver.check(env.profile.actions["restart_web"], env.profile.services))
    c = checks["name_unique:web"]
    assert c.state == NOT_MET and "notes-web-1" in c.detail and "notes/web" in c.detail
    assert checks["target_resolves:web"].state == NOT_MET, "and nothing resolves: the labelled container is absent"


async def test_a_container_of_another_project_with_the_declared_name_is_named_in_a_failed_check(env):
    # project `a` service `b-c` and project `a-b` service `c` both give a-b-c-<n>
    env.docker.add("a-b-c-1", project="a-b", service="c")
    checks = by_name(await env.driver.check(env.profile.actions["restart_ab"], env.profile.services))
    c = checks["name_unique:ab"]
    assert c.state == NOT_MET and "a-b-c-1" in c.detail


async def test_the_labelled_container_alone_is_not_a_collision(env):
    env.docker.add("notes-web-1")
    env.docker.add("notes-db-1", service="db")
    env.docker.add("someone-elses-1", project=None)
    env.docker.add("other-web-1", project="other")
    checks = by_name(await env.driver.check(env.profile.actions["restart_web"], env.profile.services))
    assert checks["name_unique:web"].state == MET


async def test_a_stopped_container_with_the_declared_name_and_no_labels_is_also_named(env):
    env.docker.add("notes-web-1", project=None, running=False)
    checks = by_name(await env.driver.check(env.profile.actions["restart_web"], env.profile.services))
    assert checks["name_unique:web"].state == NOT_MET


async def test_the_collision_check_is_one_read_only_list_call_with_no_filter(env):
    env.docker.add("notes-web-1")
    await env.driver.check(env.profile.actions["restart_web"], env.profile.services)
    unfiltered = [q for (m, p), q in zip(env.docker.calls, env.docker.queries)
                  if (m, p) == ("GET", "/containers/json") and "filters" not in q]
    assert len(unfiltered) == 1 and unfiltered[0] == {"all": "1"}


async def test_the_collision_check_is_not_checked_when_the_list_cannot_be_read(env):
    env.docker.add("notes-web-1")
    orig = env.docker.handler

    def no_unfiltered_list(request):
        if request.url.path == "/containers/json" and "filters" not in request.url.params:
            return httpx.Response(403, text="403 Forbidden")
        return orig(request)

    env.driver.http = httpx.AsyncClient(transport=httpx.MockTransport(no_unfiltered_list))
    checks = by_name(await env.driver.check(env.profile.actions["restart_web"], env.profile.services))
    assert checks["name_unique:web"].state == NOT_CHECKED and "403" in checks["name_unique:web"].detail
    assert checks["target_resolves:web"].state == MET


# ---- L6: nothing from the container's own record leaves the driver ------------------------------------------------------------
async def test_a_canary_in_the_container_env_appears_in_no_output_of_the_driver(env):
    env.docker.add("notes-web-1", memory=512 * MB)
    seen: list[str] = [json.dumps(await env.driver.state(env.web))]
    seen += [repr(c) for c in await env.driver.check(env.profile.actions["restart_web"], env.profile.services)]
    seen.append(await env.driver.resolve(env.web))
    seen.append(json.dumps(await run_steps(env.driver.steps("restart", "notes-web-1", {}))))
    assert not any(CANARY in x for x in seen)
    # the error texts too: a refused restart and a 500 (both bodies carry the canary), a dead proxy, two containers
    for status in (403, 500):
        env.docker.restart_status = status
        with pytest.raises(StepFailed) as e:
            await env.driver.steps("restart", "notes-web-1", {})[0].fn(CancelToken())
        assert CANARY not in str(e.value)
    env.docker.restart_status = 204
    env.docker.fail_all = True
    with pytest.raises(DriverError) as e:
        await env.driver.resolve(env.web)
    assert CANARY not in str(e.value)
    assert await env.driver.state(env.web) == {}
    assert not any(CANARY in repr(c) for c in await env.driver.check(env.profile.actions["restart_web"], env.profile.services))
    with pytest.raises(StepFailed) as e:
        await env.driver.steps("restart", "notes-web-1", {})[0].fn(CancelToken())
    assert CANARY not in str(e.value)
    env.docker.fail_all = False
    env.docker.add("notes-web-2")
    with pytest.raises(DriverError) as e:
        await env.driver.resolve(env.web)
    assert CANARY not in str(e.value)


# ---- L7: a `docker compose run` container ------------------------------------------------------------------------------------
async def test_a_one_off_compose_run_container_never_breaks_resolve_or_state(env):
    env.docker.add("notes-web-1")
    env.docker.add("notes-web-run-5f3a9b1c2d4e", oneoff=True)       # same project and service labels, another name
    assert await env.driver.resolve(env.web) == "notes-web-1"
    assert (await env.driver.state(env.web))["running"] == 1
    q = json.loads(env.docker.queries[0]["filters"])
    assert "com.docker.compose.oneoff=False" in q["label"], "the list asks for regular containers only"
    checks = by_name(await env.driver.check(env.profile.actions["restart_web"], env.profile.services))
    assert checks["target_resolves:web"].state == MET and checks["name_unique:web"].state == MET


# ---- L44: the probe name ------------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("project,service", [
    ("clockbot", "probe-undeclared"), ("clockbot-probe", "undeclared"), ("clockbot-probe-undeclared", "x"),
    ("a", "b"), ("clockbot", "probe"), ("1", "2"), ("a.b", "c.d"), ("a@b:c", "d_e"), ("x-" * 20 + "y", "z"),
])
def test_the_probe_name_is_one_that_no_declared_service_can_have(project, service):
    assert not container_name_re(project, service).fullmatch(UNDECLARED_NAME), "a declared service could own the probe name"
    assert not UNDECLARED_NAME[-1].isdigit(), "every declared name ends in -<number>; this one does not"
    assert re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", UNDECLARED_NAME), "and Docker would accept it as a name"


# ---- L82: the zero time and the far edge ---------------------------------------------------------------------------------------------
def test_docker_zero_time_is_none_and_a_time_past_the_far_edge_is_none_not_a_crash():
    assert parse_docker_time("0001-01-01T00:00:00Z") is None
    assert parse_docker_time("0001-01-01T00:00:00.000000000Z") is None
    assert parse_docker_time("1969-12-31T23:59:59Z") is None
    assert parse_docker_time("1970-01-01T00:00:00Z") == 0.0
    assert parse_docker_time("9999-12-31T23:59:59-01:00") is None, "converting to UTC would leave the calendar"
    assert parse_docker_time("2027-13-45T00:00:00Z") is None


# ======================================================================================================================
# Round 2 (re-review): F1 a recreate never clears "not known", F2 a reset RestartCount is not trusted, F3 no POST after a
# kill, F4 a failed step names its calls, F7 the request limit is total
# ======================================================================================================================
# ---- F1 ------------------------------------------------------------------------------------------------------------
async def test_a_recreate_never_clears_a_count_that_is_not_known(env):
    a = env.docker.add("notes-web-1", started_ago=3)
    a["restart_count"] = 8
    assert "starts_10m" not in await env.driver.state(env.web)            # fresh driver, a looping container A
    env.clock.t += 20
    _bump(env, a, 9)
    assert "starts_10m" not in await env.driver.state(env.web)
    env.clock.t += 20
    env.docker.containers.clear()                                         # `compose up -d --force-recreate`
    env.docker.add("notes-web-1", started_ago=1)                          # B: a new id, RestartCount 0, started once
    assert "starts_10m" not in await env.driver.state(env.web), "A's unseen starts are still inside the window"
    env.clock.t += 559                                                    # 599 s after the first sight of A
    assert "starts_10m" not in await env.driver.state(env.web)
    env.clock.t += 1                                                      # the whole window has been watched
    assert isinstance(( await env.driver.state(env.web))["starts_10m"], int)


async def test_a_recreate_while_the_count_is_known_keeps_the_ring_and_adds_nothing(env):
    c = env.docker.add("notes-web-1", started_ago=30)
    await env.driver.state(env.web)
    env.clock.t += 5
    _bump(env, c, 1)
    assert (await env.driver.state(env.web))["starts_10m"] == 1
    env.clock.t += 5
    env.docker.containers.clear()
    env.docker.add("notes-web-1", started_ago=1)
    assert (await env.driver.state(env.web))["starts_10m"] == 1, "the recreate is deliberate: the policy restart stays, nothing is added"


# ---- F2 ------------------------------------------------------------------------------------------------------------
async def test_the_fake_resets_restart_count_on_an_api_restart_as_docker_does(env):
    c = env.docker.add("notes-web-1")
    c["restart_count"] = 4
    await run_steps(env.driver.steps("restart", "notes-web-1", {}))
    assert c["restart_count"] == 0


# ---- F3 ------------------------------------------------------------------------------------------------------------
async def test_a_kill_that_lands_during_the_pre_read_never_sends_the_restart(env):
    env.docker.add("notes-web-1")
    token = CancelToken()
    orig = env.docker.handler

    def kill_while_the_get_is_on_the_wire(request):
        r = orig(request)
        if request.method == "GET":
            token.cancel()
        return r

    env.driver.http = httpx.AsyncClient(transport=httpx.MockTransport(kill_while_the_get_is_on_the_wire))
    with pytest.raises(Cancelled):
        await env.driver.steps("restart", "notes-web-1", {})[0].fn(token)
    assert [c for c in env.docker.calls if c[0] == "POST"] == [], "the restart was sent after the kill"


# ---- F4 ------------------------------------------------------------------------------------------------------------
async def test_a_failed_restart_names_the_calls_it_made(env):
    env.docker.add("notes-web-1")
    env.docker.restart_status = 403
    with pytest.raises(StepFailed) as e:
        await env.driver.steps("restart", "notes-web-1", {})[0].fn(CancelToken())
    msg = str(e.value)
    assert "GET /containers/notes-web-1/json" in msg and "POST /containers/notes-web-1/restart" in msg and "?" not in msg
    assert CANARY not in msg


async def test_a_restart_that_times_out_on_the_wire_names_its_calls():
    clock = FakeClock()

    def hang(request):
        if request.method == "POST":
            raise httpx.ReadTimeout("slow", request=request)
        return httpx.Response(200, json=INSPECT_OK)

    driver = declared(DockerDriver("http://dockguard:2375", httpx.AsyncClient(transport=httpx.MockTransport(hang)), clock))
    with pytest.raises(StepFailed, match=r"ReadTimeout.*GET /containers/notes-web-1/json.*POST /containers/notes-web-1/restart"):
        await driver.steps("restart", "notes-web-1", {})[0].fn(CancelToken())


async def test_a_failed_pre_read_names_its_get(env):
    env.docker.add("notes-web-1")
    env.docker.denied_prefix = ("/containers/notes-web-1/json",)
    with pytest.raises(StepFailed, match=r"status 403.*GET /containers/notes-web-1/json"):
        await env.driver.steps("restart", "notes-web-1", {})[0].fn(CancelToken())


async def test_a_wait_that_gives_up_names_its_gets_and_how_many(env):
    env.docker.add("notes-web-1")
    env.docker.comes_back = False
    env.docker.containers["notes-web-1"]["state"].update(Running=False, Status="exited")
    steps = env.driver.steps("restart", "notes-web-1", {})
    token = CancelToken()
    await steps[0].fn(token)
    gets_before = len([c for c in env.docker.calls if c == ("GET", "/containers/notes-web-1/json")])
    with pytest.raises(StepFailed, match=r"60 s after the restart.*GET /containers/notes-web-1/json x61"):
        await steps[1].fn(token)
    gets = len([c for c in env.docker.calls if c == ("GET", "/containers/notes-web-1/json")]) - gets_before
    assert gets == 61, "the number in the message is the number of GETs on the wire: one at 0 s, one after each of 60 sleeps"


# ---- F7 ------------------------------------------------------------------------------------------------------------
@pytest.fixture
def slow(monkeypatch):
    """A transport whose answer takes 3 s on the wall clock, and a 0.3 s limit on every request."""
    monkeypatch.setattr(docker_mod, "READ_TIMEOUT_S", 0.3)
    monkeypatch.setattr(docker_mod, "RESTART_HTTP_TIMEOUT_S", 0.3)

    async def dribble(request):
        await asyncio.sleep(3)
        return httpx.Response(200, json=[])

    return declared(DockerDriver("http://dockguard:2375", httpx.AsyncClient(transport=httpx.MockTransport(dribble)), FakeClock()))


async def test_a_read_that_dribbles_is_cut_at_the_limit_as_a_whole(slow):
    loop = asyncio.get_running_loop()
    t0 = loop.time()
    with pytest.raises(DriverError, match=r"GET /containers/json: TotalTimeout"):
        await slow.resolve(SimpleNamespace(kind="docker", project="notes", service="web"))
    assert loop.time() - t0 < 1.5, "the limit is total: the request was held past it"


async def test_a_step_read_that_dribbles_is_cut_at_the_limit_as_a_whole(slow):
    loop = asyncio.get_running_loop()
    t0 = loop.time()
    with pytest.raises(StepFailed, match=r"reading notes-web-1: TotalTimeout \(GET /containers/notes-web-1/json\)"):
        await slow.steps("restart", "notes-web-1", {})[0].fn(CancelToken())
    assert loop.time() - t0 < 1.5


async def test_a_restart_post_that_dribbles_is_cut_at_the_limit_as_a_whole(slow):
    loop = asyncio.get_running_loop()

    async def read_fast_then_dribble(request):
        if request.method == "GET":
            return httpx.Response(200, json=INSPECT_OK)
        await asyncio.sleep(3)
        return httpx.Response(204)

    slow.http = httpx.AsyncClient(transport=httpx.MockTransport(read_fast_then_dribble))
    t0 = loop.time()
    with pytest.raises(StepFailed, match=r"restart of notes-web-1.*POST /containers/notes-web-1/restart"):
        await slow.steps("restart", "notes-web-1", {})[0].fn(CancelToken())
    assert loop.time() - t0 < 1.5


# ---- extra-review leads (xr-p6a-fix): L153 and L946 ---------------------------------------------------------------------
async def test_a_zero_start_time_with_restarts_behind_it_is_not_known_until_watched_for_the_window(env):
    """L153: unknown is also set when StartedAt cannot be read; the 10-minute watch (not the older-than-window rule) ends it."""
    c = env.docker.add("notes-web-1", running=False, Status="created", StartedAt="0001-01-01T00:00:00Z")
    c["restart_count"] = 3
    assert "starts_10m" not in await env.driver.state(env.web)
    env.clock.t += 599
    assert "starts_10m" not in await env.driver.state(env.web)
    env.clock.t += 1
    assert (await env.driver.state(env.web))["starts_10m"] == 0, "it can clear: after the whole window was watched"


def _declared_splits(name):
    """Every way to read `name` as <project>-<service> (and <project>-<service>-<n>): the pairs a setup file could declare."""
    parts = name.split("-")
    for i in range(1, len(parts)):
        yield "-".join(parts[:i]), "-".join(parts[i:])
        if i < len(parts) - 1:
            yield "-".join(parts[:i]), "-".join(parts[i:-1])


def test_no_declared_pattern_can_match_the_probe_name_by_any_split_of_it():
    """L946: the probe is the un-numbered name; its numbered twin (`-0`) is a name a file CAN declare, so is not used."""
    pairs = set(_declared_splits(UNDECLARED_NAME)) | set(_declared_splits(UNDECLARED_NAME + "-0"))
    assert len(pairs) >= 6
    for project, service in pairs:
        assert not container_name_re(project, service).fullmatch(UNDECLARED_NAME), (project, service)
    # and the same check bites: the numbered twin IS matched by one of those pairs, so a probe named like it would prove nothing
    assert any(container_name_re(p, s).fullmatch(UNDECLARED_NAME + "-0") for p, s in pairs)


# ---- round 3: leads L104, L106, L419 -----------------------------------------------------------------------------------------
async def test_a_recreate_into_a_container_that_is_itself_unseen_restarts_the_watch(env):
    """L106: A is unseen at T0; B (a new id) is already crash-looping when first polled at T0+300. B's unseen starts lie in
    the window before T0+300, so "not known" must outlast A's deadline T0+600 and end only when B's latest start (T0+298) is
    older than the window (T0+899)."""
    a = env.docker.add("notes-web-1", started_ago=3)
    a["restart_count"] = 8
    assert "starts_10m" not in await env.driver.state(env.web)                          # T0
    env.clock.t += 300
    env.docker.containers.clear()
    b = env.docker.add("notes-web-1", started_ago=2, created_before_start=3600)         # a new id, crash-looped since its creation
    b["restart_count"] = 5
    assert "starts_10m" not in await env.driver.state(env.web)                          # T0+300: first sight of B
    env.clock.t += 300                                                                  # T0+600: A's old deadline
    assert "starts_10m" not in await env.driver.state(env.web), "B's unseen starts are still inside the window"
    env.clock.t += 297                                                                  # T0+897: B's latest start (T0+298) is 599 s old
    assert "starts_10m" not in await env.driver.state(env.web)
    env.clock.t += 2                                                                    # T0+899: it is 601 s old, so every unseen start is older than the window
    assert isinstance((await env.driver.state(env.web))["starts_10m"], int)


async def test_a_recreate_into_a_clean_container_keeps_the_old_deadline(env):
    """The other half of L106: a clean new container adds no unseen starts, so A's deadline (T0+600) is the right one."""
    a = env.docker.add("notes-web-1", started_ago=3)
    a["restart_count"] = 8
    await env.driver.state(env.web)
    env.clock.t += 300
    env.docker.containers.clear()
    env.docker.add("notes-web-1", started_ago=1)
    assert "starts_10m" not in await env.driver.state(env.web)
    env.clock.t += 300
    assert isinstance((await env.driver.state(env.web))["starts_10m"], int)


async def test_a_missing_restart_count_means_cannot_tell_for_a_start_inside_the_window(env):
    """L104: with RestartCount missing the driver cannot tell a first start from a crash loop. Not known."""
    c = env.docker.add("notes-web-1", started_ago=30, created_before_start=0.5)
    c["restart_count"] = None
    assert "starts_10m" not in await env.driver.state(env.web)
    c["restart_count"] = 0                                                             # the same container with its count: none
    assert (await DockerDriver("http://dockguard:2375", env.driver.http, env.clock).state(env.web))["starts_10m"] == 0


# ---- stats read inside the readings package's 5 s state() deadline -----------------------------------------------------------
def test_the_stats_read_has_a_limit_inside_the_5_s_state_deadline():
    assert docker_mod.STATS_TIMEOUT_S == 4.0


async def test_a_slow_stats_read_is_cut_at_its_limit_and_only_memory_ratio_drops_out(env, monkeypatch):
    monkeypatch.setattr(docker_mod, "STATS_TIMEOUT_S", 0.3)
    env.docker.add("notes-web-1", memory=512 * MB)
    orig = env.docker.handler

    async def slow_stats(request):
        if request.url.path.endswith("/stats"):
            await asyncio.sleep(3)
        return orig(request)

    env.driver.http = httpx.AsyncClient(transport=httpx.MockTransport(slow_stats))
    loop = asyncio.get_running_loop()
    t0 = loop.time()
    s = await env.driver.state(env.web)
    assert loop.time() - t0 < 1.5, "the stats read was held past its limit"
    assert "memory_ratio" not in s and s["running"] == 1 and s["oom"] == 0 and "starts_10m" in s


# ======================================================================================================================
# Round 4 (z15): starts_10m counts only restarts the platform made after an exit (rises in RestartCount)
# ======================================================================================================================
async def test_an_api_restart_reads_zero_starts(env):
    env.docker.add("notes-web-1", started_ago=3600)
    assert (await env.driver.state(env.web))["starts_10m"] == 0
    for _ in range(3):
        env.clock.t += 20
        await run_steps(env.driver.steps("restart", "notes-web-1", {}))
        assert (await env.driver.state(env.web))["starts_10m"] == 0, "Clockbot's own restart never counts"


async def test_an_operator_restart_with_a_changed_start_time_and_no_count_change_reads_zero(env):
    c = env.docker.add("notes-web-1", started_ago=3600)
    await env.driver.state(env.web)
    env.clock.t += 30
    c["state"]["StartedAt"] = iso(env.clock.t - 2)                   # `docker restart`: RestartCount stays 0 or falls to 0
    assert (await env.driver.state(env.web))["starts_10m"] == 0


async def test_a_recreate_by_a_deploy_reads_zero_starts(env):
    env.docker.add("notes-web-1", started_ago=3600)
    assert (await env.driver.state(env.web))["starts_10m"] == 0
    env.clock.t += 30
    env.docker.containers.clear()
    env.docker.add("notes-web-1", started_ago=2, created_before_start=1)     # a new id, RestartCount 0
    assert (await env.driver.state(env.web))["starts_10m"] == 0


async def test_a_restart_policy_loop_of_three_reads_three(env):
    c = env.docker.add("notes-web-1", started_ago=3600)
    assert (await env.driver.state(env.web))["starts_10m"] == 0
    for n in (1, 2, 3):
        env.clock.t += 20
        _bump(env, c, n)
        assert (await env.driver.state(env.web))["starts_10m"] == n
    env.clock.t += 601
    assert (await env.driver.state(env.web))["starts_10m"] == 0


async def test_a_bump_and_the_started_at_change_after_it_are_one_restart(env):
    c = env.docker.add("notes-web-1", started_ago=3600)
    await env.driver.state(env.web)
    env.clock.t += 5
    c["restart_count"] = 1
    assert (await env.driver.state(env.web))["starts_10m"] == 1
    env.clock.t += 5
    c["state"]["StartedAt"] = iso(env.clock.t - 1)
    assert (await env.driver.state(env.web))["starts_10m"] == 1


async def test_a_restart_count_that_falls_back_to_zero_adds_nothing(env):
    c = env.docker.add("notes-web-1", started_ago=3600)
    c["restart_count"] = 5
    await env.driver.state(env.web)
    env.clock.t += 5
    c["restart_count"] = 0                                           # Docker's API restart resets it
    c["state"]["StartedAt"] = iso(env.clock.t - 1)
    assert (await env.driver.state(env.web))["starts_10m"] == 0


async def test_a_fresh_driver_reads_count_zero_as_zero_whenever_the_container_started(env):
    env.docker.add("notes-web-1", started_ago=3, created_before_start=3600)
    assert (await env.driver.state(env.web))["starts_10m"] == 0


async def test_a_fresh_driver_on_a_looping_container_leaves_the_count_out(env):
    c = env.docker.add("notes-web-1", started_ago=3)
    c["restart_count"] = 8
    assert "starts_10m" not in await env.driver.state(env.web)


# ======================================================================================================================
# Round 4: wait_healthy after wait_running, when the service declares `health`
# ======================================================================================================================
class LocalServer:
    """A real HTTP server on 127.0.0.1 that answers the given statuses in order, then the last one forever."""

    def __init__(self, statuses):
        self.statuses, self.hits = list(statuses), 0
        self.server = None

    async def _serve(self, reader, writer):
        await reader.readuntil(b"\r\n\r\n")
        status = self.statuses[min(self.hits, len(self.statuses) - 1)]
        self.hits += 1
        writer.write(f"HTTP/1.1 {status} X\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok".encode())
        await writer.drain()
        writer.close()

    async def __aenter__(self):
        self.server = await asyncio.start_server(self._serve, "127.0.0.1", 0)
        self.port = self.server.sockets[0].getsockname()[1]
        return self

    async def __aexit__(self, *exc):
        self.server.close()
        await self.server.wait_closed()


def with_real_health(env):
    """Docker calls go to the fake; a request to 127.0.0.1 goes to the real local server."""
    real = httpx.AsyncClient()
    orig = env.docker.handler

    async def route(request):
        if request.url.host == "127.0.0.1":
            r = await real.get(str(request.url))
            return httpx.Response(r.status_code, content=r.content)
        return orig(request)

    env.driver.http = httpx.AsyncClient(transport=httpx.MockTransport(route))


def test_restart_without_health_is_two_steps_and_with_health_three(env):
    assert [s.name for s in env.driver.steps("restart", "notes-web-1", {})] == ["restart", "wait_running"]
    steps = env.driver.steps("restart", "notes-web-1", {}, health="http://127.0.0.1:9/healthz")
    assert [s.name for s in steps] == ["restart", "wait_running", "wait_healthy"]
    assert [s.longest_wait_s for s in steps] == [40.0, 10.0, 8.0], "the health request's own 8 s limit (the readings' health deadline) is the longest single request"


async def test_wait_healthy_waits_through_a_503_until_the_service_answers_200(env):
    env.docker.add("notes-web-1")
    with_real_health(env)
    async with LocalServer([503, 503, 200]) as srv:
        steps = env.driver.steps("restart", "notes-web-1", {}, health=f"http://127.0.0.1:{srv.port}/healthz")
        out = await run_steps(steps)
        assert srv.hits == 3
    assert out[2]["limit_s"] == docker_mod.HEALTHY_WAIT_S and out[2]["healthy_after_s"] == 2.0
    assert env.clock.sleeps == [1.0, 1.0], "it slept between probes with the clock's sleep"
    assert "127.0.0.1" not in json.dumps(out[2]), "the health address may carry a token: never in a result"


async def test_wait_healthy_fails_at_its_limit_and_names_it(env):
    env.docker.add("notes-web-1")
    with_real_health(env)
    async with LocalServer([503]) as srv:
        steps = env.driver.steps("restart", "notes-web-1", {}, health=f"http://127.0.0.1:{srv.port}/healthz?token=SECRETVALUE")
        await steps[0].fn(CancelToken())
        await steps[1].fn(CancelToken())
        with pytest.raises(StepFailed, match=r"does not answer healthy 60 s after the restart.*503") as e:
            await steps[2].fn(CancelToken())
    assert "SECRETVALUE" not in str(e.value) and "127.0.0.1" not in str(e.value)
    assert srv.hits == 60, "a probe needs time left: the ones at 0 s to 59 s; none at 60 s"


async def test_wait_healthy_honours_the_cancel_token_at_least_once_a_second(env):
    env.docker.add("notes-web-1")
    with_real_health(env)
    async with LocalServer([503]) as srv:
        steps = env.driver.steps("restart", "notes-web-1", {}, health=f"http://127.0.0.1:{srv.port}/")
        await steps[0].fn(CancelToken())
        await steps[1].fn(CancelToken())
        token = CancelToken()
        env.clock.on_sleep = lambda n: token.cancel() if n == 2 else None
        with pytest.raises(Cancelled):
            await steps[2].fn(token)
    assert env.clock.sleeps == [1.0, 1.0]
    assert srv.hits == 2


async def test_wait_healthy_probes_a_tcp_address(env):
    env.docker.add("notes-web-1")
    server = await asyncio.start_server(lambda r, w: w.close(), "127.0.0.1", 0)
    try:
        port = server.sockets[0].getsockname()[1]
        out = await run_steps(env.driver.steps("restart", "notes-web-1", {}, health=f"tcp://127.0.0.1:{port}"))
    finally:
        server.close()
    assert out[2]["healthy_after_s"] == 0.0 and out[2]["how"] == "a tcp connection was accepted"


async def test_wait_healthy_cuts_a_probe_that_hangs_at_the_request_limit(env, monkeypatch):
    monkeypatch.setattr(docker_mod, "HEALTH_REQUEST_TIMEOUT_S", 0.3)
    monkeypatch.setattr(docker_mod, "HEALTHY_WAIT_S", 1)
    env.docker.add("notes-web-1")
    orig = env.docker.handler

    async def hang(request):
        if request.url.host == "127.0.0.1":
            await asyncio.sleep(3)
        return orig(request)

    env.driver.http = httpx.AsyncClient(transport=httpx.MockTransport(hang))
    steps = env.driver.steps("restart", "notes-web-1", {}, health="http://127.0.0.1:9/healthz")
    await steps[0].fn(CancelToken())
    await steps[1].fn(CancelToken())
    loop = asyncio.get_running_loop()
    t0 = loop.time()
    with pytest.raises(StepFailed, match="TotalTimeout|timed out|did not answer"):
        await steps[2].fn(CancelToken())
    assert loop.time() - t0 < 2.0


@pytest.mark.parametrize("health", ["ftp://127.0.0.1/x", "127.0.0.1:80", "file:///etc/passwd", "tcp://127.0.0.1"])
def test_a_health_address_that_is_not_http_https_or_tcp_with_a_port_is_refused_by_name(env, health):
    with pytest.raises(DriverRefused, match="health"):
        env.driver.steps("restart", "notes-web-1", {}, health=health)


async def test_wait_healthy_never_probes_after_a_kill_and_stops_after_a_probe_that_a_kill_interrupted(env):
    env.docker.add("notes-web-1")
    with_real_health(env)
    async with LocalServer([503]) as srv:
        steps = env.driver.steps("restart", "notes-web-1", {}, health=f"http://127.0.0.1:{srv.port}/")
        dead = CancelToken()
        dead.cancel()
        with pytest.raises(Cancelled):
            await steps[2].fn(dead)
        assert srv.hits == 0, "a kill before the step sends nothing"
        token = CancelToken()
        orig = env.driver.http

        class Killer(httpx.AsyncClient):
            async def get(self, *a, **k):
                token.cancel()                   # the kill lands while the probe is on the wire
                return await orig.get(*a, **k)

        env.driver.http = Killer(transport=orig._transport)
        with pytest.raises(Cancelled):
            await steps[2].fn(token)
    assert env.clock.sleeps == [], "no sleep and no second probe after the kill"


# ======================================================================================================================
# Round 5: z24 (a reset counter), L3 (wait_healthy's limit is the true bound), z22 (the oom latch)
# ======================================================================================================================
async def test_a_count_that_fell_is_a_reset_and_the_crash_restarts_after_it_are_counted(env):
    """M1 / A2: count 5, then a deliberate restart (count to 0) and 3 crash restarts before the next reading."""
    c = env.docker.add("notes-web-1", started_ago=3600)
    c["restart_count"] = 5
    assert (await env.driver.state(env.web))["starts_10m"] == 0
    env.clock.t += 20
    _bump(env, c, 3)
    assert (await env.driver.state(env.web))["starts_10m"] == 3, "3 < 5 is a reset: the 3 are fresh restarts, never subtracted"
    env.clock.t += 20
    _bump(env, c, 4)
    assert (await env.driver.state(env.web))["starts_10m"] == 4


async def test_a_reading_with_no_count_keeps_the_last_count(env):
    c = env.docker.add("notes-web-1", started_ago=3600)
    c["restart_count"] = 5
    await env.driver.state(env.web)
    env.clock.t += 10
    c["restart_count"] = None
    assert (await env.driver.state(env.web)).get("starts_10m") == 0
    env.clock.t += 10
    _bump(env, c, 8)
    assert (await env.driver.state(env.web))["starts_10m"] == 3, "8 against the 5 seen before the gap"


async def test_clockbots_own_restart_resets_the_remembered_count_so_the_crash_restarts_after_it_count(env):
    """A3: old count 2, Clockbot restarts (Docker resets to 0), 2 crash restarts: 2 == 2 would read 0 without this."""
    c = env.docker.add("notes-web-1", started_ago=3600)
    c["restart_count"] = 2
    assert (await env.driver.state(env.web))["starts_10m"] == 0
    await run_steps(env.driver.steps("restart", "notes-web-1", {}))
    assert c["restart_count"] == 0
    env.clock.t += 10
    _bump(env, c, 2)
    assert (await env.driver.state(env.web))["starts_10m"] == 2


async def test_clockbots_own_restart_on_a_high_old_count_then_three_crash_restarts_reads_three(env):
    c = env.docker.add("notes-web-1", started_ago=3600)
    c["restart_count"] = 5
    await env.driver.state(env.web)
    await run_steps(env.driver.steps("restart", "notes-web-1", {}))
    env.clock.t += 10
    _bump(env, c, 3)
    assert (await env.driver.state(env.web))["starts_10m"] == 3


async def test_a_restart_the_proxy_refused_does_not_touch_the_remembered_count(env):
    c = env.docker.add("notes-web-1", started_ago=3600)
    c["restart_count"] = 2
    await env.driver.state(env.web)
    env.docker.restart_status = 403
    with pytest.raises(StepFailed):
        await env.driver.steps("restart", "notes-web-1", {})[0].fn(CancelToken())
    env.clock.t += 10
    _bump(env, c, 2)                                                  # the container was never restarted: no new restarts
    assert (await env.driver.state(env.web))["starts_10m"] == 0


# ---- L3 ------------------------------------------------------------------------------------------------------------
async def test_a_health_probe_started_near_the_end_gets_only_the_time_that_is_left(env, monkeypatch):
    monkeypatch.setattr(docker_mod, "HEALTHY_WAIT_S", 4)
    env.docker.add("notes-web-1")
    orig = env.docker.handler
    timeouts, probes = [], []

    async def probe(request):
        if request.url.host != "127.0.0.1":
            return orig(request)
        timeouts.append(request.extensions["timeout"]["read"])
        probes.append(1)
        if len(probes) == 1:
            env.clock.t += 2.6                       # the first probe takes 2.6 s of the 4; after the 1 s pause 0.4 s are left
            return httpx.Response(503)
        try:
            await asyncio.sleep(3)                   # the second hangs
        finally:
            env.clock.t += 0.4                       # and the wall time it was given passes
        return httpx.Response(200)

    env.driver.http = httpx.AsyncClient(transport=httpx.MockTransport(probe))
    steps = env.driver.steps("restart", "notes-web-1", {}, health="http://127.0.0.1:9/healthz")
    await steps[0].fn(CancelToken())
    await steps[1].fn(CancelToken())
    loop = asyncio.get_running_loop()
    t0 = loop.time()
    with pytest.raises(StepFailed, match="does not answer healthy 4 s after the restart"):
        await steps[2].fn(CancelToken())
    assert loop.time() - t0 < 1.5, "the hanging probe ran past the time that was left"
    assert len(timeouts) == 2 and timeouts[0] == 4.0 and 0.3 <= timeouts[1] <= 0.5, timeouts


# ---- z22 -----------------------------------------------------------------------------------------------------------
async def test_oom_stays_one_for_600_s_from_the_start_that_followed_an_oom_killed_exit(env):
    c = env.docker.add("notes-web-1", running=False, OOMKilled=True)
    assert (await env.driver.state(env.web))["oom"] == 1                       # exited by the OOM killer
    env.clock.t += 30
    c["state"].update(Running=True, Status="running", OOMKilled=False, StartedAt=iso(env.clock.t - 30))
    assert (await env.driver.state(env.web))["oom"] == 1, "restarted 30 s ago: the latch holds"
    env.clock.t += 569                                                         # 599 s after that start
    assert (await env.driver.state(env.web))["oom"] == 1
    env.clock.t += 2                                                           # 601 s after it
    assert (await env.driver.state(env.web))["oom"] == 0


async def test_oom_with_the_flag_still_set_while_running_latches_from_that_start(env):
    c = env.docker.add("notes-web-1", started_ago=30, OOMKilled=True)
    assert (await env.driver.state(env.web))["oom"] == 1
    c["state"]["OOMKilled"] = False
    env.clock.t += 500
    assert (await env.driver.state(env.web))["oom"] == 1                       # 530 s after the start
    env.clock.t += 100
    assert (await env.driver.state(env.web))["oom"] == 0


async def test_a_container_that_was_never_oom_killed_reads_oom_zero_after_restarts(env):
    c = env.docker.add("notes-web-1", started_ago=3600)
    assert (await env.driver.state(env.web))["oom"] == 0
    c["state"]["StartedAt"] = iso(env.clock.t - 5)
    assert (await env.driver.state(env.web))["oom"] == 0


async def test_a_second_oom_kill_extends_the_latch_from_its_own_start(env):
    c = env.docker.add("notes-web-1", running=False, OOMKilled=True)
    await env.driver.state(env.web)
    env.clock.t += 10
    c["state"].update(Running=True, Status="running", OOMKilled=False, StartedAt=iso(env.clock.t - 1))
    await env.driver.state(env.web)
    env.clock.t += 400
    c["state"].update(Running=False, Status="exited", OOMKilled=True)
    assert (await env.driver.state(env.web))["oom"] == 1
    env.clock.t += 5
    c["state"].update(Running=True, Status="running", OOMKilled=False, StartedAt=iso(env.clock.t - 1))
    env.clock.t += 590                                                         # 595 s after the second start, 995 after the first
    assert (await env.driver.state(env.web))["oom"] == 1


# ======================================================================================================================
# Round 6: a redeploy is a release (release_at from the image id); wait_healthy probes with the readings' 8 s deadline
# ======================================================================================================================
async def test_a_recreate_with_a_new_image_id_reads_a_release(env):
    env.docker.add("notes-web-1", started_ago=3600, image="sha256:aaa111")
    assert "release_at" not in await env.driver.state(env.web), "a first sight is not a release"
    env.clock.t += 30
    env.docker.containers.clear()
    env.docker.add("notes-web-1", started_ago=2, created_before_start=1, image="sha256:bbb222")
    s = await env.driver.state(env.web)
    assert s["release_at"] == int(env.clock.t - 3), "the new container's creation time: when the new image became current"
    env.clock.t += 400
    assert (await env.driver.state(env.web))["release_at"] == int(T0 + 30 - 3), "it stays the time of that release"


async def test_a_plain_restart_with_the_same_image_id_is_not_a_release(env):
    c = env.docker.add("notes-web-1", started_ago=3600)
    await env.driver.state(env.web)
    env.clock.t += 30
    await run_steps(env.driver.steps("restart", "notes-web-1", {}))
    c["state"]["StartedAt"] = iso(env.clock.t - 1)
    assert "release_at" not in await env.driver.state(env.web)


async def test_a_recreate_with_the_same_image_id_is_not_a_release(env):
    env.docker.add("notes-web-1", started_ago=3600, image="sha256:aaa111")
    await env.driver.state(env.web)
    env.clock.t += 30
    env.docker.containers.clear()
    env.docker.add("notes-web-1", started_ago=2, image="sha256:aaa111")
    assert "release_at" not in await env.driver.state(env.web)


async def test_a_missing_image_id_is_never_a_release_and_the_last_known_id_is_kept(env):
    env.docker.add("notes-web-1", started_ago=3600, image="sha256:aaa111")
    await env.driver.state(env.web)
    env.docker.containers.clear()
    env.docker.add("notes-web-1", started_ago=2, image=None)
    assert "release_at" not in await env.driver.state(env.web), "no image id: nothing to compare, not a release"
    env.docker.containers.clear()
    env.docker.add("notes-web-1", started_ago=2, image="sha256:aaa111")
    assert "release_at" not in await env.driver.state(env.web), "the same image as the last one known"
    env.docker.containers.clear()
    env.docker.add("notes-web-1", started_ago=2, image="sha256:ccc333")
    assert "release_at" in await env.driver.state(env.web), "a different id from the last known one is a release"


async def test_two_releases_report_the_latest(env):
    env.docker.add("notes-web-1", started_ago=3600, image="sha256:aaa111")
    await env.driver.state(env.web)
    for img in ("sha256:bbb222", "sha256:ccc333"):
        env.clock.t += 100
        env.docker.containers.clear()
        env.docker.add("notes-web-1", started_ago=1, created_before_start=1, image=img)
        s = await env.driver.state(env.web)
    assert s["release_at"] == int(env.clock.t - 2)


def test_the_health_probe_limit_is_the_readings_8_s_deadline():
    assert docker_mod.HEALTH_REQUEST_TIMEOUT_S == 8.0


async def test_a_page_that_answers_in_6_seconds_passes_wait_healthy(env):
    env.docker.add("notes-web-1")
    orig = env.docker.handler
    timeouts = []

    async def slow_page(request):
        if request.url.host != "127.0.0.1":
            return orig(request)
        timeouts.append(request.extensions["timeout"]["read"])
        assert timeouts[0] >= 6, f"the probe was given {timeouts[0]} s: a 6 s page is cut off"
        await asyncio.sleep(6)
        return httpx.Response(200)

    env.driver.http = httpx.AsyncClient(transport=httpx.MockTransport(slow_page))
    steps = env.driver.steps("restart", "notes-web-1", {}, health="http://127.0.0.1:9/healthz")
    await steps[0].fn(CancelToken())
    await steps[1].fn(CancelToken())
    out = await steps[2].fn(CancelToken())
    assert out["how"] == "health answered 200" and timeouts == [8.0]


async def test_a_probe_gets_the_smaller_of_8_s_and_the_time_left(env, monkeypatch):
    monkeypatch.setattr(docker_mod, "HEALTHY_WAIT_S", 10)
    env.docker.add("notes-web-1")
    orig = env.docker.handler
    timeouts = []

    async def page(request):
        if request.url.host != "127.0.0.1":
            return orig(request)
        timeouts.append(request.extensions["timeout"]["read"])
        env.clock.t += 7.5
        return httpx.Response(503)

    env.driver.http = httpx.AsyncClient(transport=httpx.MockTransport(page))
    steps = env.driver.steps("restart", "notes-web-1", {}, health="http://127.0.0.1:9/healthz")
    await steps[0].fn(CancelToken())
    await steps[1].fn(CancelToken())
    with pytest.raises(StepFailed, match="10 s after the restart"):
        await steps[2].fn(CancelToken())
    assert timeouts == [8.0, 1.5], "7.5 s used, one 1 s pause: 1.5 s left, not 8"


# ---- round 7: Docker's back-off before a restart still shows the start from before the kill ----------------------------
async def test_an_oom_kill_seen_in_the_restart_back_off_latches_from_the_start_after_it(env):
    """The container ran an hour, is OOM-killed, and Docker waits to restart it: Running, Restarting and OOMKilled are all
    true, with StartedAt still the old start. The latch must wait for the next start, not expire from the old one."""
    c = env.docker.add("notes-web-1", started_ago=3600)
    assert (await env.driver.state(env.web))["oom"] == 0
    env.clock.t += 5
    c["state"].update(Running=True, Restarting=True, Status="restarting", OOMKilled=True)     # StartedAt unchanged
    assert (await env.driver.state(env.web))["oom"] == 1
    env.clock.t += 5
    c["state"].update(Running=True, Restarting=False, Status="running", OOMKilled=False, StartedAt=iso(env.clock.t - 1))
    assert (await env.driver.state(env.web))["oom"] == 1, "restarted: the latch runs 600 s from this start"
    env.clock.t += 598
    assert (await env.driver.state(env.web))["oom"] == 1
    env.clock.t += 3
    assert (await env.driver.state(env.web))["oom"] == 0


async def test_the_flag_still_set_on_a_restarted_running_container_keeps_its_own_start(env):
    """The live state after the back-off: Running, not Restarting, the flag still set, the NEW start."""
    c = env.docker.add("notes-web-1", started_ago=3600)
    await env.driver.state(env.web)
    c["state"].update(Running=True, Restarting=False, Status="running", OOMKilled=True, StartedAt=iso(env.clock.t - 2))
    assert (await env.driver.state(env.web))["oom"] == 1
    c["state"]["OOMKilled"] = False
    env.clock.t += 500
    assert (await env.driver.state(env.web))["oom"] == 1
