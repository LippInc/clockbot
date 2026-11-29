"""The Docker driver's `start`: the exit record it reads, the step that starts a stopped container, and what it never does.

A fake Docker behind an httpx MockTransport (the one of `test_docker_unit`) that also answers `POST /containers/<n>/start`
the way Docker does: 204 when it started a stopped container, 304 for one that already runs. The proxy rule that lets the
call through is tested in `test_dockguard_start.py`; here every call the driver makes is on record (`docker.calls`).
"""
from __future__ import annotations

import httpx
import pytest

from clockbot.drivers.base import DriverError
from clockbot.drivers.docker import START_VERIFY_S, UNDECLARED_NAME, DockerDriver
from clockbot.opsapi.jobs import CancelToken, StepFailed
from clockbot.profile import load

from .test_docker_unit import PROFILE, T0, FakeClock, FakeDocker, _write, declared, iso, run_steps


class StartDocker(FakeDocker):
    """FakeDocker plus `start` (204 / 304), health answers for the plain-http health address, and the list State of every
    container as its own status."""

    def __init__(self, clock):
        super().__init__(clock)
        self.start_after_s = 0.0
        self.health_ok = True
        self.starts_ignored = False    # Docker answers 204 but the container does not come up

    def handler(self, request: httpx.Request) -> httpx.Response:
        if request.url.host != "dockguard":                      # the app's own health page
            self.calls.append((request.method, f"health:{request.url.host}"))
            return httpx.Response(200 if self.health_ok else 503)
        path, method = request.url.path, request.method
        parts = path.strip("/").split("/")
        if method == "POST" and len(parts) == 3 and parts[0] == "containers" and parts[1] in self.containers and parts[2] == "start":
            self.calls.append((method, path))
            if self.denied_prefix and path.startswith(tuple(self.denied_prefix)):
                return httpx.Response(403, text="403 Forbidden")
            c = self.containers[parts[1]]
            if c["state"]["Running"]:
                return httpx.Response(304)
            if not self.starts_ignored:
                self._pending[parts[1]] = self.clock.t + self.start_after_s
                c["state"].update(Status="created")
            return httpx.Response(204)
        r = super().handler(request)
        if method == "GET" and path == "/containers/json" and r.status_code == 200:
            import json
            out = json.loads(r.content)
            for item in out:
                c = self.containers[item["Names"][0][1:]]
                item["State"] = "running" if c["state"]["Running"] else str(c["state"].get("Status", "exited"))
            return httpx.Response(200, json=out)
        return r


def crashed(docker: StartDocker, name="notes-db-1", service="db", code=139, oom=False, finished_ago=30.0, status="exited", **kw):
    """A container that ran, then died: the exit record Docker keeps (ExitCode, OOMKilled, FinishedAt)."""
    return docker.add(name, service=service, running=False, Status=status, ExitCode=code, OOMKilled=oom,
                      FinishedAt=iso(docker.clock.t - finished_ago), **kw)


@pytest.fixture
def env(monkeypatch):
    clock = FakeClock()

    async def token_sleep(self, seconds):
        await clock.sleep(seconds)
        self.check()

    monkeypatch.setattr(CancelToken, "sleep", token_sleep)
    docker = StartDocker(clock)
    driver = declared(DockerDriver("http://dockguard:2375", httpx.AsyncClient(transport=httpx.MockTransport(docker.handler)), clock))
    profile = load(_write(PROFILE))
    return type("Env", (), {"clock": clock, "docker": docker, "driver": driver, "profile": profile,
                            "web": profile.services["web"], "db": profile.services["db"]})


def posts(env, suffix):
    return [c for c in env.docker.calls if c[0] == "POST" and c[1].endswith(suffix)]


# ---- the exit record: read on demand ---------------------------------------------------------------------------------
async def test_the_record_of_an_oom_killed_container(env):
    crashed(env.docker, code=137, oom=True)
    rec = await env.driver.start_record(env.db)
    assert rec["running"] is False and rec["status"] == "exited"
    assert (rec["exit_code"], rec["oom_killed"]) == (137, True)
    assert rec["finished_at"] == pytest.approx(T0 - 30.0, abs=1.0)
    assert rec["seen_running"] is False


async def test_a_running_container_has_no_exit_to_read(env):
    env.docker.add("notes-db-1", service="db")
    assert await env.driver.start_record(env.db) == {"source": "docker", "running": True, "seen_running": False}


async def test_a_container_that_never_ran_has_no_finish_time(env):
    env.docker.add("notes-db-1", service="db", running=False, Status="created", ExitCode=0, OOMKilled=False,
                   FinishedAt="0001-01-01T00:00:00Z")
    rec = await env.driver.start_record(env.db)
    assert rec["status"] == "created" and rec["finished_at"] is None


async def test_none_or_two_containers_raise_never_guess(env):
    with pytest.raises(DriverError, match="0 containers match"):
        await env.driver.start_record(env.db)
    crashed(env.docker, "notes-db-1")
    crashed(env.docker, "notes-db-2")
    with pytest.raises(DriverError, match="2 containers match"):
        await env.driver.start_record(env.db)


async def test_a_container_of_another_service_is_refused_by_its_labels(env):
    c = crashed(env.docker, code=1, finished_ago=5)
    c["inspect_labels"] = {"com.docker.compose.project": "other", "com.docker.compose.service": "db"}
    with pytest.raises(DriverError, match="not that service's container"):
        await env.driver.start_record(env.db)


async def test_state_does_not_carry_the_record_and_makes_no_extra_call(env):
    """The per-tick path is unchanged: no exit key in `state()`, and its calls are the list, one inspect and the stats."""
    env.docker.add("notes-db-1", service="db")
    before = len(env.docker.calls)
    st = await env.driver.state(env.db)
    assert not {"exit_code", "oom_killed", "finished_at", "seen_running", "crashed"} & set(st)
    assert [c[1].rsplit("/", 1)[-1] for c in env.docker.calls[before:]] == ["json", "json", "stats"]


async def test_seen_running_is_remembered_from_state_and_only_then(env):
    crashed(env.docker)
    assert (await env.driver.start_record(env.db))["seen_running"] is False       # never seen by this driver
    env.docker.containers["notes-db-1"]["state"].update(Running=True, Status="running")
    await env.driver.state(env.db)                                                  # a tick sees it running
    env.docker.containers["notes-db-1"]["state"].update(Running=False, Status="exited")
    assert (await env.driver.start_record(env.db))["seen_running"] is True


# ---- resolve for start -------------------------------------------------------------------------------------------------
async def test_an_exited_container_resolves_for_start_and_the_running_one_too(env):
    crashed(env.docker)
    assert await env.driver.resolve(env.db, verb="start") == "notes-db-1"
    env.docker.containers["notes-db-1"]["state"].update(Running=True, Status="running")
    assert await env.driver.resolve(env.db, verb="start") == "notes-db-1"


async def test_restart_and_plain_resolve_are_as_before(env):
    crashed(env.docker)
    with pytest.raises(DriverError, match="0 running containers"):
        await env.driver.resolve(env.db)
    assert await env.driver.resolve(env.db, verb="restart") == "notes-db-1"


# ---- the step ----------------------------------------------------------------------------------------------------------
async def test_the_start_step_posts_start_once_and_waits_until_it_runs(env):
    crashed(env.docker, code=139)
    name = await env.driver.resolve(env.db, verb="start")
    rec = await env.driver.start_record(env.db)
    steps = env.driver.steps("start", name, {"expect_finished_at": rec["finished_at"]})
    assert [s.name for s in steps] == ["start", "wait_running"]
    results = await run_steps(steps)
    assert len(posts(env, "/start")) == 1 and not posts(env, "/restart")
    assert env.docker.containers[name]["state"]["Running"] is True
    assert results[0]["calls"][-1] == f"POST /containers/{name}/start"


async def test_with_a_health_address_a_third_step_waits_until_healthy(env):
    crashed(env.docker, "notes-web-1", service="web", code=1)
    name = await env.driver.resolve(env.web, verb="start")
    steps = env.driver.steps("start", name, {}, health="http://web:8000/healthz")
    assert [s.name for s in steps] == ["start", "wait_running", "wait_healthy"]
    await run_steps(steps)
    assert any(c[1].startswith("health:") for c in env.docker.calls)


async def test_known_bad_a_running_container_at_step_time_gets_no_call_at_all(env):
    """G1 at step time: it came back between the check and the step. No POST of any kind (never a stop, never a restart)."""
    crashed(env.docker)
    name = await env.driver.resolve(env.db, verb="start")
    env.docker.containers[name]["state"].update(Running=True, Status="running")      # someone started it meanwhile
    with pytest.raises(StepFailed, match="running again, so no start was sent"):
        await run_steps(env.driver.steps("start", name, {}))
    assert [c for c in env.docker.calls if c[0] == "POST"] == []


async def test_a_304_is_a_failed_step_never_a_stop(env):
    """Docker answers 304 'already started' to a start of a running container; if it races the re-read, the step fails
    and nothing was changed."""
    crashed(env.docker)
    name = await env.driver.resolve(env.db, verb="start")
    real = env.docker.handler

    def racy(request):
        if request.method == "POST":
            env.docker.containers[name]["state"].update(Running=True, Status="running")   # it started just before the call
        return real(request)
    env.driver.http = httpx.AsyncClient(transport=httpx.MockTransport(racy))
    with pytest.raises(StepFailed, match="already started when the call arrived"):
        await run_steps(env.driver.steps("start", name, {}))
    assert [c[1] for c in env.docker.calls if c[0] == "POST"] == [f"/containers/{name}/start"]


async def test_a_container_that_stopped_again_after_the_check_is_not_started(env):
    crashed(env.docker, code=139, finished_ago=60)
    name = await env.driver.resolve(env.db, verb="start")
    checked = (await env.driver.start_record(env.db))["finished_at"]
    env.docker.containers[name]["state"]["FinishedAt"] = iso(T0 - 1)                 # a person stopped it again since
    with pytest.raises(StepFailed, match="stopped again after the exit that was checked"):
        await run_steps(env.driver.steps("start", name, {"expect_finished_at": checked}))
    assert posts(env, "/start") == []


@pytest.mark.parametrize("status", ["paused", "dead", "removing"])
async def test_paused_dead_and_removing_containers_are_not_started(env, status):
    crashed(env.docker, status=status, Paused=(status == "paused"))
    name = await env.driver.resolve(env.db, verb="start")
    with pytest.raises(StepFailed, match=f"is {status}, so it is not started"):
        await run_steps(env.driver.steps("start", name, {}))
    assert posts(env, "/start") == []


async def test_a_start_that_does_not_come_up_fails_within_60_seconds_naming_the_step(env):
    crashed(env.docker)
    env.docker.starts_ignored = True
    name = await env.driver.resolve(env.db, verb="start")
    t0 = env.clock.t
    with pytest.raises(StepFailed, match=rf"is not running with a new start time {START_VERIFY_S} s after the start"):
        await run_steps(env.driver.steps("start", name, {}))
    assert START_VERIFY_S <= env.clock.t - t0 < START_VERIFY_S + 3


async def test_the_whole_wait_to_run_and_to_be_healthy_is_one_60_second_limit(env):
    crashed(env.docker, "notes-web-1", service="web", code=1)
    env.docker.start_after_s = 40.0
    env.docker.health_ok = False
    name = await env.driver.resolve(env.web, verb="start")
    t0 = env.clock.t
    with pytest.raises(StepFailed, match=rf"does not answer healthy {START_VERIFY_S} s after the start"):
        await run_steps(env.driver.steps("start", name, {}, health="http://web:8000/healthz"))
    assert env.clock.t - t0 < START_VERIFY_S + 10        # not 40 + 60


async def test_a_refused_start_is_a_failed_step(env):
    crashed(env.docker)
    name = await env.driver.resolve(env.db, verb="start")
    env.docker.denied_prefix = ("/containers/notes-db-1/start",)
    with pytest.raises(StepFailed, match="start of notes-db-1 refused: status 403"):
        await run_steps(env.driver.steps("start", name, {}))


async def test_a_start_step_without_resolve_is_refused(env):
    crashed(env.docker)
    env.driver._key_of.clear()
    env.driver._key_of = {}                 # not the `declared` stand-in: nothing records which service owns the name
    with pytest.raises(StepFailed, match="resolve first"):
        await run_steps(env.driver.steps("start", "notes-db-1", {}))
    assert posts(env, "/start") == []


def test_the_other_verbs_are_still_refused():
    d = DockerDriver("http://dockguard:2375", httpx.AsyncClient(), FakeClock())
    from clockbot.drivers.base import DriverRefused
    with pytest.raises(DriverRefused):
        d.steps("rollback", "notes-db-1", {})


# ---- the setup check: a start action proves the start call is refused for an undeclared container ---------------------------
async def test_a_start_action_probes_that_an_undeclared_start_is_refused(env):
    crashed(env.docker)
    action = type("A", (), {"verb": "start", "targets": ["db"]})()
    checks = await env.driver.check(action, env.profile.services)
    names = [c.name for c in checks]
    assert "undeclared_start_refused" in names and "undeclared_restart_refused" not in names
    assert ("POST", f"/containers/{UNDECLARED_NAME}/start") in env.docker.calls


async def test_a_restart_action_still_probes_exactly_what_it_did(env):
    crashed(env.docker)
    action = type("A", (), {"verb": "restart", "targets": ["db"]})()
    names = [c.name for c in await env.driver.check(action, env.profile.services)]
    assert "undeclared_restart_refused" in names and "undeclared_start_refused" not in names
