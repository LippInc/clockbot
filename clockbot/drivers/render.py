"""Render driver (contract section 6): restart and rollback of one declared Render service.

Plain httpx against the public REST API. The driver supplies steps and TRUSTED readings and never
decides. Every API fact used here is quoted in the lane return note ("API facts"); anything the docs do
not say is marked `unverified` in a comment with what would prove it.

Safety shape:
- the key is read once from env RENDER_API_KEY at construction and only ever sits in the Authorization
  header of a request; it is never put in a result, a reason, a check detail or an exception message;
- platform response text is UNTRUSTED: no response body text is copied into any message or result, only
  ids that match a strict pattern and numbers parsed from known fields;
- `steps()` acts only on a service this driver resolved from the declared file value (nothing else);
- a 429 or 5xx is retried once after the time the platform asks for (cap 30 s), then the step fails.
"""
from __future__ import annotations

import math
import os
import re
from datetime import datetime, timezone
from typing import Any

import httpx

from clockbot.opsapi.jobs import CancelToken

from .base import Check, DriverError, DriverRefused, DriverStep, SystemClock

BASE_URL = "https://api.render.com/v1"
ENV_KEY = "RENDER_API_KEY"

SRV_ID = re.compile(r"^srv-[0-9a-z]{6,40}$")
DEP_ID = re.compile(r"^dep-[0-9a-z]{6,40}$")
INSTANCE_ID = re.compile(r"^srv-[0-9a-z]{6,40}-[0-9a-z]{3,16}$")
SAFE_WORD = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")

RESTART_WAIT_S = 180.0
ROLLBACK_WAIT_S = 300.0
POLL_EVERY_S = 2.0          # the API is polled this often; the cancel token is checked every second
TICK_S = 1.0
RETRY_CAP_S = 30.0
HTTP_TIMEOUT_S = 15.0
STARTS_WINDOW_S = 600
MEMORY_WINDOW_S = 600

# Events that count as "the service started again or failed" for starts_10m.
# Source: the `type` enum of GET /services/{serviceId}/events (server_restarted, server_failed,
# server_hardware_failure).
START_EVENTS = frozenset({"server_restarted", "server_failed", "server_hardware_failure"})

# How many deploys back a rollback can reach.
# Free compute plan: https://render.com/docs/free.md "Rollbacks (only to the two most recent previous deploys)".
FREE_PLAN_ROLLBACK_DEPTH = 2
# Other plans: https://render.com/pricing.md "Instant rollbacks | 5 builds retained | 15 | 30 | 30" (Hobby,
# Pro, Scale, Enterprise workspace plans). The API does not tell us the workspace plan (unverified: no
# field found in the owner schema), so the smallest number is used: a deploy further back than that reads
# as not available. That can only make the driver refuse more, never roll back to a lost build.
PAID_PLAN_ROLLBACK_DEPTH = 5

FORBIDDEN_CALL_DETAIL = ("this key can act on every service of the workspace; "
                         "Render keys cannot be limited to one service")


def _safe_word(value: Any) -> str:
    """Echo a user-declared value only when it is id-shaped; never anything else."""
    return value if isinstance(value, str) and SAFE_WORD.match(value) else "<value>"


def _ts(value: Any) -> float | None:
    if not isinstance(value, str):
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _iso(unix: float) -> str:
    return datetime.fromtimestamp(unix, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _api(method: str, path: str, status: int | None = None) -> dict:
    out: dict = {"method": method, "path": path}
    if status is not None:
        out["status"] = status
    return out


class RenderDriver:
    """Render driver for services with platform `render{service}`."""

    kind = "render"

    def __init__(self, api_key: str | None = None, http: httpx.AsyncClient | None = None, clock=None):
        self._key = api_key if api_key is not None else os.environ.get(ENV_KEY, "")
        self._http = http if http is not None else httpx.AsyncClient(timeout=HTTP_TIMEOUT_S)
        self._clock = clock if clock is not None else SystemClock()
        self._declared: set[str] = set()      # service ids this driver resolved from the declared file value

    # ---- http ------------------------------------------------------------------------------------

    async def _sleep(self, seconds: float, token: CancelToken | None = None) -> None:
        """Sleep in slices of at most one second, checking the cancel token before each."""
        left = seconds
        while left > 0:
            if token is not None:
                token.check()
            step = min(TICK_S, left)
            await self._clock.sleep(step)
            left -= step
        if token is not None:
            token.check()

    def _retry_after(self, resp: httpx.Response) -> float:
        raw = resp.headers.get("retry-after")
        if raw is not None:
            try:
                return min(max(float(raw), 0.0), RETRY_CAP_S)
            except ValueError:
                pass
        reset = resp.headers.get("ratelimit-reset")
        if reset is not None:
            try:
                v = float(reset)
            except ValueError:
                return 1.0
            # the docs call it "UTC Epoch Seconds" but show a small number; accept both
            wait = v - self._clock.now() if v > 1e9 else v
            return min(max(wait, 0.0), RETRY_CAP_S)
        return 1.0

    async def _call(self, method: str, path: str, *, params: dict | None = None, body: dict | None = None,
                    allow: tuple[int, ...] = (), token: CancelToken | None = None) -> httpx.Response:
        """One API call. 2xx or a status in `allow` is returned; 429 and 5xx are retried once; anything else
        raises DriverError naming only the method, path and status."""
        if not self._key:
            raise DriverError(f"{ENV_KEY} is not set, so the Render API cannot be called")
        headers = {"Authorization": f"Bearer {self._key}", "Accept": "application/json"}
        what = f"{method} {path}"
        resp: httpx.Response | None = None
        for attempt in (1, 2):
            if token is not None:
                token.check()
            try:
                resp = await self._http.request(method, BASE_URL + path, params=params, json=body,
                                                headers=headers)
            except httpx.HTTPError as exc:
                raise DriverError(f"{what} failed: {type(exc).__name__}") from None
            if resp.status_code == 429 or resp.status_code >= 500:
                if attempt == 1:
                    await self._sleep(self._retry_after(resp), token)
                    continue
                raise DriverError(f"{what} answered {resp.status_code} twice; giving up")
            break
        assert resp is not None
        code = resp.status_code
        if 200 <= code < 300 or code in allow:
            return resp
        if code == 401:
            raise DriverError(f"{what} answered 401: the Render key was refused")
        if code == 403:
            raise DriverError(f"{what} answered 403: the Render key may not do this")
        if code == 404:
            raise DriverError(f"{what} answered 404: not found")
        raise DriverError(f"{what} answered {code}")

    @staticmethod
    def _json(resp: httpx.Response) -> Any:
        try:
            return resp.json()
        except ValueError:
            return None

    # ---- resolve ---------------------------------------------------------------------------------

    async def resolve(self, service: str) -> str:
        """The declared `render{service}` value is a service id (srv-...) or, failing that, an exact service
        name. Returns the service id. A service that is missing, ambiguous or suspended is a DriverError."""
        if not isinstance(service, str) or not service:
            raise DriverError("the Render service is empty")
        if SRV_ID.match(service):
            sid = service
            resp = await self._call("GET", f"/services/{sid}", allow=(404,))
            if resp.status_code == 404:
                raise DriverError(f"no Render service with id {sid}")
            body = self._json(resp)
            if not isinstance(body, dict) or body.get("id") != sid:
                raise DriverError(f"Render answered with a different service than {sid}")
            self._refuse_if_suspended(body, sid)
            self._declared.add(sid)
            return sid
        # a name: exact match only, never the first of several
        resp = await self._call("GET", "/services", params={"name": service, "limit": "100"})
        body = self._json(resp)
        rows = body if isinstance(body, list) else []
        found = []
        for row in rows:
            svc = row.get("service") if isinstance(row, dict) else None
            if isinstance(svc, dict) and svc.get("name") == service and isinstance(svc.get("id"), str) \
                    and SRV_ID.match(svc["id"]):
                found.append(svc)
        label = _safe_word(service)
        if not found:
            raise DriverError(f"no Render service named {label}")
        if len(found) > 1:
            raise DriverError(f"{len(found)} Render services are named {label}; declare the service id (srv-...)")
        self._refuse_if_suspended(found[0], found[0]["id"])
        self._declared.add(found[0]["id"])
        return found[0]["id"]

    @staticmethod
    def _refuse_if_suspended(svc: dict, sid: str) -> None:
        if svc.get("suspended") == "suspended":
            raise DriverError(f"Render service {sid} is suspended; resume it in the Render dashboard first")

    async def _declared_id(self, service: str) -> str:
        """The id of a service this driver may read: the declared value, resolved (read-only)."""
        if SRV_ID.match(service or "") and service in self._declared:
            return service
        return await self.resolve(service)

    # ---- readings --------------------------------------------------------------------------------

    async def _deploys(self, sid: str, limit: int = 20) -> list[dict]:
        resp = await self._call("GET", f"/services/{sid}/deploys", params={"limit": str(limit)})
        body = self._json(resp)
        out = []
        for row in body if isinstance(body, list) else []:
            d = row.get("deploy") if isinstance(row, dict) else None
            if isinstance(d, dict) and isinstance(d.get("id"), str) and DEP_ID.match(d["id"]):
                out.append(d)
        return out   # newest first (the API lists newest first; unverified order is re-sorted below)

    @staticmethod
    def _sorted(deploys: list[dict]) -> list[dict]:
        """Newest first by createdAt; deploys with no readable time keep their API order at the end."""
        keyed = [(d, _ts(d.get("createdAt"))) for d in deploys]
        known = sorted([k for k in keyed if k[1] is not None], key=lambda k: k[1], reverse=True)
        unknown = [k for k in keyed if k[1] is None]
        return [k[0] for k in known + unknown]

    @staticmethod
    def _became_live(d: dict) -> float | None:
        return _ts(d.get("finishedAt")) or _ts(d.get("startedAt")) or _ts(d.get("createdAt"))

    def _release_readings(self, deploys: list[dict], depth: int) -> dict:
        """Release readings from the deploys list (newest first). `depth` = how many previous deploys a
        rollback can reach on this service's plan."""
        out: dict = {}
        live_i = next((i for i, d in enumerate(deploys) if d.get("status") == "live"), None)
        if live_i is None:
            return out
        live = deploys[live_i]
        out["release_id"] = live["id"]
        at = self._became_live(live)
        if at is not None:
            out["release_at"] = at
        prev_i = next((i for i in range(live_i + 1, len(deploys)) if deploys[i].get("status") == "deactivated"),
                      None)
        if prev_i is None:
            return out
        prev = deploys[prev_i]
        out["previous_release_id"] = prev["id"]
        prev_at = self._became_live(prev)
        if at is not None and prev_at is not None:
            out["previous_release_live_s"] = max(at - prev_at, 0.0)
        commit = prev.get("commit")
        image = prev.get("image")
        pinned = 0
        if isinstance(commit, dict) and isinstance(commit.get("id"), str) and commit["id"]:
            pinned = 1
        elif isinstance(image, dict) and isinstance(image.get("ref"), str) and "@sha256:" in image["ref"]:
            # an image named by tag is pulled again on rollback ("Render pulls the latest image associated
            # with that tag"), so only a digest in the reference counts, not the sha it resolved to
            pinned = 1
        elif isinstance(commit, dict) or isinstance(image, dict):
            pinned = 0
        else:
            return out   # the deploy names neither a commit nor an image: pinned not readable, left out
        out["previous_release_pinned"] = pinned
        # rank among the deploys older than the live one, counting every status (the stricter reading)
        rank = prev_i - live_i
        out["previous_release_available"] = 1 if rank <= depth else 0
        return out

    async def _service(self, sid: str) -> dict:
        body = self._json(await self._call("GET", f"/services/{sid}"))
        if not isinstance(body, dict) or body.get("id") != sid:
            raise DriverError(f"Render answered with a different service than {sid}")
        return body

    @staticmethod
    def _depth(svc: dict) -> int:
        details = svc.get("serviceDetails")
        plan = details.get("plan") if isinstance(details, dict) else None
        return FREE_PLAN_ROLLBACK_DEPTH if plan == "free" else PAID_PLAN_ROLLBACK_DEPTH

    async def _events(self, sid: str, since: float, token: CancelToken | None = None) -> list[dict]:
        resp = await self._call("GET", f"/services/{sid}/events",
                                params={"startTime": _iso(since), "limit": "100"}, token=token)
        body = self._json(resp)
        out = []
        for row in body if isinstance(body, list) else []:
            ev = row.get("event") if isinstance(row, dict) else None
            if isinstance(ev, dict) and isinstance(ev.get("id"), str) and isinstance(ev.get("type"), str):
                out.append(ev)
        return out

    async def _memory_ratio(self, sid: str, now: float) -> float | None:
        params = {"resource": sid, "startTime": _iso(now - MEMORY_WINDOW_S), "endTime": _iso(now),
                  "resolutionSeconds": "60"}
        mem = self._last_by_instance(self._json(await self._call("GET", "/metrics/memory", params=params)))
        lim = self._last_by_instance(self._json(await self._call("GET", "/metrics/memory-limit", params=params)))
        ratios = []
        for key, used in mem.items():
            limit = lim.get(key, lim.get("") if len(lim) == 1 else None)
            if limit is not None and limit > 0 and math.isfinite(used) and math.isfinite(limit):
                ratios.append(used / limit)
        return max(ratios) if ratios else None

    @staticmethod
    def _last_by_instance(body: Any) -> dict[str, float]:
        out: dict[str, float] = {}
        for series in body if isinstance(body, list) else []:
            if not isinstance(series, dict):
                continue
            key = ""
            for lab in series.get("labels") or []:
                if isinstance(lab, dict) and lab.get("field") == "instance" and isinstance(lab.get("value"), str):
                    key = lab["value"]
            vals = [v for v in series.get("values") or []
                    if isinstance(v, dict) and isinstance(v.get("value"), (int, float))
                    and not isinstance(v.get("value"), bool)]
            vals.sort(key=lambda v: _ts(v.get("timestamp")) or 0.0)
            if vals:
                out[key] = float(vals[-1]["value"])
        return out

    async def state(self, service: str) -> dict:
        """TRUSTED runtime readings. A key the platform did not report is left out (not_checked)."""
        sid = await self._declared_id(service)
        now = self._clock.now()
        svc = await self._service(sid)
        out: dict = {}
        suspended = svc.get("suspended") == "suspended"
        deploys: list[dict] = []
        try:
            deploys = self._sorted(await self._deploys(sid))
        except DriverError:
            deploys = []
        last_change: list[float] = []
        if deploys:
            out["running"] = 1 if (not suspended and deploys[0].get("status") == "live") else 0
            t = self._became_live(deploys[0])
            if t is not None:
                last_change.append(t)
            out.update(self._release_readings(deploys, self._depth(svc)))
        elif suspended:
            out["running"] = 0
        try:
            events = await self._events(sid, now - STARTS_WINDOW_S)
            counted = [e for e in events if e["type"] in START_EVENTS
                       and (_ts(e.get("timestamp")) or 0) >= now - STARTS_WINDOW_S]
            out["starts_10m"] = len(counted)
            for e in events:
                if e["type"] in START_EVENTS:
                    t = _ts(e.get("timestamp"))
                    if t is not None:
                        last_change.append(t)
        except DriverError:
            pass
        if last_change:
            out["last_change_at"] = max(last_change)
        try:
            ratio = await self._memory_ratio(sid, now)
            if ratio is not None:
                out["memory_ratio"] = ratio
        except DriverError:
            pass
        return out

    # ---- steps -----------------------------------------------------------------------------------

    def steps(self, verb: str, target: str, params: dict | None = None) -> list[DriverStep]:
        params = params or {}
        if verb == "scale":
            raise DriverRefused("Render scale is not driven by Clockbot; change the instance count in the "
                                "Render dashboard (Scaling), or use restart or rollback")
        if verb == "compress_logs":
            raise DriverRefused("Render keeps and trims service logs itself; there is nothing for Clockbot to "
                                "compress. Read them in the Render dashboard (Logs)")
        if verb not in ("restart", "rollback"):
            raise DriverRefused(f"the Render driver has no verb {_safe_word(verb)}; it does restart and rollback")
        if not isinstance(target, str) or target not in self._declared or not SRV_ID.match(target):
            raise DriverError("this Render service was not resolved from the declared file; refusing to act on it")
        if verb == "restart":
            return self._restart_steps(target)
        return self._rollback_steps(target, params)

    async def _instances(self, sid: str, token: CancelToken | None = None) -> list[dict]:
        resp = await self._call("GET", f"/services/{sid}/instances", token=token)
        body = self._json(resp)
        out = []
        for row in body if isinstance(body, list) else []:
            if isinstance(row, dict) and isinstance(row.get("id"), str) and INSTANCE_ID.match(row["id"]):
                out.append(row)
        return out

    def _restart_steps(self, sid: str) -> list[DriverStep]:
        ctx: dict = {}

        async def request(token: CancelToken) -> dict:
            token.check()
            now = self._clock.now()
            svc = await self._service(sid)
            self._refuse_if_suspended(svc, sid)
            # what to compare against, read before the restart so the wait cannot be fooled by the old instance
            ctx["instances"] = {i["id"] for i in await self._instances(sid, token)}
            ctx["events"] = {e["id"] for e in await self._events(sid, now - 3600, token)}
            path = f"/services/{sid}/restart"
            resp = await self._call("POST", path, token=token)
            ctx["since"] = now
            return {"api": [_api("GET", f"/services/{sid}"), _api("GET", f"/services/{sid}/instances"),
                            _api("GET", f"/services/{sid}/events"), _api("POST", path, resp.status_code)]}

        async def wait_live(token: CancelToken) -> dict:
            """Live again = a new instance (an id not seen before the restart) that the platform reports ready.
            The instance list documents only `id` and `createdAt`; `ready` is what the API returns today
            (observed in the live run, not in the OpenAPI schema), so an instance with no `ready` key counts
            once it exists and the result says so."""
            deadline = self._clock.now() + RESTART_WAIT_S
            polls = 0
            while True:
                token.check()
                events = await self._events(sid, ctx["since"] - 60, token)
                if any(e["id"] not in ctx["events"] and e["type"] in ("server_failed", "server_hardware_failure")
                       for e in events):
                    raise DriverError(f"Render reports the server failed after the restart of {sid}")
                fresh = [i for i in await self._instances(sid, token) if i["id"] not in ctx["instances"]]
                polls += 1
                ready = [i for i in fresh if i.get("ready") is True or "ready" not in i]
                if ready:
                    return {"live": True, "polls": polls, "ready_reported": "ready" in ready[0],
                            "api": [_api("GET", f"/services/{sid}/events"), _api("GET", f"/services/{sid}/instances")]}
                if self._clock.now() >= deadline:
                    raise DriverError(f"Render service {sid} had no new ready instance within "
                                      f"{int(RESTART_WAIT_S)} s of the restart")
                await self._sleep(POLL_EVERY_S, token)

        return [DriverStep("restart_request", request, longest_wait_s=HTTP_TIMEOUT_S * 4),
                DriverStep("wait_until_live", wait_live, longest_wait_s=RESTART_WAIT_S)]

    def _rollback_steps(self, sid: str, params: dict) -> list[DriverStep]:
        prev_id = params.get("previous_release_id")
        if not isinstance(prev_id, str) or not DEP_ID.match(prev_id):
            raise DriverError("rollback needs previous_release_id, the deploy id the checks were read against")
        ctx: dict = {}

        async def recheck(token: CancelToken) -> dict:
            token.check()
            svc = await self._service(sid)
            self._refuse_if_suspended(svc, sid)
            deploys = self._sorted(await self._deploys(sid))
            rr = self._release_readings(deploys, self._depth(svc))
            now_prev = rr.get("previous_release_id")
            if now_prev != prev_id:
                raise DriverError(f"the previous release changed since the checks: they saw {prev_id}, "
                                  f"Render now has {now_prev if now_prev else 'none'}; not rolling back")
            if rr.get("previous_release_available") != 1:
                raise DriverError(f"{prev_id} is no longer reachable by rollback on this plan; not rolling back")
            ctx["live_before"] = rr.get("release_id")
            return {"previous_release_id": prev_id, "release_id": rr.get("release_id"),
                    "api": [_api("GET", f"/services/{sid}"), _api("GET", f"/services/{sid}/deploys")]}

        async def request(token: CancelToken) -> dict:
            token.check()
            path = f"/services/{sid}/rollback"
            resp = await self._call("POST", path, body={"deployId": prev_id}, token=token)
            body = self._json(resp)
            new_id = body.get("id") if isinstance(body, dict) else None
            ctx["new_id"] = new_id if isinstance(new_id, str) and DEP_ID.match(new_id) else None
            return {"rollback_deploy_id": ctx["new_id"], "api": [_api("POST", path, resp.status_code)]}

        async def wait_live(token: CancelToken) -> dict:
            deadline = self._clock.now() + ROLLBACK_WAIT_S
            polls = 0
            while True:
                token.check()
                new_id = ctx.get("new_id")
                if new_id:
                    d = self._json(await self._call("GET", f"/services/{sid}/deploys/{new_id}", token=token))
                    status = d.get("status") if isinstance(d, dict) else None
                    path = f"/services/{sid}/deploys/{new_id}"
                else:
                    deploys = self._sorted(await self._deploys(sid, 5))
                    status = deploys[0].get("status") if deploys else None
                    path = f"/services/{sid}/deploys"
                polls += 1
                if status == "live":
                    return {"live": True, "polls": polls, "api": [_api("GET", path)]}
                if status in ("build_failed", "update_failed", "canceled", "pre_deploy_failed", "deactivated"):
                    raise DriverError(f"the rollback deploy of {sid} ended as {status}")
                if self._clock.now() >= deadline:
                    raise DriverError(f"the rollback deploy of {sid} was not live within {int(ROLLBACK_WAIT_S)} s")
                await self._sleep(POLL_EVERY_S, token)

        return [DriverStep("recheck_previous_release", recheck, longest_wait_s=HTTP_TIMEOUT_S * 3),
                DriverStep("rollback_request", request, longest_wait_s=HTTP_TIMEOUT_S * 3),
                DriverStep("wait_until_live", wait_live, longest_wait_s=ROLLBACK_WAIT_S)]

    # ---- check -----------------------------------------------------------------------------------

    async def check(self, action: Any, services: dict) -> list[Check]:
        """Read-only proof for the Render services an action targets: it resolves, the key reads its deploys,
        and the forbidden-call line (Render keys cannot be limited to one service, so it is reported as it is)."""
        targets = getattr(action, "targets", None)
        if targets is None and isinstance(action, dict):
            targets = action.get("targets")
        if targets is None:
            targets = list(services)
        rows = []
        for t in targets:
            svc = services.get(t) if isinstance(services, dict) else None
            plat = getattr(svc, "platform", None)
            if getattr(plat, "kind", None) == "render":
                rows.append((t, plat.service))
        if not rows:
            return [Check("render.targets", "not_met", "the action targets no Render service", source="render")]
        checks: list[Check] = []
        for sid_name, declared in rows:
            who = _safe_word(sid_name)
            sid = None
            try:
                sid = await self.resolve(declared)
                checks.append(Check(f"render.{who}.resolves", "met",
                                    f"Render service {sid} exists, is the one declared and is not suspended",
                                    sid, source="render"))
            except DriverError as exc:
                checks.append(Check(f"render.{who}.resolves", "not_met", str(exc), source="render"))
            if sid is not None:
                try:
                    deploys = await self._deploys(sid, 1)
                    checks.append(Check(f"render.{who}.reads_deploys", "met",
                                        f"the key can read the deploys of {sid} ({len(deploys)} read)",
                                        len(deploys), source="render"))
                except DriverError as exc:
                    checks.append(Check(f"render.{who}.reads_deploys", "not_met", str(exc), source="render"))
            else:
                checks.append(Check(f"render.{who}.reads_deploys", "not_checked",
                                    "not read: the service did not resolve", source="render"))
            # Docs (https://render.com/docs/api-keys.md): a key is limited to one workspace and given
            # permissions per resource type; no per-service limit exists. So the forbidden call (touching
            # another service) cannot be refused by the platform: never a fake pass.
            checks.append(Check(f"render.{who}.forbidden_call_refused", "not_met", FORBIDDEN_CALL_DETAIL,
                                source="render docs: api-keys"))
        return checks
