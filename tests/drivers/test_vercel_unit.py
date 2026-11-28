"""Unit tests for the Vercel driver: httpx.MockTransport and a fake clock, no network.

The fixtures hold the shapes of Vercel's answers (project, deployments), taken from one live run with the
ids replaced by test ids.
"""
from __future__ import annotations

import asyncio
import copy
import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from clockbot.drivers.base import DriverError, DriverRefused, DriverStep
from clockbot.drivers.vercel import VercelDriver
from clockbot.opsapi.jobs import Cancelled, CancelToken, StepFailed

FIX = Path(__file__).parent / "fixtures"
TOKEN = "vcp_" + "AbCdEfGhIj" + "KlMnOpQrSt" + "UvWxYz0123"          # test values, built in pieces
OTHER_SECRET = "vcp_" + "ZZZZ9999yy" + "yy8888xxxx" + "7777wwww66"
P, V1, V2 = "prj_TESTproject00000000000000", "dpl_TESTv1000000000000000000", "dpl_TESTv2000000000000000000"


def load(name):
    return json.loads((FIX / name).read_text(encoding="utf-8"))


class FakeClock:
    def __init__(self, on_sleep=None):
        self.t = 1_700_001_000.0
        self.slept = []
        self.on_sleep = on_sleep

    def now(self):
        return self.t

    async def sleep(self, s):
        self.slept.append(s)
        self.t += s
        if self.on_sleep:
            self.on_sleep(self)
        await asyncio.sleep(0)


class Api:
    """A fake Vercel: serves the fixtures, records every call, lets a test script the answers."""

    def __init__(self):
        self.project = load("vercel-project.json")
        self.deps = load("vercel-deployments.json")
        self.calls = []                 # (method, path, query dict)
        self.rollback_status = 201
        self.flip_after_polls = 0       # the project reads as rolled back once POST was seen and N more GETs passed
        self.posted = False
        self.polls_since_post = 0
        self.script = []                # (predicate, response) tried first, popped when used
        self.team_list_status = 200

    def handler(self, request: httpx.Request) -> httpx.Response:
        path, q = request.url.path, dict(request.url.params)
        self.calls.append((request.method, path, q))
        assert request.headers["authorization"] == f"Bearer {TOKEN}"
        for i, (pred, resp) in enumerate(self.script):
            if pred(request):
                self.script.pop(i)
                return resp(request) if callable(resp) else resp
        if request.method == "GET" and path.startswith("/v9/projects/"):
            ref = path.rsplit("/", 1)[1]
            if ref not in ("web", P):
                return httpx.Response(404, json={"error": {"code": "not_found", "message": "nope"}})
            proj = copy.deepcopy(self.project)
            if self.posted:
                self.polls_since_post += 1
                if self.polls_since_post > self.flip_after_polls:
                    proj = load("vercel-project-rolled-back.json")
            return httpx.Response(200, json=proj)
        if request.method == "GET" and path == "/v7/deployments":
            return httpx.Response(200, json=self.deps)
        if request.method == "POST" and path == f"/v1/projects/{P}/rollback/{V1}":
            self.posted = self.rollback_status == 201
            return httpx.Response(self.rollback_status, json={})
        if request.method == "GET" and path == "/v10/projects":
            if self.team_list_status == 200:
                return httpx.Response(200, json={"projects": [{"name": "web"}]})
            return httpx.Response(self.team_list_status, json={"error": {"code": "forbidden", "message": "no"}})
        return httpx.Response(500, json={"error": {"code": "unscripted", "message": "unscripted call"}})


def make(api=None, clock=None, token=TOKEN, team=None):
    api = api or Api()
    http = httpx.AsyncClient(transport=httpx.MockTransport(api.handler))
    clock = clock or FakeClock()
    return VercelDriver(token=token, team_id=team, http=http, clock=clock), api, clock


SVC = SimpleNamespace(platform=SimpleNamespace(kind="vercel", project="web"))
ACTION = SimpleNamespace(targets=["web"])


async def declared(drv):
    await drv.resolve(SVC)


# ---- resolve ---------------------------------------------------------------------------------------

async def test_resolve_one():
    drv, api, _ = make()
    assert await drv.resolve(SVC) == "web"
    assert api.calls[0][:2] == ("GET", "/v9/projects/web")


async def test_resolve_by_id_returns_the_name():
    drv, _, _ = make()
    assert await drv.resolve(SimpleNamespace(platform=SimpleNamespace(kind="vercel", project=P))) == "web"


async def test_resolve_none():
    drv, _, _ = make()
    with pytest.raises(DriverError, match=r"0 found"):
        await drv.resolve(SimpleNamespace(platform=SimpleNamespace(kind="vercel", project="ghost")))


async def test_resolve_refuses_an_answer_that_is_not_the_project_named():
    api = Api()
    api.project["name"] = "someone-else"
    api.project["id"] = "prj_other"
    drv, _, _ = make(api)
    with pytest.raises(DriverError, match="not 'web'"):
        await drv.resolve(SVC)


async def test_resolve_refuses_a_service_on_another_platform():
    drv, api, _ = make()
    with pytest.raises(DriverError, match="not vercel"):
        await drv.resolve(SimpleNamespace(platform=SimpleNamespace(kind="docker", project="web")))
    assert api.calls == []


# ---- state -----------------------------------------------------------------------------------------

async def test_state_every_key():
    drv, _, _ = make()
    st = await drv.state(SVC)
    assert st == {"running": 1, "release_id": V2, "release_at": 1_700_000_600.0, "last_change_at": 1_700_000_600.0,
                  "previous_release_id": V1, "previous_release_pinned": 1, "previous_release_available": 1,
                  "previous_release_live_s": 600.0}
    for absent in ("starts_10m", "oom", "memory_ratio"):
        assert absent not in st


async def test_state_after_a_rollback_uses_the_rollback_time_and_has_no_previous():
    api = Api()
    api.project = load("vercel-project-rolled-back.json")
    drv, _, _ = make(api)
    st = await drv.state(SVC)
    assert st["release_id"] == V1 and st["release_at"] == 1_700_001_500.0
    for k in ("previous_release_id", "previous_release_pinned", "previous_release_available",
              "previous_release_live_s"):
        assert k not in st


async def test_state_leaves_out_keys_the_platform_does_not_report():
    api = Api()
    for d in api.deps["deployments"]:
        d.pop("isRollbackCandidate")
    drv, _, _ = make(api)
    st = await drv.state(SVC)
    assert "previous_release_available" not in st and st["previous_release_id"] == V1


async def test_state_previous_not_eligible_reads_zero():
    api = Api()
    api.deps["deployments"][1]["isRollbackCandidate"] = False
    drv, _, _ = make(api)
    assert (await drv.state(SVC))["previous_release_available"] == 0


async def test_state_no_production_deployment_gives_no_readings():
    api = Api()
    api.project["targets"] = {}
    drv, _, _ = make(api)
    assert await drv.state(SVC) == {}


async def test_state_current_deployment_not_ready_is_not_running():
    api = Api()
    api.project["targets"]["production"]["readyState"] = "ERROR"
    drv, _, _ = make(api)
    assert (await drv.state(SVC))["running"] == 0


async def test_state_single_deployment_has_no_previous():
    api = Api()
    api.deps["deployments"] = api.deps["deployments"][:1]
    drv, _, _ = make(api)
    st = await drv.state(SVC)
    assert "previous_release_id" not in st and st["release_id"] == V2


async def test_state_ignores_deployments_that_are_not_ready_production():
    api = Api()
    api.deps["deployments"].insert(1, {**api.deps["deployments"][0], "uid": "dpl_preview", "target": None,
                                       "created": 1_700_000_300_000})
    api.deps["deployments"].insert(1, {**api.deps["deployments"][0], "uid": "dpl_broken", "state": "ERROR",
                                       "readyState": "ERROR", "created": 1_700_000_400_000})
    drv, _, _ = make(api)
    assert (await drv.state(SVC))["previous_release_id"] == V1


async def test_team_id_is_sent_when_given():
    drv, api, _ = make(team="team_TEST")
    await drv.resolve(SVC)
    assert api.calls[0][2]["teamId"] == "team_TEST"


async def test_missing_token_fails_before_any_call():
    drv, api, _ = make(token="")
    drv._token = ""
    with pytest.raises(DriverError, match="VERCEL_TOKEN is not set"):
        await drv.resolve(SVC)
    assert api.calls == []


async def test_token_is_read_from_env_once(monkeypatch):
    monkeypatch.setenv("VERCEL_TOKEN", TOKEN)
    monkeypatch.setenv("VERCEL_TEAM_ID", "team_TEST")
    api = Api()
    drv = VercelDriver(http=httpx.AsyncClient(transport=httpx.MockTransport(api.handler)), clock=FakeClock())
    monkeypatch.setenv("VERCEL_TOKEN", "changed")
    await drv.resolve(SVC)                           # the handler asserts the first token is still the one sent
    assert api.calls[0][2]["teamId"] == "team_TEST"


# ---- refusals --------------------------------------------------------------------------------------

@pytest.mark.parametrize("verb,word", [("restart", "rollback"), ("scale", "scales"), ("compress_logs", "log")])
async def test_other_verbs_are_refused_with_the_way_out(verb, word):
    drv, api, _ = make()
    await declared(drv)
    api.calls.clear()
    with pytest.raises(DriverRefused, match=word):
        drv.steps(verb, "web", {})
    assert api.calls == []


async def test_unknown_verb_is_refused():
    drv, _, _ = make()
    with pytest.raises(DriverRefused):
        drv.steps("delete_everything", "web", {})


async def test_undeclared_target_is_refused_before_any_call():
    # known-bad 1: acting on a project the setup file does not declare
    drv, api, _ = make()
    await declared(drv)
    api.calls.clear()
    with pytest.raises(DriverRefused, match="not one this setup file declares"):
        drv.steps("rollback", "somebody-elses-project", {"previous_release_id": V1})
    assert api.calls == []


async def test_rollback_needs_the_previous_release_id():
    drv, _, _ = make()
    await declared(drv)
    with pytest.raises(DriverRefused, match="previous_release_id"):
        drv.steps("rollback", "web", {})


# ---- rollback steps --------------------------------------------------------------------------------

async def run_all(steps, token=None):
    token = token or CancelToken()
    out = []
    for s in steps:
        out.append(await s.fn(token))
    return out


async def test_rollback_happy_path_names_method_and_path_and_waits_for_the_flip():
    drv, api, clock = make()
    api.flip_after_polls = 2
    await declared(drv)
    api.calls.clear()
    steps = drv.steps("rollback", "web", {"previous_release_id": V1})
    assert all(isinstance(s, DriverStep) and s.longest_wait_s > 0 for s in steps)
    assert [s.name for s in steps] == ["recheck_previous_release", "request_rollback", "wait_previous_is_current"]
    res = await run_all(steps)
    assert res[1]["http"] == [f"POST /v1/projects/{P}/rollback/{V1}"] and res[1]["status"] == 201
    assert "auto-assignment" in res[1]["note"]
    assert res[2]["now_current"] == V1 and res[2]["polls"] == 3
    posts = [c for c in api.calls if c[0] == "POST"]
    assert len(posts) == 1
    blob = json.dumps(res)
    assert TOKEN not in blob and "teamId" not in blob and "?" not in blob


async def test_rollback_refuses_when_the_previous_release_changed_after_the_check():
    # known-bad 3: the checks saw V1 as previous; the platform now reports another one
    api = Api()
    api.deps["deployments"].append({**api.deps["deployments"][1], "uid": "dpl_OLDER", "created": 1_699_999_000_000})
    api.deps["deployments"][1]["uid"] = "dpl_NEWPREVIOUS"
    drv, _, _ = make(api)
    await declared(drv)
    api.calls.clear()
    steps = drv.steps("rollback", "web", {"previous_release_id": V1})
    with pytest.raises(StepFailed, match="changed since the checks"):
        await steps[0].fn(CancelToken())
    assert not [c for c in api.calls if c[0] == "POST"]


async def test_rollback_refuses_when_the_current_release_changed():
    drv, api, _ = make()
    await declared(drv)
    steps = drv.steps("rollback", "web", {"previous_release_id": V1, "release_id": "dpl_something_else"})
    with pytest.raises(StepFailed, match="current production deployment changed"):
        await steps[0].fn(CancelToken())


async def test_rollback_refuses_when_the_previous_is_not_eligible():
    api = Api()
    api.deps["deployments"][1]["isRollbackCandidate"] = False
    drv, _, _ = make(api)
    await declared(drv)
    steps = drv.steps("rollback", "web", {"previous_release_id": V1})
    with pytest.raises(StepFailed, match="eligible"):
        await steps[0].fn(CancelToken())


async def test_rollback_409_names_the_running_job():
    drv, api, _ = make()
    api.rollback_status = 409
    await declared(drv)
    steps = drv.steps("rollback", "web", {"previous_release_id": V1})
    await steps[0].fn(CancelToken())
    with pytest.raises(StepFailed, match="409"):
        await steps[1].fn(CancelToken())


async def test_request_step_without_the_recheck_does_not_post():
    drv, api, _ = make()
    await declared(drv)
    api.calls.clear()
    steps = drv.steps("rollback", "web", {"previous_release_id": V1})
    with pytest.raises(StepFailed):
        await steps[1].fn(CancelToken())
    assert api.calls == []


async def test_kill_between_steps_stops_before_the_post():
    drv, api, _ = make()
    await declared(drv)
    steps = drv.steps("rollback", "web", {"previous_release_id": V1})
    tok = CancelToken()
    await steps[0].fn(tok)
    api.calls.clear()
    tok.cancel()
    with pytest.raises(Cancelled):
        await steps[1].fn(tok)
    assert api.calls == []


async def test_kill_during_the_wait_stops_within_a_second_of_fake_time():
    api = Api()
    api.flip_after_polls = 10_000                       # never flips
    tok = CancelToken()
    killed_at = {}

    def on_sleep(clock):
        if len(clock.slept) == 3 and "t" not in killed_at:
            killed_at["t"] = clock.t
            tok.cancel()

    clock = FakeClock(on_sleep)
    drv, _, _ = make(api, clock)
    await declared(drv)
    steps = drv.steps("rollback", "web", {"previous_release_id": V1})
    await steps[0].fn(tok)
    api.posted = True
    with pytest.raises(Cancelled):
        await steps[2].fn(tok)
    assert clock.t - killed_at["t"] <= 1.0
    assert max(clock.slept) <= 1.0                       # no sleep longer than a second: the token is checked each


async def test_the_wait_gives_up_after_120_seconds():
    api = Api()
    api.flip_after_polls = 10_000
    drv, _, clock = make(api)
    await declared(drv)
    api.posted = True
    steps = drv.steps("rollback", "web", {"previous_release_id": V1})
    start = clock.t
    with pytest.raises(StepFailed, match="120 s"):
        await steps[2].fn(CancelToken())
    assert 120 <= clock.t - start <= 122


async def test_the_wait_fails_when_vercel_reports_the_job_failed():
    api = Api()
    api.project["lastAliasRequest"] = {"fromDeploymentId": V2, "toDeploymentId": V1, "jobStatus": "failed",
                                       "requestedAt": 1, "type": "rollback"}
    drv, _, _ = make(api)
    await declared(drv)
    steps = drv.steps("rollback", "web", {"previous_release_id": V1})
    with pytest.raises(StepFailed, match="job failed"):
        await steps[2].fn(CancelToken())


async def test_the_wait_keeps_going_while_the_alias_job_is_in_progress():
    api = Api()
    rb = load("vercel-project-rolled-back.json")
    rb["lastAliasRequest"]["jobStatus"] = "in-progress"
    done = load("vercel-project-rolled-back.json")
    drv, _, _ = make(api)
    await declared(drv)
    api.script = [(is_project, httpx.Response(200, json=rb)), (is_project, httpx.Response(200, json=done))]
    steps = drv.steps("rollback", "web", {"previous_release_id": V1})
    out = await steps[2].fn(CancelToken())
    assert out["polls"] == 2


# ---- retries ---------------------------------------------------------------------------------------

def is_project(r):
    return r.url.path.startswith("/v9/projects/")


async def test_429_then_success_waits_the_time_asked():
    api = Api()
    clock = FakeClock()
    api.script = [(is_project, httpx.Response(429, headers={"x-ratelimit-reset": str(int(clock.t) + 4)}, json={}))]
    drv, _, _ = make(api, clock)
    assert await drv.resolve(SVC) == "web"
    assert 3.0 <= sum(clock.slept) <= 5.0
    assert len(api.calls) == 2


async def test_429_wait_is_capped_at_30_seconds():
    api = Api()
    clock = FakeClock()
    api.script = [(is_project, httpx.Response(429, headers={"x-ratelimit-reset": str(int(clock.t) + 9000)}))]
    drv, _, _ = make(api, clock)
    await drv.resolve(SVC)
    assert sum(clock.slept) == pytest.approx(30.0)


async def test_429_twice_fails_with_the_status_and_no_third_call():
    api = Api()
    api.script = [(is_project, httpx.Response(429)), (is_project, httpx.Response(429))]
    drv, _, _ = make(api)
    with pytest.raises(DriverError, match="429 twice"):
        await drv.resolve(SVC)
    assert len(api.calls) == 2


async def test_5xx_is_retried_once_then_succeeds():
    api = Api()
    api.script = [(is_project, httpx.Response(503, headers={"retry-after": "2"}))]
    drv, _, clock = make(api)
    assert await drv.resolve(SVC) == "web"
    assert sum(clock.slept) == pytest.approx(2.0)


async def test_5xx_twice_fails_with_the_status():
    api = Api()
    api.script = [(is_project, httpx.Response(502)), (is_project, httpx.Response(500))]
    drv, _, _ = make(api)
    with pytest.raises(DriverError, match="500 twice"):
        await drv.resolve(SVC)
    assert len(api.calls) == 2


async def test_a_kill_during_the_retry_wait_is_seen():
    api = Api()
    clock = FakeClock()
    api.script = [(is_project, httpx.Response(429, headers={"x-ratelimit-reset": str(int(clock.t) + 20)}))]
    tok = CancelToken()
    clock.on_sleep = lambda c: tok.cancel() if len(c.slept) == 2 else None
    drv, _, _ = make(api, clock)
    with pytest.raises(Cancelled):
        await drv._project("web", tok)
    assert sum(clock.slept) <= 2.0


# ---- secrets ---------------------------------------------------------------------------------------

async def test_a_token_in_a_response_body_is_never_echoed():
    # known-bad 2: the platform's text (and our own token) must not reach a reason
    api = Api()
    body = {"error": {"code": f"bad_{OTHER_SECRET}", "message": f"token {TOKEN} and {OTHER_SECRET} rejected"}}
    api.script = [(is_project, httpx.Response(400, json=body))]
    drv, _, _ = make(api)
    with pytest.raises(DriverError) as ei:
        await drv.resolve(SVC)
    msg = str(ei.value)
    assert TOKEN not in msg and OTHER_SECRET not in msg and "rejected" not in msg
    assert "400" in msg


async def test_a_token_in_an_error_code_is_scrubbed_in_step_failures():
    api = Api()
    drv, _, _ = make(api)
    await declared(drv)
    steps = drv.steps("rollback", "web", {"previous_release_id": V1})
    await steps[0].fn(CancelToken())
    api.script = [(lambda r: r.method == "POST", httpx.Response(
        422, json={"error": {"code": "x", "message": f"{TOKEN}"}}))]
    with pytest.raises(StepFailed) as ei:
        await steps[1].fn(CancelToken())
    assert TOKEN not in str(ei.value)


async def test_a_network_error_does_not_leak_the_token():
    def boom(request):
        raise httpx.ConnectError(f"cannot reach host with {TOKEN}")
    drv = VercelDriver(token=TOKEN, http=httpx.AsyncClient(transport=httpx.MockTransport(boom)), clock=FakeClock())
    with pytest.raises(DriverError) as ei:
        await drv.resolve(SVC)
    assert TOKEN not in str(ei.value) and "ConnectError" in str(ei.value)


# ---- check -----------------------------------------------------------------------------------------

def by_name(checks):
    return {c.name: c for c in checks}


async def test_check_scoped_token_is_met():
    drv, api, _ = make()
    api.team_list_status = 403
    cs = by_name(await drv.check(ACTION, {"web": SVC}))
    assert {c.state for c in cs.values()} == {"met"}
    assert set(cs) == {"vercel.project:web", "vercel.read_deployments:web", "vercel.forbidden_call_refused"}
    assert all(m == "GET" for m, _, _ in api.calls)


async def test_check_reports_a_platform_that_allows_the_forbidden_call_as_failed():
    drv, api, _ = make()
    api.team_list_status = 200
    cs = by_name(await drv.check(ACTION, {"web": SVC}))
    bad = cs["vercel.forbidden_call_refused"]
    assert bad.state == "not_met" and "every project of the team" in bad.detail
    assert cs["vercel.project:web"].state == "met"


async def test_check_forbidden_call_unreadable_is_not_checked_not_a_pass():
    drv, api, _ = make()
    api.team_list_status = 418
    cs = by_name(await drv.check(ACTION, {"web": SVC}))
    assert cs["vercel.forbidden_call_refused"].state == "not_checked"


async def test_check_missing_project_is_not_met_and_skips_the_rest():
    drv, api, _ = make()
    ghost = SimpleNamespace(platform=SimpleNamespace(kind="vercel", project="ghost"))
    cs = await drv.check(SimpleNamespace(targets=["g"]), {"g": ghost})
    assert cs[0].state == "not_met" and "0 found" in cs[0].detail
    assert not [n for n in by_name(cs) if n.startswith("vercel.read_deployments")]


async def test_check_deployments_unreadable_is_not_met():
    drv, api, _ = make()
    api.script = [(lambda r: r.url.path == "/v7/deployments", httpx.Response(403, json={"error": {"code": "forbidden"}}))]
    cs = by_name(await drv.check(ACTION, {"web": SVC}))
    assert cs["vercel.read_deployments:web"].state == "not_met"


async def test_check_with_no_vercel_service_is_not_checked():
    drv, api, _ = make()
    other = SimpleNamespace(platform=SimpleNamespace(kind="docker", project="web"))
    cs = await drv.check(ACTION, {"web": other})
    assert [c.state for c in cs] == ["not_checked"] and api.calls == []
