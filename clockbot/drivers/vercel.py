"""The Vercel driver (contract section 6): readings and steps for a service whose platform is vercel{project}.

It supplies TRUSTED readings and rollback steps and never decides. Every Vercel API fact used here comes
from Vercel's own docs or its published OpenAPI document; the URLs and quotes are in the lane's return note.

Facts the code leans on (each marked VERIFIED in the return note unless a comment here says unverified):
  GET    /v9/projects/{idOrName}            the project; `targets.production` is the current production
                                            deployment; `?rollbackInfo=true` adds `lastAliasRequest`.
  GET    /v7/deployments                    deployments of a project (`projectId`, `target`, `state`, `limit`).
  POST   /v1/projects/{projectId}/rollback/{deploymentId}   instant rollback, answers 201.
  Team and project scoped tokens exist; a project scoped token is denied every other project and every
  team level resource, a team token is not.
  Rate limit headers: X-RateLimit-Limit, -Remaining, -Reset. UNVERIFIED: that Reset is epoch seconds
  (read from a search summary of the docs page) and that a 429 carries Retry-After; both are tried, in
  that order, and a missing value means a 1 second wait.
"""
from __future__ import annotations

import asyncio
import os
import re

import httpx

from clockbot.opsapi.jobs import CancelToken, StepFailed

from .base import Check, DriverError, DriverRefused, DriverStep, SystemClock

API = "https://api.vercel.com"
TOKEN_ENV = "VERCEL_TOKEN"
TEAM_ENV = "VERCEL_TEAM_ID"

HTTP_TIMEOUT_S = 10.0          # one call's own timeout
CANCEL_POLL_S = 0.2            # while a call is out, the cancel token is looked at this often
STEP_WAIT_S = 1.0              # each step's longest_wait_s: a kill is seen within this (measured live)
RETRY_CAP_S = 30.0             # the most a 429 or 5xx may ask us to wait before the one retry
WAIT_LIMIT_S = 120.0           # rollback: how long to wait for the previous deployment to be current and READY
POLL_S = 1.0                   # the wait loop checks the cancel token at least this often
LIST_LIMIT = 50
ERR_CAP = 2000

_CODE_RE = re.compile(r"^[a-z0-9_\-]{1,40}$")
_SECRETISH = re.compile(r"(vc[a-z]_[A-Za-z0-9]{6,}|[A-Za-z0-9+/=_\-]{32,})")
_ID_RE = re.compile(r"^[A-Za-z0-9_.\-]{1,100}$")

PINNED_QUOTE = "a new unique URL and a new immutable Deployment"   # Vercel changelog, see the return note
STOP_AUTO_ASSIGN = ("Vercel turns off auto-assignment of production domains after a rollback: new pushes "
                    "will not go live until a person promotes a deployment (docs: Undo a rollback)")


def _scrub(text: str, secret: str | None = None) -> str:
    out = str(text)
    if secret:
        out = out.replace(secret, "<token>")
    out = _SECRETISH.sub("<redacted>", out)
    return out[:ERR_CAP]


class _Resp:
    def __init__(self, status: int, data, headers):
        self.status = status
        self.data = data if isinstance(data, dict) else {}
        self.headers = headers

    def code(self) -> str:
        err = self.data.get("error")
        code = err.get("code") if isinstance(err, dict) else None
        return code if isinstance(code, str) and _CODE_RE.match(code) else ""


class VercelDriver:
    kind = "vercel"

    def __init__(self, token: str | None = None, team_id: str | None = None, http=None, clock=None):
        # credentials are read once, here; the value never leaves this object
        self._token = token if token is not None else os.environ.get(TOKEN_ENV, "")
        self._team = team_id if team_id is not None else (os.environ.get(TEAM_ENV) or None)
        self._http = http
        self._own_http = http is None
        self._clock = clock or SystemClock()
        self._declared: set[str] = set()

    # ---- plumbing ------------------------------------------------------------------------------

    def _client(self):
        if self._http is None:
            self._http = httpx.AsyncClient(timeout=HTTP_TIMEOUT_S)
        return self._http

    async def aclose(self) -> None:
        if self._own_http and self._http is not None:
            await self._http.aclose()
            self._http = None

    def _fail(self, msg: str) -> DriverError:
        return DriverError(_scrub(msg, self._token))

    async def _sleep(self, seconds: float, token: CancelToken | None) -> None:
        left = max(0.0, seconds)
        while left > 0:
            step = min(POLL_S, left)
            if token is not None and isinstance(self._clock, SystemClock):
                await token.sleep(step)                 # wakes the moment a kill arrives
            else:
                await self._clock.sleep(step)
                if token is not None:
                    token.check()
            left -= step

    async def _send(self, method, url, q, body, headers, token: CancelToken | None):
        """One HTTP request; with a cancel token it is dropped within CANCEL_POLL_S of a kill."""
        coro = self._client().request(method, url, params=q, json=body, headers=headers, timeout=HTTP_TIMEOUT_S)
        if token is None:
            return await coro
        task = asyncio.ensure_future(coro)
        try:
            while True:
                done, _ = await asyncio.wait({task}, timeout=CANCEL_POLL_S)
                if done:
                    return task.result()
                token.check()
        finally:
            if not task.done():
                task.cancel()

    def _retry_wait(self, resp: httpx.Response) -> float:
        reset = resp.headers.get("x-ratelimit-reset")
        after = resp.headers.get("retry-after")
        wait = None
        for raw, is_epoch in ((reset, True), (after, False)):
            if raw is None:
                continue
            try:
                val = float(raw)
            except ValueError:
                continue
            wait = (val - self._clock.now()) if is_epoch else val
            break
        if wait is None:
            wait = 1.0
        return min(max(wait, 0.0), RETRY_CAP_S)

    async def _call(self, method: str, path: str, params: dict | None = None, body: dict | None = None,
                    token: CancelToken | None = None) -> _Resp:
        """One API call. 429 and 5xx are retried once after the time they ask for (cap 30 s), then fail."""
        if not self._token:
            raise DriverError(f"{TOKEN_ENV} is not set, so no Vercel call can be made")
        q = dict(params or {})
        if self._team:
            q["teamId"] = self._team
        headers = {"Authorization": f"Bearer {self._token}"}
        label = f"{method} {path}"
        for attempt in (1, 2):
            if token is not None:
                token.check()
            try:
                r = await self._send(method, API + path, q, body, headers, token)
            except httpx.HTTPError as exc:
                raise self._fail(f"{label} failed: {type(exc).__name__}") from None
            if r.status_code == 429 or r.status_code >= 500:
                if attempt == 1:
                    await self._sleep(self._retry_wait(r), token)
                    continue
                raise self._fail(f"{label} answered {r.status_code} twice")
            try:
                data = r.json() if r.content else {}
            except ValueError:
                data = {}
            return _Resp(r.status_code, data, r.headers)
        raise self._fail(f"{label} failed")  # unreachable

    def _unexpected(self, label: str, r: _Resp) -> DriverError:
        code = r.code()
        return self._fail(f"{label} answered {r.status}" + (f" ({code})" if code else ""))

    # ---- which project -------------------------------------------------------------------------

    @staticmethod
    def _project_ref(service) -> str:
        if isinstance(service, str):
            name = service
        else:
            plat = service.get("platform") if isinstance(service, dict) else getattr(service, "platform", None)
            if plat is None:
                raise DriverError("this service has no platform block, so the Vercel project is unknown")
            kind = plat.get("kind") if isinstance(plat, dict) else getattr(plat, "kind", None)
            name = plat.get("project") if isinstance(plat, dict) else getattr(plat, "project", None)
            if kind != "vercel":
                raise DriverError(f"this service is on platform {kind!r}, not vercel")
        if not isinstance(name, str) or not _ID_RE.match(name):
            raise DriverError("the Vercel project name is missing or not id-shaped")
        return name

    async def _project(self, ref: str, token: CancelToken | None = None) -> dict:
        path = f"/v9/projects/{ref}"
        r = await self._call("GET", path, {"rollbackInfo": "true"}, token=token)
        if r.status == 404:
            raise DriverError(f"no Vercel project {ref!r} in this token's team (0 found)")
        if r.status in (401, 403):
            raise DriverError(f"the token may not read project {ref!r} (status {r.status})")
        if r.status != 200:
            raise self._unexpected(f"GET {path}", r)
        d = r.data
        if ref not in (d.get("name"), d.get("id")) or not isinstance(d.get("id"), str):
            raise DriverError(f"Vercel answered with a project that is not {ref!r}; refusing to use it")
        return d

    async def resolve(self, service) -> str:
        ref = self._project_ref(service)
        proj = await self._project(ref)
        name = proj["name"]
        self._declared.update({ref, name, proj["id"]})
        return name

    # ---- readings ------------------------------------------------------------------------------

    async def _release(self, ref: str, token: CancelToken | None = None) -> tuple[dict, dict]:
        """Returns (readings, internals). internals carries ids the steps need; readings go to state()."""
        proj = await self._project(ref, token)
        pid = proj["id"]
        cur = (proj.get("targets") or {}).get("production") or {}
        out: dict = {}
        internals = {"project_id": pid, "project_name": proj["name"], "http": [f"GET /v9/projects/{ref}"]}
        cur_id = cur.get("id")
        if not isinstance(cur_id, str):
            return out, internals                      # nothing is in production: no reading to give
        state = cur.get("readyState")
        out["running"] = 1 if state == "READY" else 0
        out["release_id"] = cur_id
        # when it became current: the last promote or rollback request that finished for it, else its ready time
        last = proj.get("lastAliasRequest") or {}
        at = None
        if (isinstance(last, dict) and last.get("toDeploymentId") == cur_id
                and last.get("jobStatus") == "succeeded" and isinstance(last.get("requestedAt"), (int, float))):
            at = last["requestedAt"] / 1000.0
        else:
            for key in ("readyAt", "ready", "createdAt"):
                v = cur.get(key)
                if isinstance(v, (int, float)):
                    at = v / 1000.0
                    break
        if at is not None:
            out["release_at"] = at
            out["last_change_at"] = at
        r = await self._call("GET", "/v7/deployments",
                             {"projectId": pid, "target": "production", "state": "READY", "limit": LIST_LIMIT},
                             token=token)
        internals["http"].append("GET /v7/deployments")
        if r.status != 200:
            raise self._unexpected("GET /v7/deployments", r)
        rows = [d for d in (r.data.get("deployments") or []) if isinstance(d, dict) and isinstance(d.get("uid"), str)
                and d.get("target", "production") == "production"
                and d.get("state", d.get("readyState", "READY")) == "READY"]
        rows.sort(key=lambda d: d.get("created") or d.get("createdAt") or 0, reverse=True)
        ids = [d["uid"] for d in rows]
        if cur_id in ids and ids.index(cur_id) + 1 < len(ids):
            prev = rows[ids.index(cur_id) + 1]
            out["previous_release_id"] = prev["uid"]
            # "every deployment is immutable": see PINNED_QUOTE
            out["previous_release_pinned"] = 1
            # Docs: Hobby "can roll back to the previous deployment"; Pro and Enterprise "any eligible
            # deployment" = one "previously aliased to a production domain". The previous production
            # deployment is the immediate predecessor, so both plans allow it when it is eligible; the
            # list's own isRollbackCandidate says whether it is. A missing field leaves the reading out.
            cand = prev.get("isRollbackCandidate")
            if isinstance(cand, bool):
                out["previous_release_available"] = 1 if cand else 0
            pstart = prev.get("ready") or prev.get("created") or prev.get("createdAt")
            if at is not None and isinstance(pstart, (int, float)):
                out["previous_release_live_s"] = max(0.0, at - pstart / 1000.0)
        return out, internals

    async def state(self, service) -> dict:
        ref = self._project_ref(service)
        self._declared.add(ref)
        out, _ = await self._release(ref)
        return out

    # ---- steps ---------------------------------------------------------------------------------

    def steps(self, verb: str, target: str, params: dict | None = None) -> list[DriverStep]:
        if verb in ("restart", "scale", "compress_logs"):
            way = {
                "restart": "Vercel has no restart: a deployment is immutable and serverless. Redeploy from Git or "
                           "the dashboard, or use the rollback action to go back to the previous production deployment.",
                "scale": "Vercel scales a project on its own; there is no replica count to set. Use a declared "
                         "set_switch or run_action if a limit must change.",
                "compress_logs": "Vercel keeps no log files on a host Clockbot can reach; use its log drains or "
                                 "the dashboard.",
            }[verb]
            raise DriverRefused(f"the vercel driver does not do {verb}. {way}")
        if verb != "rollback":
            raise DriverRefused(f"the vercel driver has no step for {verb!r}; the only verb it does is rollback")
        if not isinstance(target, str) or target not in self._declared:
            raise DriverRefused("that Vercel project is not one this setup file declares; no call was made")
        prev_id = (params or {}).get("previous_release_id")
        if not isinstance(prev_id, str) or not _ID_RE.match(prev_id):
            raise DriverRefused("rollback needs the previous_release_id the checks were run against")
        expect_cur = (params or {}).get("release_id")
        shared: dict = {}

        async def recheck(token: CancelToken) -> dict:
            try:
                readings, inner = await self._release(target, token)
            except DriverError as exc:
                raise StepFailed(str(exc)) from None
            shared.update(inner)
            if readings.get("previous_release_id") != prev_id:
                raise StepFailed("the previous production deployment changed since the checks ran; "
                                 "refusing to roll back to something no check saw")
            if isinstance(expect_cur, str) and readings.get("release_id") != expect_cur:
                raise StepFailed("the current production deployment changed since the checks ran; refusing")
            if readings.get("previous_release_available") != 1:
                raise StepFailed("Vercel does not list the previous deployment as eligible for instant rollback")
            return {"http": inner["http"], "current": readings.get("release_id"), "previous": prev_id}

        async def request(token: CancelToken) -> dict:
            pid = shared.get("project_id")
            if not pid:
                raise StepFailed("the recheck step did not run")
            path = f"/v1/projects/{pid}/rollback/{prev_id}"
            try:
                r = await self._call("POST", path, {"description": "clockbot rollback"}, token=token)
            except DriverError as exc:
                raise StepFailed(str(exc)) from None
            if r.status == 409:
                raise StepFailed(f"POST {path} answered 409: another rollback or promotion is still running")
            if r.status != 201:
                raise StepFailed(str(self._unexpected(f"POST {path}", r)))
            return {"http": [f"POST {path}"], "status": r.status, "note": STOP_AUTO_ASSIGN}

        async def wait_live(token: CancelToken) -> dict:
            deadline = self._clock.now() + WAIT_LIMIT_S
            calls = 0
            while True:
                token.check()
                try:
                    proj = await self._project(target, token)
                except DriverError as exc:
                    raise StepFailed(str(exc)) from None
                calls += 1
                cur = (proj.get("targets") or {}).get("production") or {}
                last = proj.get("lastAliasRequest") or {}
                job = last.get("jobStatus") if isinstance(last, dict) and last.get("toDeploymentId") == prev_id else None
                if cur.get("id") == prev_id and cur.get("readyState") == "READY" and job not in ("pending", "in-progress"):
                    return {"http": [f"GET /v9/projects/{target}"], "polls": calls, "now_current": prev_id}
                if (isinstance(last, dict) and last.get("toDeploymentId") == prev_id
                        and last.get("jobStatus") == "failed"):
                    raise StepFailed("Vercel reports the rollback job failed")
                if self._clock.now() >= deadline:
                    raise StepFailed(f"the previous deployment was not current and READY after {int(WAIT_LIMIT_S)} s")
                await self._sleep(POLL_S, token)

        return [
            DriverStep("recheck_previous_release", recheck, STEP_WAIT_S),
            DriverStep("request_rollback", request, STEP_WAIT_S),
            DriverStep("wait_previous_is_current", wait_live, STEP_WAIT_S),
        ]

    # ---- check ---------------------------------------------------------------------------------

    async def check(self, action, services) -> list[Check]:
        targets = list(getattr(action, "targets", None) or (action.get("targets") if isinstance(action, dict) else []) or [])
        svcs = [(t, services[t]) for t in targets if t in services]
        refs = []
        for sid, svc in svcs:
            try:
                refs.append((sid, self._project_ref(svc)))
            except DriverError:
                continue                                   # a service on another platform: not ours to check
        if not refs:
            return [Check("vercel.target", "not_checked", "the action names no service on platform vercel",
                          source="vercel")]
        out: list[Check] = []
        for sid, ref in refs:
            try:
                name = await self.resolve(ref)
                out.append(Check(f"vercel.project:{sid}", "met", f"project {name} exists and is the one named",
                                 value=name, source="vercel GET /v9/projects"))
            except DriverError as exc:
                out.append(Check(f"vercel.project:{sid}", "not_met", str(exc), source="vercel GET /v9/projects"))
                continue
            try:
                r = await self._call("GET", "/v7/deployments", {"projectId": ref, "limit": 1})
                if r.status == 200:
                    out.append(Check(f"vercel.read_deployments:{sid}", "met",
                                     "the token can read the project's deployments", source="vercel GET /v7/deployments"))
                else:
                    out.append(Check(f"vercel.read_deployments:{sid}", "not_met",
                                     str(self._unexpected("GET /v7/deployments", r)), source="vercel GET /v7/deployments"))
            except DriverError as exc:
                out.append(Check(f"vercel.read_deployments:{sid}", "not_checked", str(exc),
                                 source="vercel GET /v7/deployments"))
        out.append(await self._forbidden_check())
        return out

    async def _forbidden_check(self) -> Check:
        """One call a project scoped token must be refused: listing the team's projects (a team level resource).

        Docs: "A project-scoped token denies any request to another project, to a user-level resource, or to
        a team-level resource." The platform's 403 is the proof. A 200 means the token is not project scoped.
        Only the status is read; the list itself is dropped unread.
        """
        name = "vercel.forbidden_call_refused"
        src = "vercel GET /v10/projects"
        try:
            r = await self._call("GET", "/v10/projects", {"limit": 1})
        except DriverError as exc:
            return Check(name, "not_checked", str(exc), source=src)
        if r.status in (401, 403):
            return Check(name, "met", f"Vercel itself refused a team level call (status {r.status}): the token is "
                         "limited to the project", value=r.status, threshold="refused", source=src)
        if r.status == 200:
            return Check(name, "not_met",
                         "this token can act on every project of the team: it listed the team's projects. Vercel "
                         "supports a project scoped token (docs: \"Limited to a single project within a team\"); "
                         "create one and set it as the token", value=r.status, threshold="refused", source=src)
        return Check(name, "not_checked", str(self._unexpected("GET /v10/projects", r)), source=src)
