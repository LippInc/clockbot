"""Render driver (contract section 6): restart and rollback of one declared Render service.

Plain httpx against the public REST API. The driver supplies steps and TRUSTED readings and never
decides. Every API fact used here is quoted in the lane return note ("API facts"); anything the docs do
not say is marked `unverified` in a comment with what would prove it.

Safety shape:
- the key is read once from env RENDER_API_KEY at construction and only ever sits in the Authorization
  header of a request; it is never put in a result, a reason, a check detail or an exception message;
- platform response text is UNTRUSTED: no response body text is copied into any message or result, only
  ids that match a strict pattern, a few enum values and numbers parsed from known fields;
- `steps()` acts only on a service this driver resolved from the declared file value (nothing else);
- every request is bounded in total by asyncio.timeout (HTTP_TIMEOUT_S), so `longest_wait_s` of every
  step is that number; each step also enforces and reports its own total limit (`limit_s`);
- a 429 is retried once after the time the platform asks for (cap 30 s, and never past the step's limit);
  a 5xx on a GET is retried once the same way; a POST answered 5xx is never retried (Render may have
  acted), the step fails and says so.
"""
from __future__ import annotations

import asyncio
import math
import os
import re
from datetime import datetime, timezone
from typing import Any

import httpx

from clockbot.opsapi.jobs import Cancelled, CancelToken

from .base import Check, DriverError, DriverRefused, DriverStep, SystemClock

BASE_URL = "https://api.render.com/v1"
ENV_KEY = "RENDER_API_KEY"

SRV_ID = re.compile(r"^srv-[0-9a-z]{6,40}$")
DEP_ID = re.compile(r"^dep-[0-9a-z]{6,40}$")
INSTANCE_ID = re.compile(r"^srv-[0-9a-z]{6,40}-[0-9a-z]{3,16}$")
SAFE_WORD = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")

# Total limit each step enforces and names in its result (`limit_s`).
RESTART_REQUEST_LIMIT_S = 60
RESTART_WAIT_S = 180
RECHECK_LIMIT_S = 60
ROLLBACK_REQUEST_LIMIT_S = 60
ROLLBACK_WAIT_S = 300
POLL_EVERY_S = 2.0          # the API is polled this often; the cancel token is checked every second
TICK_S = 1.0
RETRY_CAP_S = 30.0
# One request, in total (connect + send + read), bounded with asyncio.timeout. This is the `longest_wait_s`
# of every step (contract 6, 15:00: worst case from a kill to the step stopping its own work).
HTTP_TIMEOUT_S = 15.0
STARTS_WINDOW_S = 600
MEMORY_WINDOW_S = 600
FREE_IDLE_SLEEP_S = 900     # free services sleep after 15 idle minutes (https://render.com/docs/free.md)
INSTANCE_RECOVERY_S = 60    # instances seen at least 60 s after a failure event clear it in memory
LIST_PAGE = 100
LIST_PAGES_MAX = 5

# Events that count as "the service started again or failed" for starts_10m.
# Source: the `type` enum of GET /services/{serviceId}/events (server_restarted, server_failed,
# server_hardware_failure).
START_EVENTS = frozenset({"server_restarted", "server_failed", "server_hardware_failure"})
FAILURE_EVENTS = frozenset({"server_failed", "server_hardware_failure"})
SERVER_EVENTS = frozenset({"server_failed", "server_hardware_failure", "server_available", "server_restarted"})

# How many deploys back a rollback can reach. The count runs over the deploys list newest first, every
# status counted, failed and newer-than-live ones included (the stricter reading; Render does not say how it
# counts, so the driver can only refuse more, never reach for a lost build).
# Free compute plan: https://render.com/docs/free.md "Rollbacks (only to the two most recent previous deploys)".
FREE_PLAN_ROLLBACK_DEPTH = 2
# Other plans: https://render.com/pricing.md "Instant rollbacks | 5 builds retained | 15 | 30 | 30" (Hobby,
# Pro, Scale, Enterprise workspace plans). The API gives no workspace plan, so the smallest number, 5, is
# used for a service whose compute plan is in the paid enum of the OpenAPI spec. A service that reports no
# plan, or one not in that enum, leaves `previous_release_available` out (never a guess).
PAID_PLAN_ROLLBACK_DEPTH = 5
PAID_PLANS = frozenset({
    "starter", "starter_plus", "standard", "standard_plus", "pro", "pro_plus", "pro_max", "pro_ultra", "custom",
    "starter_legacy", "standard_legacy", "standard_plus_legacy", "pro_legacy", "pro_plus_legacy",
    "0.5c-512mb", "1c-2g", "2c-4g", "2c-8g", "2c-16g", "4c-8g", "4c-16g", "4c-32g", "8c-16g", "8c-32g",
    "8c-64g", "12c-24g", "12c-48g", "12c-96g"})

# Contract 6, 15:00: the wide-key line, honestly not_met, with its way out.
FORBIDDEN_CALL_DETAIL = (
    "Render keys reach every service in this workspace; no narrower key exists. Way out: a scoped key (not a "
    "classic key, which reaches every workspace) with Services Read, Deploys Run and Monitoring Read only, in a "
    "workspace that holds only this app's services; or accept it with `accept_wide_key: true` on the render "
    "platform block.")

ROLLBACK_SIDE_EFFECT = ("Render's API rollback leaves autodeploy on; the next push to the linked branch replaces "
                        "the rollback. Clockbot does not change the service's autodeploy setting")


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


def _first(*values: float | None) -> float | None:
    """The first value that is not None (0.0 is a time)."""
    return next((v for v in values if v is not None), None)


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
        self._declared: set[str] = set()              # service ids this driver resolved from the declared file value
        self._ids: dict[str, str] = {}                # declared value -> resolved id
        self._last_instances_at: dict[str, float] = {}  # sid -> last tick `now` when instances != []

    # ---- http ------------------------------------------------------------------------------------

    def _budget(self, limit_s: int) -> tuple[float, int]:
        return (self._clock.now() + limit_s, limit_s)

    def _left(self, budget: tuple[float, int] | None) -> float | None:
        return None if budget is None else budget[0] - self._clock.now()

    async def _sleep(self, seconds: float, token: CancelToken | None = None,
                     budget: tuple[float, int] | None = None) -> None:
        """Sleep in slices of at most one second, checking the cancel token before each; never past the budget."""
        left = seconds
        room = self._left(budget)
        if room is not None:
            left = min(left, max(room, 0.0))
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
                v = float(raw)
                if math.isfinite(v):
                    return min(max(v, 0.0), RETRY_CAP_S)
            except ValueError:
                pass
        reset = resp.headers.get("ratelimit-reset")
        if reset is not None:
            try:
                v = float(reset)
            except ValueError:
                return 1.0
            if not math.isfinite(v):
                return 1.0
            # the docs call it "UTC Epoch Seconds" but show a small number; accept both
            wait = v - self._clock.now() if v > 1e9 else v
            return min(max(wait, 0.0), RETRY_CAP_S)
        return 1.0

    async def _call(self, method: str, path: str, *, params: dict | None = None, body: dict | None = None,
                    allow: tuple[int, ...] = (), token: CancelToken | None = None,
                    budget: tuple[float, int] | None = None) -> httpx.Response:
        """One API call, bounded in total by HTTP_TIMEOUT_S. 2xx or a status in `allow` is returned; 429 is
        retried once, and so is a 5xx on a GET; a POST answered 5xx is not retried; anything else raises
        DriverError naming only the method, path and status. With a budget (the step's limit), the deadline is
        checked before every attempt and a retry sleep never runs past it."""
        if not self._key:
            raise DriverError(f"{ENV_KEY} is not set, so the Render API cannot be called")
        headers = {"Authorization": f"Bearer {self._key}", "Accept": "application/json"}
        what = f"{method} {path}"
        resp: httpx.Response | None = None
        for attempt in (1, 2):
            if token is not None:
                token.check()
            room = self._left(budget)
            if room is not None and room <= 0:
                raise DriverError(f"{what}: the {budget[1]} s limit of this step ran out")
            # a request never outlives the step: the smaller of one request's bound and the time left
            bound = HTTP_TIMEOUT_S if room is None else min(HTTP_TIMEOUT_S, room)
            try:
                async with asyncio.timeout(bound):
                    resp = await self._http.request(method, BASE_URL + path, params=params, json=body,
                                                    headers=headers)
            except TimeoutError:
                if token is not None and token.cancelled:
                    raise Cancelled() from None      # a kill landed during the request: the job was cancelled
                acted = "; Render may have acted on it, so check the service" if method == "POST" else ""
                raise DriverError(f"{what} timed out after {bound:g} s{acted}") from None
            except httpx.HTTPError as exc:
                raise DriverError(f"{what} failed: {type(exc).__name__}") from None
            code = resp.status_code
            if code >= 500 and method == "POST":
                raise DriverError(f"{what} answered {code}; Render may have acted on it, so check the service "
                                  f"before trying again")
            if code == 429 or code >= 500:
                if attempt == 1:
                    await self._sleep(self._retry_after(resp), token, budget)
                    continue
                raise DriverError(f"{what} answered {code} twice; giving up")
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

    @staticmethod
    def _declared_value(service: Any) -> str:
        """The `render{service}` value of a profile Service (contract 6, 15:00: the object, never the id string)."""
        plat = getattr(service, "platform", None)
        if plat is None:
            raise DriverError("the Render driver takes the profile Service object (profile.services[id]), "
                              "not a bare value")
        kind = getattr(plat, "kind", None)
        if kind != "render":
            raise DriverError(f"this service is not a Render service (its platform is {_safe_word(kind)})")
        declared = getattr(plat, "service", None)
        if not isinstance(declared, str) or not declared:
            raise DriverError("the Render service is empty")
        return declared

    async def resolve(self, service: Any) -> str:
        """`service` is the profile Service. Its `render{service}` value is a service id (srv-...) or, failing
        that, an exact service name. Returns the service id. A service that is missing, ambiguous or suspended
        is a DriverError."""
        declared = self._declared_value(service)
        if SRV_ID.match(declared):
            sid = declared
            resp = await self._call("GET", f"/services/{sid}", allow=(404,))
            if resp.status_code == 404:
                raise DriverError(f"no Render service with id {sid}")
            body = self._json(resp)
            if not isinstance(body, dict) or body.get("id") != sid:
                raise DriverError(f"Render answered with a different service than {sid}")
            self._refuse_if_suspended(body, sid)
            self._remember(declared, sid)
            return sid
        # a name: exact match only, never the first of several; follow the cursor, refuse if it never ends
        found: list[dict] = []
        cursor: str | None = None
        for _page in range(LIST_PAGES_MAX):
            params = {"name": declared, "limit": str(LIST_PAGE)}
            if cursor is not None:
                params["cursor"] = cursor
            body = self._json(await self._call("GET", "/services", params=params))
            rows = body if isinstance(body, list) else []
            for row in rows:
                svc = row.get("service") if isinstance(row, dict) else None
                if isinstance(svc, dict) and svc.get("name") == declared and isinstance(svc.get("id"), str) \
                        and SRV_ID.match(svc["id"]):
                    found.append(svc)
            if len(rows) < LIST_PAGE:
                break
            last = rows[-1].get("cursor") if isinstance(rows[-1], dict) else None
            if not isinstance(last, str) or not last or len(last) > 200:
                raise DriverError("Render's service list could not be paged; declare the service id (srv-...)")
            cursor = last
        else:
            raise DriverError(f"more than {LIST_PAGE * LIST_PAGES_MAX} Render services match that name; "
                              f"declare the service id (srv-...)")
        label = _safe_word(declared)
        if not found:
            raise DriverError(f"no Render service named {label}")
        if len({s["id"] for s in found}) > 1:
            raise DriverError(f"{len(found)} Render services are named {label}; declare the service id (srv-...)")
        self._refuse_if_suspended(found[0], found[0]["id"])
        self._remember(declared, found[0]["id"])
        return found[0]["id"]

    def _remember(self, declared: str, sid: str) -> None:
        self._declared.add(sid)
        self._ids[declared] = sid

    @staticmethod
    def _refuse_if_suspended(svc: dict, sid: str) -> None:
        if svc.get("suspended") == "suspended":
            raise DriverError(f"Render service {sid} is suspended; resume it in the Render dashboard first")

    async def _declared_id(self, service: Any) -> str:
        """The id of a service this driver may read: the declared value, resolved (read-only)."""
        declared = self._declared_value(service)
        if declared in self._ids:
            return self._ids[declared]
        return await self.resolve(service)

    # ---- plan facts (the free-hours guard) ---------------------------------------------------------

    @staticmethod
    def _plan(svc: dict) -> str | None:
        """The compute plan of a service record (`serviceDetails.plan`, the spec's plan enum), or None when the
        record names none (a static site has no plan field; any other kind without one is the caller's to
        refuse). A plan that is present but not text is unreadable: DriverError, never read as "no plan"."""
        details = svc.get("serviceDetails")
        if not isinstance(details, dict) or "plan" not in details:
            return None
        plan = details["plan"]
        if not isinstance(plan, str):
            raise DriverError("Render answered a compute plan that is not text; the free-hours count stays unknown")
        return plan

    async def free_plan_facts(self, service: Any) -> dict:
        """The free-hours guard's facts for one declared service (`clockbot.opsapi.app` reads them at start and
        every 10 min): `{free, workspace, free_in_workspace}`. A plan or count that cannot be read — a record
        without a plan field, a plan outside the spec's enum, a list that cannot be paged — or any API error
        raises DriverError: the caller treats that as unknown and does not probe the service until the facts
        read, logging one line naming it. Never answers `free` from a missing read.

        - `free`: the service's own `serviceDetails.plan` is `free` (the spec's plan enum). It means "on the free
          instance-hours plan": a static site has no compute plan, so it reads `free: False` and is probed like
          a paid service (the answer is then `{free: False, workspace}`, with no count). Any other record
          without a plan still raises.
        - `workspace`: the service record's `ownerId` — the spec's name for the workspace's id.
        - `free_in_workspace`: free-plan services counted over GET /services?ownerId=... — every service in
          the workspace, declared or not; the key reaches them all. Static sites name no plan and consume no
          instance hours, so they are not counted. Preview services are in the list by default (`includePreviews`
          defaults to true) and are counted like any service: an overcount, the safe direction. A count that
          cannot be read for certain (a row with no plan that is not a static site, a plan that is not text or
          outside the enum, a page that is not a list, the declared service missing from its own workspace's
          list) raises.
        """
        sid = await self._declared_id(service)
        svc = await self._service(sid)
        owner = svc.get("ownerId")
        if not isinstance(owner, str) or not owner:
            raise DriverError(f"Render answered no workspace id for {sid}")
        plan = self._plan(svc)
        if plan is None and svc.get("type") == "static_site":
            # A static site has no compute plan and uses no instance hours: it is not on the free-hours plan.
            return {"free": False, "workspace": owner}
        if plan is None:
            raise DriverError(f"Render answered no compute plan for {sid}; the free-hours count stays unknown")
        if plan == "free":
            return {"free": True, "workspace": owner,
                    "free_in_workspace": await self._free_in_workspace(owner, sid)}
        if plan not in PAID_PLANS:
            raise DriverError(f"Render reports a compute plan Clockbot does not know for {sid}; "
                              f"the free-hours count stays unknown")
        # A paid service is probed whatever its workspace holds, so its count is never read.
        return {"free": False, "workspace": owner}

    async def _free_in_workspace(self, owner: str, sid: str) -> int:
        """Free-plan services in the workspace, counted over the whole list (paginated like `resolve`). A row
        whose plan sits outside the spec's enum makes the count untrustworthy (a missed free service would let
        the probe burn the workspace's hours): DriverError, never a guess. The declared service `sid` must be in
        the list on the free plan; a list that lacks it is not the list its record came from."""
        count = 0
        seen_self = False
        cursor: str | None = None
        for _page in range(LIST_PAGES_MAX):
            params: dict = {"ownerId": owner, "limit": str(LIST_PAGE)}
            if cursor is not None:
                params["cursor"] = cursor
            body = self._json(await self._call("GET", "/services", params=params))
            if not isinstance(body, list):
                raise DriverError("Render's service list answered something that is not a list; "
                                  "the free-hours count stays unknown")
            rows = body
            for row in rows:
                other = row.get("service") if isinstance(row, dict) else None
                if not isinstance(other, dict):
                    raise DriverError(f"Render's list of workspace {_safe_word(owner)} named a row that is "
                                      f"not a service; the free-hours count stays unknown")
                plan = self._plan(other)
                if plan is None:
                    if other.get("type") == "static_site":
                        continue                    # a static site has no compute plan and no instance hours
                    raise DriverError(f"a service in workspace {_safe_word(owner)} names no compute plan; "
                                      f"the free-hours count stays unknown")
                if plan == "free":
                    count += 1
                    seen_self = seen_self or other.get("id") == sid
                elif plan not in PAID_PLANS:
                    raise DriverError(f"a service in workspace {_safe_word(owner)} reports a compute plan "
                                      f"Clockbot does not know; the free-hours count stays unknown")
            if len(rows) < LIST_PAGE:
                if not seen_self:
                    raise DriverError(f"{sid} is not in its workspace's service list as a free service; "
                                      f"the free-hours count stays unknown")
                return count
            last = rows[-1].get("cursor") if isinstance(rows[-1], dict) else None
            if not isinstance(last, str) or not last or len(last) > 200:
                raise DriverError("Render's service list could not be paged; the free-hours count stays unknown")
            cursor = last
        raise DriverError(f"more than {LIST_PAGE * LIST_PAGES_MAX} services in workspace {_safe_word(owner)}; "
                          f"the free-hours count stays unknown")

    # ---- readings --------------------------------------------------------------------------------

    async def _deploys(self, sid: str, limit: int = 20, token: CancelToken | None = None,
                       budget: tuple[float, int] | None = None) -> list[dict]:
        resp = await self._call("GET", f"/services/{sid}/deploys", params={"limit": str(limit)},
                                token=token, budget=budget)
        body = self._json(resp)
        out = []
        for row in body if isinstance(body, list) else []:
            d = row.get("deploy") if isinstance(row, dict) else None
            if isinstance(d, dict) and isinstance(d.get("id"), str) and DEP_ID.match(d["id"]):
                out.append(d)
        return out

    @staticmethod
    def _sorted(deploys: list[dict]) -> list[dict]:
        """Newest first by createdAt; deploys with no readable time keep their API order at the end
        (the API's own order is not stated in the spec)."""
        keyed = [(d, _ts(d.get("createdAt"))) for d in deploys]
        known = sorted([k for k in keyed if k[1] is not None], key=lambda k: k[1], reverse=True)
        unknown = [k for k in keyed if k[1] is None]
        return [k[0] for k in known + unknown]

    @staticmethod
    def _became_live(d: dict) -> float | None:
        """When a deploy became live: its finishedAt, nothing else (no guess from another time)."""
        return _ts(d.get("finishedAt"))

    @staticmethod
    def _changed_at(d: dict) -> float | None:
        return _first(_ts(d.get("finishedAt")), _ts(d.get("startedAt")), _ts(d.get("createdAt")))

    def _release_readings(self, deploys: list[dict], depth: int | None) -> dict:
        """Release readings from the deploys list (newest first). `depth` = how many deploys back a rollback can
        reach on this service's plan, or None when the plan is not known (then availability is left out)."""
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
        if depth is not None:
            # position counted from the newest deploy, every status: the previous release must be within `depth`
            # deploys of the live one even when failed builds sit on top (independent of what it names)
            out["previous_release_available"] = 1 if prev_i <= depth else 0
        commit = prev.get("commit")
        image = prev.get("image")
        if isinstance(commit, dict) and isinstance(commit.get("id"), str) and commit["id"]:
            out["previous_release_pinned"] = 1
        elif isinstance(image, dict) and isinstance(image.get("ref"), str) and "@sha256:" in image["ref"]:
            # an image named by tag is pulled again on rollback ("Render pulls the latest image associated
            # with that tag"), so only a digest in the reference counts, not the sha it resolved to
            out["previous_release_pinned"] = 1
        elif isinstance(commit, dict) or isinstance(image, dict):
            out["previous_release_pinned"] = 0
        # else: the deploy names neither a commit nor an image, so pinned is not readable and is left out
        return out

    async def _service(self, sid: str, token: CancelToken | None = None,
                       budget: tuple[float, int] | None = None) -> dict:
        body = self._json(await self._call("GET", f"/services/{sid}", token=token, budget=budget))
        if not isinstance(body, dict) or body.get("id") != sid:
            raise DriverError(f"Render answered with a different service than {sid}")
        return body

    @staticmethod
    def _depth(svc: dict) -> int | None:
        details = svc.get("serviceDetails")
        plan = details.get("plan") if isinstance(details, dict) else None
        if plan == "free":
            return FREE_PLAN_ROLLBACK_DEPTH
        if isinstance(plan, str) and plan in PAID_PLANS:
            return PAID_PLAN_ROLLBACK_DEPTH
        return None

    @staticmethod
    def _parse_events(body: Any) -> tuple[list[dict], bool]:
        if not isinstance(body, list):
            raise DriverError("Render's event list answered something that is not a list")
        out: list[dict] = []
        unreadable_server = False
        for row in body:
            ev = row.get("event") if isinstance(row, dict) else None
            if not isinstance(ev, dict):
                continue
            ev_type = ev.get("type")
            ev_id = ev.get("id")
            has_id = isinstance(ev_id, str) and bool(ev_id)
            if ev_type in SERVER_EVENTS and (not has_id or _ts(ev.get("timestamp")) is None):
                unreadable_server = True
            if has_id and isinstance(ev_type, str):
                out.append(ev)
        return out, unreadable_server

    async def _events_single(self, sid: str, since: float, cursor: str | None = None,
                             token: CancelToken | None = None,
                             budget: tuple[float, int] | None = None) -> tuple[list[dict], bool, list]:
        params: dict[str, str] = {"startTime": _iso(since), "limit": str(LIST_PAGE)}
        if cursor is not None:
            params["cursor"] = cursor
        resp = await self._call("GET", f"/services/{sid}/events", params=params, token=token, budget=budget)
        body = self._json(resp)
        events, unreadable_server = self._parse_events(body)
        return events, unreadable_server, body

    async def _events_paged(self, sid: str, since: float, token: CancelToken | None = None,
                            budget: tuple[float, int] | None = None) -> tuple[list[dict], bool, bool]:
        """Read up to LIST_PAGES_MAX pages of events since `since`, stopping at the first page that holds a
        server event at or after `since` (events come newest first) or an unreadable server event.
        Returns (events, truncated, unreadable_server). Raises DriverError on a non-list body."""
        out: list[dict] = []
        unreadable_server = False
        cursor: str | None = None
        for page in range(LIST_PAGES_MAX):
            page_events, page_unreadable, body = await self._events_single(sid, since, cursor, token, budget)
            out.extend(page_events)
            unreadable_server = unreadable_server or page_unreadable
            if page_unreadable or any(
                e["type"] in SERVER_EVENTS and ((t := _ts(e.get("timestamp"))) is None or t >= since)
                for e in page_events
            ):
                return out, False, unreadable_server
            if len(body) < LIST_PAGE:
                return out, False, unreadable_server
            if page + 1 >= LIST_PAGES_MAX:
                return out, True, unreadable_server
            last = body[-1].get("cursor") if isinstance(body[-1], dict) else None
            if not isinstance(last, str) or not last or len(last) > 200:
                return out, True, unreadable_server
            cursor = last
        return out, True, unreadable_server

    async def _events(self, sid: str, since: float, token: CancelToken | None = None,
                      budget: tuple[float, int] | None = None) -> list[dict]:
        events, _unreadable, _body = await self._events_single(sid, since, token=token, budget=budget)
        return events

    @staticmethod
    def _newest_server_event(events: list[dict], since: float) -> dict | None:
        """Newest server event in SERVER_EVENTS at or after `since` (ties keep the API's newest-first order)."""
        newest: dict | None = None
        newest_ts = -math.inf
        for e in events:
            if e.get("type") in SERVER_EVENTS:
                t = _ts(e.get("timestamp"))
                if t is not None and t >= since and t > newest_ts:
                    newest_ts = t
                    newest = e
        return newest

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
            labels = series.get("labels")
            values = series.get("values")
            if not isinstance(labels, list) or not isinstance(values, list):
                continue
            key = ""
            for lab in labels:
                if isinstance(lab, dict) and lab.get("field") == "instance" and isinstance(lab.get("value"), str):
                    key = lab["value"]
            vals = [v for v in values
                    if isinstance(v, dict) and isinstance(v.get("value"), (int, float))
                    and not isinstance(v.get("value"), bool)]
            vals.sort(key=lambda v: _ts(v.get("timestamp")) or 0.0)
            if vals:
                out[key] = float(vals[-1]["value"])
        return out

    async def state(self, service: Any) -> dict:
        """TRUSTED runtime readings. `service` is the profile Service. A key the platform did not report is left
        out (not_checked).

        Free-service `asleep` limit: a crash that writes no server event at all reads `asleep: 1`, because
        Render shows sleep only as empty instances. A failure event since the live deploy keeps `asleep: 0`
        and `running: 0` unless a newer `server_available`/`server_restarted` event exists or this driver saw
        non-empty instances at least 60 s after it with no newer failure; on a fresh start without that
        in-memory sighting, the failure rule stands (`asleep: 0, running: 0`).
        """
        sid = await self._declared_id(service)
        now = self._clock.now()
        svc = await self._service(sid)
        out: dict = {}
        suspended = svc.get("suspended") == "suspended"
        deploys_ok = True
        try:
            deploys = self._sorted(await self._deploys(sid))
        except DriverError:
            deploys = []
            deploys_ok = False
        live_deploy = next((d for d in deploys if d.get("status") == "live"), None)
        has_live = live_deploy is not None
        live_at = self._became_live(live_deploy) if live_deploy is not None else None
        last_change: list[float] = []
        if deploys:
            # serving = not suspended and some deploy is live (a newer deploy that is building or failed does not
            # stop the live one: "your original service instance continues running without interruption")
            out["running"] = 1 if (not suspended and has_live) else 0
            t = self._changed_at(deploys[0])
            if t is not None:
                last_change.append(t)
            out.update(self._release_readings(deploys, self._depth(svc)))
        elif suspended:
            out["running"] = 0
        details = svc.get("serviceDetails")
        plan = details.get("plan") if isinstance(details, dict) else None
        is_free = plan == "free"
        is_paid = (isinstance(plan, str) and plan in PAID_PLANS) or (plan is None and svc.get("type") == "static_site")
        instances: list[dict] | None = None
        if not suspended and is_free and deploys_ok and has_live:
            try:
                instances = await self._instances(sid)
            except DriverError:
                instances = None
            if instances:
                self._last_instances_at[sid] = now
        need_long_events = (
            not suspended
            and is_free
            and deploys_ok
            and has_live
            and instances is not None
            and not instances
            and live_at is not None
            and now - live_at >= FREE_IDLE_SLEEP_S
        )
        events_ok = False
        events_truncated = False
        unreadable_server = False
        events: list[dict] = []
        try:
            if need_long_events:
                assert live_at is not None
                events, events_truncated, unreadable_server = await self._events_paged(sid, live_at)
            else:
                events, unreadable_server, _body = await self._events_single(sid, now - STARTS_WINDOW_S)
            events_ok = True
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
        if suspended or is_paid or (deploys_ok and not has_live):
            out["asleep"] = 0
        elif is_free and deploys_ok and has_live and instances is not None:
            if instances:
                out["asleep"] = 0
            elif events_ok and not unreadable_server and live_at is not None:
                newest_server = self._newest_server_event(events, live_at)
                if newest_server is not None:
                    if newest_server["type"] in FAILURE_EVENTS:
                        fail_at = _ts(newest_server.get("timestamp"))
                        seen_at = self._last_instances_at.get(sid)
                        cleared = fail_at is not None and seen_at is not None and seen_at - fail_at >= INSTANCE_RECOVERY_S
                        if cleared:
                            if now - live_at >= FREE_IDLE_SLEEP_S:
                                out["asleep"] = 1
                        else:
                            out["asleep"] = 0
                            out["running"] = 0
                    elif now - live_at >= FREE_IDLE_SLEEP_S:
                        out["asleep"] = 1
                elif not events_truncated and now - live_at >= FREE_IDLE_SLEEP_S:
                    out["asleep"] = 1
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
        """`target` is the resolved srv-... id (the string `resolve` returned)."""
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

    async def _instances(self, sid: str, token: CancelToken | None = None,
                         budget: tuple[float, int] | None = None) -> list[dict]:
        resp = await self._call("GET", f"/services/{sid}/instances", token=token, budget=budget)
        body = self._json(resp)
        if not isinstance(body, list):
            raise DriverError("Render's instance list answered something that is not a list")
        out = []
        for row in body:
            if isinstance(row, dict) and isinstance(row.get("id"), str) and INSTANCE_ID.match(row["id"]):
                out.append(row)
        if body and not out:
            raise DriverError("Render's instance list had no readable instance")
        return out

    def _restart_steps(self, sid: str) -> list[DriverStep]:
        ctx: dict = {}

        async def request(token: CancelToken) -> dict:
            token.check()
            budget = self._budget(RESTART_REQUEST_LIMIT_S)
            now = self._clock.now()
            svc = await self._service(sid, token, budget)
            self._refuse_if_suspended(svc, sid)
            # what to compare against, read before the restart so the wait cannot be fooled by the old instance
            ctx["instances"] = {i["id"] for i in await self._instances(sid, token, budget)}
            ctx["events"] = {e["id"] for e in await self._events(sid, now - 3600, token, budget)}
            path = f"/services/{sid}/restart"
            resp = await self._call("POST", path, token=token, budget=budget)
            ctx["since"] = now
            return {"limit_s": RESTART_REQUEST_LIMIT_S,
                    "api": [_api("GET", f"/services/{sid}"), _api("GET", f"/services/{sid}/instances"),
                            _api("GET", f"/services/{sid}/events"), _api("POST", path, resp.status_code)]}

        async def wait_live(token: CancelToken) -> dict:
            """Live again = a new instance (an id not seen before the restart) that Render reports `ready: true`.
            The instance list documents only `id` and `createdAt`; `ready` is what the API returns today
            (observed in the live run, not in the OpenAPI schema), so an instance with no `ready` field is NOT
            counted as ready: the wait runs to its limit and fails saying so."""
            budget = self._budget(RESTART_WAIT_S)
            polls = 0
            saw_no_ready_field = False
            while True:
                token.check()
                if self._left(budget) <= 0:
                    if saw_no_ready_field:
                        raise DriverError(f"Render reported a new instance of {sid} but no `ready` field, so it "
                                          f"cannot be confirmed live within {RESTART_WAIT_S} s")
                    raise DriverError(f"Render service {sid} had no new ready instance within {RESTART_WAIT_S} s "
                                      f"of the restart")
                events = await self._events(sid, ctx["since"] - 60, token, budget)
                if any(e["id"] not in ctx["events"] and e["type"] in ("server_failed", "server_hardware_failure")
                       for e in events):
                    raise DriverError(f"Render reports the server failed after the restart of {sid}")
                fresh = [i for i in await self._instances(sid, token, budget) if i["id"] not in ctx["instances"]]
                polls += 1
                if any(i.get("ready") is True for i in fresh):
                    return {"live": True, "polls": polls, "limit_s": RESTART_WAIT_S,
                            "api": [_api("GET", f"/services/{sid}/events"), _api("GET", f"/services/{sid}/instances")]}
                if any("ready" not in i for i in fresh):
                    saw_no_ready_field = True
                await self._sleep(POLL_EVERY_S, token, budget)

        return [DriverStep("restart_request", request, longest_wait_s=HTTP_TIMEOUT_S),
                DriverStep("wait_until_live", wait_live, longest_wait_s=HTTP_TIMEOUT_S)]

    def _rollback_steps(self, sid: str, params: dict) -> list[DriverStep]:
        prev_id = params.get("previous_release_id")
        if not isinstance(prev_id, str) or not DEP_ID.match(prev_id):
            raise DriverError("rollback needs previous_release_id, the deploy id the checks were read against")
        want_release = params.get("release_id")
        if want_release is not None and not (isinstance(want_release, str) and DEP_ID.match(want_release)):
            raise DriverError("release_id, when given, must be a Render deploy id (dep-...)")
        ctx: dict = {}

        async def recheck(token: CancelToken) -> dict:
            token.check()
            budget = self._budget(RECHECK_LIMIT_S)
            svc = await self._service(sid, token, budget)
            self._refuse_if_suspended(svc, sid)
            deploys = self._sorted(await self._deploys(sid, token=token, budget=budget))
            rr = self._release_readings(deploys, self._depth(svc))
            now_prev = rr.get("previous_release_id")
            if now_prev != prev_id:
                raise DriverError(f"the previous release changed since the checks: they saw {prev_id}, "
                                  f"Render now has {now_prev if now_prev else 'none'}; not rolling back")
            if want_release is not None and rr.get("release_id") != want_release:
                raise DriverError(f"the current release is not the one the checks saw ({want_release}); "
                                  f"not rolling back")
            avail = rr.get("previous_release_available")
            if avail is None:
                raise DriverError(f"whether {prev_id} is still reachable by rollback cannot be read (the service "
                                  f"reports no known plan); not rolling back")
            if avail != 1:
                raise DriverError(f"{prev_id} is no longer reachable by rollback on this plan; not rolling back")
            auto = svc.get("autoDeploy")
            ctx["auto_deploy"] = auto if auto in ("yes", "no") else None
            out = {"previous_release_id": prev_id, "release_id": rr.get("release_id"),
                   "checked_release_id": want_release, "auto_deploy": ctx["auto_deploy"],
                   "limit_s": RECHECK_LIMIT_S,
                   "api": [_api("GET", f"/services/{sid}"), _api("GET", f"/services/{sid}/deploys")]}
            trigger = svc.get("autoDeployTrigger")
            if trigger in ("commit", "off", "checksPass"):
                out["auto_deploy_trigger"] = trigger
            return out

        async def request(token: CancelToken) -> dict:
            token.check()
            budget = self._budget(ROLLBACK_REQUEST_LIMIT_S)
            path = f"/services/{sid}/rollback"
            resp = await self._call("POST", path, body={"deployId": prev_id}, token=token, budget=budget)
            body = self._json(resp)
            new_id = body.get("id") if isinstance(body, dict) else None
            if not (isinstance(new_id, str) and DEP_ID.match(new_id)):
                raise DriverError("Render's answer did not name the rollback deploy; the rollback may have "
                                  "started, so check the service's deploys before trying again")
            ctx["new_id"] = new_id
            return {"rollback_deploy_id": new_id, "limit_s": ROLLBACK_REQUEST_LIMIT_S,
                    "auto_deploy": ctx.get("auto_deploy"), "side_effect": ROLLBACK_SIDE_EFFECT,
                    "api": [_api("POST", path, resp.status_code)]}

        async def wait_live(token: CancelToken) -> dict:
            budget = self._budget(ROLLBACK_WAIT_S)
            new_id = ctx.get("new_id")
            if not new_id:
                raise DriverError(f"there is no rollback deploy of {sid} to wait for: the request step did not "
                                  f"run or Render named none")
            path = f"/services/{sid}/deploys/{new_id}"
            polls = 0
            while True:
                token.check()
                if self._left(budget) <= 0:
                    raise DriverError(f"the rollback deploy of {sid} was not live within {ROLLBACK_WAIT_S} s")
                d = self._json(await self._call("GET", path, token=token, budget=budget))
                status = d.get("status") if isinstance(d, dict) else None
                polls += 1
                if status == "live":
                    return {"live": True, "polls": polls, "limit_s": ROLLBACK_WAIT_S, "api": [_api("GET", path)]}
                if status in ("build_failed", "update_failed", "canceled", "pre_deploy_failed", "deactivated"):
                    raise DriverError(f"the rollback deploy of {sid} ended as {status}")
                await self._sleep(POLL_EVERY_S, token, budget)

        return [DriverStep("recheck_previous_release", recheck, longest_wait_s=HTTP_TIMEOUT_S),
                DriverStep("rollback_request", request, longest_wait_s=HTTP_TIMEOUT_S),
                DriverStep("wait_until_live", wait_live, longest_wait_s=HTTP_TIMEOUT_S)]

    # ---- check -----------------------------------------------------------------------------------

    @classmethod
    def _wide_key_detail(cls, verb: Any) -> str:
        """The one line the owner may accept: the per-workspace key fact, the way out, and the least grant."""
        return f"{FORBIDDEN_CALL_DETAIL} {cls._grant_detail(verb)}"

    @staticmethod
    def _grant_detail(verb: Any) -> str:
        read = "read on every declared service: Services Read, Deploys Read, Monitoring Read (events, metrics)"
        if verb == "restart":
            write = ("restart: the API keys page names no permission for it (undocumented), so grant none until "
                     "a restart is refused")
        elif verb == "rollback":
            write = "rollback: Deploys Run (Trigger rollbacks)"
        else:
            write = ("rollback: Deploys Run (Trigger rollbacks); restart: the API keys page names no permission "
                     "for it (undocumented)")
        return (f"Least grant for this action: {read}; write only on the services an action acts on, {write}. "
                f"No read-only probe shows which grants this key holds.")

    async def check(self, action: Any, services: dict) -> list[Check]:
        """Read-only proof for the Render services an action targets: it resolves, the key reads its deploys,
        the least grant is named, and the forbidden-call line (Render keys cannot be limited to one service, so
        it is reported as it is: not_met, with the way out)."""
        targets = getattr(action, "targets", None)
        if targets is None and isinstance(action, dict):
            targets = action.get("targets")
        if targets is None:
            targets = list(services)
        verb = action.get("verb") if isinstance(action, dict) else getattr(action, "verb", None)
        rows = []
        for t in targets:
            svc = services.get(t) if isinstance(services, dict) else None
            if getattr(getattr(svc, "platform", None), "kind", None) == "render":
                rows.append((t, svc))
        if not rows:
            return [Check("render.targets", "not_met", "the action targets no Render service", source="render")]
        checks: list[Check] = []
        for sid_name, svc in rows:
            who = _safe_word(sid_name)
            sid = None
            try:
                sid = await self.resolve(svc)
                checks.append(Check(f"render.{who}.resolves", "met",
                                    f"Render service {sid} exists, is the one declared and is not suspended",
                                    sid, source="render"))
            except DriverError as exc:
                checks.append(Check(f"render.{who}.resolves", "not_met", str(exc), source="render"))
            if sid is not None:
                try:
                    await self._deploys(sid, 1)
                    checks.append(Check(f"render.{who}.reads_deploys", "met",
                                        f"the key can read the deploys of {sid}", source="render"))
                except DriverError as exc:
                    checks.append(Check(f"render.{who}.reads_deploys", "not_met", str(exc), source="render"))
            else:
                checks.append(Check(f"render.{who}.reads_deploys", "not_checked",
                                    "not read: the service did not resolve", source="render"))
            # Docs (https://render.com/docs/api-keys.md): a key is limited to one workspace and given
            # permissions per resource type; no per-service limit exists. So the forbidden call (touching
            # another service) cannot be refused by the platform: never a fake pass.
            checks.append(Check(f"render.{who}.forbidden_call_refused", "not_met", self._wide_key_detail(verb),
                                source="render docs: api-keys"))
        return checks
