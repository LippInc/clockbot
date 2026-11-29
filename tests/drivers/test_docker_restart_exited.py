"""Part B: the restart verb can resolve and restart a container that crashed and exited, and only that.

`resolve(service, verb="restart")` accepts exactly one container of the declared project and service in state running or
exited; created, dead, removing, paused (and restarting) are refused naming the state. Without the verb, resolve is the
running-only rule it always was (a crashed container stays unresolved for every other caller)."""
from __future__ import annotations

import httpx
import pytest

from clockbot.drivers.base import DriverError
from clockbot.drivers.docker import DockerDriver
from clockbot.opsapi.jobs import CancelToken, StepFailed
from clockbot.profile import load

from .test_docker_unit import PROFILE, T0, FakeClock, FakeDocker, _write, declared, iso, run_steps


class StatefulDocker(FakeDocker):
    """The list says each container's own state (Docker does), not only running or exited."""

    def handler(self, request: httpx.Request) -> httpx.Response:
        r = super().handler(request)
        if request.method == "GET" and request.url.path == "/containers/json" and r.status_code == 200:
            import json
            out = json.loads(r.content)
            for item in out:
                name = item["Names"][0][1:]
                st = self.containers[name]["state"]
                item["State"] = "running" if st["Running"] else str(st.get("Status", "exited"))
            return httpx.Response(200, json=out)
        return r


@pytest.fixture
def env(monkeypatch):
    clock = FakeClock()

    async def token_sleep(self, seconds):
        await clock.sleep(seconds)
        self.check()

    monkeypatch.setattr(CancelToken, "sleep", token_sleep)
    docker = StatefulDocker(clock)
    driver = declared(DockerDriver("http://dockguard:2375", httpx.AsyncClient(transport=httpx.MockTransport(docker.handler)), clock))
    profile = load(_write(PROFILE))
    return type("Env", (), {"clock": clock, "docker": docker, "driver": driver, "profile": profile,
                            "web": profile.services["web"]})


def crashed(env, name="notes-web-1", status="exited", **kw):
    return env.docker.add(name, running=False, Status=status, **kw)


# ---- the exited container is the one ----------------------------------------------------------------------------------
async def test_an_exited_container_resolves_for_the_restart_verb(env):
    crashed(env)
    assert await env.driver.resolve(env.web, verb="restart") == "notes-web-1"


async def test_without_the_restart_verb_an_exited_container_is_still_not_a_running_one(env):
    crashed(env)
    with pytest.raises(DriverError, match=r"0 running containers match project notes service web"):
        await env.driver.resolve(env.web)
    with pytest.raises(DriverError, match=r"0 running containers"):
        await env.driver.resolve(env.web, verb="compress_logs")


async def test_a_running_container_resolves_for_restart_as_before(env):
    env.docker.add("notes-web-1")
    assert await env.driver.resolve(env.web, verb="restart") == "notes-web-1"
    assert await env.driver.resolve(env.web) == "notes-web-1"


async def test_a_running_container_wins_over_an_old_exited_one_as_state_reads_it(env):
    crashed(env, "notes-web-1")
    env.docker.add("notes-web-2")
    assert await env.driver.resolve(env.web, verb="restart") == "notes-web-2"


async def test_two_running_containers_are_refused_as_today(env):
    env.docker.add("notes-web-1")
    env.docker.add("notes-web-2")
    with pytest.raises(DriverError, match="2 running containers"):
        await env.driver.resolve(env.web, verb="restart")


async def test_two_exited_containers_are_refused_not_guessed_between(env):
    crashed(env, "notes-web-1")
    crashed(env, "notes-web-2")
    with pytest.raises(DriverError, match=r"2 containers \(none of them running\)"):
        await env.driver.resolve(env.web, verb="restart")


async def test_no_container_at_all_is_refused_for_restart(env):
    with pytest.raises(DriverError, match=r"0 running containers match project notes service web"):
        await env.driver.resolve(env.web, verb="restart")


# ---- the other states are refused by name ------------------------------------------------------------------------------
@pytest.mark.parametrize("status,why", [("created", "never started"), ("dead", "cannot be restarted"), ("removing", "removing it"),
                                        ("restarting", "already bringing it back")])
async def test_a_container_in_any_other_state_is_refused_naming_the_state(env, status, why):
    crashed(env, status=status)
    with pytest.raises(DriverError, match=rf"is {status}, so it is not restarted: .*{why}"):
        await env.driver.resolve(env.web, verb="restart")


async def test_a_paused_container_is_refused_unpause_it_first(env):
    crashed(env, status="paused", Paused=True)
    with pytest.raises(DriverError, match=r"is paused, so it is not restarted: unpause it first"):
        await env.driver.resolve(env.web, verb="restart")


async def test_a_state_nobody_knows_is_refused(env):
    crashed(env, status="teleporting")
    with pytest.raises(DriverError, match="is teleporting, so it is not restarted: only a container that is running or exited"):
        await env.driver.resolve(env.web, verb="restart")


# ---- never another project's or service's container ----------------------------------------------------------------------
async def test_an_exited_container_of_another_project_is_not_accepted(env):
    crashed(env, "other-web-1", project="other")
    with pytest.raises(DriverError, match=r"0 running containers match project notes service web"):
        await env.driver.resolve(env.web, verb="restart")


async def test_an_exited_container_of_another_service_is_not_accepted(env):
    crashed(env, "notes-db-1", service="db")
    with pytest.raises(DriverError, match=r"0 running containers match project notes service web"):
        await env.driver.resolve(env.web, verb="restart")


async def test_a_one_off_exited_container_is_not_the_service(env):
    crashed(env, "notes-web-run-1", oneoff=True)
    with pytest.raises(DriverError, match=r"0 running containers match project notes service web"):
        await env.driver.resolve(env.web, verb="restart")


async def test_an_exited_container_with_a_name_that_is_not_the_compose_one_is_refused(env):
    crashed(env, "my-own-name")
    with pytest.raises(DriverError, match="not named notes-web-<number>"):
        await env.driver.resolve(env.web, verb="restart")


async def test_the_list_query_carries_both_labels_and_all(env):
    import json
    crashed(env)
    await env.driver.resolve(env.web, verb="restart")
    q = env.docker.queries[0]
    assert q["all"] == "1" and json.loads(q["filters"])["label"][:2] == [
        "com.docker.compose.project=notes", "com.docker.compose.service=web"]


# ---- state(), check() and the restart itself ---------------------------------------------------------------------------
async def test_state_of_an_exited_container_reads_not_running_so_service_down_fires(env):
    crashed(env, started_ago=600)
    st = await env.driver.state(env.web)
    assert st["running"] == 0 and st["acting"] is False


async def test_check_resolves_an_exited_target_for_a_restart_action_and_only_then(env):
    crashed(env)
    action = env.profile.actions["restart_web"]
    checks = await env.driver.check(action, env.profile.services)
    resolves = [c for c in checks if c.name == "target_resolves:web"]
    assert resolves and resolves[0].state == "met" and "notes-web-1" in resolves[0].detail
    other = type("A", (), {"targets": ["web"], "verb": "set_flag"})()
    resolves = [c for c in await env.driver.check(other, env.profile.services) if c.name == "target_resolves:web"]
    assert resolves[0].state == "not_met"


async def test_an_exited_container_is_restarted_through_the_steps_and_comes_back(env):
    crashed(env, started_ago=900)
    env.docker.back_after_s = 3
    name = await env.driver.resolve(env.web, verb="restart")
    out = await run_steps(env.driver.steps("restart", name, {}))
    assert [c for c in env.docker.calls if c[0] == "POST"] == [("POST", "/containers/notes-web-1/restart")]
    assert out[0]["previous_started_at"] == iso(T0 - 900) and out[1]["started_at"] == iso(T0 + 3)
    assert env.docker.containers["notes-web-1"]["state"]["Running"] is True


@pytest.mark.parametrize("status,extra", [("paused", {"Paused": True}), ("created", {}), ("dead", {}), ("removing", {})])
async def test_the_restart_step_itself_refuses_a_container_that_changed_state_after_the_resolve(env, status, extra):
    crashed(env, status=status, **extra)
    with pytest.raises(StepFailed, match=rf"is {status}, so it is not restarted"):
        await env.driver.steps("restart", "notes-web-1", {})[0].fn(CancelToken())
    assert not [c for c in env.docker.calls if c[0] == "POST"], "a paused container is never sent a restart"


async def test_the_restart_step_still_restarts_a_container_in_its_restart_back_off(env):
    env.docker.add("notes-web-1", Restarting=True, Status="restarting", Running=False)
    out = await env.driver.steps("restart", "notes-web-1", {})[0].fn(CancelToken())
    assert out["container"] == "notes-web-1" and [c for c in env.docker.calls if c[0] == "POST"]


# ---- LOW-3: the proxy's name rule lets a plain `docker run --name <project>-<service>-<n>` through; the labels must agree ----
def _relabel(env, name, project=None, service=None, drop=False):
    """What `inspect` says the labels are, while the list (the filter by label) still says the declared ones."""
    labels = dict(env.docker.containers[name]["labels"])
    if drop:
        labels.clear()
    else:
        labels["com.docker.compose.project"] = project or labels["com.docker.compose.project"]
        labels["com.docker.compose.service"] = service or labels["com.docker.compose.service"]
    env.docker.containers[name]["inspect_labels"] = labels


@pytest.mark.parametrize("how", [dict(project="idrapp"), dict(service="worker"), dict(drop=True)])
async def test_the_restart_step_refuses_a_container_whose_labels_are_not_the_declared_service(env, how):
    crashed(env, "notes-web-1")
    await env.driver.resolve(env.web, verb="restart")          # the caller resolved it; then the labels turned out to differ
    _relabel(env, "notes-web-1", **how)
    with pytest.raises(StepFailed, match=r"carries com.docker.compose.project=.* it is refused"):
        await env.driver.steps("restart", "notes-web-1", {})[0].fn(CancelToken())
    assert not [c for c in env.docker.calls if c[0] == "POST"], "no restart is ever sent to it"


async def test_the_refusal_names_both_labels_and_the_declared_pair(env):
    crashed(env, "notes-web-1")
    await env.driver.resolve(env.web, verb="restart")
    _relabel(env, "notes-web-1", project="idrapp")
    with pytest.raises(StepFailed) as e:
        await env.driver.steps("restart", "notes-web-1", {})[0].fn(CancelToken())
    msg = str(e.value)
    assert "com.docker.compose.project='idrapp'" in msg and "com.docker.compose.service='web'" in msg
    assert "project='notes' service='web'" in msg


async def test_state_reads_nothing_from_a_container_with_the_wrong_labels(env):
    env.docker.add("notes-web-1")
    assert (await env.driver.state(env.web))["running"] == 1
    _relabel(env, "notes-web-1", project="idrapp")
    assert await env.driver.state(env.web) == {}


# ---- fix run 1, LOW-3: no recorded declaration, no restart ("resolve first") -------------------------------------------------
def fresh_driver(env):
    return DockerDriver("http://dockguard:2375", httpx.AsyncClient(transport=httpx.MockTransport(env.docker.handler)), env.clock)


async def test_a_restart_step_for_a_container_nobody_resolved_is_refused_with_resolve_first_and_sends_nothing(env):
    env.docker.add("notes-web-1")
    with pytest.raises(StepFailed, match="resolve first"):
        await fresh_driver(env).steps("restart", "notes-web-1", {})[0].fn(CancelToken())
    assert env.docker.calls == [], "not even the inspect is sent"


async def test_the_hyphen_split_cannot_fool_the_label_check(env):
    # declared project `a`, service `b-c`; a container of project `a-b`, service `c` carries the name `a-b-c-1`, which is
    # also `a` + `b-c` + `-1` to the proxy's name rule. Its own labels are consistent with its name, so only the declaration
    # (which nobody recorded for this instance) can tell it is not the declared service's.
    env.docker.add("a-b-c-1", project="a-b", service="c")
    with pytest.raises(StepFailed, match="resolve first"):
        await fresh_driver(env).steps("restart", "a-b-c-1", {})[0].fn(CancelToken())
    assert [c for c in env.docker.calls if c[0] == "POST"] == []


async def test_after_a_resolve_of_the_declared_service_the_same_step_runs(env):
    env.docker.add("notes-web-1")
    drv = fresh_driver(env)
    assert await drv.resolve(env.web, verb="restart") == "notes-web-1"
    out = await drv.steps("restart", "notes-web-1", {})[0].fn(CancelToken())
    assert out["container"] == "notes-web-1" and [c for c in env.docker.calls if c[0] == "POST"]


async def test_a_resolve_of_one_service_does_not_declare_another_container(env):
    env.docker.add("notes-web-1")
    env.docker.add("a-b-c-1", project="a-b", service="c")
    drv = fresh_driver(env)
    await drv.resolve(env.web, verb="restart")
    with pytest.raises(StepFailed, match="resolve first"):
        await drv.steps("restart", "a-b-c-1", {})[0].fn(CancelToken())


async def test_state_records_the_declaration_as_well(env):
    env.docker.add("notes-web-1")
    drv = fresh_driver(env)
    await drv.state(env.web)
    assert (await drv.steps("restart", "notes-web-1", {})[0].fn(CancelToken()))["container"] == "notes-web-1"


async def test_after_a_resolve_of_an_exited_container_the_same_step_runs(env):
    crashed(env, "notes-web-1", started_ago=900)
    drv = fresh_driver(env)
    assert await drv.resolve(env.web, verb="restart") == "notes-web-1"
    assert (await drv.steps("restart", "notes-web-1", {})[0].fn(CancelToken()))["container"] == "notes-web-1"


async def test_a_plain_resolve_records_the_declaration_too(env):
    env.docker.add("notes-web-1")
    drv = fresh_driver(env)
    assert await drv.resolve(env.web) == "notes-web-1"
    assert (await drv.steps("restart", "notes-web-1", {})[0].fn(CancelToken()))["container"] == "notes-web-1"
