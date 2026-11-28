"""The Vercel driver (contract section 6): readings and steps for a service whose platform is vercel{project}.

It supplies TRUSTED readings and rollback steps and never decides. Every Vercel API fact used here comes
from Vercel's own docs or its published OpenAPI document; the URLs and quotes are in the lane's return note.

Facts the code leans on (each marked VERIFIED in the return note unless a comment here says unverified):
  GET    /v9/projects/{idOrName}            the project; `targets.production` is the current production
                                            deployment; `?rollbackInfo=true` adds `lastAliasRequest`.
  GET    /v7/deployments                    deployments of a project (`projectId`, `target`, `state`, `limit`).
  POST   /v1/projects/{projectId}/rollback/{deploymentId}   instant rollback, answers 201.
  GET    /v10/projects                      the team's projects (a team level resource).
  Team and project scoped tokens exist; a project scoped token is denied every other project and every
  team level resource, a team token is not. UNVERIFIED live: what a project scoped token gets from the
  project listing (the docs show "Listing projects with a scoped access token"); see _forbidden_check.
  Rate limits: the 429 body carries error.limit.reset in epoch seconds (VERIFIED, docs REST errors page).
  UNVERIFIED: the unit of the X-RateLimit-Reset header and whether a 429 carries Retry-After; both are
  read only after the body field, and an odd value means a fixed 5 second backoff.

Everything the platform answers is checked before it is used: a project id must be prj_ plus letters and
digits, a deployment id dpl_ plus letters and digits, a project name must be name-shaped. Anything else
is refused with no text from the answer, so an answer can never steer a URL path or reach a log line.
"""
from __future__ import annotations

import asyncio
import math
import os
import re
import time
from urllib.parse import quote

import httpx

from clockbot.opsapi.jobs import Cancelled, CancelToken, StepFailed

from .base import Check, DriverError, DriverRefused, DriverStep, SystemClock

API = "https://api.vercel.com"
TOKEN_ENV = "VERCEL_TOKEN"
TEAM_ENV = "VERCEL_TEAM_ID"

HTTP_TIMEOUT_S = 10.0          # httpx's per-phase timeout
HTTP_TOTAL_S = 15.0            # one call, all phases together (httpx's own timeout is per phase)
CANCEL_POLL_S = 0.2            # while a call is out, the cancel token is looked at this often
STEP_WAIT_S = 1.0              # each step's longest_wait_s: a kill drops the request within the poll slice
RETRY_CAP_S = 30.0             # the most a 429 or 5xx may ask us to wait before the one retry
ODD_BACKOFF_S = 5.0            # the wait when a rate limit header holds nothing usable (nan, negative, a date)
NO_HINT_BACKOFF_S = 1.0        # the wait when the answer gives no hint at all
RECHECK_LIMIT_S = 60.0         # total limit of each step, named in its result
REQUEST_LIMIT_S = 45.0
WAIT_LIMIT_S = 120.0           # rollback: how long to wait for the previous deployment to be current and READY
POLL_S = 1.0                   # the wait loop checks the cancel token at least this often
LIST_LIMIT = 50
ERR_CAP = 2000

_CODE_RE = re.compile(r"^[a-z0-9_\-]{1,40}$")
_SECRETISH = re.compile(r"(vc[a-z]_[A-Za-z0-9]{6,}|[A-Za-z0-9+/=_\-]{32,})")
_PRJ_ID_RE = re.compile(r"^prj_[A-Za-z0-9]{1,64}$")          # DERIVED from live shapes; widen only with a doc quote
_DPL_ID_RE = re.compile(r"^dpl_[A-Za-z0-9]{1,64}$")
_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.\-]{0,99}$")


def _is_name(s) -> bool:
    return isinstance(s, str) and bool(_NAME_RE.match(s)) and ".." not in s


# Instant rollback docs: "After a rollback, Vercel turns off auto-assignment of production domains."
STOP_AUTO_ASSIGN = ("Vercel turns off auto-assignment of production domains after a rollback: new pushes "
                    "will not go live until a person promotes a deployment (docs: Undo a rollback)")
MAY_STILL = ("the rollback may still take effect; if it does, Vercel stops auto-assigning production domains "
             "until a person promotes a deployment")


def _seg(part: str) -> str:
    """One URL path segment, with nothing left unescaped."""
    return quote(part, safe="")


def _scrub(text: str, secret: str | None = None) -> str:
    out = str(text)
    if secret:
        out = out.replace(secret, "<token>")
    out = _SECRETISH.sub("<redacted>", out)
    return out[:ERR_CAP]


class _BadAnswer(DriverError):
    """The platform answered in a shape this driver will not use. The message holds no text from the answer."""


class _Resp:
    def __init__(self, status: int, data, headers, attempts: int = 1):
        self.status = status
        self.data = data if isinstance(data, dict) else {}
        self.headers = headers
        self.attempts = attempts

    def code(self) -> str:
        err = self.data.get("error")
        code = err.get("code") if isinstance(err, dict) else None
        return code if isinstance(code, str) and _CODE_RE.match(code) else ""

    def bad_token(self) -> bool:
        err = self.data.get("error")
        return any(isinstance(src, dict) and (src.get("invalidToken") is True or src.get("missingToken") is True)
                   for src in (err, self.data))


class VercelDriver:
    kind = "vercel"

    def __init__(self, token: str | None = None, team_id: str | None = None, http=None, clock=None):
        # credentials are read once, here; the value never leaves this object
        self._token = token if token is not None else os.environ.get(TOKEN_ENV, "")
        self._team = team_id if team_id is not None else (os.environ.get(TEAM_ENV) or None)
        self._http = http
        self._own_http = http is None
        self._clock = clock or SystemClock()
        self._declared: set[str] = set()       # filled by resolve() only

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

    def _left(self, deadline: float | None) -> float | None:
        return None if deadline is None else deadline - self._clock.now()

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

    async def _send(self, method, url, q, body, headers, token: CancelToken | None, total: float):
        """One HTTP request. It is dropped within CANCEL_POLL_S of a kill and after `total` seconds in all."""
        task = asyncio.ensure_future(self._client().request(
            method, url, params=q, json=body, headers=headers, timeout=min(HTTP_TIMEOUT_S, total)))
        end = time.monotonic() + total
        try:
            while True:
                done, _ = await asyncio.wait({task}, timeout=CANCEL_POLL_S)
                if done:
                    return task.result()
                if token is not None:
                    token.check()
                if time.monotonic() >= end:
                    raise httpx.ReadTimeout("the whole call took longer than its limit")
        finally:
            if not task.done():
                task.cancel()

    def _retry_wait(self, resp: httpx.Response) -> float:
        """Seconds to wait before the one retry: what the answer asks, bounded to 0..30; odd values mean 5."""
        now = self._clock.now()
        try:
            body_reset = resp.json()["error"]["limit"]["reset"]       # epoch seconds, VERIFIED (REST errors page)
        except (ValueError, KeyError, TypeError):
            body_reset = None
        for raw, kind in ((body_reset, "reset"), (resp.headers.get("x-ratelimit-reset"), "reset"),
                          (resp.headers.get("retry-after"), "after")):
            if raw is None:
                continue
            try:
                val = float(raw)
            except (TypeError, ValueError):
                return ODD_BACKOFF_S
            if not math.isfinite(val) or val < 0:
                return ODD_BACKOFF_S
            wait = (val - now if val >= 1e9 else val) if kind == "reset" else val
            return min(max(wait, 0.0), RETRY_CAP_S)
        return NO_HINT_BACKOFF_S

    async def _call(self, method: str, path: str, params: dict | None = None, body: dict | None = None,
                    token: CancelToken | None = None, deadline: float | None = None, on_send=None) -> _Resp:
        """One API call. 429 and 5xx are retried once after the time they ask for (cap 30 s), then fail.

        `deadline` is the step's own end (clock time): no call or retry wait runs past it. `on_send` is called
        just before each request leaves, so a caller knows a mutation may have landed."""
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
            left = self._left(deadline)
            if left is not None and left <= 0:
                raise self._fail(f"{label} not sent: the step limit was reached")
            total = HTTP_TOTAL_S if left is None else min(HTTP_TOTAL_S, left)
            if on_send:
                on_send()
            try:
                r = await self._send(method, API + path, q, body, headers, token, total)
            except httpx.HTTPError as exc:
                raise self._fail(f"{label} failed: {type(exc).__name__}") from None
            if r.status_code == 429 or r.status_code >= 500:
                if attempt == 1:
                    wait = self._retry_wait(r)
                    left = self._left(deadline)
                    if left is not None and wait > left:
                        raise self._fail(f"{label} answered {r.status_code} and asked for a wait past the step limit")
                    await self._sleep(wait, token)
                    continue
                raise self._fail(f"{label} answered {r.status_code} twice")
            try:
                data = r.json() if r.content else {}
            except ValueError:
                data = {}
            return _Resp(r.status_code, data, r.headers, attempt)
        raise self._fail(f"{label} failed")  # unreachable

    def _unexpected(self, label: str, r: _Resp) -> DriverError:
        code = r.code()
        return self._fail(f"{label} answered {r.status}" + (f" ({code})" if code else ""))

    # ---- which project -------------------------------------------------------------------------

    @staticmethod
    def _project_ref(service) -> str:
        """The project the setup file names for this service. Only the profile's Service object is taken."""
        if service is None or isinstance(service, (str, bytes, dict, list, tuple)):
            raise TypeError("the vercel driver takes the profile's Service object, not a string or a dict")
        plat = getattr(service, "platform", None)
        if plat is None:
            raise DriverError("this service has no platform block, so the Vercel project is unknown")
        kind = getattr(plat, "kind", None)
        name = getattr(plat, "project", None)
        if kind != "vercel":
            raise DriverError("this service is on a platform that is not vercel")
        if not _is_name(name):
            raise DriverError("the Vercel project name in the setup file is missing or not name-shaped")
        return name

    async def _project(self, ref: str, token: CancelToken | None = None, deadline: float | None = None) -> dict:
        path = "/v9/projects/" + _seg(ref)
        r = await self._call("GET", path, {"rollbackInfo": "true"}, token=token, deadline=deadline)
        if r.status == 404:
            raise DriverError(f"no Vercel project {ref!r} in this token's team (0 found)")
        if r.status in (401, 403):
            raise DriverError(f"the token may not read project {ref!r} (status {r.status})")
        if r.status != 200:
            raise self._unexpected(f"GET {path}", r)
        d = r.data
        pid, name = d.get("id"), d.get("name")
        if not (isinstance(pid, str) and _PRJ_ID_RE.match(pid) and _is_name(name)):
            raise _BadAnswer("Vercel's project answer has no usable id and name; refusing to use it")
        if ref not in (name, pid):
            raise _BadAnswer(f"Vercel answered with a project that is not {ref!r}; refusing to use it")
        return d

    async def _resolve_ref(self, ref: str) -> tuple[str, str]:
        proj = await self._project(ref)
        self._declared.update({ref, proj["name"], proj["id"]})
        return proj["name"], proj["id"]

    async def resolve(self, service) -> str:
        return (await self._resolve_ref(self._project_ref(service)))[0]

    # ---- readings ------------------------------------------------------------------------------

    async def _release(self, ref: str, token: CancelToken | None = None,
                       deadline: float | None = None) -> tuple[dict, dict]:
        """Returns (readings, internals). internals carries ids the steps need; readings go to state()."""
        proj = await self._project(ref, token, deadline)
        pid = proj["id"]
        cur = (proj.get("targets") or {}).get("production") or {}
        out: dict = {}
        internals = {"project_id": pid, "http": ["GET /v9/projects/" + _seg(ref)]}
        cur_id = cur.get("id")
        if cur_id is None:
            return out, internals                      # nothing is in production: no reading to give
        if not (isinstance(cur_id, str) and _DPL_ID_RE.match(cur_id)):
            raise _BadAnswer("Vercel's production deployment id is not in the expected shape; refusing to use it")
        out["running"] = 1 if cur.get("readyState") == "READY" else 0
        out["release_id"] = cur_id
        # How it became current. A finished promote or rollback request for it gives the time; otherwise
        # the deployment's ready time. With rollbackInfo the field is present (null when none ever ran).
        last = proj.get("lastAliasRequest") if "lastAliasRequest" in proj else False
        from_alias = isinstance(last, dict) and last.get("toDeploymentId") == cur_id
        at = None
        if from_alias and last.get("jobStatus") == "succeeded" and isinstance(last.get("requestedAt"), (int, float)):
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
                             token=token, deadline=deadline)
        internals["http"].append("GET /v7/deployments")
        if r.status != 200:
            raise self._unexpected("GET /v7/deployments", r)
        rows = []
        for d in (r.data.get("deployments") or []):
            if not isinstance(d, dict):
                continue
            uid = d.get("uid")
            if not (isinstance(uid, str) and _DPL_ID_RE.match(uid)):
                raise _BadAnswer("Vercel's deployment list holds an id not in the expected shape; refusing to use it")
            if (d.get("target", "production") == "production"
                    and d.get("state", d.get("readyState", "READY")) == "READY"
                    and d.get("readySubstate") != "STAGED"):           # STAGED = never saw production traffic
                rows.append(d)
        # The "previous" release is only the creation-order neighbour when every deploy went live in order.
        # After a promote or a rollback (or when we cannot tell) that is a guess, so the readings are left out
        # and the rollback precondition reads "not checked".
        if last is False or from_alias:
            return out, internals
        alias_target = alias_at = None
        if isinstance(last, dict):
            # An alias request that is not for the current release: deploys made after it went live in order
            # (auto-assign is back on after a promote), deploys before it may not have. Without a dpl_ target
            # the request cannot be read, so nothing is guessed.
            alias_target, alias_at = last.get("toDeploymentId"), last.get("requestedAt")
            if not (isinstance(alias_target, str) and _DPL_ID_RE.match(alias_target)):
                return out, internals
        rows.sort(key=lambda d: d.get("created") or d.get("createdAt") or 0, reverse=True)
        ids = [d["uid"] for d in rows]
        if cur_id in ids and ids.index(cur_id) + 1 < len(ids):
            prev = rows[ids.index(cur_id) + 1]
            if isinstance(last, dict) and prev["uid"] != alias_target:
                made = prev.get("created") or prev.get("createdAt")
                if not (isinstance(made, (int, float)) and isinstance(alias_at, (int, float)) and made >= alias_at):
                    return out, internals          # made before the promote or rollback: the order may differ
            out["previous_release_id"] = prev["uid"]
            # Docs (instant rollback): Vercel "will roll back to a previous build" and treats the rolled-back
            # deployment "as a restored version of a previous deployment"; changelog: "a new immutable
            # Deployment". A deployment is never edited, so pinned.
            out["previous_release_pinned"] = 1
            # Docs: Hobby "can roll back to the previous deployment"; Pro and Enterprise "any eligible
            # deployment" = one "previously aliased to a production domain". With in-order history the
            # previous production deployment is the immediate predecessor, which both plans allow when it is
            # eligible; the list's own isRollbackCandidate says whether it is. A missing field leaves it out.
            cand = prev.get("isRollbackCandidate")
            if isinstance(cand, bool):
                out["previous_release_available"] = 1 if cand else 0
            pstart = prev.get("ready") or prev.get("created") or prev.get("createdAt")
            if at is not None and isinstance(pstart, (int, float)):
                out["previous_release_live_s"] = max(0.0, at - pstart / 1000.0)
        return out, internals

    async def state(self, service) -> dict:
        out, _ = await self._release(self._project_ref(service))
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
        if not isinstance(prev_id, str) or not _DPL_ID_RE.match(prev_id):
            raise DriverRefused("rollback needs the previous_release_id the checks were run against, as a dpl_ id")
        expect_cur = (params or {}).get("release_id")
        if expect_cur is not None and not (isinstance(expect_cur, str) and _DPL_ID_RE.match(expect_cur)):
            raise DriverRefused("release_id must be a dpl_ id")
        shared: dict = {}

        async def recheck(token: CancelToken) -> dict:
            deadline = self._clock.now() + RECHECK_LIMIT_S
            try:
                readings, inner = await self._release(target, token, deadline)
            except DriverError as exc:
                raise StepFailed(str(exc)) from None
            shared.update(inner)
            if readings.get("previous_release_id") != prev_id:
                raise StepFailed("the previous production deployment changed since the checks ran (or can no longer "
                                 "be told); refusing to roll back to something no check saw")
            if expect_cur is not None and readings.get("release_id") != expect_cur:
                raise StepFailed("the current production deployment changed since the checks ran; refusing")
            if readings.get("previous_release_available") != 1:
                raise StepFailed("Vercel does not list the previous deployment as eligible for instant rollback")
            return {"http": inner["http"], "current": readings.get("release_id"), "previous": prev_id,
                    "limit_s": RECHECK_LIMIT_S}

        async def request(token: CancelToken) -> dict:
            pid = shared.get("project_id")
            if not pid:
                raise StepFailed("the recheck step did not run")
            deadline = self._clock.now() + REQUEST_LIMIT_S
            path = "/v1/projects/" + _seg(pid) + "/rollback/" + _seg(prev_id)
            sent = {"v": False}
            try:
                r = await self._call("POST", path, {"description": "clockbot rollback"}, token=token,
                                     deadline=deadline, on_send=lambda: sent.__setitem__("v", True))
            except Cancelled:
                raise (Cancelled(MAY_STILL) if sent["v"] else Cancelled()) from None
            except DriverError as exc:
                raise StepFailed(f"{exc}; {MAY_STILL}" if sent["v"] else str(exc)) from None
            if r.status == 409:
                if r.attempts > 1 and await self._rollback_landed(target, prev_id, token, deadline):
                    # the first POST was applied and the retry only met its own running job
                    return {"http": [f"POST {path}"], "status": r.status, "landed_on_first_try": True,
                            "note": STOP_AUTO_ASSIGN, "limit_s": REQUEST_LIMIT_S}
                raise StepFailed(f"POST {path} answered 409: another rollback or promotion is still running")
            if r.status != 201:
                raise StepFailed(str(self._unexpected(f"POST {path}", r)))
            return {"http": [f"POST {path}"], "status": r.status, "note": STOP_AUTO_ASSIGN,
                    "limit_s": REQUEST_LIMIT_S}

        async def wait_live(token: CancelToken) -> dict:
            deadline = self._clock.now() + WAIT_LIMIT_S
            calls = 0
            while True:
                token.check()
                if self._clock.now() >= deadline:
                    raise StepFailed(f"the previous deployment was not current and READY after {int(WAIT_LIMIT_S)} s "
                                     "(the step limit)")
                try:
                    proj = await self._project(target, token, deadline)
                except DriverError as exc:
                    raise StepFailed(str(exc)) from None
                calls += 1
                cur = (proj.get("targets") or {}).get("production") or {}
                last = proj.get("lastAliasRequest") or {}
                job = last.get("jobStatus") if isinstance(last, dict) and last.get("toDeploymentId") == prev_id else None
                if cur.get("id") == prev_id and cur.get("readyState") == "READY" and job not in ("pending", "in-progress"):
                    return {"http": ["GET /v9/projects/" + _seg(target)], "polls": calls, "now_current": prev_id,
                            "limit_s": WAIT_LIMIT_S}
                if job == "failed":
                    raise StepFailed("Vercel reports the rollback job failed")
                if self._clock.now() >= deadline:
                    raise StepFailed(f"the previous deployment was not current and READY after {int(WAIT_LIMIT_S)} s "
                                     "(the step limit)")
                await self._sleep(POLL_S, token)

        return [
            DriverStep("recheck_previous_release", recheck, STEP_WAIT_S),
            DriverStep("request_rollback", request, STEP_WAIT_S),
            DriverStep("wait_previous_is_current", wait_live, STEP_WAIT_S),
        ]

    async def _rollback_landed(self, target: str, prev_id: str, token: CancelToken, deadline: float) -> bool:
        try:
            proj = await self._project(target, token, deadline)
        except DriverError:
            return False
        last = proj.get("lastAliasRequest")
        cur = (proj.get("targets") or {}).get("production") or {}
        if (isinstance(last, dict) and last.get("toDeploymentId") == prev_id and last.get("type") == "rollback"
                and last.get("jobStatus") in ("pending", "in-progress", "succeeded")):
            return True
        return cur.get("id") == prev_id

    # ---- check ---------------------------------------------------------------------------------

    async def check(self, action, services) -> list[Check]:
        targets = list(getattr(action, "targets", None) or [])
        verb = getattr(action, "verb", None)
        refs = []
        for sid in targets:
            if sid not in services:
                continue
            try:
                refs.append((sid, self._project_ref(services[sid])))
            except DriverError:
                continue                                   # a service on another platform: not ours to check
        if not refs:
            return [Check("vercel.target", "not_checked", "the action names no service on platform vercel",
                          source="vercel")]
        out: list[Check] = []
        read_ok = False
        seen_ids: set[str] = set()
        for sid, ref in refs:
            try:
                name, pid = await self._resolve_ref(ref)
            except _BadAnswer as exc:
                out.append(Check(f"vercel.project:{sid}", "not_checked", str(exc), source="vercel GET /v9/projects"))
                continue
            except DriverError as exc:
                out.append(Check(f"vercel.project:{sid}", "not_met", str(exc), source="vercel GET /v9/projects"))
                continue
            seen_ids.add(pid)
            # the least grant: Vercel has no read-only token, so both need a token that can also write
            grant = (f"rollback needs write on project {name}; Vercel has no read-only token"
                     if verb == "rollback" else
                     f"this action needs read on project {name}; Vercel has no read-only token")
            out.append(Check(f"vercel.project:{sid}", "met", f"project {name} exists and is the one named; {grant}",
                             value=name, source="vercel GET /v9/projects"))
            try:
                r = await self._call("GET", "/v7/deployments", {"projectId": pid, "limit": 1})
                if r.status == 200:
                    read_ok = True
                    out.append(Check(f"vercel.read_deployments:{sid}", "met",
                                     "the token can read the project's deployments", source="vercel GET /v7/deployments"))
                else:
                    out.append(Check(f"vercel.read_deployments:{sid}", "not_met",
                                     str(self._unexpected("GET /v7/deployments", r)), source="vercel GET /v7/deployments"))
            except DriverError as exc:
                out.append(Check(f"vercel.read_deployments:{sid}", "not_checked", str(exc),
                                 source="vercel GET /v7/deployments"))
        out.append(await self._forbidden_check(read_ok, seen_ids))
        return out

    async def _forbidden_check(self, read_ok: bool, declared_ids: set[str]) -> Check:
        """One call a project scoped token must be refused: listing the team's projects (a team level resource).

        Docs: "A project-scoped token denies any request to another project, to a user-level resource, or to
        a team-level resource." Three rules keep this honest:
          * it runs its proof only after an allowed call succeeded with the same token in this check, and a
            403 that says the token itself is invalid or missing proves nothing;
          * a 200 is `not_met` only when the list shows a project this setup does not declare;
          * a 200 that shows only the declared project(s) is `not_checked`: the docs show a scoped token
            listing projects, so this may be how a project token behaves. NOT YET SEEN LIVE.
        Only ids are read from the list; nothing from it is shown.
        """
        name = "vercel.forbidden_call_refused"
        src = "vercel GET /v10/projects"
        if not read_ok:
            return Check(name, "not_checked",
                         "no allowed call succeeded with this token in this check (it may be wrong, expired or "
                         "deleted), so a refused call would prove nothing", source=src)
        try:
            r = await self._call("GET", "/v10/projects", {"limit": 3})
        except DriverError as exc:
            return Check(name, "not_checked", str(exc), source=src)
        if r.status in (401, 403):
            if r.bad_token():
                return Check(name, "not_checked", "Vercel says the token itself is invalid or missing, so the refusal "
                             "proves nothing about its scope", value=r.status, source=src)
            return Check(name, "met", f"Vercel itself refused a team level call (status {r.status}): the token is "
                         "limited to the project", value=r.status, threshold="refused", source=src)
        if r.status == 200:
            rows = r.data.get("projects")
            ids = ([p.get("id") for p in rows if isinstance(p, dict) and isinstance(p.get("id"), str)]
                   if isinstance(rows, list) else [])
            if not ids:
                return Check(name, "not_checked", "the project listing came back without project ids", source=src)
            if any(i not in declared_ids for i in ids):
                return Check(name, "not_met",
                             "this token can act on every project of the team: it listed projects this setup does "
                             "not declare. Vercel supports a project scoped token (docs: \"Limited to a single "
                             "project within a team\"); create one and set it as the token",
                             value=r.status, threshold="refused", source=src)
            return Check(name, "not_checked",
                         "Vercel allows the listing but it shows only the declared project, so nothing proves other "
                         "projects are refused (how a project scoped token answers here is not yet seen live)",
                         value=r.status, source=src)
        return Check(name, "not_checked", str(self._unexpected("GET /v10/projects", r)), source=src)
