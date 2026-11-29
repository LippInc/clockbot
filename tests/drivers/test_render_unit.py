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
from clockbot.profile.schema import Service
from clockbot.opsapi.preconditions import all_met
from clockbot.watch.freehours import decide

FIX = Path(__file__).parent / "fixtures"
SID = "srv-d0cjkelq67qs70c2pugg"
KEY = "rnd_TESTKEY0123456789abcdefghij"
LIVE, PREV, OLD = "dep-d0live000003", "dep-d0prev000002", "dep-d0old0000001"
NOW = 1795867500.0   # 2026-11-28T12:05:00Z, five minutes after the newest fixture event


def svc_of(declared: str, kind: str = "render") -> Service:
    """A real profile Service, as the registry passes it (contract 6, 15:00)."""
    platform = {"kind": "render", "service": declared} if kind == "render" else         {"kind": "docker", "project": "p", "service": declared}
    return Service.model_validate({"platform": platform})


SVC = svc_of(SID)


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
    assert await drv.resolve(SVC) == SID
    return drv


# ---- resolve -----------------------------------------------------------------------------------------

async def test_resolve_one_by_id():
    fake = FakeRender()
    drv = fake.driver()
    assert await drv.resolve(SVC) == SID
    assert fake.paths() == [f"/services/{SID}"]
    assert fake.auth_seen == [f"Bearer {KEY}"]


async def test_resolve_and_state_take_the_profile_service_and_refuse_anything_else():
    fake = FakeRender()
    drv = fake.driver()
    with pytest.raises(DriverError, match="not a Render service"):
        await drv.resolve(svc_of("web", kind="docker"))
    with pytest.raises(DriverError, match="not a Render service"):
        await drv.state(svc_of("web", kind="docker"))
    for not_a_service in (SID, None, 5, {"platform": {"kind": "render", "service": SID}}):
        with pytest.raises(DriverError, match="profile Service"):
            await drv.resolve(not_a_service)
        with pytest.raises(DriverError, match="profile Service"):
            await drv.state(not_a_service)
    assert fake.calls == []
    assert await drv.resolve(SVC) == SID                      # the declared value comes from platform.service


async def test_resolve_none_id_unknown():
    fake = FakeRender()
    fake.queue[("GET", f"/services/{SID}")] = [httpx.Response(404, json={"message": "x"})]
    with pytest.raises(DriverError, match="no Render service with id"):
        await fake.driver().resolve(SVC)


async def test_resolve_answer_for_a_different_service_is_refused():
    fake = FakeRender()
    fake.service["id"] = "srv-d0zzzzzzzzzzzzzzzzzz"
    with pytest.raises(DriverError, match="different service"):
        await fake.driver().resolve(SVC)


async def test_resolve_suspended_service_says_so():
    fake = FakeRender()
    fake.service["suspended"] = "suspended"
    with pytest.raises(DriverError, match="is suspended"):
        await fake.driver().resolve(SVC)


async def test_resolve_by_name_none_one_several():
    fake = FakeRender()
    svc = copy.deepcopy(fake.service)
    svc["name"] = "web-a"
    drv = fake.driver()
    with pytest.raises(DriverError, match="no Render service named web-a"):
        await drv.resolve(svc_of("web-a"))
    fake.named = [svc, {**svc, "name": "web-a-extra", "id": "srv-d0bbbbbbbbbbbbbbbbbb"}]   # a near name is not a match
    assert await drv.resolve(svc_of("web-a")) == SID
    fake.named = [svc, {**svc, "id": "srv-d0bbbbbbbbbbbbbbbbbb"}]
    with pytest.raises(DriverError, match="2 Render services are named web-a"):
        await drv.resolve(svc_of("web-a"))


async def test_resolve_by_name_follows_the_cursor_and_sees_a_duplicate_on_page_two():
    fake = FakeRender()
    base = copy.deepcopy(fake.service)
    base["name"] = "web-a"
    page1 = [{"service": {**base, "id": SID, "name": f"web-a-{i}" if i else "web-a"}, "cursor": f"cur{i}"}
             for i in range(100)]
    page2 = [{"service": {**base, "id": "srv-d0bbbbbbbbbbbbbbbbbb"}, "cursor": "cur100"}]
    seen = []

    def listing(request):
        cursor = request.url.params.get("cursor")
        seen.append(cursor)
        return httpx.Response(200, json=page1 if cursor is None else page2)

    fake.dynamic[("GET", "/services")] = listing
    with pytest.raises(DriverError, match="2 Render services are named web-a"):
        await fake.driver().resolve(svc_of("web-a"))
    assert seen == [None, "cur99"]


async def test_resolve_by_name_refuses_when_the_pages_never_end():
    fake = FakeRender()
    base = copy.deepcopy(fake.service)
    rows = [{"service": {**base, "name": f"other-{i}"}, "cursor": f"cur{i}"} for i in range(100)]
    fake.dynamic[("GET", "/services")] = lambda r: httpx.Response(200, json=rows)
    with pytest.raises(DriverError, match="declare the service id"):
        await fake.driver().resolve(svc_of("web-a"))
    assert len(fake.calls) <= 6


async def test_resolve_without_a_key_names_the_variable_not_a_value():
    fake = FakeRender()
    with pytest.raises(DriverError, match="RENDER_API_KEY is not set"):
        await fake.driver(key="").resolve(SVC)
    assert fake.calls == []


async def test_key_is_read_once_from_the_environment(monkeypatch):
    monkeypatch.setenv("RENDER_API_KEY", KEY)
    fake = FakeRender()
    drv = RenderDriver(http=httpx.AsyncClient(transport=httpx.MockTransport(fake.handler)), clock=fake.clock)
    monkeypatch.setenv("RENDER_API_KEY", "changed-after-construction")
    assert await drv.resolve(SVC) == SID
    assert fake.auth_seen == [f"Bearer {KEY}"]


# ---- state -------------------------------------------------------------------------------------------

async def test_state_every_key():
    fake = FakeRender()
    st = await (await resolved(fake)).state(SVC)
    assert st == {
        "running": 1,
        "asleep": 0,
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
    st = await drv.state(SVC)
    assert "starts_10m" not in st and "memory_ratio" not in st
    assert st["running"] == 1 and st["release_id"] == LIVE
    assert st["last_change_at"] == pytest.approx(NOW - 900)   # only the deploy time is known now


async def test_state_memory_ratio_left_out_without_a_limit():
    fake = FakeRender()
    fake.limit = []
    st = await (await resolved(fake)).state(SVC)
    assert "memory_ratio" not in st
    fake.limit = [{**fake.memory[0], "values": [{"timestamp": "2026-11-28T12:04:00Z", "value": 0}]}]
    assert "memory_ratio" not in await (await resolved(fake)).state(SVC)


async def test_state_no_deploys_leaves_out_the_deploy_readings():
    fake = FakeRender()
    fake.deploys = []
    st = await (await resolved(fake)).state(SVC)
    assert "running" not in st and "release_id" not in st and "previous_release_id" not in st


async def test_state_running_one_while_a_newer_deploy_builds_or_failed_and_zero_when_nothing_is_live():
    fake = FakeRender()
    drv = await resolved(fake)
    fake.deploys.insert(0, {"deploy": {"id": "dep-d0new0000005", "status": "update_in_progress",
                                       "createdAt": "2026-11-28T12:04:00Z"}, "cursor": "c"})
    st = await drv.state(SVC)
    assert st["running"] == 1 and st["release_id"] == LIVE        # the old instance keeps serving
    fake.deploys[0]["deploy"]["status"] = "build_failed"
    assert (await drv.state(SVC))["running"] == 1
    for row in fake.deploys:
        if row["deploy"]["status"] == "live":
            row["deploy"]["status"] = "deactivated"
    assert (await drv.state(SVC))["running"] == 0                  # deploys exist and none is live
    fake.deploys[0]["deploy"]["status"] = "live"
    fake.service["suspended"] = "suspended"
    assert (await drv.state(SVC))["running"] == 0                  # suspended wins


async def test_state_pinned_reads_commit_digest_and_tag():
    fake = FakeRender()
    drv = await resolved(fake)
    prev = fake.deploys[1]["deploy"]
    prev.pop("image")
    prev["commit"] = {"id": "9fceb02d0ae598e95dc970b74767f19372d61af8"}
    assert (await drv.state(SVC))["previous_release_pinned"] == 1
    prev.pop("commit")
    prev["image"] = {"ref": "docker.io/library/nginx:latest", "sha": "sha256:" + "a" * 64}   # a tag, even with a sha
    assert (await drv.state(SVC))["previous_release_pinned"] == 0
    prev.pop("image")   # names neither: not readable, so left out (the template reads "not checked")
    assert "previous_release_pinned" not in await drv.state(SVC)


def filler(n, at="1"):
    created = f"2026-11-28T11:3{n}:00Z" if at == "1" else f"2026-11-28T12:0{n}:00Z"
    return {"deploy": {"id": f"dep-d0fill00000{n}", "status": "build_failed", "createdAt": created}, "cursor": "c"}


async def test_state_rollback_depth_is_two_on_free_and_five_on_a_paid_plan():
    fake = FakeRender()
    drv = await resolved(fake)
    fake.deploys[1:1] = [filler(1)]
    assert (await drv.state(SVC))["previous_release_available"] == 1     # prev is 2 deploys back: allowed
    fake.deploys[1:1] = [filler(2)]
    assert (await drv.state(SVC))["previous_release_available"] == 0     # 3 back on a free service: gone
    fake.service["serviceDetails"]["plan"] = "starter"
    assert (await drv.state(SVC))["previous_release_available"] == 1     # paid plan keeps 5 builds
    for n in (3, 4, 5):
        fake.deploys[1:1] = [filler(n)]
    assert (await drv.state(SVC))["previous_release_available"] == 0     # 6 back: past 5 retained


async def test_state_availability_counts_failed_deploys_newer_than_the_live_one():
    fake = FakeRender()
    drv = await resolved(fake)
    fake.deploys[0:0] = [filler(1, "2"), filler(2, "2")]       # two failed deploys on top of the live one
    st = await drv.state(SVC)
    assert st["release_id"] == LIVE and st["previous_release_id"] == PREV
    assert st["previous_release_available"] == 0                # prev is the fourth deploy: past a free depth of 2


async def test_state_without_a_plan_or_with_an_unknown_one_leaves_availability_out():
    fake = FakeRender()
    drv = await resolved(fake)
    fake.service["serviceDetails"].pop("plan")
    st = await drv.state(SVC)
    assert "previous_release_available" not in st and st["previous_release_id"] == PREV
    fake.service["serviceDetails"]["plan"] = "mystery_plan"
    assert "previous_release_available" not in await drv.state(SVC)
    fake.service.pop("serviceDetails")
    assert "previous_release_available" not in await drv.state(SVC)


async def test_state_without_finished_at_leaves_release_at_and_live_seconds_out():
    fake = FakeRender()
    drv = await resolved(fake)
    fake.deploys[1]["deploy"].pop("finishedAt")
    st = await drv.state(SVC)
    assert "previous_release_live_s" not in st and st["release_at"] == pytest.approx(NOW - 900)
    fake.deploys[0]["deploy"].pop("finishedAt")
    st = await drv.state(SVC)
    assert "release_at" not in st and "previous_release_live_s" not in st and st["release_id"] == LIVE


async def test_state_a_metrics_answer_of_odd_shape_leaves_memory_ratio_out_and_state_survives():
    fake = FakeRender()
    drv = await resolved(fake)
    for bad in ([{"labels": 5, "values": [{"timestamp": "2026-11-28T12:04:00Z", "value": 1}]}],
                [{"labels": [1, None, "x"], "values": 7}], {"not": "a list"}, [None, 3]):
        fake.memory = bad
        st = await drv.state(SVC)
        assert "memory_ratio" not in st and st["running"] == 1


async def test_state_only_one_live_deploy_means_no_previous_release_keys():
    fake = FakeRender()
    fake.deploys = fake.deploys[:1]
    st = await (await resolved(fake)).state(SVC)
    assert st["release_id"] == LIVE and "previous_release_id" not in st and "previous_release_available" not in st


async def test_state_unresolvable_service_raises():
    fake = FakeRender()
    fake.queue[("GET", f"/services/{SID}")] = [httpx.Response(404, json={})]
    with pytest.raises(DriverError):
        await fake.driver().state(SVC)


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
    assert [s.longest_wait_s for s in steps] == [15, 15]       # 15:00 rule: largest single request timeout
    tok = CancelToken()
    out1 = await steps[0].fn(tok)
    assert {"method": "POST", "path": f"/services/{SID}/restart", "status": 200} in out1["api"]
    out2 = await steps[1].fn(tok)
    assert out2["live"] is True and out2["limit_s"] == 180 and out1["limit_s"] == 60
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


async def test_restart_wait_fails_closed_when_the_new_instance_reports_no_ready_field():
    fake = FakeRender()
    make_available_after(fake, 0, ready=None)
    drv = await resolved(fake)
    steps = drv.steps("restart", SID, {})
    tok = CancelToken()
    await steps[0].fn(tok)
    with pytest.raises(DriverError, match="no `ready` field"):
        await steps[1].fn(tok)
    assert 180 <= sum(fake.clock.slept) <= 183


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
    assert [s.longest_wait_s for s in steps] == [15, 15, 15]
    tok = CancelToken()
    outs = [await s.fn(tok) for s in steps]
    assert outs[0]["previous_release_id"] == PREV
    assert outs[1]["rollback_deploy_id"] == "dep-d0roll000004"
    assert outs[2]["live"] is True
    assert [o["limit_s"] for o in outs] == [60, 60, 300]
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
    assert await fake.driver().resolve(SVC) == SID
    assert fake.paths().count(f"/services/{SID}") == 2
    assert sum(fake.clock.slept) == pytest.approx(7)


async def test_429_wait_is_capped_at_30_seconds_and_reads_the_ratelimit_header():
    fake = FakeRender()
    fake.queue[("GET", f"/services/{SID}")] = [httpx.Response(429, headers={"retry-after": "900"}, json={})]
    await fake.driver().resolve(SVC)
    assert sum(fake.clock.slept) == pytest.approx(30)
    fake2 = FakeRender()
    fake2.queue[("GET", f"/services/{SID}")] = [httpx.Response(429, headers={"ratelimit-reset": "12"}, json={})]
    await fake2.driver().resolve(SVC)
    assert sum(fake2.clock.slept) == pytest.approx(12)


async def test_429_twice_fails_with_the_status_and_stops():
    fake = FakeRender()
    fake.queue[("GET", f"/services/{SID}")] = [httpx.Response(429, json={"message": "slow down"}),
                                               httpx.Response(429, json={"message": "slow down"})]
    with pytest.raises(DriverError, match="429 twice"):
        await fake.driver().resolve(SVC)
    assert fake.paths().count(f"/services/{SID}") == 2     # one retry, no more


async def test_5xx_retried_once_then_succeeds_or_fails_with_the_status():
    fake = FakeRender()
    fake.queue[("GET", f"/services/{SID}")] = [httpx.Response(503, json={})]
    assert await fake.driver().resolve(SVC) == SID
    fake2 = FakeRender()
    fake2.queue[("GET", f"/services/{SID}")] = [httpx.Response(500, json={}), httpx.Response(502, json={})]
    with pytest.raises(DriverError, match="502 twice"):
        await fake2.driver().resolve(SVC)


async def test_a_restart_post_that_gets_5xx_is_not_retried():
    fake = FakeRender()
    drv = await resolved(fake)
    steps = drv.steps("restart", SID, {})
    fake.queue[("POST", f"/services/{SID}/restart")] = [httpx.Response(500, json={}), httpx.Response(500, json={})]
    with pytest.raises(DriverError, match="500; Render may have acted"):
        await steps[0].fn(CancelToken())
    assert fake.paths("POST") == [f"/services/{SID}/restart"]


TOKENISH = "rnd_" + "A1b2C3d4" * 6
BAD_BODY = {"message": f"token {TOKENISH} sk-live-abcdefghijklmnopqrstuvwxyz0123 key {KEY}", "id": TOKENISH}


@pytest.mark.parametrize("status", [400, 401, 403, 404, 409, 500, 502])
async def test_a_response_body_holding_a_token_is_never_echoed(status):
    fake = FakeRender()
    fake.queue[("GET", f"/services/{SID}")] = [httpx.Response(status, json=BAD_BODY)] * 2
    with pytest.raises(DriverError) as ei:
        await fake.driver().resolve(SVC)
    text = str(ei.value)
    for secret in (TOKENISH, "sk-live", KEY):
        assert secret not in text


async def test_known_bad_token_echo_in_check_reason_state_and_steps():
    fake = FakeRender()
    drv = await resolved(fake)
    fake.queue[("GET", f"/services/{SID}")] = [httpx.Response(403, json=BAD_BODY)]
    checks = await drv.check(*profile_bits())
    blob = json.dumps([c.as_dict() for c in checks])
    assert TOKENISH not in blob and KEY not in blob and "sk-live" not in blob
    # a body that names the key inside deploy fields never reaches state or step results
    fake.deploys[0]["deploy"]["commit"] = {"id": TOKENISH, "message": KEY}
    fake.service["name"] = KEY
    st = await drv.state(SVC)
    assert KEY not in json.dumps(st) and TOKENISH not in json.dumps(st)
    steps = drv.steps("restart", SID, {})
    out = await steps[0].fn(CancelToken())
    assert KEY not in json.dumps(out) and TOKENISH not in json.dumps(out)


async def test_ids_from_the_platform_are_validated_before_they_reach_a_path_or_a_result():
    fake = FakeRender()
    drv = await resolved(fake)
    fake.deploys.insert(0, {"deploy": {"id": "dep-../../services/srv-other", "status": "live",
                                       "createdAt": "2026-11-28T12:04:00Z"}, "cursor": "c"})
    st = await drv.state(SVC)
    assert st["release_id"] == LIVE                       # the malformed id never became a reading
    fake.dynamic[("POST", f"/services/{SID}/rollback")] = lambda r: httpx.Response(
        201, json={"id": "../../../owners", "status": "created"})
    steps = drv.steps("rollback", SID, {"previous_release_id": PREV})
    tok = CancelToken()
    await steps[0].fn(tok)
    with pytest.raises(DriverError, match="did not name the rollback deploy"):
        await steps[1].fn(tok)                            # never guess which deploy is "the" rollback


async def test_transport_error_names_only_the_exception_type():
    def boom(request):
        raise httpx.ConnectError(f"cannot reach host with {KEY}")

    drv = RenderDriver(api_key=KEY, http=httpx.AsyncClient(transport=httpx.MockTransport(boom)), clock=FakeClock())
    with pytest.raises(DriverError) as ei:
        await drv.resolve(SVC)
    assert KEY not in str(ei.value) and "ConnectError" in str(ei.value)


# ---- check -------------------------------------------------------------------------------------------

def profile_bits(service=SID, kind="render", verb="restart"):
    services = {"web": svc_of(service, kind)}
    return SimpleNamespace(targets=["web"], verb=verb), services


async def test_check_proves_resolve_and_deploys_and_reports_the_forbidden_call_as_not_met():
    fake = FakeRender()
    action, services = profile_bits()
    checks = await fake.driver().check(action, services)
    by = {c.name.rsplit(".", 1)[1]: c for c in checks}
    assert by["resolves"].state == "met" and by["reads_deploys"].state == "met"
    forbidden = by["forbidden_call_refused"]
    assert forbidden.state == "not_met"
    assert forbidden.detail.startswith(FORBIDDEN_CALL_DETAIL)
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
    st = await drv.state(SVC)
    steps = drv.steps("rollback", SID, {"previous_release_id": st["previous_release_id"]})
    fake.deploys[1]["deploy"]["status"] = "build_failed"      # the checked release is no longer a rollback target
    with pytest.raises(DriverError):
        for s in steps:
            await s.fn(CancelToken())
    assert fake.paths("POST") == []


def test_module_has_no_hidden_event_loop_requirement():
    assert asyncio.iscoroutinefunction(RenderDriver.resolve) and asyncio.iscoroutinefunction(RenderDriver.state)
    assert asyncio.iscoroutinefunction(RenderDriver.check) and not asyncio.iscoroutinefunction(RenderDriver.steps)


# ---- the 15:00 rules: bounded requests, enforced total limits ----------------------------------------

async def test_a_request_is_bounded_in_total_not_per_read(monkeypatch):
    import clockbot.drivers.render as mod
    monkeypatch.setattr(mod, "HTTP_TIMEOUT_S", 0.2)

    async def drip(request):
        await asyncio.sleep(5)            # an answer that never finishes: no single read ever times out
        return httpx.Response(200, json={})

    drv = RenderDriver(api_key=KEY, http=httpx.AsyncClient(transport=httpx.MockTransport(drip)), clock=FakeClock())
    with pytest.raises(DriverError, match="timed out after"):
        await drv.resolve(SVC)


async def test_restart_wait_never_runs_past_its_limit_when_429s_come_late():
    fake = FakeRender()
    drv = await resolved(fake)
    steps = drv.steps("restart", SID, {})
    tok = CancelToken()
    await steps[0].fn(tok)
    start = fake.clock.now()
    n = {"i": 0}

    def instances(request):
        n["i"] += 1
        if n["i"] % 2:
            return httpx.Response(429, headers={"retry-after": "30"}, json={})
        return httpx.Response(200, json=fake.instances)

    fake.dynamic[("GET", f"/services/{SID}/instances")] = instances
    with pytest.raises(DriverError):
        await steps[1].fn(tok)
    assert fake.clock.now() - start <= 181


async def test_a_short_step_has_a_total_limit_that_retry_sleeps_cannot_pass():
    fake = FakeRender()
    drv = await resolved(fake)
    steps = drv.steps("restart", SID, {})
    for path in (f"/services/{SID}", f"/services/{SID}/instances", f"/services/{SID}/events"):
        fake.queue[("GET", path)] = [httpx.Response(429, headers={"retry-after": "30"}, json={})]
    start = fake.clock.now()
    with pytest.raises(DriverError, match="60 s limit"):
        await steps[0].fn(CancelToken())
    assert fake.clock.now() - start <= 60
    assert fake.paths("POST") == []


# ---- platform side effect, release id, suspended rollback --------------------------------------------

async def test_rollback_request_states_the_autodeploy_side_effect_and_the_services_value():
    for value in ("no", "yes"):
        fake = FakeRender()
        fake.service["autoDeploy"] = value
        drv = await resolved(fake)
        steps = drv.steps("rollback", SID, {"previous_release_id": PREV})
        tok = CancelToken()
        rc = await steps[0].fn(tok)
        out = await steps[1].fn(tok)
        assert rc["auto_deploy"] == value and out["auto_deploy"] == value
        assert "leaves autodeploy" in out["side_effect"] and "replaces the rollback" in out["side_effect"]


async def test_rollback_release_id_is_logged_and_the_current_release_must_be_it():
    fake = FakeRender()
    drv = await resolved(fake)
    steps = drv.steps("rollback", SID, {"previous_release_id": PREV, "release_id": LIVE})
    out = await steps[0].fn(CancelToken())
    assert out["release_id"] == LIVE and out["checked_release_id"] == LIVE
    steps = drv.steps("rollback", SID, {"previous_release_id": PREV, "release_id": "dep-d0other00007"})
    with pytest.raises(DriverError, match="current release is not the one the checks saw"):
        await steps[0].fn(CancelToken())
    assert fake.paths("POST") == []
    with pytest.raises(DriverError, match="release_id"):
        drv.steps("rollback", SID, {"previous_release_id": PREV, "release_id": "../x"})


async def test_rollback_of_a_suspended_service_is_refused_before_any_post():
    fake = FakeRender()
    drv = await resolved(fake)
    steps = drv.steps("rollback", SID, {"previous_release_id": PREV})
    fake.service["suspended"] = "suspended"
    with pytest.raises(DriverError, match="suspended"):
        await steps[0].fn(CancelToken())
    assert fake.paths("POST") == []


async def test_rollback_with_an_unreadable_plan_refuses_and_says_why():
    fake = FakeRender()
    drv = await resolved(fake)
    steps = drv.steps("rollback", SID, {"previous_release_id": PREV})
    fake.service["serviceDetails"].pop("plan")
    with pytest.raises(DriverError, match="cannot be read"):
        await steps[0].fn(CancelToken())
    assert fake.paths("POST") == []


async def test_a_post_answered_5xx_is_never_retried_but_a_429_is():
    fake = FakeRender()
    drv = await resolved(fake)
    steps = drv.steps("rollback", SID, {"previous_release_id": PREV})
    tok = CancelToken()
    await steps[0].fn(tok)
    fake.queue[("POST", f"/services/{SID}/rollback")] = [httpx.Response(502, json=BAD_BODY)]
    with pytest.raises(DriverError, match="may have acted") as ei:
        await steps[1].fn(tok)
    assert fake.paths("POST") == [f"/services/{SID}/rollback"]
    assert TOKENISH not in str(ei.value)
    fake.queue[("POST", f"/services/{SID}/rollback")] = [httpx.Response(429, headers={"retry-after": "2"}, json={})]
    out = await steps[1].fn(tok)
    assert out["rollback_deploy_id"] == "dep-d0roll000004"
    assert fake.paths("POST").count(f"/services/{SID}/rollback") == 3


async def test_check_names_the_least_grant_in_the_wide_key_line_and_has_no_row_of_its_own():
    fake = FakeRender()
    for verb, needs, absent in (("rollback", "Deploys Run", None), ("restart", "undocumented", "Deploys Run")):
        action, services = profile_bits(verb=verb)
        checks = await fake.driver().check(action, services)
        by = {c.name.rsplit(".", 1)[1]: c for c in checks}
        assert "least_grant" not in by
        wide = by["forbidden_call_refused"]
        assert wide.state == "not_met"
        assert wide.detail.startswith("Render keys reach every service in this workspace; no narrower key exists")
        assert "accept_wide_key: true" in wide.detail and "scoped key" in wide.detail
        assert "Services Read" in wide.detail and "Monitoring Read" in wide.detail and needs in wide.detail
        if absent:
            assert absent not in wide.detail.split("Least grant", 1)[1]


async def test_check_with_the_wide_key_accepted_leaves_every_row_met_or_accepted():
    """The setup check, not the driver, turns the wide-key row into `accepted` (contract 6, 15:00). Simulate that
    one mapping and require that nothing else in check() blocks: no not_checked row, no other not_met row."""
    fake = FakeRender()
    action, services = profile_bits(verb="rollback")
    checks = await fake.driver().check(action, services)
    blocking = [c.name for c in checks if c.state != "met"]
    assert blocking == [f"render.web.forbidden_call_refused"]          # without accept_wide_key: only this row
    accepted = [("accepted" if c.name.endswith("forbidden_call_refused") else c.state) for c in checks]
    assert set(accepted) <= {"met", "accepted"}


# ---- fix round 2: request timeout inside the step limit, kill vs timeout, guards ----------------------------

def recording_timeout(monkeypatch, fake, log):
    """Wrap asyncio.timeout as the driver sees it, noting each request's timeout and the clock when it started."""
    import clockbot.drivers.render as mod

    class Shim:
        @staticmethod
        def timeout(delay):
            log.append((delay, fake.clock.now()))
            return asyncio.timeout(delay)

    monkeypatch.setattr(mod, "asyncio", Shim)


async def test_each_request_gets_the_smaller_of_15_s_and_the_time_left_in_the_step(monkeypatch):
    fake = FakeRender()
    drv = await resolved(fake)
    steps = drv.steps("restart", SID, {})
    tok = CancelToken()
    await steps[0].fn(tok)
    log: list = []
    recording_timeout(monkeypatch, fake, log)
    start = fake.clock.now()
    orig = fake.handler

    def handler(request):
        fake.clock._now += log[-1][0]          # a slow server that uses its whole timeout on every request
        return orig(request)

    drv._http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    with pytest.raises(DriverError):
        await steps[1].fn(tok)
    assert fake.clock.now() - start <= 180 + 1e-6                  # never past limit_s by a request
    assert log and all(d <= 15 for d, _ in log)
    assert all(d <= (start + 180) - at + 1e-6 for d, at in log)    # each timeout fits in the time left
    assert min(d for d, _ in log) < 15                             # and it really was cut near the end


async def test_a_kill_during_a_request_that_then_times_out_is_cancelled_not_failed(monkeypatch):
    import clockbot.drivers.render as mod
    monkeypatch.setattr(mod, "HTTP_TIMEOUT_S", 0.2)
    tok = CancelToken()

    async def slow(request):
        tok.cancel()                      # the kill lands while the request is on the wire
        await asyncio.sleep(5)
        return httpx.Response(200, json={})

    drv = RenderDriver(api_key=KEY, http=httpx.AsyncClient(transport=httpx.MockTransport(slow)), clock=FakeClock())
    with pytest.raises(Cancelled):
        await drv._call("GET", f"/services/{SID}", token=tok)


async def test_a_post_that_times_out_says_render_may_have_acted(monkeypatch):
    import clockbot.drivers.render as mod
    monkeypatch.setattr(mod, "HTTP_TIMEOUT_S", 0.2)

    async def slow(request):
        await asyncio.sleep(5)
        return httpx.Response(200)

    drv = RenderDriver(api_key=KEY, http=httpx.AsyncClient(transport=httpx.MockTransport(slow)), clock=FakeClock())
    with pytest.raises(DriverError, match="may have acted") as ei:
        await drv._call("POST", f"/services/{SID}/restart", token=CancelToken())
    assert "timed out" in str(ei.value)
    with pytest.raises(DriverError) as ej:
        await drv._call("GET", f"/services/{SID}", token=CancelToken())
    assert "may have acted" not in str(ej.value) and "timed out" in str(ej.value)


async def test_the_rollback_wait_without_a_rollback_deploy_id_is_a_driver_error_not_a_key_error():
    fake = FakeRender()
    drv = await resolved(fake)
    steps = drv.steps("rollback", SID, {"previous_release_id": PREV})
    with pytest.raises(DriverError, match="no rollback deploy"):
        await steps[2].fn(CancelToken())          # the request step never ran
    assert fake.paths("POST") == [] and fake.calls[-1][1] == f"/services/{SID}"      # and nothing was called


def live_tool():
    import importlib.util
    path = Path(__file__).resolve().parents[2] / "tools" / "drivers" / "render_live.py"
    spec = importlib.util.spec_from_file_location("render_live_under_test", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_live_tool_cleanup_checks_the_shape_of_an_id_found_by_name():
    tool = live_tool()
    before = [{"id": "srv-d0aaaaaaaaaaaaaaaaaa", "name": "other"}]
    ok = before + [{"id": "srv-d0cjkelq67qs70c2pugg", "name": tool.NAME}]
    assert tool.found_by_name(before, ok) == "srv-d0cjkelq67qs70c2pugg"
    assert tool.found_by_name(before, before) is None
    for bad in ("../services/srv-d0aaaaaaaaaaaaaaaaaa", "srv-x/../owners", "", "dep-d0cjkelq67qs70c2pugg"):
        with pytest.raises(RuntimeError, match="by hand"):
            tool.found_by_name(before, before + [{"id": bad, "name": tool.NAME}])
    twice = ok + [{"id": "srv-d0bbbbbbbbbbbbbbbbbb", "name": tool.NAME}]
    with pytest.raises(RuntimeError, match="by hand"):
        tool.found_by_name(before, twice)               # two candidates: never pick one


# ---- extra-review leads ------------------------------------------------------------------------------

async def test_live_seconds_is_the_live_time_minus_the_previous_time_never_negative():
    fake = FakeRender()
    drv = await resolved(fake)
    fake.deploys[1]["deploy"]["finishedAt"] = "2026-11-28T11:35:00Z"      # live 11:50
    assert (await drv.state(SVC))["previous_release_live_s"] == pytest.approx(900)
    fake.deploys[1]["deploy"]["finishedAt"] = "2026-11-28T11:55:00Z"      # odd: previous "finished" after live
    assert (await drv.state(SVC))["previous_release_live_s"] == 0


async def test_a_deploy_time_of_epoch_zero_is_a_time_not_a_missing_one():
    fake = FakeRender()
    drv = await resolved(fake)
    fake.deploys[0]["deploy"]["finishedAt"] = "1970-01-01T00:00:00Z"
    fake.deploys[0]["deploy"]["startedAt"] = "2026-11-28T11:49:00Z"
    assert (await drv.state(SVC))["release_at"] == 0.0


async def test_previous_deploy_naming_neither_commit_nor_image_still_reports_availability():
    fake = FakeRender()
    drv = await resolved(fake)
    fake.deploys[1]["deploy"].pop("image")
    st = await drv.state(SVC)
    assert "previous_release_pinned" not in st
    assert st["previous_release_available"] == 1 and st["previous_release_live_s"] == pytest.approx(1800)
    steps = drv.steps("rollback", SID, {"previous_release_id": PREV})
    assert (await steps[0].fn(CancelToken()))["previous_release_id"] == PREV     # reachable, so not refused here


async def test_availability_counts_deploys_of_every_status_not_only_successful_ones():
    fake = FakeRender()
    drv = await resolved(fake)
    for n, status in enumerate(("canceled", "update_failed", "pre_deploy_failed"), 1):
        fake.deploys[n:n] = [{"deploy": {"id": f"dep-d0gap00000{n}", "status": status,
                                         "createdAt": f"2026-11-28T11:3{n}:00Z"}, "cursor": "c"}]
        st = await drv.state(SVC)
        assert st["previous_release_id"] == PREV
        assert st["previous_release_available"] == (1 if n <= 1 else 0)   # depth 2: PREV is deploy number n+1 back


async def test_check_detail_does_not_claim_a_count_it_did_not_read():
    fake = FakeRender()
    action, services = profile_bits()
    by = {c.name.rsplit(".", 1)[1]: c for c in await fake.driver().check(action, services)}
    assert "read)" not in by["reads_deploys"].detail


# ---- round 3: the live tool never retries a POST after a 5xx; availability counted from the newest deploy ---

def _live_world(post_status, created_visible):
    """A fake Render for the live tool: two existing services, a create POST answering `post_status`, and (when
    `created_visible`) a new service named like the test service in the list afterwards."""
    tool = live_tool()
    existing = [{"service": {"id": "srv-d0aaaaaaaaaaaaaaaaaa", "name": "keep-a", "suspended": "not_suspended",
                             "updatedAt": "2026-01-01T00:00:00Z"}, "cursor": "c"}]
    mine = {"service": {"id": "srv-d0mmmmmmmmmmmmmmmmmm", "name": tool.NAME, "suspended": "not_suspended",
                        "updatedAt": "2026-11-28T12:00:00Z"}, "cursor": "c"}
    calls, state = [], {"posted": False}

    def handler(request):
        calls.append((request.method, request.url.path))
        if request.method == "GET" and request.url.path == "/v1/owners":
            return httpx.Response(200, json=[{"owner": {"id": "tea-d0aaaaaaaaaaaaaaaaaa"}}])
        if request.method == "GET" and request.url.path == "/v1/services":
            return httpx.Response(200, json=existing + ([mine] if state["posted"] and created_visible else []))
        if request.method == "POST" and request.url.path == "/v1/services":
            state["posted"] = True
            return httpx.Response(post_status, json={"message": "boom"})
        if request.method == "DELETE":
            return httpx.Response(204)
        return httpx.Response(404, json={})

    return tool, calls, httpx.MockTransport(handler)


async def _run_live(tool, transport, tmp_path, monkeypatch, capsys):
    env = tmp_path / "platforms.env"
    env.write_text("RENDER_API_KEY=rnd_TESTKEY0123456789abcdefghij\n", encoding="utf-8")

    async def no_sleep(_):
        return None

    monkeypatch.setattr(tool.asyncio, "sleep", no_sleep)
    code = await tool.main(str(env), transport)
    return code, capsys.readouterr().out


async def test_live_tool_a_create_answered_5xx_is_posted_once_and_the_by_name_cleanup_runs(
        tmp_path, monkeypatch, capsys):
    tool, calls, transport = _live_world(502, created_visible=True)
    code, out = await _run_live(tool, transport, tmp_path, monkeypatch, capsys)
    assert code == 4
    assert calls.count(("POST", "/v1/services")) == 1                    # never retried
    assert "check the workspace by hand for clockbot-test-render" in out
    assert ("DELETE", "/v1/services/srv-d0mmmmmmmmmmmmmmmmmm") in calls   # the one new service of that name
    assert [c for c in calls if c[0] == "DELETE"] == [("DELETE", "/v1/services/srv-d0mmmmmmmmmmmmmmmmmm")]


async def test_live_tool_a_create_answered_5xx_that_made_nothing_deletes_nothing(tmp_path, monkeypatch, capsys):
    tool, calls, transport = _live_world(503, created_visible=False)
    code, out = await _run_live(tool, transport, tmp_path, monkeypatch, capsys)
    assert code == 4 and not [c for c in calls if c[0] == "DELETE"]
    assert calls.count(("POST", "/v1/services")) == 1 and "by hand" in out


async def test_live_tool_a_refused_create_4xx_looks_for_nothing(tmp_path, monkeypatch, capsys):
    tool, calls, transport = _live_world(400, created_visible=True)
    code, _ = await _run_live(tool, transport, tmp_path, monkeypatch, capsys)
    assert code == 4 and not [c for c in calls if c[0] == "DELETE"]


async def test_live_tool_raw_call_retries_429_for_a_post_and_5xx_for_a_get_only(monkeypatch):
    tool = live_tool()

    async def no_sleep(_):
        return None

    monkeypatch.setattr(tool.asyncio, "sleep", no_sleep)
    seen = []

    def handler(request):
        seen.append(request.method)
        first = seen.count(request.method) == 1
        want = {"POST429": 429, "GET5xx": 502}
        return httpx.Response(want[request.headers["x-case"]] if first else 200, json={})

    raw = tool.Raw("k", httpx.MockTransport(handler))
    raw.h["x-case"] = "POST429"
    assert (await raw.call("POST", "/x")).status_code == 200 and seen == ["POST", "POST"]
    seen.clear()
    raw.h["x-case"] = "GET5xx"
    assert (await raw.call("GET", "/x")).status_code == 200 and seen == ["GET", "GET"]
    seen.clear()
    raw.h["x-case"] = "GET5xx"
    assert (await raw.call("POST", "/y")).status_code == 502 and seen == ["POST"]   # POST + 5xx: no second try


async def test_availability_with_a_failed_build_on_top_of_the_live_deploy_is_not_off_by_one():
    """Lead L353: newest = failed build, live = index 1, previous = index 2. Free depth 2 counts from the newest
    deploy (the stricter reading, every status): index 2 is inside, index 3 is not."""
    fake = FakeRender()
    drv = await resolved(fake)
    fake.deploys.insert(0, filler(1, "2"))                      # failed build on top: live=1, previous=2
    st = await drv.state(SVC)
    assert st["release_id"] == LIVE and st["previous_release_id"] == PREV
    assert st["previous_release_available"] == 1
    fake.deploys.insert(1, filler(2, "2"))                      # a second failed build between: previous=4... out
    st = await drv.state(SVC)
    assert st["previous_release_id"] == PREV and st["previous_release_available"] == 0
    fake.deploys.pop(1)
    fake.service["serviceDetails"]["plan"] = "starter"          # paid depth 5: boundary at index 5
    for n in (3, 4):
        fake.deploys.insert(2, filler(n, "2"))                  # previous now at index 4
    assert (await drv.state(SVC))["previous_release_available"] == 1
    fake.deploys.insert(2, filler(5, "2"))                      # index 5: still inside depth 5
    assert (await drv.state(SVC))["previous_release_available"] == 1
    fake.deploys.insert(2, filler(6, "2"))                      # index 6: outside
    assert (await drv.state(SVC))["previous_release_available"] == 0


# ---- plan facts (the free-hours guard; map 4.6) -------------------------------------------------------

OWNER = "tea-d0aaaaaaaaaaaaaaaaaa"
AM_SOURCE = "{id: am, kind: alertmanager, secret_env: P2C_AM_TOKEN, service_label: service}"


def guard_doc() -> str:
    """A minimal setup file the app's free-hours read accepts: one Render service with a probe."""
    return ("version: 1\n"
            "app: {name: wired}\n"
            "services:\n"
            f"  web: {{platform: {{kind: render, service: {SID}}}, health: \"http://web:8000/healthz\", "
            "stateless: true}\n"
            "actions:\n"
            "  restart_web: {verb: restart, targets: [web], mode: auto, budget: 5/h}\n"
            "alerts:\n"
            "  sources:\n"
            "    - {id: builtin, kind: builtin, rules: on}\n"
            f"    - {AM_SOURCE}\n")


def ws_service(sid: str, plan="free", owner: str = OWNER) -> dict:
    """A service record of the same workspace with the plan set (`None` = the record names no plan)."""
    row = copy.deepcopy(load("render-service.json"))
    row["id"] = sid
    row["ownerId"] = owner
    if plan is None:
        row["serviceDetails"].pop("plan")
    else:
        row["serviceDetails"]["plan"] = plan
    return row


def static_site(sid: str, owner: str = OWNER) -> dict:
    """A real static-site record (the spec's staticSiteDetails: no compute plan, only a build plan)."""
    row = copy.deepcopy(load("render-service.json"))
    row["id"] = sid
    row["ownerId"] = owner
    row["type"] = "static_site"
    row.pop("imagePath", None)
    row["serviceDetails"] = {"buildCommand": "npm run build", "publishPath": "dist", "buildPlan": "starter",
                             "url": "https://docs-site.onrender.com"}
    return row


async def test_a_free_web_service_reads_free_and_the_guard_probes_it():
    fake = FakeRender()
    fake.named = [fake.service]
    drv = await resolved(fake)
    facts = await drv.free_plan_facts(SVC)
    assert facts == {"free": True, "workspace": OWNER, "free_in_workspace": 1}
    assert fake.paths() == [f"/services/{SID}", f"/services/{SID}", "/services"]
    assert fake.calls[-1][2] == {"ownerId": OWNER, "limit": "100"}   # the count reads the whole workspace
    assert decide(["web"], {"web": facts}, accept=False) == {"web": True}   # alone in it: probed


async def test_the_workspace_count_covers_every_free_service_declared_or_not():
    fake = FakeRender()
    fake.named = [fake.service,                                        # the declared free web service
                  ws_service("srv-d0bbbbbbbbbbbbbbbbbb"),              # an undeclared free service
                  ws_service("srv-d0cccccccccccccccccc", "starter"),   # paid: never counted
                  static_site("srv-d0dddddddddddddddddd")]             # a static site: no plan, no instance hours
    drv = await resolved(fake)
    facts = await drv.free_plan_facts(SVC)
    assert facts["free_in_workspace"] == 2
    assert decide(["web"], {"web": facts}, accept=False) == {"web": False}   # a probe would starve the other


async def test_the_count_follows_the_cursor_over_a_long_workspace():
    fake = FakeRender()
    base = copy.deepcopy(fake.service)
    page1 = [{"service": {**base, "id": SID if i == 0 else f"srv-d0{i:018d}"}, "cursor": f"cur{i}"}
             for i in range(100)]
    page2 = [{"service": {**base, "id": "srv-d0bbbbbbbbbbbbbbbbbb"}, "cursor": "cur100"}]
    seen = []

    def listing(request):
        cursor = request.url.params.get("cursor")
        seen.append(cursor)
        return httpx.Response(200, json=page1 if cursor is None else page2)

    fake.dynamic[("GET", "/services")] = listing
    drv = await resolved(fake)
    facts = await drv.free_plan_facts(SVC)
    assert facts["free_in_workspace"] == 101
    assert seen == [None, "cur99"]
    assert fake.calls[-2][2] == {"ownerId": OWNER, "limit": "100"}
    assert fake.calls[-1][2] == {"ownerId": OWNER, "limit": "100", "cursor": "cur99"}


@pytest.mark.parametrize("page", [0, 1])
@pytest.mark.parametrize("answer", [
    httpx.Response(200, json={"error": "wrapped"}), httpx.Response(200, json=None),
    httpx.Response(200, json={}), httpx.Response(200, text="<html>gateway</html>")])
async def test_a_list_page_that_is_not_a_list_leaves_the_count_unknown(page, answer):
    """A 200 whose body is not an array is not "the end of the list": the count is unknown, so it raises (on
    a later page it would otherwise stop the count at the earlier pages' total and let the probe run)."""
    fake = FakeRender()
    base = copy.deepcopy(fake.service)
    paid = copy.deepcopy(base)
    paid["serviceDetails"]["plan"] = "starter"
    page1 = [{"service": base, "cursor": "cur0"}] + [
        {"service": {**paid, "id": f"srv-d0{i:018d}"}, "cursor": f"cur{i}"} for i in range(1, 100)]
    answers = iter([answer] if page == 0 else [httpx.Response(200, json=page1), answer])
    fake.dynamic[("GET", "/services")] = lambda r: next(answers)
    drv = await resolved(fake)
    with pytest.raises(DriverError, match="not a list"):
        await drv.free_plan_facts(SVC)


async def test_a_workspace_list_without_the_declared_service_leaves_the_count_unknown():
    """The count must include the declared service itself; a list that lacks it (or shows it on another plan)
    is not the list the record came from, so the count could read one too low."""
    for rows in ([ws_service("srv-d0bbbbbbbbbbbbbbbbbb")],                        # only another free service
                 [ws_service(SID, "starter"), ws_service("srv-d0bbbbbbbbbbbbbbbbbb")]):   # the plan disagrees
        fake = FakeRender()
        fake.named = rows
        drv = await resolved(fake)
        with pytest.raises(DriverError, match="not in its workspace"):
            await drv.free_plan_facts(SVC)


async def test_a_paid_service_is_paid_and_never_counts_the_workspace():
    fake = FakeRender()
    fake.service = ws_service(SID, "starter")
    fake.named = [fake.service, ws_service("srv-d0bbbbbbbbbbbbbbbbbb")]
    drv = await resolved(fake)
    facts = await drv.free_plan_facts(SVC)
    assert facts == {"free": False, "workspace": OWNER}
    assert fake.paths() == [f"/services/{SID}", f"/services/{SID}"]   # no list: probed whatever the workspace holds
    assert decide(["web"], {"web": facts}, accept=False) == {"web": True}


async def test_a_record_without_a_plan_is_unknown_never_free():
    fake = FakeRender()
    fake.service = ws_service(SID, None)
    with pytest.raises(DriverError, match="no compute plan"):
        await fake.driver().free_plan_facts(SVC)
    assert decide(["web"], {}, accept=False) == {"web": False}   # unknown: not probed, same as today


async def test_a_web_service_row_without_a_plan_makes_the_count_unknown():
    """Only a row that is a static site may name no plan; any other kind without one is unreadable."""
    for strip in ("serviceDetails", "plan"):
        fake = FakeRender()
        row = ws_service("srv-d0bbbbbbbbbbbbbbbbbb")                 # a free web service, type web_service
        if strip == "serviceDetails":
            row.pop("serviceDetails")
        else:
            row["serviceDetails"].pop("plan")
        fake.named = [fake.service, row]
        drv = await resolved(fake)
        with pytest.raises(DriverError, match="no compute plan"):
            await drv.free_plan_facts(SVC)


@pytest.mark.parametrize("bad", [5, {"name": "free"}, ["free"], None])
async def test_a_plan_that_is_not_text_is_unknown_in_a_row_and_in_the_own_record(bad):
    row = ws_service("srv-d0bbbbbbbbbbbbbbbbbb")
    row["serviceDetails"]["plan"] = bad                              # present, but not a plan name
    fake = FakeRender()
    fake.named = [fake.service, row]
    drv = await resolved(fake)
    with pytest.raises(DriverError, match="compute plan"):
        await drv.free_plan_facts(SVC)
    own = FakeRender()
    own.service = ws_service(SID)
    own.service["serviceDetails"]["plan"] = bad
    with pytest.raises(DriverError, match="compute plan"):
        await own.driver().free_plan_facts(SVC)


async def test_a_declared_static_site_is_not_free_hours_and_the_guard_probes_it():
    """A static site has no compute plan and uses no instance hours: its facts read, it is probed, and the
    file-wide `free_hours: accept` is not the only way out."""
    fake = FakeRender()
    fake.service = static_site(SID)
    facts = await fake.driver().free_plan_facts(SVC)
    assert facts == {"free": False, "workspace": OWNER}
    assert "/services" not in fake.paths()                           # no list read: nothing to count
    assert decide(["web"], {"web": facts}, accept=False) == {"web": True}


_NO_TYPE = object()


@pytest.mark.parametrize("kind", [_NO_TYPE, None, "", 5, "private_service", "background_worker", "cron_job"])
async def test_an_own_record_without_a_plan_is_unknown_unless_it_reads_as_a_static_site(kind):
    """Only a record that reads `type: static_site` may name no plan and read `free: False`. A missing,
    empty, non-text or other-kind type with no plan is unreadable: unknown, never "paid", never probed."""
    fake = FakeRender()
    fake.service = ws_service(SID, None)
    if kind is _NO_TYPE:
        fake.service.pop("type")
    else:
        fake.service["type"] = kind
    with pytest.raises(DriverError, match="no compute plan"):
        await fake.driver().free_plan_facts(SVC)
    assert "/services" not in fake.paths()                           # it stopped at the record, no list read


async def test_a_list_row_with_no_type_and_no_plan_makes_the_count_unknown():
    """A row that names neither a plan nor a type is not known to be a static site: it must not drop out of
    the count (it could be a free service), so the count is unknown."""
    row = ws_service("srv-d0bbbbbbbbbbbbbbbbbb", None)
    row.pop("type")
    fake = FakeRender()
    fake.named = [fake.service, row]
    drv = await resolved(fake)
    with pytest.raises(DriverError, match="no compute plan"):
        await drv.free_plan_facts(SVC)


async def test_an_unknown_plan_value_is_unknown():
    fake = FakeRender()
    fake.service = ws_service(SID, "hobby")
    with pytest.raises(DriverError, match="does not know"):
        await fake.driver().free_plan_facts(SVC)


async def test_an_unknown_plan_in_the_workspace_makes_the_count_unknown():
    """A missed free service would let the probe burn the workspace's hours: refuse the count, skip instead."""
    fake = FakeRender()
    fake.named = [fake.service, ws_service("srv-d0bbbbbbbbbbbbbbbbbb", "hobby")]
    drv = await resolved(fake)
    with pytest.raises(DriverError, match="does not know"):
        await drv.free_plan_facts(SVC)


async def test_an_http_500_leaves_the_facts_unknown():
    fake = FakeRender()
    fake.queue[("GET", f"/services/{SID}")] = [httpx.Response(500, json={}), httpx.Response(500, json={})]
    with pytest.raises(DriverError, match="answered 500 twice"):
        await fake.driver().free_plan_facts(SVC)
    assert fake.paths() == [f"/services/{SID}", f"/services/{SID}"]   # the GET was retried once, then refused


async def test_a_list_row_that_is_not_a_service_stays_unknown():
    fake = FakeRender()
    fake.dynamic[("GET", "/services")] = lambda r: httpx.Response(
        200, json=[{"service": fake.service, "cursor": "c"}, "junk"])
    drv = await resolved(fake)
    with pytest.raises(DriverError, match="not a service"):
        await drv.free_plan_facts(SVC)


async def test_previews_are_counted_the_list_asks_for_the_default_and_the_docstring_says_so():
    """Render's list includes previews by default (`includePreviews` defaults to true); the driver sends no
    override, so a free preview counts like any service (the safe direction), and the docstring says that."""
    fake = FakeRender()
    fake.named = [fake.service]
    drv = await resolved(fake)
    await drv.free_plan_facts(SVC)
    assert "includePreviews" not in fake.calls[-1][2]
    doc = RenderDriver.free_plan_facts.__doc__
    assert "includePreviews" in doc and "stay out of the list" not in doc


@pytest.mark.parametrize("last_cursor", ["", "c" * 201, 7, None])
async def test_a_full_page_with_no_usable_next_cursor_leaves_the_count_unknown(last_cursor):
    fake = FakeRender()
    rows = [{"service": ws_service(SID if i == 0 else f"srv-d0{i:018d}"), "cursor": f"cur{i}"} for i in range(100)]
    rows[-1]["cursor"] = last_cursor
    fake.dynamic[("GET", "/services")] = lambda r: httpx.Response(200, json=rows)
    drv = await resolved(fake)
    with pytest.raises(DriverError, match="could not be paged"):
        await drv.free_plan_facts(SVC)
    assert fake.paths().count("/services") == 1                      # it stops, never asks again


async def test_a_workspace_that_never_ends_is_refused_not_a_hang():
    fake = FakeRender()
    rows = [{"service": ws_service(f"srv-d0{i:018d}"), "cursor": f"cur{i}"} for i in range(100)]
    fake.dynamic[("GET", "/services")] = lambda r: httpx.Response(200, json=rows)
    drv = await resolved(fake)
    with pytest.raises(DriverError, match="more than 500 services"):
        await drv.free_plan_facts(SVC)
    assert fake.paths().count("/services") <= 6


async def test_a_full_last_page_with_the_declared_service_on_it_is_still_unknown():
    """LIST_PAGES_MAX full pages with no short page: the count may be cut short, so it is unknown even when the
    declared service is on the list and every row read cleanly (no `seen_self` shortcut at the page limit)."""
    fake = FakeRender()
    pages = []
    for p in range(5):
        pages.append([{"service": ws_service(SID if (p, i) == (0, 0) else f"srv-d0{p}{i:017d}"),
                       "cursor": f"cur{p}-{i}"} for i in range(100)])
    answers = iter(pages)
    fake.dynamic[("GET", "/services")] = lambda r: httpx.Response(200, json=next(answers))
    drv = await resolved(fake)
    with pytest.raises(DriverError, match="more than 500 services"):
        await drv.free_plan_facts(SVC)
    assert fake.paths().count("/services") == 5                      # exactly the five pages, no sixth ask


async def test_the_app_reads_unknown_facts_and_logs_one_line_naming_the_service(tmp_path, monkeypatch, caplog):
    """The consumer's unknown path end to end: the driver's failure leaves the service out (not probed) and
    says so once, in one log line that names it (clockbot.opsapi.app._free_plan_facts)."""
    import logging
    from clockbot.opsapi.app import _free_plan_facts
    from clockbot.profile import load as load_profile
    monkeypatch.setenv("P2C_AM_TOKEN", "am-token-render-facts-0001")
    path = tmp_path / "clockbot.yaml"
    path.write_text(guard_doc(), encoding="utf-8", newline="\n")
    profile = load_profile(path)
    fake = FakeRender()
    fake.queue[("GET", f"/services/{SID}")] = [httpx.Response(500, json={}), httpx.Response(500, json={})]
    with caplog.at_level(logging.WARNING, logger="clockbot.opsapi.app"):
        facts = await _free_plan_facts(profile, {"render": fake.driver()})
    assert facts == {}
    assert [r.getMessage() for r in caplog.records if r.name == "clockbot.opsapi.app"] \
        == ["free-hours facts of web: DriverError"]
    assert decide(["web"], facts, accept=False) == {"web": False}


# ---- asleep on Render free services (lane render-asleep, step 1) -------------------------------------

def _quiet_events(fake: FakeRender) -> None:
    """Keep only events outside the 10 min failure window (deploy_ended at 11:50, restart at 11:40)."""
    fake.events = [row for row in fake.events if row["event"]["type"] not in ("server_failed", "server_hardware_failure")]


async def test_asleep_one_when_free_instances_empty_and_no_failure_event():
    fake = FakeRender()
    fake.instances = []
    _quiet_events(fake)
    st = await (await resolved(fake)).state(SVC)
    assert st["asleep"] == 1
    assert st["running"] == 1


async def test_asleep_zero_when_free_instances_empty_and_failure_event_in_window():
    for kind in ("server_failed", "server_hardware_failure"):
        fake = FakeRender()
        fake.instances = []
        _quiet_events(fake)
        fake.events.insert(0, {"event": {"id": "evt-d0fail000001", "timestamp": "2026-11-28T12:02:00Z",
                                         "serviceId": SID, "type": kind, "details": {}}, "cursor": "c"})
        st = await (await resolved(fake)).state(SVC)
        assert st["asleep"] == 0


async def test_asleep_one_when_failure_before_the_live_deploy_is_ignored():
    """A failure event before the live deploy's finishedAt (11:50) is ignored; empty instances read asleep: 1."""
    fake = FakeRender()
    fake.instances = []
    _quiet_events(fake)
    fake.events.insert(0, {"event": {"id": "evt-d0oldfail001", "timestamp": "2026-11-28T11:40:00Z",
                                     "serviceId": SID, "type": "server_failed", "details": {}}, "cursor": "c"})
    st = await (await resolved(fake)).state(SVC)
    assert st["asleep"] == 1


async def test_asleep_zero_when_instances_present():
    fake = FakeRender()
    st = await (await resolved(fake)).state(SVC)
    assert st["asleep"] == 0


async def test_asleep_never_one_on_paid_plan_or_suspended_service():
    fake = FakeRender()
    fake.instances = []
    _quiet_events(fake)
    fake.service["serviceDetails"]["plan"] = "starter"
    drv = await resolved(fake)
    assert (await drv.state(SVC))["asleep"] == 0
    fake.service["serviceDetails"]["plan"] = "free"
    fake.service["suspended"] = "suspended"
    assert (await drv.state(SVC))["asleep"] == 0
    fake.service = static_site(SID)
    assert (await drv.state(SVC))["asleep"] == 0


async def test_asleep_left_out_when_instances_have_no_readable_id():
    from clockbot.readings import NOT_CHECKED, runtime_readings

    fake = FakeRender()
    _quiet_events(fake)
    fake.instances = [{"id": "inst-123", "createdAt": "2026-11-28T12:00:00Z"}]
    drv = await resolved(fake)
    st = await drv.state(SVC)
    assert "asleep" not in st
    vals = {v.name: v for v in await runtime_readings("web", drv, NOW, svc=SVC)}
    assert vals["web.asleep"].state == NOT_CHECKED
    assert vals["web.asleep"].why == "driver does not report it"


async def test_asleep_left_out_with_a_why_when_instances_or_plan_unreadable():
    from clockbot.readings import NOT_CHECKED, runtime_readings

    for bad in ([httpx.Response(500, json={}), httpx.Response(500, json={})],
                [httpx.Response(200, json={"error": "bad"})],
                [httpx.Response(200, text="<html>gateway</html>")]):
        fake = FakeRender()
        _quiet_events(fake)
        drv = await resolved(fake)
        fake.queue[("GET", f"/services/{SID}/instances")] = list(bad)
        st = await drv.state(SVC)
        assert "asleep" not in st
        fake.queue[("GET", f"/services/{SID}/instances")] = list(bad)
        vals = {v.name: v for v in await runtime_readings("web", drv, NOW, svc=SVC)}
        assert vals["web.asleep"].state == NOT_CHECKED
        assert vals["web.asleep"].why == "driver does not report it"

    # Unreadable plan and unreadable events when instances are empty also leave asleep out
    fake = FakeRender()
    fake.instances = []
    _quiet_events(fake)
    fake.service["serviceDetails"].pop("plan")
    st = await (await resolved(fake)).state(SVC)
    assert "asleep" not in st

    fake2 = FakeRender()
    fake2.instances = []
    drv2 = await resolved(fake2)
    fake2.queue[("GET", f"/services/{SID}/events")] = [httpx.Response(403, json={})]
    st2 = await drv2.state(SVC)
    assert "asleep" not in st2


async def test_asleep_blocks_servicedown_on_waking_free_service():
    from clockbot.watch.track import ServiceTrack
    from clockbot.readings import runtime_readings, ok

    fake = FakeRender()
    fake.instances = []
    _quiet_events(fake)
    drv = await resolved(fake)
    vals = {v.name: v for v in await runtime_readings("web", drv, NOW, svc=SVC)}
    vals["web.up"] = ok("web.up", 0, "probe", NOW)

    class MapView:
        def read(self, name):
            return vals[name]

    track = ServiceTrack("web", has_health=True, started_at=NOW - 300.0)
    track.observe(NOW, MapView(), None)
    assert vals["web.asleep"].value == 1
    assert track.blocks("ServiceDown", NOW) is True


# ---- crashed free service reads running=0 and fires ServiceDown (lane render-asleep, step 2) --------

async def test_crashed_free_service_reads_running_zero():
    for kind in ("server_failed", "server_hardware_failure"):
        fake = FakeRender()
        fake.instances = []
        _quiet_events(fake)
        fake.events.insert(0, {"event": {"id": "evt-d0crash0001", "timestamp": "2026-11-28T12:02:00Z",
                                         "serviceId": SID, "type": kind, "details": {}}, "cursor": "c"})
        st = await (await resolved(fake)).state(SVC)
        assert st["asleep"] == 0
        assert st["running"] == 0


async def _run_crashed_watcher(tmp_path, steps: int) -> list[tuple[str, str]]:
    from clockbot.profile import load as load_profile
    from clockbot.readings import ReadingsSource
    from clockbot.watch.watcher import Watcher

    yaml_path = tmp_path / "clockbot.yaml"
    yaml_path.write_text(
        "version: 1\n"
        "app: {name: notes}\n"
        "services:\n"
        f"  web: {{platform: {{kind: render, service: {SID}}}, health: \"https://clockbot-demo-web.onrender.com/healthz\"}}\n"
        "alerts:\n"
        "  sources:\n"
        "    - {id: builtin, kind: builtin, rules: on}\n",
        encoding="utf-8",
    )
    profile = load_profile(yaml_path)
    fake = FakeRender()
    _quiet_events(fake)
    drv = await resolved(fake)
    now = [NOW]

    class Intake:
        def __init__(self):
            self.book: dict[str, str] = {}
            self.changes: list[tuple[str, str]] = []

        def sweep(self, t): pass
        def restore(self, alerts, t): pass
        def reforward(self, alert, t): pass
        def withdraw(self, key, why, t): self.book.pop(key, None)

        def accept(self, alerts, t):
            for a in alerts:
                if self.book.get(a.key) != a.status:
                    self.changes.append((a.name, a.status))
                self.book[a.key] = a.status

    http = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200)))
    src = ReadingsSource(profile, {"render": drv}, http, clock=lambda: now[0], poll_s=10.0)
    intake = Intake()
    watcher = Watcher(profile, src, intake, clock=lambda: now[0])
    watcher.set_probe_skip({"web": "free_hours"})
    watcher.attach()

    await src.tick(now[0])
    assert intake.changes == []

    fake.instances = []
    fake.events.insert(0, {"event": {"id": "evt-d0crash0002", "timestamp": "2026-11-28T12:05:05Z",
                                     "serviceId": SID, "type": "server_failed", "details": {}}, "cursor": "c"})
    for step in range(1, steps):
        now[0] = NOW + step * 10.0
        fake.clock._now = now[0]
        await src.tick(now[0])
    return intake.changes


async def test_crashed_free_service_with_skipped_probe_fires_servicedown(tmp_path):
    changes = await _run_crashed_watcher(tmp_path, 16)
    assert ("ServiceDown", "firing") in changes


# ---- fix run 1, MED-1: newest server event decides, however old ------------------------------------

async def test_med1_e1_failure_601s_ago_stays_crashed_not_asleep():
    for kind in ("server_failed", "server_hardware_failure"):
        fake = FakeRender()
        fake.instances = []
        fake.deploys[0]["deploy"]["finishedAt"] = "2026-11-28T11:30:00Z"   # 35 min before NOW (12:05:00Z)
        fake.events = [
            {"event": {"id": "evt-d0oldfail601", "timestamp": "2026-11-28T11:54:59Z",
                       "serviceId": SID, "type": kind, "details": {}}, "cursor": "c1"},
        ]
        st = await (await resolved(fake)).state(SVC)
        assert st["asleep"] == 0
        assert st["running"] == 0


async def test_med1_e2_watcher_keeps_servicedown_firing_past_600s_while_instances_empty(tmp_path):
    changes = await _run_crashed_watcher(tmp_path, 75)
    assert ("ServiceDown", "firing") in changes
    assert ("ServiceDown", "resolved") not in changes


async def test_med1_e5_failure_then_server_available_reads_asleep_one():
    for recovery in ("server_available", "server_restarted"):
        fake = FakeRender()
        fake.instances = []
        fake.events = [
            {"event": {"id": "evt-d0rec00001", "timestamp": "2026-11-28T12:02:00Z",
                       "serviceId": SID, "type": recovery, "details": {}}, "cursor": "c1"},
            {"event": {"id": "evt-d0fail0001", "timestamp": "2026-11-28T11:58:00Z",
                       "serviceId": SID, "type": "server_failed", "details": {}}, "cursor": "c2"},
        ]
        st = await (await resolved(fake)).state(SVC)
        assert st["asleep"] == 1
        assert st["running"] == 1


async def test_med1_e3_deploy_finished_5min_ago_leaves_asleep_out():
    from clockbot.readings import NOT_CHECKED, runtime_readings

    fake = FakeRender()
    fake.instances = []
    fake.deploys[0]["deploy"]["finishedAt"] = "2026-11-28T12:00:00Z"   # 5 min before NOW
    fake.events = [
        {"event": {"id": "evt-d0dep00001", "timestamp": "2026-11-28T12:00:00Z",
                   "serviceId": SID, "type": "deploy_ended", "details": {}}, "cursor": "c1"},
    ]
    drv = await resolved(fake)
    st = await drv.state(SVC)
    assert "asleep" not in st
    vals = {v.name: v for v in await runtime_readings("web", drv, NOW, svc=SVC)}
    assert vals["web.asleep"].state == NOT_CHECKED
    assert vals["web.asleep"].why == "driver does not report it"


async def test_med1_events_paged_and_page_limit_hit_leaves_asleep_out():
    from clockbot.readings import NOT_CHECKED, runtime_readings

    # 5 full pages of non-server events -> page limit hit -> asleep left out
    fake = FakeRender()
    fake.instances = []
    fake.deploys[0]["deploy"]["finishedAt"] = "2026-11-28T11:00:00Z"
    page = [{"event": {"id": f"evt-d0p{i:05d}", "timestamp": "2026-11-28T12:04:00Z",
                       "serviceId": SID, "type": "deploy_ended", "details": {}}, "cursor": f"cur{i}"}
            for i in range(100)]
    fake.dynamic[("GET", f"/services/{SID}/events")] = lambda r: httpx.Response(200, json=page)
    drv = await resolved(fake)
    st = await drv.state(SVC)
    assert "asleep" not in st
    assert fake.paths().count(f"/services/{SID}/events") == 5
    vals = {v.name: v for v in await runtime_readings("web", drv, NOW, svc=SVC)}
    assert vals["web.asleep"].state == NOT_CHECKED
    assert vals["web.asleep"].why == "driver does not report it"

    # Server failure on page 2 (under the 5-page limit) IS found via cursor paging -> crashed
    fake2 = FakeRender()
    fake2.instances = []
    fake2.deploys[0]["deploy"]["finishedAt"] = "2026-11-28T11:00:00Z"
    seen: list[str | None] = []
    page2 = [{"event": {"id": "evt-d0p2fail", "timestamp": "2026-11-28T11:20:00Z",
                        "serviceId": SID, "type": "server_failed", "details": {}}, "cursor": "last"}]

    def paged(request):
        c = request.url.params.get("cursor")
        seen.append(c)
        return httpx.Response(200, json=page if c is None else page2)

    fake2.dynamic[("GET", f"/services/{SID}/events")] = paged
    st2 = await (await resolved(fake2)).state(SVC)
    assert seen == [None, "cur99"]
    assert st2["asleep"] == 0 and st2["running"] == 0


# ---- fix run 1, MED-2: unreadable events answer never gives asleep 1 --------------------------------

@pytest.mark.parametrize("bad", [
    httpx.Response(200, json={}),
    httpx.Response(200, text="<html>gateway</html>"),
    httpx.Response(200, json=None),
])
async def test_med2_unreadable_events_body_leaves_asleep_out(bad):
    from clockbot.readings import NOT_CHECKED, runtime_readings

    fake = FakeRender()
    fake.instances = []
    drv = await resolved(fake)
    fake.dynamic[("GET", f"/services/{SID}/events")] = lambda r: bad
    st = await drv.state(SVC)
    assert "asleep" not in st
    vals = {v.name: v for v in await runtime_readings("web", drv, NOW, svc=SVC)}
    assert vals["web.asleep"].state == NOT_CHECKED
    assert vals["web.asleep"].why == "driver does not report it"


@pytest.mark.parametrize("bad_event", [
    {"timestamp": "2026-11-28T12:02:00Z", "serviceId": SID, "type": "server_failed", "details": {}},
    {"id": "evt-d0badts00001", "timestamp": "soon", "serviceId": SID, "type": "server_failed", "details": {}},
    {"timestamp": "2026-11-28T12:02:00Z", "serviceId": SID, "type": "server_available", "details": {}},
    {"id": "evt-d0badts00002", "timestamp": "soon", "serviceId": SID, "type": "server_restarted", "details": {}},
])
async def test_med2_unreadable_server_event_row_leaves_asleep_out(bad_event):
    from clockbot.readings import NOT_CHECKED, runtime_readings

    fake = FakeRender()
    fake.instances = []
    fake.events = [{"event": bad_event, "cursor": "c1"}]
    drv = await resolved(fake)
    st = await drv.state(SVC)
    assert "asleep" not in st
    vals = {v.name: v for v in await runtime_readings("web", drv, NOW, svc=SVC)}
    assert vals["web.asleep"].state == NOT_CHECKED
    assert vals["web.asleep"].why == "driver does not report it"


async def test_med2_restart_raises_driver_error_on_unreadable_events_body():
    fake = FakeRender()
    drv = await resolved(fake)
    steps = drv.steps("restart", SID, {})
    fake.queue[("GET", f"/services/{SID}/events")] = [httpx.Response(200, json={})]
    with pytest.raises(DriverError, match="not a list"):
        await steps[0].fn(CancelToken())
    assert fake.paths("POST") == []

    fake2 = FakeRender()
    drv2 = await resolved(fake2)
    steps2 = drv2.steps("restart", SID, {})
    tok = CancelToken()
    await steps2[0].fn(tok)
    fake2.queue[("GET", f"/services/{SID}/events")] = [httpx.Response(200, text="<html>gateway</html>")]
    with pytest.raises(DriverError, match="not a list"):
        await steps2[1].fn(tok)


# ---- fix run 2, MED: single-page events unless free + live + empty + >=900s, stop on server event ---

def _full_non_server_page(prefix: str = "evt-d0p", count: int = 100,
                          ev_type: str = "deploy_ended", cursor: str | None = "cur") -> list[dict]:
    return [
        {"event": {"id": f"{prefix}{i:05d}", "timestamp": "2026-11-28T12:04:00Z",
                   "serviceId": SID, "type": ev_type, "details": {}},
         "cursor": "" if cursor == "" else f"{cursor}{i}"}
        for i in range(count)
    ]


async def test_fix2_med_paid_service_makes_one_events_call():
    fake = FakeRender()
    fake.service["serviceDetails"]["plan"] = "starter"
    fake.deploys[0]["deploy"]["finishedAt"] = "2026-11-28T11:00:00Z"
    page = _full_non_server_page()
    fake.dynamic[("GET", f"/services/{SID}/events")] = lambda r: httpx.Response(200, json=page)
    drv = await resolved(fake)
    st = await drv.state(SVC)
    assert fake.paths().count(f"/services/{SID}/events") == 1
    assert st["asleep"] == 0 and st["running"] == 1


async def test_fix2_med_slow_paid_service_keeps_running_under_state_timeout():
    from clockbot.readings import OK, runtime_readings

    fake = FakeRender()
    fake.service["serviceDetails"]["plan"] = "starter"
    fake.deploys[0]["deploy"]["finishedAt"] = "2026-11-28T11:00:00Z"
    page = _full_non_server_page()
    fake.dynamic[("GET", f"/services/{SID}/events")] = lambda r: httpx.Response(200, json=page)

    async def slow(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(0.6)
        return fake.handler(request)

    drv = RenderDriver(api_key=KEY, http=httpx.AsyncClient(transport=httpx.MockTransport(slow)), clock=fake.clock)
    assert await drv.resolve(SVC) == SID
    vals = {v.name: v for v in await runtime_readings("web", drv, NOW, svc=SVC)}
    assert vals["web.running"].state == OK and vals["web.running"].value == 1
    assert fake.paths().count(f"/services/{SID}/events") == 1


async def test_fix2_med_full_first_page_with_empty_cursor_keeps_starts_10m():
    page = _full_non_server_page(count=97, ev_type="deploy_ended", cursor="c")
    page.extend([
        {"event": {"id": f"evt-d0start{i:03d}", "timestamp": "2026-11-28T12:04:00Z",
                   "serviceId": SID, "type": "server_restarted", "details": {}}, "cursor": ""}
        for i in range(3)
    ])
    fake = FakeRender()
    fake.dynamic[("GET", f"/services/{SID}/events")] = lambda r: httpx.Response(200, json=page)
    st = await (await resolved(fake)).state(SVC)
    assert st["starts_10m"] == 3
    assert st["last_change_at"] == pytest.approx(NOW - 60)

    # Free empty service with an empty cursor on a full first page still reads starts_10m (asleep stays unknown)
    fake2 = FakeRender()
    fake2.instances = []
    fake2.deploys[0]["deploy"]["finishedAt"] = "2026-11-28T11:00:00Z"
    page_no_server = _full_non_server_page(count=100, ev_type="deploy_ended", cursor="")
    fake2.dynamic[("GET", f"/services/{SID}/events")] = lambda r: httpx.Response(200, json=page_no_server)
    st2 = await (await resolved(fake2)).state(SVC)
    assert st2["starts_10m"] == 0
    assert "asleep" not in st2


async def test_fix2_med_free_empty_service_stops_paging_at_first_server_event_page():
    fake = FakeRender()
    fake.instances = []
    fake.deploys[0]["deploy"]["finishedAt"] = "2026-11-28T11:00:00Z"
    page1 = _full_non_server_page(prefix="evt-d0p1_", cursor="p1_")
    page2 = _full_non_server_page(prefix="evt-d0p2_", count=99, cursor="p2_")
    page2.insert(0, {"event": {"id": "evt-d0p2fail", "timestamp": "2026-11-28T11:20:00Z",
                               "serviceId": SID, "type": "server_failed", "details": {}}, "cursor": "p2_0"})
    page3 = [{"event": {"id": "evt-d0p3", "timestamp": "2026-11-28T11:05:00Z",
                        "serviceId": SID, "type": "deploy_ended", "details": {}}, "cursor": "last"}]

    def paged(request: httpx.Request) -> httpx.Response:
        c = request.url.params.get("cursor")
        if c is None:
            return httpx.Response(200, json=page1)
        if c == "p1_99":
            return httpx.Response(200, json=page2)
        return httpx.Response(200, json=page3)

    fake.dynamic[("GET", f"/services/{SID}/events")] = paged
    st = await (await resolved(fake)).state(SVC)
    assert fake.paths().count(f"/services/{SID}/events") == 2
    assert st["asleep"] == 0 and st["running"] == 0


# ---- fix run 2, P3: instances seen >= 60s after failure clear it in memory ----------------------------

async def test_fix2_p3_instances_seen_2min_after_failure_then_empty_reads_asleep_one():
    fake = FakeRender()
    _quiet_events(fake)
    fake.events.insert(0, {"event": {"id": "evt-d0p3fail01", "timestamp": "2026-11-28T12:05:00Z",
                                     "serviceId": SID, "type": "server_failed", "details": {}}, "cursor": "c1"})
    drv = await resolved(fake)
    fake.clock._now = NOW + 120.0                                       # 2 min later: instances present
    assert (await drv.state(SVC))["asleep"] == 0
    fake.clock._now = NOW + 1320.0                                      # 20 min later: scaled to zero
    fake.instances = []
    st = await drv.state(SVC)
    assert st["asleep"] == 1 and st["running"] == 1


async def test_fix2_p3_crash_loop_newer_failure_after_instances_stays_crashed():
    fake = FakeRender()
    _quiet_events(fake)
    fake.events.insert(0, {"event": {"id": "evt-d0p3fail01", "timestamp": "2026-11-28T12:05:00Z",
                                     "serviceId": SID, "type": "server_failed", "details": {}}, "cursor": "c1"})
    drv = await resolved(fake)
    fake.clock._now = NOW + 120.0
    assert (await drv.state(SVC))["asleep"] == 0
    fake.events.insert(0, {"event": {"id": "evt-d0p3fail02", "timestamp": "2026-11-28T12:08:00Z",
                                     "serviceId": SID, "type": "server_hardware_failure", "details": {}}, "cursor": "c2"})
    fake.clock._now = NOW + 1320.0
    fake.instances = []
    st = await drv.state(SVC)
    assert st["asleep"] == 0 and st["running"] == 0


async def test_fix2_p3_instances_seen_only_30s_after_failure_stays_crashed():
    fake = FakeRender()
    _quiet_events(fake)
    fake.events.insert(0, {"event": {"id": "evt-d0p3fail01", "timestamp": "2026-11-28T12:05:00Z",
                                     "serviceId": SID, "type": "server_failed", "details": {}}, "cursor": "c1"})
    drv = await resolved(fake)
    fake.clock._now = NOW + 30.0                                        # only 30 s after failure: too brief
    assert (await drv.state(SVC))["asleep"] == 0
    fake.clock._now = NOW + 1200.0
    fake.instances = []
    st = await drv.state(SVC)
    assert st["asleep"] == 0 and st["running"] == 0


async def test_fix2_p3_fresh_driver_with_no_memory_keeps_todays_answer():
    fake = FakeRender()
    _quiet_events(fake)
    fake.events.insert(0, {"event": {"id": "evt-d0p3fail01", "timestamp": "2026-11-28T12:05:00Z",
                                     "serviceId": SID, "type": "server_failed", "details": {}}, "cursor": "c1"})
    drv = await resolved(fake)
    fake.clock._now = NOW + 120.0
    await drv.state(SVC)
    fake.clock._now = NOW + 1320.0
    fake.instances = []
    st_warm = await drv.state(SVC)
    assert st_warm["asleep"] == 1 and st_warm["running"] == 1

    fresh = await resolved(fake)
    st_fresh = await fresh.state(SVC)
    assert st_fresh["asleep"] == 0 and st_fresh["running"] == 0
