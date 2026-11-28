"""Unit tests for the Render driver. No network: every call goes through httpx.MockTransport."""
from __future__ import annotations

import asyncio
import copy
import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from clockbot.drivers.base import DriverError, DriverRefused
from clockbot.drivers.render import FORBIDDEN_CALL_DETAIL, RenderDriver
from clockbot.opsapi.jobs import Cancelled, CancelToken
from clockbot.opsapi.preconditions import all_met

FIX = Path(__file__).parent / "fixtures"
SID = "srv-d0cjkelq67qs70c2pugg"
KEY = "rnd_TESTKEY0123456789abcdefghij"
LIVE, PREV, OLD = "dep-d0live000003", "dep-d0prev000002", "dep-d0old0000001"
NOW = 1795867500.0   # 2026-11-28T12:05:00Z, five minutes after the newest fixture event


def load(name: str):
    return json.loads((FIX / name).read_text(encoding="utf-8"))


class FakeClock:
    def __init__(self, now: float = NOW):
        self._now = now
        self.slept: list[float] = []
        self.on_sleep = None

    def now(self) -> float:
        return self._now

    async def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self._now += seconds
        if self.on_sleep:
            self.on_sleep(self)


class FakeRender:
    """A small Render API: fixture-backed defaults, queued one-off answers, and per-route callables."""

    def __init__(self, clock: FakeClock | None = None):
        self.clock = clock or FakeClock()
        self.service = load("render-service.json")
        self.deploys = load("render-deploys.json")
        self.events = load("render-events.json")
        self.memory = load("render-memory.json")
        self.limit = load("render-memory-limit.json")
        self.instances = load("render-instances.json")
        self.calls: list[tuple[str, str, dict]] = []
        self.queue: dict[tuple[str, str], list[httpx.Response]] = {}
        self.dynamic: dict[tuple[str, str], object] = {}
        self.named: list[dict] = []
        self.auth_seen: list[str] = []

    def paths(self, method: str | None = None) -> list[str]:
        return [p for m, p, _ in self.calls if method is None or m == method]

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/v1")
        self.calls.append((request.method, path, dict(request.url.params)))
        self.auth_seen.append(request.headers.get("authorization", ""))
        if request.headers.get("authorization") != f"Bearer {KEY}":
            return httpx.Response(401, json={"message": "unauthorized"})
        key = (request.method, path)
        if self.queue.get(key):
            return self.queue[key].pop(0)
        if key in self.dynamic:
            return self.dynamic[key](request)
        m = request.method
        if m == "GET" and path == f"/services/{SID}":
            return httpx.Response(200, json=self.service)
        if m == "GET" and path == "/services":
            return httpx.Response(200, json=[{"service": s, "cursor": "c"} for s in self.named])
        if m == "GET" and path == f"/services/{SID}/deploys":
            return httpx.Response(200, json=self.deploys)
        if m == "GET" and path.startswith(f"/services/{SID}/deploys/"):
            did = path.rsplit("/", 1)[1]
            for row in self.deploys:
                if row["deploy"]["id"] == did:
                    return httpx.Response(200, json=row["deploy"])
            return httpx.Response(404, json={"message": "nope"})
        if m == "GET" and path == f"/services/{SID}/events":
            return httpx.Response(200, json=self.events)
        if m == "GET" and path == f"/services/{SID}/instances":
            return httpx.Response(200, json=self.instances)
        if m == "GET" and path == "/metrics/memory":
            return httpx.Response(200, json=self.memory)
        if m == "GET" and path == "/metrics/memory-limit":
            return httpx.Response(200, json=self.limit)
        if m == "POST" and path == f"/services/{SID}/restart":
            return httpx.Response(200)
        if m == "POST" and path == f"/services/{SID}/rollback":
            return httpx.Response(201, json={"id": "dep-d0roll000004", "status": "created"})
        return httpx.Response(404, json={"message": "no such route"})

    def driver(self, key: str = KEY) -> RenderDriver:
        http = httpx.AsyncClient(transport=httpx.MockTransport(self.handler))
        return RenderDriver(api_key=key, http=http, clock=self.clock)


async def resolved(fake: FakeRender) -> RenderDriver:
    drv = fake.driver()
    assert await drv.resolve(SID) == SID
    return drv


# ---- resolve -----------------------------------------------------------------------------------------

async def test_resolve_one_by_id():
    fake = FakeRender()
    drv = fake.driver()
    assert await drv.resolve(SID) == SID
    assert fake.paths() == [f"/services/{SID}"]
    assert fake.auth_seen == [f"Bearer {KEY}"]


async def test_resolve_none_id_unknown():
    fake = FakeRender()
    fake.queue[("GET", f"/services/{SID}")] = [httpx.Response(404, json={"message": "x"})]
    with pytest.raises(DriverError, match="no Render service with id"):
        await fake.driver().resolve(SID)


async def test_resolve_answer_for_a_different_service_is_refused():
    fake = FakeRender()
    fake.service["id"] = "srv-d0zzzzzzzzzzzzzzzzzz"
    with pytest.raises(DriverError, match="different service"):
        await fake.driver().resolve(SID)


async def test_resolve_suspended_service_says_so():
    fake = FakeRender()
    fake.service["suspended"] = "suspended"
    with pytest.raises(DriverError, match="is suspended"):
        await fake.driver().resolve(SID)


async def test_resolve_by_name_none_one_several():
    fake = FakeRender()
    svc = copy.deepcopy(fake.service)
    svc["name"] = "web-a"
    drv = fake.driver()
    with pytest.raises(DriverError, match="no Render service named web-a"):
        await drv.resolve("web-a")
    fake.named = [svc, {**svc, "name": "web-a-extra", "id": "srv-d0bbbbbbbbbbbbbbbbbb"}]   # a near name is not a match
    assert await drv.resolve("web-a") == SID
    fake.named = [svc, {**svc, "id": "srv-d0bbbbbbbbbbbbbbbbbb"}]
    with pytest.raises(DriverError, match="2 Render services are named web-a"):
        await drv.resolve("web-a")


async def test_resolve_without_a_key_names_the_variable_not_a_value():
    fake = FakeRender()
    with pytest.raises(DriverError, match="RENDER_API_KEY is not set"):
        await fake.driver(key="").resolve(SID)
    assert fake.calls == []


async def test_key_is_read_once_from_the_environment(monkeypatch):
    monkeypatch.setenv("RENDER_API_KEY", KEY)
    fake = FakeRender()
    drv = RenderDriver(http=httpx.AsyncClient(transport=httpx.MockTransport(fake.handler)), clock=fake.clock)
    monkeypatch.setenv("RENDER_API_KEY", "changed-after-construction")
    assert await drv.resolve(SID) == SID
    assert fake.auth_seen == [f"Bearer {KEY}"]


# ---- state -------------------------------------------------------------------------------------------

async def test_state_every_key():
    fake = FakeRender()
    st = await (await resolved(fake)).state(SID)
    assert st == {
        "running": 1,
        "starts_10m": 2,                        # server_restarted 12:01 + server_failed 11:58; 11:40 is outside
        "memory_ratio": pytest.approx(0.5),     # 256 MB of 512 MB, newest point
        "last_change_at": pytest.approx(NOW - 240),   # server_restarted 12:01 is the newest change
        "release_id": LIVE,
        "release_at": pytest.approx(NOW - 900),       # live deploy finished 11:50
        "previous_release_id": PREV,
        "previous_release_live_s": pytest.approx(1800),  # 11:20 -> 11:50
        "previous_release_pinned": 1,           # image ref names a digest
        "previous_release_available": 1,        # free plan, first previous deploy
    }


async def test_state_does_not_invent_a_key_the_platform_does_not_report():
    fake = FakeRender()
    fake.queue[("GET", f"/services/{SID}/events")] = [httpx.Response(403, json={})]
    fake.queue[("GET", "/metrics/memory")] = [httpx.Response(404, json={})]
    drv = await resolved(fake)
    st = await drv.state(SID)
    assert "starts_10m" not in st and "memory_ratio" not in st
    assert st["running"] == 1 and st["release_id"] == LIVE
    assert st["last_change_at"] == pytest.approx(NOW - 900)   # only the deploy time is known now


async def test_state_memory_ratio_left_out_without_a_limit():
    fake = FakeRender()
    fake.limit = []
    st = await (await resolved(fake)).state(SID)
    assert "memory_ratio" not in st
    fake.limit = [{**fake.memory[0], "values": [{"timestamp": "2026-11-28T12:04:00Z", "value": 0}]}]
    assert "memory_ratio" not in await (await resolved(fake)).state(SID)


async def test_state_no_deploys_leaves_out_the_deploy_readings():
    fake = FakeRender()
    fake.deploys = []
    st = await (await resolved(fake)).state(SID)
    assert "running" not in st and "release_id" not in st and "previous_release_id" not in st


async def test_state_running_zero_when_latest_deploy_is_not_live_or_suspended():
    fake = FakeRender()
    fake.deploys.insert(0, {"deploy": {"id": "dep-d0new0000005", "status": "update_in_progress",
                                       "createdAt": "2026-11-28T12:04:00Z"}, "cursor": "c"})
    st = await (await resolved(fake)).state(SID)
    assert st["running"] == 0 and st["release_id"] == LIVE
    fake2 = FakeRender()
    drv = await resolved(fake2)
    fake2.service["suspended"] = "suspended"
    assert (await drv.state(SID))["running"] == 0


async def test_state_pinned_reads_commit_digest_and_tag():
    fake = FakeRender()
    drv = await resolved(fake)
    prev = fake.deploys[1]["deploy"]
    prev.pop("image")
    prev["commit"] = {"id": "9fceb02d0ae598e95dc970b74767f19372d61af8"}
    assert (await drv.state(SID))["previous_release_pinned"] == 1
    prev.pop("commit")
    prev["image"] = {"ref": "docker.io/library/nginx:latest", "sha": "sha256:" + "a" * 64}   # a tag, even with a sha
    assert (await drv.state(SID))["previous_release_pinned"] == 0
    prev.pop("image")   # names neither: not readable, so left out (the template reads "not checked")
    assert "previous_release_pinned" not in await drv.state(SID)


async def test_state_rollback_depth_is_two_on_free_and_five_otherwise():
    fake = FakeRender()
    drv = await resolved(fake)
    # live, prev, old, fail: the previous deploy is rank 1; push 2 failed deploys in between
    def filler(n):
        return {"deploy": {"id": f"dep-d0fill00000{n}", "status": "build_failed",
                           "createdAt": f"2026-11-28T11:3{n}:00Z"}, "cursor": "c"}
    fake.deploys[1:1] = [filler(1)]
    assert (await drv.state(SID))["previous_release_available"] == 1     # prev is 2 deploys back: allowed
    fake.deploys[1:1] = [filler(2)]
    assert (await drv.state(SID))["previous_release_available"] == 0     # 3 back on a free service: gone
    fake.service["serviceDetails"]["plan"] = "starter"
    assert (await drv.state(SID))["previous_release_available"] == 1     # paid plan keeps 5 builds
    for n in (3, 4, 5):
        fake.deploys[1:1] = [filler(n)]
    assert (await drv.state(SID))["previous_release_available"] == 0     # 6 back: past 5 retained


async def test_state_only_one_live_deploy_means_no_previous_release_keys():
    fake = FakeRender()
    fake.deploys = fake.deploys[:1]
    st = await (await resolved(fake)).state(SID)
    assert st["release_id"] == LIVE and "previous_release_id" not in st and "previous_release_available" not in st


async def test_state_unresolvable_service_raises():
    fake = FakeRender()
    fake.queue[("GET", f"/services/{SID}")] = [httpx.Response(404, json={})]
    with pytest.raises(DriverError):
        await fake.driver().state(SID)


# ---- steps: refusals ---------------------------------------------------------------------------------

async def test_scale_and_compress_logs_are_refused_with_the_way_out():
    drv = await resolved(FakeRender())
    with pytest.raises(DriverRefused, match="Render dashboard"):
        drv.steps("scale", SID, {})
    with pytest.raises(DriverRefused, match="nothing for Clockbot to compress"):
        drv.steps("compress_logs", SID, {})
    with pytest.raises(DriverRefused, match="restart and rollback"):
        drv.steps("delete_everything", SID, {})


async def test_steps_refuse_an_undeclared_target_before_any_call():
    fake = FakeRender()
    drv = await resolved(fake)
    n = len(fake.calls)
    for target in ("srv-d0ffffffffffffffffff", "srv-x/../../owners", "", None):
        with pytest.raises(DriverError, match="not resolved from the declared file"):
            drv.steps("restart", target, {})
        with pytest.raises(DriverError, match="not resolved from the declared file"):
            drv.steps("rollback", target, {"previous_release_id": PREV})
    assert len(fake.calls) == n   # nothing was called
    with pytest.raises(DriverError, match="not resolved"):
        fake.driver().steps("restart", SID, {})   # a fresh driver has resolved nothing


# ---- restart -----------------------------------------------------------------------------------------

def make_available_after(fake: FakeRender, delay_s: float, ready=True):
    """Instances: a new one shows `delay_s` after the restart call (ready, or not yet ready)."""
    t0 = {}

    def instances(request):
        rows = list(fake.instances)
        if "t" in t0:
            new = {"id": SID + "-newxy", "createdAt": "2026-11-28T12:05:01Z", "status": "RUNNING"}
            if ready is not None:
                new["ready"] = ready if fake.clock.now() >= t0["t"] + delay_s else False
            rows.append(new)
        return httpx.Response(200, json=rows)

    def restart(request):
        t0["t"] = fake.clock.now()
        return httpx.Response(200)

    fake.dynamic[("GET", f"/services/{SID}/instances")] = instances
    fake.dynamic[("POST", f"/services/{SID}/restart")] = restart


async def test_restart_steps_then_wait_until_available():
    fake = FakeRender()
    make_available_after(fake, 7)
    drv = await resolved(fake)
    steps = drv.steps("restart", SID, {})
    assert [s.name for s in steps] == ["restart_request", "wait_until_live"]
    assert [s.longest_wait_s for s in steps][1] == 180
    tok = CancelToken()
    out1 = await steps[0].fn(tok)
    assert {"method": "POST", "path": f"/services/{SID}/restart", "status": 200} in out1["api"]
    out2 = await steps[1].fn(tok)
    assert out2["live"] is True and out2["ready_reported"] is True
    assert fake.paths("POST") == [f"/services/{SID}/restart"]
    assert 6 <= sum(fake.clock.slept) <= 10
    assert all(s <= 1.0 for s in fake.clock.slept)           # the wait sleeps in slices of at most one second
    for out in (out1, out2):                                 # method + path named, no query string
        for call in out["api"]:
            assert set(call) <= {"method", "path", "status"} and "?" not in call["path"]


async def test_restart_wait_times_out_after_180_seconds():
    fake = FakeRender()
    drv = await resolved(fake)
    steps = drv.steps("restart", SID, {})
    tok = CancelToken()
    await steps[0].fn(tok)
    with pytest.raises(DriverError, match="no new ready instance within 180 s"):
        await steps[1].fn(tok)
    assert 180 <= sum(fake.clock.slept) <= 183


async def test_restart_wait_is_not_fooled_by_the_old_instance_or_an_unready_new_one():
    fake = FakeRender()
    make_available_after(fake, 1000)          # the new instance never turns ready
    drv = await resolved(fake)
    steps = drv.steps("restart", SID, {})
    tok = CancelToken()
    await steps[0].fn(tok)
    with pytest.raises(DriverError, match="no new ready instance"):
        await steps[1].fn(tok)


async def test_restart_wait_accepts_a_new_instance_that_reports_no_ready_key_and_says_so():
    fake = FakeRender()
    make_available_after(fake, 0, ready=None)
    drv = await resolved(fake)
    steps = drv.steps("restart", SID, {})
    tok = CancelToken()
    await steps[0].fn(tok)
    out = await steps[1].fn(tok)
    assert out["live"] is True and out["ready_reported"] is False


async def test_restart_wait_fails_fast_when_render_reports_the_server_failed():
    fake = FakeRender()
    drv = await resolved(fake)
    steps = drv.steps("restart", SID, {})
    tok = CancelToken()
    await steps[0].fn(tok)
    fake.events.insert(0, {"event": {"id": "evt-d0fail000009", "timestamp": "2026-11-28T12:05:10Z",
                                     "serviceId": SID, "type": "server_failed", "details": {}}, "cursor": "c"})
    with pytest.raises(DriverError, match="server failed after the restart"):
        await steps[1].fn(tok)


async def test_restart_kill_between_steps_stops_before_the_second_step_calls_anything():
    fake = FakeRender()
    drv = await resolved(fake)
    steps = drv.steps("restart", SID, {})
    tok = CancelToken()
    await steps[0].fn(tok)
    tok.cancel()
    n = len(fake.calls)
    with pytest.raises(Cancelled):
        await steps[1].fn(tok)
    assert len(fake.calls) == n


async def test_restart_kill_during_the_wait_stops_within_one_second():
    fake = FakeRender()
    drv = await resolved(fake)
    steps = drv.steps("restart", SID, {})
    tok = CancelToken()
    await steps[0].fn(tok)
    state = {}

    def hook(clock):
        if len(clock.slept) == 5:
            state["at"] = clock.now()
            state["calls"] = len(fake.calls)
            tok.cancel()

    fake.clock.on_sleep = hook
    with pytest.raises(Cancelled):
        await steps[1].fn(tok)
    assert fake.clock.now() - state["at"] <= 1.0
    assert len(fake.calls) == state["calls"]          # no API call after the kill


async def test_restart_of_a_suspended_service_is_refused_before_the_restart_call():
    fake = FakeRender()
    drv = await resolved(fake)
    steps = drv.steps("restart", SID, {})
    fake.service["suspended"] = "suspended"
    with pytest.raises(DriverError, match="suspended"):
        await steps[0].fn(CancelToken())
    assert fake.paths("POST") == []


# ---- rollback ----------------------------------------------------------------------------------------

def rollback_goes_live(fake: FakeRender, after_s: float = 6):
    t0 = {}

    def post(request):
        t0["t"] = fake.clock.now()
        assert json.loads(request.content) == {"deployId": PREV}
        return httpx.Response(201, json={"id": "dep-d0roll000004", "status": "created"})

    def get(request):
        live = fake.clock.now() >= t0["t"] + after_s
        return httpx.Response(200, json={"id": "dep-d0roll000004",
                                         "status": "live" if live else "update_in_progress"})

    fake.dynamic[("POST", f"/services/{SID}/rollback")] = post
    fake.dynamic[("GET", f"/services/{SID}/deploys/dep-d0roll000004")] = get


async def test_rollback_rechecks_posts_with_the_deploy_id_and_waits_until_live():
    fake = FakeRender()
    rollback_goes_live(fake)
    drv = await resolved(fake)
    steps = drv.steps("rollback", SID, {"previous_release_id": PREV})
    assert [s.name for s in steps] == ["recheck_previous_release", "rollback_request", "wait_until_live"]
    assert steps[2].longest_wait_s == 300
    tok = CancelToken()
    outs = [await s.fn(tok) for s in steps]
    assert outs[0]["previous_release_id"] == PREV
    assert outs[1]["rollback_deploy_id"] == "dep-d0roll000004"
    assert outs[2]["live"] is True
    assert fake.paths("POST") == [f"/services/{SID}/rollback"]
    assert 5 <= sum(fake.clock.slept) <= 10


async def test_rollback_without_previous_release_id_is_refused():
    drv = await resolved(FakeRender())
    for params in ({}, {"previous_release_id": "not-an-id"}, {"previous_release_id": "dep-x/../y"}):
        with pytest.raises(DriverError, match="needs previous_release_id"):
            drv.steps("rollback", SID, params)


async def test_rollback_refuses_when_the_previous_release_changed_after_the_check():
    fake = FakeRender()
    drv = await resolved(fake)
    steps = drv.steps("rollback", SID, {"previous_release_id": PREV})
    # after the checks read PREV, a newer deploy went live: the previous release is now another deploy
    fake.deploys.insert(0, {"deploy": {"id": "dep-d0newer00006", "status": "live", "createdAt": "2026-11-28T12:03:00Z",
                                       "finishedAt": "2026-11-28T12:03:30Z",
                                       "image": {"ref": "docker.io/library/nginx@sha256:" + "d" * 64}},
                            "cursor": "c"})
    fake.deploys[1]["deploy"]["status"] = "deactivated"
    with pytest.raises(DriverError, match="previous release changed since the checks"):
        await steps[0].fn(CancelToken())
    assert fake.paths("POST") == []


async def test_rollback_refuses_when_the_previous_release_is_out_of_reach():
    fake = FakeRender()
    drv = await resolved(fake)
    steps = drv.steps("rollback", SID, {"previous_release_id": PREV})
    for n in (1, 2):
        fake.deploys[1:1] = [{"deploy": {"id": f"dep-d0fill00000{n}", "status": "build_failed",
                                         "createdAt": f"2026-11-28T11:3{n}:00Z"}, "cursor": "c"}]
    with pytest.raises(DriverError, match="no longer reachable by rollback"):
        await steps[0].fn(CancelToken())
    assert fake.paths("POST") == []


async def test_rollback_wait_fails_when_the_new_deploy_fails_or_times_out():
    fake = FakeRender()
    drv = await resolved(fake)
    steps = drv.steps("rollback", SID, {"previous_release_id": PREV})
    tok = CancelToken()
    await steps[0].fn(tok)
    await steps[1].fn(tok)
    fake.queue[("GET", f"/services/{SID}/deploys/dep-d0roll000004")] = [
        httpx.Response(200, json={"id": "dep-d0roll000004", "status": "update_failed"})]
    with pytest.raises(DriverError, match="ended as update_failed"):
        await steps[2].fn(tok)
    fake.dynamic[("GET", f"/services/{SID}/deploys/dep-d0roll000004")] = lambda r: httpx.Response(
        200, json={"id": "dep-d0roll000004", "status": "update_in_progress"})
    with pytest.raises(DriverError, match="not live within 300 s"):
        await steps[2].fn(tok)


async def test_rollback_kill_between_steps_and_during_the_wait():
    fake = FakeRender()
    rollback_goes_live(fake, after_s=50)
    drv = await resolved(fake)
    steps = drv.steps("rollback", SID, {"previous_release_id": PREV})
    tok = CancelToken()
    await steps[0].fn(tok)
    tok.cancel()
    with pytest.raises(Cancelled):
        await steps[1].fn(tok)
    assert fake.paths("POST") == []                   # killed before the rollback call: nothing was rolled back
    # now a kill during the wait of a rollback that did start
    fake2 = FakeRender()
    rollback_goes_live(fake2, after_s=50)
    drv2 = await resolved(fake2)
    s2 = drv2.steps("rollback", SID, {"previous_release_id": PREV})
    tok2 = CancelToken()
    await s2[0].fn(tok2)
    await s2[1].fn(tok2)
    mark = {}

    def hook(clock):
        if len(clock.slept) == 4:
            mark["at"], mark["calls"] = clock.now(), len(fake2.calls)
            tok2.cancel()

    fake2.clock.on_sleep = hook
    with pytest.raises(Cancelled):
        await s2[2].fn(tok2)
    assert fake2.clock.now() - mark["at"] <= 1.0 and len(fake2.calls) == mark["calls"]


# ---- 429, 5xx, and what is never echoed -------------------------------------------------------------

async def test_429_then_success_waits_the_asked_time_once():
    fake = FakeRender()
    fake.queue[("GET", f"/services/{SID}")] = [httpx.Response(429, headers={"retry-after": "7"}, json={})]
    assert await fake.driver().resolve(SID) == SID
    assert fake.paths().count(f"/services/{SID}") == 2
    assert sum(fake.clock.slept) == pytest.approx(7)


async def test_429_wait_is_capped_at_30_seconds_and_reads_the_ratelimit_header():
    fake = FakeRender()
    fake.queue[("GET", f"/services/{SID}")] = [httpx.Response(429, headers={"retry-after": "900"}, json={})]
    await fake.driver().resolve(SID)
    assert sum(fake.clock.slept) == pytest.approx(30)
    fake2 = FakeRender()
    fake2.queue[("GET", f"/services/{SID}")] = [httpx.Response(429, headers={"ratelimit-reset": "12"}, json={})]
    await fake2.driver().resolve(SID)
    assert sum(fake2.clock.slept) == pytest.approx(12)


async def test_429_twice_fails_with_the_status_and_stops():
    fake = FakeRender()
    fake.queue[("GET", f"/services/{SID}")] = [httpx.Response(429, json={"message": "slow down"}),
                                               httpx.Response(429, json={"message": "slow down"})]
    with pytest.raises(DriverError, match="429 twice"):
        await fake.driver().resolve(SID)
    assert fake.paths().count(f"/services/{SID}") == 2     # one retry, no more


async def test_5xx_retried_once_then_succeeds_or_fails_with_the_status():
    fake = FakeRender()
    fake.queue[("GET", f"/services/{SID}")] = [httpx.Response(503, json={})]
    assert await fake.driver().resolve(SID) == SID
    fake2 = FakeRender()
    fake2.queue[("GET", f"/services/{SID}")] = [httpx.Response(500, json={}), httpx.Response(502, json={})]
    with pytest.raises(DriverError, match="502 twice"):
        await fake2.driver().resolve(SID)


async def test_a_restart_post_that_gets_5xx_is_retried_once_only():
    fake = FakeRender()
    drv = await resolved(fake)
    steps = drv.steps("restart", SID, {})
    fake.queue[("POST", f"/services/{SID}/restart")] = [httpx.Response(500, json={}), httpx.Response(500, json={})]
    with pytest.raises(DriverError, match="500 twice"):
        await steps[0].fn(CancelToken())
    assert fake.paths("POST") == [f"/services/{SID}/restart"] * 2


TOKENISH = "rnd_" + "A1b2C3d4" * 6
BAD_BODY = {"message": f"token {TOKENISH} sk-live-abcdefghijklmnopqrstuvwxyz0123 key {KEY}", "id": TOKENISH}


@pytest.mark.parametrize("status", [400, 401, 403, 404, 409, 500, 502])
async def test_a_response_body_holding_a_token_is_never_echoed(status):
    fake = FakeRender()
    fake.queue[("GET", f"/services/{SID}")] = [httpx.Response(status, json=BAD_BODY)] * 2
    with pytest.raises(DriverError) as ei:
        await fake.driver().resolve(SID)
    text = str(ei.value)
    for secret in (TOKENISH, "sk-live", KEY):
        assert secret not in text


async def test_known_bad_token_echo_in_check_reason_state_and_steps():
    fake = FakeRender()
    drv = await resolved(fake)
    fake.queue[("GET", f"/services/{SID}")] = [httpx.Response(403, json=BAD_BODY)]
    checks = await drv.check(SimpleNamespace(targets=["web"]), {"web": SimpleNamespace(
        platform=SimpleNamespace(kind="render", service=SID))})
    blob = json.dumps([c.as_dict() for c in checks])
    assert TOKENISH not in blob and KEY not in blob and "sk-live" not in blob
    # a body that names the key inside deploy fields never reaches state or step results
    fake.deploys[0]["deploy"]["commit"] = {"id": TOKENISH, "message": KEY}
    fake.service["name"] = KEY
    st = await drv.state(SID)
    assert KEY not in json.dumps(st) and TOKENISH not in json.dumps(st)
    steps = drv.steps("restart", SID, {})
    out = await steps[0].fn(CancelToken())
    assert KEY not in json.dumps(out) and TOKENISH not in json.dumps(out)


async def test_ids_from_the_platform_are_validated_before_they_reach_a_path_or_a_result():
    fake = FakeRender()
    drv = await resolved(fake)
    fake.deploys.insert(0, {"deploy": {"id": "dep-../../services/srv-other", "status": "live",
                                       "createdAt": "2026-11-28T12:04:00Z"}, "cursor": "c"})
    st = await drv.state(SID)
    assert st["release_id"] == LIVE                       # the malformed id never became a reading
    fake.dynamic[("POST", f"/services/{SID}/rollback")] = lambda r: httpx.Response(
        201, json={"id": "../../../owners", "status": "created"})
    steps = drv.steps("rollback", SID, {"previous_release_id": PREV})
    tok = CancelToken()
    await steps[0].fn(tok)
    out = await steps[1].fn(tok)
    assert out["rollback_deploy_id"] is None


async def test_transport_error_names_only_the_exception_type():
    def boom(request):
        raise httpx.ConnectError(f"cannot reach host with {KEY}")

    drv = RenderDriver(api_key=KEY, http=httpx.AsyncClient(transport=httpx.MockTransport(boom)), clock=FakeClock())
    with pytest.raises(DriverError) as ei:
        await drv.resolve(SID)
    assert KEY not in str(ei.value) and "ConnectError" in str(ei.value)


# ---- check -------------------------------------------------------------------------------------------

def profile_bits(service=SID, kind="render"):
    services = {"web": SimpleNamespace(platform=SimpleNamespace(kind=kind, service=service))}
    return SimpleNamespace(targets=["web"]), services


async def test_check_proves_resolve_and_deploys_and_reports_the_forbidden_call_as_not_met():
    fake = FakeRender()
    action, services = profile_bits()
    checks = await fake.driver().check(action, services)
    by = {c.name.rsplit(".", 1)[1]: c for c in checks}
    assert by["resolves"].state == "met" and by["reads_deploys"].state == "met"
    forbidden = by["forbidden_call_refused"]
    assert forbidden.state == "not_met"
    assert forbidden.detail == ("this key can act on every service of the workspace; "
                                "Render keys cannot be limited to one service") == FORBIDDEN_CALL_DETAIL
    assert not all_met(checks)           # a platform that cannot refuse the forbidden call never reads as ready
    assert all(m == "GET" for m, _, _ in fake.calls)    # read-only probes only


async def test_check_reports_a_missing_service_and_a_key_that_cannot_read_deploys():
    fake = FakeRender()
    fake.queue[("GET", f"/services/{SID}")] = [httpx.Response(404, json={})]
    action, services = profile_bits()
    by = {c.name.rsplit(".", 1)[1]: c for c in await fake.driver().check(action, services)}
    assert by["resolves"].state == "not_met" and by["reads_deploys"].state == "not_checked"
    fake2 = FakeRender()
    fake2.queue[("GET", f"/services/{SID}/deploys")] = [httpx.Response(403, json={})]
    by2 = {c.name.rsplit(".", 1)[1]: c for c in await fake2.driver().check(action, services)}
    assert by2["resolves"].state == "met" and by2["reads_deploys"].state == "not_met"
    assert "403" in by2["reads_deploys"].detail


async def test_check_with_no_render_target_is_not_met():
    fake = FakeRender()
    action, services = profile_bits(kind="docker")
    checks = await fake.driver().check(action, services)
    assert len(checks) == 1 and checks[0].state == "not_met" and fake.calls == []


# ---- known-bad 3, stated as the one property: no rollback call for a release no check saw -----------

async def test_known_bad_rollback_never_posts_when_previous_changed_between_check_and_run():
    fake = FakeRender()
    drv = await resolved(fake)
    st = await drv.state(SID)
    steps = drv.steps("rollback", SID, {"previous_release_id": st["previous_release_id"]})
    fake.deploys[1]["deploy"]["status"] = "build_failed"      # the checked release is no longer a rollback target
    with pytest.raises(DriverError):
        for s in steps:
            await s.fn(CancelToken())
    assert fake.paths("POST") == []


def test_module_has_no_hidden_event_loop_requirement():
    assert asyncio.iscoroutinefunction(RenderDriver.resolve) and asyncio.iscoroutinefunction(RenderDriver.state)
    assert asyncio.iscoroutinefunction(RenderDriver.check) and not asyncio.iscoroutinefunction(RenderDriver.steps)
