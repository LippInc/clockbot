"""The Docker driver against a fake Docker behind an httpx MockTransport: no real Docker, no real clock.

The fake answers the way the Docker API does for the calls the driver makes (list by label, inspect, one-shot stats,
restart) and, like the generated proxy, answers 403 to everything else, unless a test switches the proxy to leaky.
"""
from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone
from pathlib import Path

import httpx
import pytest

from clockbot.drivers.docker import (
    RESTART_WAIT_S, DockerDriver, DriverError, DriverRefused, DriverStep, parse_docker_time,
)
from clockbot.opsapi.jobs import Cancelled, CancelToken, JobRunner, Step, StepFailed
from clockbot.opsapi.oplog import Lockdown, OpsLog
from clockbot.opsapi.preconditions import MET, NOT_CHECKED, NOT_MET
from clockbot.profile import load

T0 = 1_800_000_000.0   # the fake clock's start, unix seconds
MB = 1024 * 1024

PROFILE = """\
version: 1
app: {name: notes}
services:
  web: {platform: {kind: docker, project: notes, service: web}, health: "http://web:8000/healthz", stateless: true}
  db: {platform: {kind: docker, project: notes, service: db}, stateful: true}
  job: {platform: {kind: systemd, unit: job.service}}
actions:
  restart_web: {verb: restart, targets: [web], mode: watch}
  restart_job: {verb: restart, targets: [job], mode: watch}
"""


def iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.") + "123456789Z"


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
        self.leaky = False           # a proxy that wrongly lets the forbidden calls through (Docker then answers itself)
        self.denied_prefix = ()      # paths the proxy refuses with 403
        self.fail_all = False
        self.restart_status = 204
        self.comes_back = True       # a restart brings the container up with a new StartedAt
        self.back_after_s = 0.0
        self._pending: dict[str, float] = {}

    def add(self, name: str, project="notes", service="web", running=True, memory=0, started_ago=3600.0, **state) -> dict:
        c = {
            "id": ("%064x" % (len(self.containers) + 1)), "project": project, "service": service,
            "state": {"Status": "running" if running else "exited", "Running": running, "Restarting": False, "OOMKilled": False,
                      "StartedAt": iso(self.clock.t - started_ago), **state},
            "restart_count": 0, "memory": memory,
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
            return httpx.Response(500, text="boom")
        if path.startswith(tuple(self.denied_prefix)) and self.denied_prefix:
            return httpx.Response(403, text="403 Forbidden")
        parts = path.strip("/").split("/")
        if method == "GET" and path == "/containers/json":
            filt = json.loads(request.url.params["filters"])["label"]
            want = {k: v for k, v in (x.split("=", 1) for x in filt)}
            all_ = request.url.params.get("all") == "1"
            out = []
            for name, c in self.containers.items():
                c = self._settle(name)
                if want.get("com.docker.compose.project") != c["project"] or want.get("com.docker.compose.service") != c["service"]:
                    continue
                if not all_ and not c["state"]["Running"]:
                    continue
                out.append({"Id": c["id"], "Names": ["/" + name], "State": "running" if c["state"]["Running"] else "exited"})
            return httpx.Response(200, json=out)
        if len(parts) == 3 and parts[0] == "containers" and parts[1] in self.containers and method == "GET" and parts[2] == "json":
            c = self._settle(parts[1])
            body = {"Id": c["id"], "State": c["state"], "HostConfig": {"Memory": c["memory"]}}
            if c["restart_count"] is not None:
                body["RestartCount"] = c["restart_count"]
            return httpx.Response(200, json=body)
        if len(parts) == 3 and parts[0] == "containers" and parts[1] in self.containers and method == "GET" and parts[2] == "stats":
            assert request.url.params.get("stream") == "false"
            return httpx.Response(200, json=self.containers[parts[1]]["stats"])
        if len(parts) == 3 and parts[0] == "containers" and parts[1] in self.containers and method == "POST" and parts[2] == "restart":
            assert request.url.params.get("t") == "10"
            c = self.containers[parts[1]]
            if self.restart_status == 204 and self.comes_back:
                c["state"].update(Running=False, Status="restarting")
                self._pending[parts[1]] = self.clock.t + self.back_after_s
            return httpx.Response(self.restart_status)
        if self.leaky:   # no proxy in the way: Docker answers for itself
            if method == "POST" and parts[0] == "containers" and parts[-1] == "restart":
                return httpx.Response(404, json={"message": "No such container"})
            if method == "POST" and path == "/containers/create":
                return httpx.Response(400, json={"message": "invalid JSON: EOF"})
        return httpx.Response(403, text="403 Forbidden")


@pytest.fixture
def env():
    clock = FakeClock()
    docker = FakeDocker(clock)
    http = httpx.AsyncClient(transport=httpx.MockTransport(docker.handler))
    driver = DockerDriver("http://dockguard:2375", http, clock)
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
    assert json.loads(q["filters"]) == {"label": ["com.docker.compose.project=notes", "com.docker.compose.service=web"]}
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


async def test_memory_ratio_reads_the_old_cgroup_key_and_never_goes_below_zero(env):
    c = env.docker.add("notes-web-1", memory=100 * MB)
    c["stats"]["memory_stats"] = {"usage": 90 * MB, "limit": 100 * MB, "stats": {"total_inactive_file": 30 * MB}}
    assert (await env.driver.state(env.web))["memory_ratio"] == 0.6
    c["stats"]["memory_stats"] = {"usage": 10 * MB, "limit": 100 * MB, "stats": {"inactive_file": 30 * MB}}
    assert (await env.driver.state(env.web))["memory_ratio"] == 0.0


async def test_no_memory_limit_means_memory_ratio_is_left_out_and_stats_are_not_even_read(env):
    env.docker.add("notes-web-1", memory=0)
    s = await env.driver.state(env.web)
    assert "memory_ratio" not in s and s["running"] == 1
    assert not any(p.endswith("/stats") for _, p in env.docker.calls)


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


async def test_starts_10m_counts_a_start_inside_the_window_and_forgets_it_after_ten_minutes(env):
    env.docker.add("notes-web-1", started_ago=120)
    assert (await env.driver.state(env.web))["starts_10m"] == 1
    assert (await env.driver.state(env.web))["starts_10m"] == 1, "reading twice does not count the same start twice"
    env.clock.t += 600
    assert (await env.driver.state(env.web))["starts_10m"] == 0


async def test_starts_10m_adds_restart_count_deltas_from_the_restart_policy(env):
    c = env.docker.add("notes-web-1", started_ago=3600)
    c["restart_count"] = 7                     # old history before the first reading is not counted
    assert (await env.driver.state(env.web))["starts_10m"] == 0
    for n in (8, 9):                           # two crash restarts between readings, each with a new StartedAt
        env.clock.t += 20
        c["restart_count"] = n
        c["state"]["StartedAt"] = iso(env.clock.t - 1)
        s = await env.driver.state(env.web)
    assert s["starts_10m"] == 2
    env.clock.t += 20                          # three restarts between two readings: one StartedAt, a delta of 3
    c["restart_count"] = 12
    c["state"]["StartedAt"] = iso(env.clock.t - 1)
    assert (await env.driver.state(env.web))["starts_10m"] == 5
    env.clock.t += 601
    assert (await env.driver.state(env.web))["starts_10m"] == 0


async def test_a_restart_through_the_api_counts_as_one_start_although_docker_does_not_count_it(env):
    c = env.docker.add("notes-web-1", started_ago=3600)
    assert (await env.driver.state(env.web))["starts_10m"] == 0
    env.clock.t += 30
    c["state"]["StartedAt"] = iso(env.clock.t - 2)       # RestartCount stays 0
    assert (await env.driver.state(env.web))["starts_10m"] == 1


async def test_a_recreated_container_starts_its_own_count(env):
    env.docker.add("notes-web-1", started_ago=3600)
    await env.driver.state(env.web)
    env.docker.containers.clear()
    env.docker.add("notes-web-1", started_ago=30)         # same name, new id, RestartCount back at 0
    assert (await env.driver.state(env.web))["starts_10m"] == 1


async def test_each_service_keeps_its_own_ring(env):
    env.docker.add("notes-web-1", started_ago=30)
    env.docker.add("notes-db-1", service="db", started_ago=3600)
    assert (await env.driver.state(env.web))["starts_10m"] == 1
    assert (await env.driver.state(env.db))["starts_10m"] == 0


# ---- steps -----------------------------------------------------------------------------------------------------------
def test_compress_logs_is_refused_with_the_reason_and_the_way_out(env):
    with pytest.raises(DriverRefused) as e:
        env.driver.steps("compress_logs", "notes-web-1", {})
    msg = str(e.value)
    assert "Docker's own storage" in msg and "bind mount" in msg and "systemd/host path" in msg and "run_action" in msg


def test_a_verb_the_driver_does_not_do_is_refused_by_name(env):
    with pytest.raises(DriverRefused, match="does not do the verb 'scale'"):
        env.driver.steps("scale", "notes-web-1", {})


def test_restart_is_two_steps_and_each_names_its_longest_uninterruptible_wait(env):
    steps = env.driver.steps("restart", "notes-web-1", {})
    assert [s.name for s in steps] == ["restart", "wait_running"]
    assert all(isinstance(s, DriverStep) and isinstance(s, Step) for s in steps)
    assert [s.longest_wait_s for s in steps] == [10.0, 1.0]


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
        return httpx.Response(200, json={"State": {"StartedAt": iso(T0), "Running": True}})

    driver = DockerDriver("http://dockguard:2375", httpx.AsyncClient(transport=httpx.MockTransport(hang)), clock)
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
        ("target_resolves:web", MET), ("inspect_allowed:web", MET), ("undeclared_restart_refused", MET), ("create_refused", MET)]
    assert by_name(checks)["target_resolves:web"].value == "notes-web-1"


async def test_check_is_read_only_apart_from_the_two_calls_the_proxy_must_refuse(env):
    env.docker.add("notes-web-1")
    await env.driver.check(env.profile.actions["restart_web"], env.profile.services)
    assert set(env.docker.calls) == {
        ("GET", "/containers/json"), ("GET", "/containers/notes-web-1/json"),
        ("POST", "/containers/clockbot-probe-undeclared-0/restart"), ("POST", "/containers/create")}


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
