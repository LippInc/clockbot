"""The demo router driver, in-process against the real sandbox platform admin app (httpx.ASGITransport).

Nothing here talks to a network: the driver's HTTP client routes `platform` to the real admin app and the two
colours' health URLs to a small table the test controls. The profile is the real `sandbox/clockbot.yaml`, so the
driver is handed the same `Service` objects the registry would hand it.
"""
from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path

import httpx
import pytest

from clockbot.drivers.base import DriverError, DriverRefused, DriverStep
from clockbot.opsapi.jobs import Cancelled, CancelToken, JobRunner, StepFailed
from clockbot.opsapi.oplog import Lockdown, OpsLog
from clockbot.profile import load
from sandbox.demo import Driver
from sandbox.platform.app import Settings, create_apps

REPO = Path(__file__).resolve().parents[2]
CLOCKBOT_KEY = "ck-demo-test-key-9f3a"
CHAOS_KEY = "ch-demo-test-key-77b1"
HOSTS = {"shop-blue": "blue", "shop-green": "green"}


class Clock:
    def __init__(self, start: float = 1_000.0) -> None:
        self.t = start

    def now(self) -> float:
        return self.t

    def __call__(self) -> float:           # the platform app takes a plain callable
        return self.t

    async def sleep(self, seconds: float) -> None:
        self.t += seconds


class World(httpx.AsyncBaseTransport):
    """`platform` -> the real admin app. The colours' health URLs -> `health[host]`: a status, "down", or a
    float (answer 200 after that many seconds)."""

    def __init__(self, admin_app) -> None:
        self.asgi = httpx.ASGITransport(app=admin_app)
        self.health: dict[str, object] = {"shop-blue": 200, "shop-green": 200}
        self.platform_delay = 0.0
        self.seen: list[tuple[str, str]] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        host = request.url.host
        self.seen.append((request.method, f"{host}{request.url.path}"))
        if host == "platform":
            if self.platform_delay and request.method == "POST" and request.url.path == "/switch-back":
                await asyncio.sleep(self.platform_delay)
            return await self.asgi.handle_async_request(request)
        beh = self.health[host]
        if beh == "down":
            raise httpx.ConnectError("refused", request=request)
        if isinstance(beh, float):
            await asyncio.sleep(beh)
            return httpx.Response(200, json={"status": "ok"})
        return httpx.Response(int(beh), json={"status": "x"})


@pytest.fixture(scope="module")
def profile():
    return load(REPO / "sandbox" / "clockbot.yaml")


class Rig:
    def __init__(self, tmp_path, profile, **block_over) -> None:
        self.clock = Clock()
        env = {"DATA_DIR": str(tmp_path / "platform"), "PLATFORM_KEYS": f"clockbot={CLOCKBOT_KEY},chaos={CHAOS_KEY}"}
        _, self.admin = create_apps(Settings(env=env), http=httpx.AsyncClient(
            transport=httpx.MockTransport(lambda r: httpx.Response(200))), clock=self.clock)
        self.world = World(self.admin)
        self.http = httpx.AsyncClient(transport=self.world)
        self.profile = profile
        self.shop = profile.services["shop"]
        block = dict(self.shop.platform.model_extra)
        block.update(kind="demo", probe_gap_s=0.01, **block_over)
        self.driver = Driver(block, http=self.http, clock=self.clock, env={"PLATFORM_KEY": CLOCKBOT_KEY})
        self.driver.bind(profile)

    async def deploy(self, colour: str, advance: float = 1.0) -> None:
        self.clock.t += advance
        r = await self.http.post("http://platform:8081/deploy", headers={"X-Platform-Key": CHAOS_KEY},
                                 json={"color": colour, "reason": "test"})
        assert r.status_code == 200, r.text

    async def ledger(self) -> list[dict]:
        return (await self.http.get("http://platform:8081/ledger")).json()["entries"]

    async def active(self) -> str:
        return (await self.http.get("http://platform:8081/active")).json()["color"]

    def params(self, **over) -> dict:
        p = {"previous_release_id": "blue:v1", "release_id": "green:v2", "idempotency_key": "idem-test-0001"}
        p.update(over)
        return p

    async def run(self, steps, token: CancelToken | None = None) -> list[dict]:
        token = token or CancelToken()
        out = []
        for s in steps:
            token.check()
            out.append(await s.fn(token))
        return out


@pytest.fixture
def rig(tmp_path, profile):
    return Rig(tmp_path, profile)


# ---- resolve and state -------------------------------------------------------------------------------------
async def test_resolve_names_the_colour_that_takes_traffic(rig):
    assert await rig.driver.resolve(rig.shop) == "shop-blue"
    await rig.deploy("green")
    assert await rig.driver.resolve(rig.shop) == "shop-green"


async def test_state_before_any_deploy_has_no_previous_release(rig):
    st = await rig.driver.state(rig.shop)
    assert st["release_id"] == "blue:v1"
    assert st["previous_release_available"] == 0
    assert "previous_release_id" not in st and "previous_release_warm" not in st


async def test_state_after_a_deploy_reports_the_previous_release(rig):
    await rig.deploy("green")
    st = await rig.driver.state(rig.shop)
    assert st["release_id"] == "green:v2"
    assert st["previous_release_id"] == "blue:v1"
    assert st["previous_release_pinned"] == 1
    assert st["previous_release_available"] == 1
    assert st["previous_release_warm"] == 1
    assert st["release_at"] == rig.clock.t
    # the ledger does not say how long blue served before this deploy: left out, never guessed
    assert "previous_release_live_s" not in st


async def test_previous_release_live_s_comes_from_the_ledger(rig):
    await rig.deploy("green")                    # blue -> green at t0
    await rig.deploy("blue", advance=640.0)      # green -> blue 640 s later: green served 640 s
    st = await rig.driver.state(rig.shop)
    assert st["previous_release_id"] == "green:v2"
    assert st["previous_release_live_s"] == pytest.approx(640.0)


async def test_state_numbers_are_numbers_and_ids_are_id_shaped(rig):
    await rig.deploy("green")
    st = await rig.driver.state(rig.shop)
    for k, v in st.items():
        assert isinstance(v, (int, float, str)) and not isinstance(v, bool), k
    assert all(isinstance(st[k], (int, float)) for k in st if k not in ("release_id", "previous_release_id"))


# ---- warm vs available ------------------------------------------------------------------------------------
@pytest.mark.parametrize("beh", [500, 503, "down", 3.0])
async def test_warm_is_0_when_the_previous_colour_health_fails(rig, beh):
    """Known-bad 1: warm read 1 while the previous colour's health fails."""
    await rig.deploy("green")
    rig.world.health["shop-blue"] = beh
    rig.driver._cfg = type(rig.driver._cfg)(**{**rig.driver._cfg.__dict__, "probe_timeout_s": 0.3})
    st = await rig.driver.state(rig.shop)
    assert st["previous_release_warm"] == 0


async def test_warm_is_1_only_when_the_previous_colour_answers_2xx(rig):
    await rig.deploy("green")
    rig.world.health["shop-blue"] = 204
    assert (await rig.driver.state(rig.shop))["previous_release_warm"] == 1
    rig.world.health["shop-blue"] = 404
    assert (await rig.driver.state(rig.shop))["previous_release_warm"] == 0


async def test_warm_is_about_the_previous_colour_not_the_current_one(rig):
    await rig.deploy("green")
    rig.world.health["shop-green"] = 500          # the bad new release
    rig.world.health["shop-blue"] = 200
    assert (await rig.driver.state(rig.shop))["previous_release_warm"] == 1


async def test_available_is_the_platforms_history_not_a_health_reading(rig):
    """Known-bad 4: available set from health instead of the platform's history."""
    await rig.deploy("green")
    rig.world.health["shop-blue"] = 500
    st = await rig.driver.state(rig.shop)
    assert st["previous_release_available"] == 1 and st["previous_release_warm"] == 0
    # and the other way: both colours healthy, but the platform has nothing to go back to
    rig.world.health["shop-blue"] = 200
    await rig.http.post("http://platform:8081/reset", headers={"X-Platform-Key": CHAOS_KEY})
    st = await rig.driver.state(rig.shop)
    assert st["previous_release_available"] == 0


async def test_available_drops_to_0_once_the_platform_has_switched_back(rig):
    await rig.deploy("green")
    await rig.run(rig.driver.steps("rollback", "shop-green", rig.params()))
    st = await rig.driver.state(rig.shop)
    assert st["release_id"] == "blue:v1"
    assert st["previous_release_available"] == 0     # the platform refuses a second switch back


async def test_state_with_unbound_profile_leaves_warm_out(rig):
    await rig.deploy("green")
    rig.driver._services = {}
    st = await rig.driver.state(rig.shop)
    assert "previous_release_warm" not in st and st["previous_release_available"] == 1


async def test_unreadable_platform_is_a_driver_error(rig):
    async def boom(request):
        raise httpx.ConnectError("refused", request=request)
    dead = Driver(dict(rig.shop.platform.model_extra, kind="demo"), env={"PLATFORM_KEY": CLOCKBOT_KEY},
                  http=httpx.AsyncClient(transport=httpx.MockTransport(boom)))
    for call in (dead.state, dead.resolve):
        with pytest.raises(DriverError) as ei:
            await call(rig.shop)
        assert "ConnectError" in str(ei.value) and CLOCKBOT_KEY not in str(ei.value)


# ---- rollback ---------------------------------------------------------------------------------------------
async def test_rollback_switches_traffic_back_to_the_previous_colour(rig):
    await rig.deploy("green")
    steps = rig.driver.steps("rollback", await rig.driver.resolve(rig.shop), rig.params())
    assert [s.name for s in steps] == ["probe_previous_1", "probe_previous_2", "probe_previous_3", "flip", "confirm"]
    results = await rig.run(steps)
    assert await rig.active() == "blue"
    entry = next(e for e in await rig.ledger() if e["kind"] == "switch_back")
    assert entry["to_color"] == "blue" and entry["actor"] == "clockbot"
    flip = results[3]
    assert flip["calls"] == ["GET /active", "GET /ledger", "POST /switch-back"] and flip["status"] == 200
    assert results[4]["active"] == "blue"


async def test_rollback_results_never_hold_the_key_and_always_name_a_limit(rig):
    await rig.deploy("green")
    steps = rig.driver.steps("rollback", "shop-green", rig.params())
    results = await rig.run(steps)
    blob = json.dumps(results) + " ".join(s.cancel_text for s in steps)
    assert CLOCKBOT_KEY not in blob and CHAOS_KEY not in blob
    for s, r in zip(steps, results):
        assert isinstance(s, DriverStep)
        assert s.limit_s > 0 and r["limit_s"] == s.limit_s
        assert 0 < s.longest_wait_s <= s.limit_s
        assert "not recalled" in s.cancel_text
        assert all(c.split(" ", 1)[0] in ("GET", "POST") and "?" not in c for c in r["calls"])


async def test_each_rollback_step_names_its_true_token_only_bound(rig):
    steps = rig.driver.steps("rollback", "shop-green", rig.params())
    cfg = rig.driver._cfg
    by = {s.name: s for s in steps}
    assert by["probe_previous_1"].longest_wait_s == cfg.probe_timeout_s
    assert by["flip"].longest_wait_s == cfg.flip_timeout_s
    assert by["confirm"].longest_wait_s == cfg.flip_timeout_s
    assert "POST /switch-back" in by["flip"].cancel_text and "not recalled" in by["flip"].cancel_text


async def test_a_failing_probe_stops_the_job_before_the_flip(rig):
    await rig.deploy("green")
    rig.world.health["shop-blue"] = 500
    steps = rig.driver.steps("rollback", "shop-green", rig.params())
    with pytest.raises(StepFailed) as ei:
        await rig.run(steps)
    assert "shop-blue failed health probe 1 of 3" in str(ei.value)
    assert await rig.active() == "green"
    assert not [e for e in await rig.ledger() if e["kind"] == "switch_back"]


async def test_rollback_refuses_when_the_previous_release_changed_since_the_checks(rig):
    await rig.deploy("green")
    steps = rig.driver.steps("rollback", "shop-green", rig.params())      # checked against blue:v1
    await rig.deploy("blue")                                              # a new deploy: the previous is green now
    with pytest.raises(StepFailed) as ei:
        await rig.run(steps)
    assert "no longer the one the checks saw" in str(ei.value)
    assert not [e for e in await rig.ledger() if e["kind"] == "switch_back"]


async def test_a_wrong_key_is_a_failed_step_that_never_echoes_the_key(rig):
    await rig.deploy("green")
    bad = Driver(dict(rig.shop.platform.model_extra, kind="demo", probe_gap_s=0.01), http=rig.http,
                 clock=rig.clock, env={"PLATFORM_KEY": "wrong-key-value-xyz"})
    bad.bind(rig.profile)
    with pytest.raises(StepFailed) as ei:
        await rig.run(bad.steps("rollback", "shop-green", rig.params()))
    assert "401" in str(ei.value) and "wrong-key-value-xyz" not in str(ei.value)


async def test_a_step_past_its_limit_fails(rig):
    await rig.deploy("green")
    steps = {s.name: s for s in rig.driver.steps("rollback", "shop-green", rig.params())}
    ticks = iter(range(0, 10_000, 1000))
    rig.clock.now = lambda: float(next(ticks))        # every look at the clock jumps 1000 s
    with pytest.raises(StepFailed) as ei:
        await steps["flip"].fn(CancelToken())
    assert "limit" in str(ei.value)
    assert not [e for e in await rig.ledger() if e["kind"] == "switch_back"]


# ---- kill and the cancel token ----------------------------------------------------------------------------
@pytest.fixture
def slow_rig(tmp_path, profile):
    """Probe gap of 30 s: a step that ignores the token would sit in it."""
    r = Rig(tmp_path, profile)
    r.driver._cfg = type(r.driver._cfg)(**{**r.driver._cfg.__dict__, "probe_gap_s": 30.0})
    return r


async def test_a_kill_through_the_job_runner_ends_cancelled_with_no_flip(slow_rig, tmp_path):
    rig = slow_rig
    await rig.deploy("green")
    runner = JobRunner(OpsLog(tmp_path / "ops"), Lockdown(tmp_path / "ops"))
    task = runner.start("job-1", "switch_back", {}, rig.driver.steps("rollback", "shop-green", rig.params()))
    await asyncio.sleep(0.3)                       # probe 1 is done, probe 2 sits in the gap
    killed = await runner.kill()
    await asyncio.wait([task], timeout=3)
    assert killed["job_id"] == "job-1"
    assert runner.results["job-1"]["status"] == "cancelled"
    assert await rig.active() == "green"
    assert not [e for e in await rig.ledger() if e["kind"] == "switch_back"]


async def test_the_cancel_token_alone_stops_a_waiting_step_within_a_second(slow_rig):
    """Known-bad 2: a rollback step that ignores the cancel token. The token is the only signal here
    (no task cancel), so a step that sleeps its own sleep sits in the 30 s gap and this goes red."""
    rig = slow_rig
    await rig.deploy("green")
    step = rig.driver.steps("rollback", "shop-green", rig.params())[1]          # probe_previous_2
    token = CancelToken()
    t0 = time.monotonic()
    task = asyncio.create_task(step.fn(token))
    await asyncio.sleep(0.2)
    token.cancel()
    with pytest.raises(Cancelled):
        await asyncio.wait_for(task, 1.0)
    assert time.monotonic() - t0 < 1.5


@pytest.mark.parametrize("name", ["probe_previous_1", "flip", "confirm"])
async def test_a_cancelled_token_stops_every_step_before_its_first_request(rig, name):
    await rig.deploy("green")
    step = {s.name: s for s in rig.driver.steps("rollback", "shop-green", rig.params())}[name]
    token = CancelToken()
    token.cancel()
    before = len(rig.world.seen)
    with pytest.raises(Cancelled):
        await step.fn(token)
    assert len(rig.world.seen) == before            # no request was sent after the kill
    assert await rig.active() == "green"


async def test_an_unanswered_request_ends_inside_longest_wait_s(tmp_path, profile):
    rig = Rig(tmp_path, profile, flip_timeout_s=0.5, probe_timeout_s=0.3)
    await rig.deploy("green")
    steps = {s.name: s for s in rig.driver.steps("rollback", "shop-green", rig.params())}
    rig.world.health["shop-blue"] = 30.0
    t0 = time.monotonic()
    with pytest.raises(StepFailed):
        await steps["probe_previous_1"].fn(CancelToken())
    assert time.monotonic() - t0 <= steps["probe_previous_1"].longest_wait_s + 0.5
    rig.world.platform_delay = 30.0
    t0 = time.monotonic()
    with pytest.raises(StepFailed) as ei:
        await steps["flip"].fn(CancelToken())
    assert time.monotonic() - t0 <= steps["flip"].longest_wait_s + 0.5 + 0.5      # the reads before the POST
    assert "may have been done" in str(ei.value)


# ---- refusals ---------------------------------------------------------------------------------------------
@pytest.mark.parametrize("call", ["resolve", "state"])
async def test_a_bare_id_string_is_refused(rig, call):
    with pytest.raises(DriverRefused) as ei:
        await getattr(rig.driver, call)("shop")
    assert "Service object" in str(ei.value)


@pytest.mark.parametrize("sid", ["shop-blue", "shop-green", "payments"])
@pytest.mark.parametrize("call", ["resolve", "state"])
async def test_a_service_that_is_not_the_demo_router_is_refused(rig, sid, call):
    with pytest.raises(DriverRefused):
        await getattr(rig.driver, call)(rig.profile.services[sid])


def test_the_colours_run_on_the_docker_driver(profile):
    assert profile.services["shop-blue"].platform.kind == "docker"
    assert profile.services["shop-green"].platform.kind == "docker"
    assert profile.services["shop"].platform.kind == "demo"


@pytest.mark.parametrize("verb", ["restart", "compress_logs", "set_switch", "run_action", "scale", "exec"])
def test_steps_refuses_every_verb_but_rollback(rig, verb):
    with pytest.raises(DriverRefused):
        rig.driver.steps(verb, "shop-blue", {})


@pytest.mark.parametrize("over", [
    {"previous_release_id": None}, {"previous_release_id": "violet:v1"}, {"previous_release_id": "green:v2"},
    {"previous_release_id": "no-colon"}, {"idempotency_key": None}, {"idempotency_key": ""},
])
def test_rollback_refuses_bad_params(rig, over):
    with pytest.raises(DriverRefused):
        rig.driver.steps("rollback", "shop-green", rig.params(**over))


def test_rollback_refuses_a_target_that_is_not_a_declared_colour(rig):
    with pytest.raises(DriverRefused):
        rig.driver.steps("rollback", "payments", rig.params())


def test_rollback_refuses_without_the_key_or_the_health_url(tmp_path, profile):
    rig = Rig(tmp_path, profile)
    nokey = Driver(dict(rig.shop.platform.model_extra, kind="demo"), http=rig.http, env={})
    nokey.bind(profile)
    with pytest.raises(DriverRefused) as ei:
        nokey.steps("rollback", "shop-green", rig.params())
    assert "PLATFORM_KEY" in str(ei.value)
    rig.driver._services = {}
    with pytest.raises(DriverRefused):
        rig.driver.steps("rollback", "shop-green", rig.params())


def test_a_block_that_is_not_a_demo_router_cannot_build_a_driver(profile):
    for sid in ("shop-blue", "payments"):
        with pytest.raises(DriverRefused):
            Driver(profile.services[sid], env={})


# ---- check ------------------------------------------------------------------------------------------------
async def test_check_is_met_on_the_real_platform_and_the_forbidden_call_is_refused(rig):
    action = rig.profile.actions["switch_back"]
    checks = await rig.driver.check(action, rig.profile.services)
    by = {c.name: c for c in checks}
    assert {c.state for c in checks} == {"met"}, [(c.name, c.state, c.detail) for c in checks]
    assert by["forbidden_call_refused"].value == 403
    assert "least grant" in by["forbidden_call_refused"].detail
    assert CLOCKBOT_KEY not in " ".join(c.detail for c in checks)
    assert not [e for e in await rig.ledger() if e["kind"] == "deploy"]     # the probe changed nothing


async def test_check_fails_when_the_key_can_deploy_and_still_deploys_nothing(rig):
    chaos = Driver(dict(rig.shop.platform.model_extra, kind="demo"), http=rig.http, clock=rig.clock,
                   env={"PLATFORM_KEY": CHAOS_KEY})
    checks = {c.name: c for c in await chaos.check(rig.profile.actions["switch_back"], rig.profile.services)}
    assert checks["forbidden_call_refused"].state == "not_met"
    assert CHAOS_KEY not in checks["forbidden_call_refused"].detail
    assert not [e for e in await rig.ledger() if e["kind"] == "deploy"]     # a bad body: nothing was deployed


async def test_check_without_a_key_or_with_an_unknown_key(rig):
    nokey = Driver(dict(rig.shop.platform.model_extra, kind="demo"), http=rig.http, env={})
    c = {x.name: x for x in await nokey.check(rig.profile.actions["switch_back"], rig.profile.services)}
    assert c["credential_present"].state == "not_met" and c["forbidden_call_refused"].state == "not_checked"
    unk = Driver(dict(rig.shop.platform.model_extra, kind="demo"), http=rig.http, env={"PLATFORM_KEY": "nope-nope"})
    c = {x.name: x for x in await unk.check(rig.profile.actions["switch_back"], rig.profile.services)}
    assert c["forbidden_call_refused"].state == "not_met" and "nope-nope" not in c["forbidden_call_refused"].detail


async def test_check_names_a_colour_without_a_health_url(rig):
    services = dict(rig.profile.services)
    blue = services["shop-blue"]
    services["shop-blue"] = type("S", (), {"health": None, "platform": blue.platform})()
    c = {x.name: x for x in await rig.driver.check(rig.profile.actions["switch_back"], services)}
    assert c["colours_declared"].state == "not_met" and "shop-blue" in c["colours_declared"].detail


async def test_check_refuses_other_verbs(rig):
    c = await rig.driver.check(rig.profile.actions["restart_service"], rig.profile.services)
    assert [x.state for x in c] == ["not_met"]
