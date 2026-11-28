"""The demo router driver (`kind: demo`, `role: router`).

It talks to the sandbox platform's admin app (`sandbox/platform/app.py`): GET /active and /ledger for readings,
POST /switch-back for the one rollback step, and one forbidden call (POST /deploy with the Clockbot key) in `check`.
It supplies steps and TRUSTED numbers and never decides (contract section 6, 15:00 settlement).

Contract shape:
- `Driver(settings, http=None, clock=None)`; `settings` is the router's `platform:` block (a mapping or the
  loaded `Demo` block). The key is read once, here, from the env var the block names (`env=` replaces os.environ
  for tests). It never appears in a step result, a reason, a check detail or a log line.
- `resolve(service)` and `state(service)` take the profile's `Service` object. A bare id string, or a Service
  whose platform is not a demo router, is refused with DriverRefused.
- `state` returns numbers (and the id-shaped release names) read from the platform's own record; a value it cannot
  read is left out, so that reading is not_checked.
- `steps("rollback", target, params)` builds probe_previous_1..N, flip, confirm. Each step is a `DemoStep`:
  a `DriverStep` that also names its own `limit_s` and a `cancel_text`.
- The colours' own health URLs come from the profile, so `bind(profile)` (or `services=`) must run before
  `steps`, and before `state` can read `previous_release_warm`.

The shop colours (restart, compress_logs) run on the product Docker driver; this driver refuses those verbs.
"""
from __future__ import annotations

import asyncio
import math
import os
import re
from dataclasses import dataclass
from typing import Any, Mapping
from urllib.parse import urlsplit

import httpx

from clockbot.drivers.base import Check, DriverError, DriverRefused, DriverStep, SystemClock
from clockbot.opsapi.jobs import CancelToken, StepFailed

# "<colour>:<version>", the shape this router gives a release (blue:v1). Id-shaped, so it is safe to echo.
RELEASE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,31}:[A-Za-z0-9][A-Za-z0-9._-]{0,31}$")
PINNED_RE = re.compile(r"^v[0-9]+$")
_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
# The platform's own wording for what each refusal status means; its response text is never echoed.
_STATUS_HINT = {
    400: "the platform did not accept the request body",
    401: "the platform does not know this key",
    403: "this key is not allowed for that route",
    409: "the platform refuses this switch now",
}


def _echo(value: Any) -> str:
    """A value goes into a message only when id-shaped; anything else is named, not shown."""
    return value if isinstance(value, str) and _ID_RE.match(value) else "<value>"


def _num(v: Any) -> float | None:
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
        return None
    return float(v)


def _as_step_failure(fn):
    """A DriverError inside a step is a failed step (the job runner records StepFailed as `failed`)."""
    async def wrapped(token: CancelToken) -> dict:
        try:
            return await fn(token)
        except DriverError as exc:
            raise StepFailed(str(exc)) from None
    return wrapped


@dataclass
class DemoStep(DriverStep):
    """A DriverStep that names its own total limit and what a kill does to it."""
    limit_s: float = 0.0
    cancel_text: str = ""


@dataclass(frozen=True)
class RouterSettings:
    admin_url: str
    key_env: str
    colors: dict[str, str]          # colour name -> the profile's service id for that colour
    probes: int = 3
    probe_gap_s: float = 2.0
    probe_timeout_s: float = 1.0
    flip_timeout_s: float = 5.0

    @staticmethod
    def parse(block: Any) -> "RouterSettings":
        """From the `platform:` block: a loaded Demo model, a Service, or a plain mapping."""
        plat = getattr(block, "platform", block)
        if isinstance(plat, Mapping):
            raw = dict(plat)
        else:
            raw = dict(getattr(plat, "model_extra", None) or {})
            raw["kind"] = getattr(plat, "kind", None)
        if raw.get("kind") != "demo":
            raise DriverRefused("this driver serves `kind: demo` blocks only; other platforms have their own driver")
        if raw.get("role") != "router":
            raise DriverRefused(
                "the demo driver does the router only (`role: router`); the shop colours run on the docker driver")
        url = raw.get("admin_url")
        parts = urlsplit(url) if isinstance(url, str) else None
        if not parts or parts.scheme not in ("http", "https") or not parts.hostname or parts.query or parts.fragment:
            raise DriverError("the router block needs `admin_url`, an http(s) URL with no query")
        if parts.username or parts.password:
            raise DriverError("`admin_url` must not carry a user or password; the key comes from `key_env`")
        key_env = raw.get("key_env")
        if not isinstance(key_env, str) or not re.fullmatch(r"[A-Z][A-Z0-9_]{1,63}", key_env):
            raise DriverError("the router block needs `key_env`, the name of the env var that holds the key")
        colors = raw.get("colors")
        if (not isinstance(colors, Mapping) or not colors
                or not all(isinstance(k, str) and isinstance(v, str) and _ID_RE.match(k) and _ID_RE.match(v)
                           for k, v in colors.items())):
            raise DriverError("the router block needs `colors`: a map of colour name to service id")
        if len(set(colors.values())) != len(colors):
            raise DriverError("`colors` maps two colours to one service id")
        nums: dict[str, float] = {}
        for name, default, lo, hi in (("probes", 3, 1, 10), ("probe_gap_s", 2.0, 0.0, 30.0),
                                      ("probe_timeout_s", 1.0, 0.1, 10.0), ("flip_timeout_s", 5.0, 0.5, 30.0)):
            v = raw.get(name, default)
            n = _num(v)
            if n is None or not lo <= n <= hi:
                raise DriverError(f"`{name}` must be a number from {lo:g} to {hi:g}")
            nums[name] = n
        return RouterSettings(
            admin_url=url.rstrip("/"), key_env=key_env, colors=dict(colors), probes=int(nums["probes"]),
            probe_gap_s=nums["probe_gap_s"], probe_timeout_s=nums["probe_timeout_s"],
            flip_timeout_s=nums["flip_timeout_s"])


def _is_router(service: Any) -> bool:
    plat = getattr(service, "platform", None)
    if plat is None:
        return False
    if isinstance(plat, Mapping):
        return plat.get("kind") == "demo" and plat.get("role") == "router"
    extra = getattr(plat, "model_extra", None) or {}
    return getattr(plat, "kind", None) == "demo" and extra.get("role") == "router"


class Driver:
    def __init__(self, settings: Any, http: httpx.AsyncClient | None = None, clock: Any = None,
                 env: Mapping[str, str] | None = None, services: Mapping[str, Any] | None = None) -> None:
        self._cfg = RouterSettings.parse(settings)
        self._own_http = http is None
        self._http = http if http is not None else httpx.AsyncClient()
        self._clock = clock if clock is not None else SystemClock()
        self._key = (os.environ if env is None else env).get(self._cfg.key_env, "")
        self._services: dict[str, Any] = dict(services or {})

    async def aclose(self) -> None:
        if self._own_http:
            await self._http.aclose()

    def bind(self, profile: Any) -> None:
        """Called by the registry on build and on reload: the profile's services replace the old ones."""
        self._services = dict(profile.services)

    # ---- the profile's Service object, never an id string -----------------------------------------------
    def _router(self, service: Any) -> None:
        if isinstance(service, (str, bytes)) or not hasattr(service, "platform"):
            raise DriverRefused("resolve and state take the profile's Service object, not an id string")
        if not _is_router(service):
            raise DriverRefused(
                "the demo driver does the router only (`kind: demo`, `role: router`); "
                "the shop colours run on the docker driver")
        plat = getattr(service, "platform")
        raw = plat if isinstance(plat, Mapping) else (getattr(plat, "model_extra", None) or {})
        if str(raw.get("admin_url", "")).rstrip("/") != self._cfg.admin_url:
            raise DriverRefused("this driver is bound to another admin_url than the service names")

    def _health_url(self, colour: str) -> str | None:
        svc = self._services.get(self._cfg.colors.get(colour, ""))
        url = getattr(svc, "health", None)
        return url if isinstance(url, str) and url else None

    # ---- HTTP, always bounded by wait_for so the stated timeout is a real total bound -------------------
    async def _call(self, method: str, url: str, path: str, timeout: float, **kw: Any) -> httpx.Response:
        try:
            return await asyncio.wait_for(self._http.request(method, url, timeout=timeout, **kw), timeout)
        except asyncio.TimeoutError:
            raise DriverError(f"{method} {path}: no answer in {timeout:g} s") from None
        except httpx.HTTPError as exc:
            raise DriverError(f"{method} {path}: {type(exc).__name__}") from None

    async def _admin_json(self, path: str, timeout: float) -> Any:
        r = await self._call("GET", self._cfg.admin_url + path, path, timeout)
        if r.status_code != 200:
            raise DriverError(f"GET {path}: status {r.status_code}")
        try:
            return r.json()
        except ValueError:
            raise DriverError(f"GET {path}: the answer is not JSON") from None

    async def _healthy(self, url: str, timeout: float) -> bool:
        """One health probe: only a 2xx inside the timeout counts. A failure to answer is a 0, not a gap."""
        try:
            r = await asyncio.wait_for(self._http.get(url, timeout=timeout), timeout)
        except (asyncio.TimeoutError, httpx.HTTPError):
            return False
        return 200 <= r.status_code < 300

    # ---- what the platform's record says ---------------------------------------------------------------
    async def _view(self, timeout: float) -> dict[str, Any]:
        active = await self._admin_json("/active", timeout)
        ledger = await self._admin_json("/ledger", timeout)
        colour = active.get("color") if isinstance(active, dict) else None
        entries = ledger.get("entries") if isinstance(ledger, dict) else None
        if not isinstance(colour, str) or colour not in self._cfg.colors or not isinstance(entries, list):
            raise DriverError("GET /active: the answer names no declared colour")
        entries = [e for e in entries if isinstance(e, dict)]
        version = active.get("version") if isinstance(active.get("version"), str) else ""
        since = _num(active.get("since"))
        deploy = next((e for e in reversed(entries) if e.get("kind") == "deploy"), None)
        out: dict[str, Any] = {"colour": colour, "version": version, "since": since, "deploy": deploy,
                               "entries": entries}
        # The platform goes back to the colour the last deploy left, once, and only while that deploy's
        # colour is still the active one (sandbox/platform/app.py: /switch-back).
        prev = None
        if deploy and deploy.get("to_color") == colour:
            frm = deploy.get("from_color")
            if isinstance(frm, str) and frm != colour:
                prev = frm
        out["prev_colour"] = prev
        return out

    @staticmethod
    def _live_s(view: dict[str, Any]) -> float | None:
        """How long the previous colour served before the deploy, from the platform's own ledger entries:
        the deploy time minus the time that colour last became active. None when the ledger does not go back."""
        d, prev = view["deploy"], view["prev_colour"]
        d_ts = _num(d.get("ts"))
        if d_ts is None or prev is None:
            return None
        for e in reversed(view["entries"]):
            if e.get("id") is not None and d.get("id") is not None and not e["id"] < d["id"]:
                continue
            if e.get("kind") in ("deploy", "switch_back") and e.get("to_color") == prev:
                ts = _num(e.get("ts"))
                return max(0.0, d_ts - ts) if ts is not None and ts <= d_ts else None
        return None

    @staticmethod
    def _previous_id(view: dict[str, Any]) -> str | None:
        d = view["deploy"]
        if view["prev_colour"] is None:
            return None
        rid = f"{view['prev_colour']}:{d.get('from_version')}"
        return rid if RELEASE_ID_RE.match(rid) else None

    async def resolve(self, service: Any) -> str:
        self._router(service)
        view = await self._view(self._cfg.flip_timeout_s)
        return self._cfg.colors[view["colour"]]

    async def state(self, service: Any) -> dict[str, Any]:
        self._router(service)
        view = await self._view(self._cfg.flip_timeout_s)
        out: dict[str, Any] = {}
        d = view["deploy"]
        rid = f"{view['colour']}:{view['version']}"
        if RELEASE_ID_RE.match(rid):
            out["release_id"] = rid
        at = _num(d.get("ts")) if view["prev_colour"] is not None else view["since"]
        if at is not None:
            out["release_at"] = at
        # previous_release_available: the platform's own history says it can still go back (a deploy exists and
        # is still the current one). It is NOT a health fact; warm is.
        out["previous_release_available"] = 1 if view["prev_colour"] is not None else 0
        if view["prev_colour"] is None:
            return out
        prev_id = self._previous_id(view)
        if prev_id is not None:
            out["previous_release_id"] = prev_id
            out["previous_release_pinned"] = 1 if PINNED_RE.match(str(d.get("from_version"))) else 0
        live = self._live_s(view)
        if live is not None:
            out["previous_release_live_s"] = live
        url = self._health_url(view["prev_colour"])
        if url is not None:
            out["previous_release_warm"] = 1 if await self._healthy(url, self._cfg.probe_timeout_s) else 0
        return out

    # ---- steps -----------------------------------------------------------------------------------------
    def steps(self, verb: str, target: str, params: dict[str, Any]) -> list[DemoStep]:
        if verb == "rollback":
            return self._rollback_steps(target, params or {})
        if verb in ("restart", "compress_logs"):
            raise DriverRefused(f"the demo driver does the router only; {_echo(verb)} on a shop colour runs on "
                                "the docker driver (declare the colour as `kind: docker`)")
        if verb in ("set_switch", "run_action"):
            raise DriverRefused("the action runner carries out declared actions; the demo driver does not")
        raise DriverRefused(f"the demo driver does rollback only, not {_echo(verb)}")

    def _rollback_steps(self, target: str, params: dict[str, Any]) -> list[DemoStep]:
        cfg = self._cfg
        if not isinstance(target, str) or target not in cfg.colors.values():
            raise DriverRefused("rollback target must be one of the router's own colour services")
        prev_id = params.get("previous_release_id")
        if not isinstance(prev_id, str) or not RELEASE_ID_RE.match(prev_id):
            raise DriverRefused("rollback needs `previous_release_id` (colour:version) from the checks")
        to_colour = prev_id.split(":", 1)[0]
        if to_colour not in cfg.colors:
            raise DriverRefused("previous_release_id names a colour this router does not declare")
        if cfg.colors[to_colour] == target:
            raise DriverRefused("the previous release is the colour that is live now")
        idem = params.get("idempotency_key")
        if not isinstance(idem, str) or not 1 <= len(idem) <= 200:
            raise DriverRefused("rollback needs the request's `idempotency_key`")
        if not self._key:
            raise DriverRefused(f"the router key env var {cfg.key_env} is not set")
        health = self._health_url(to_colour)
        if health is None:
            raise DriverRefused(f"no health URL known for {cfg.colors[to_colour]}: bind the profile first")
        health_path = urlsplit(health).path or "/"
        clock, key = self._clock, self._key
        svc = cfg.colors[to_colour]

        def probe_step(i: int) -> DemoStep:
            limit = (cfg.probe_gap_s if i > 1 else 0.0) + cfg.probe_timeout_s

            async def fn(token: CancelToken) -> dict:
                deadline = clock.now() + limit
                if i > 1:
                    await token.sleep(cfg.probe_gap_s)   # wakes at once on a kill
                token.check()
                left = deadline - clock.now()
                if left <= 0:
                    raise StepFailed(f"probe {i} passed its limit of {limit:g} s")
                ok = await self._healthy(health, min(cfg.probe_timeout_s, left))
                if not ok:
                    raise StepFailed(f"{svc} failed health probe {i} of {cfg.probes}")
                return {"probe": i, "service": svc, "calls": [f"GET {health_path}"], "limit_s": limit}
            return DemoStep(
                f"probe_previous_{i}", _as_step_failure(fn), longest_wait_s=cfg.probe_timeout_s, limit_s=limit,
                cancel_text=("A kill stops this probe before its next request and wakes the wait between probes "
                             f"at once; a probe request already sent is not recalled (at most {cfg.probe_timeout_s:g} s)."))

        flip_limit = 3 * cfg.flip_timeout_s

        async def flip(token: CancelToken) -> dict:
            deadline = clock.now() + flip_limit
            token.check()
            view = await self._view(min(cfg.flip_timeout_s, max(deadline - clock.now(), 0.1)))
            if self._previous_id(view) != prev_id:
                raise StepFailed("the platform's previous release is no longer the one the checks saw; "
                                 "nothing was switched")
            token.check()
            left = deadline - clock.now()
            if left <= 0:
                raise StepFailed(f"flip passed its limit of {flip_limit:g} s; nothing was switched")
            try:
                r = await self._call("POST", cfg.admin_url + "/switch-back", "/switch-back",
                                     min(cfg.flip_timeout_s, left), headers={"X-Platform-Key": key},
                                     json={"to_color": to_colour, "idempotency_key": idem})
            except DriverError as exc:
                raise StepFailed(f"{exc}; the switch may have been done, so confirm was not trusted") from None
            if r.status_code != 200:
                hint = _STATUS_HINT.get(r.status_code, "the platform answered with an error")
                raise StepFailed(f"POST /switch-back refused: status {r.status_code} ({hint})")
            return {"calls": ["GET /active", "GET /ledger", "POST /switch-back"], "status": r.status_code,
                    "to_color": to_colour, "limit_s": flip_limit}

        confirm_limit = cfg.flip_timeout_s

        async def confirm(token: CancelToken) -> dict:
            token.check()
            active = await self._admin_json("/active", confirm_limit)
            if not isinstance(active, dict) or active.get("color") != to_colour:
                raise StepFailed(f"the router did not switch to {_echo(to_colour)}")
            return {"calls": ["GET /active"], "active": to_colour, "limit_s": confirm_limit}

        return [probe_step(i) for i in range(1, cfg.probes + 1)] + [
            DemoStep("flip", _as_step_failure(flip), longest_wait_s=cfg.flip_timeout_s, limit_s=flip_limit,
                     cancel_text=("A kill stops the job before the next request. A request already sent is not "
                                  "recalled: POST /switch-back, once on the wire, is finished by the platform, "
                                  f"for at most {cfg.flip_timeout_s:g} s.")),
            DemoStep("confirm", _as_step_failure(confirm), longest_wait_s=cfg.flip_timeout_s, limit_s=confirm_limit,
                     cancel_text=("A kill stops the job before the read; a read already sent is not recalled "
                                  f"(at most {cfg.flip_timeout_s:g} s).")),
        ]

    # ---- check: read-only probes plus one forbidden call that must be refused --------------------------
    async def check(self, action: Any, services: Mapping[str, Any]) -> list[Check]:
        cfg, src = self._cfg, "demo:" + urlsplit(self._cfg.admin_url).netloc
        verb = getattr(action, "verb", None)
        targets = list(getattr(action, "targets", []) or [])
        routers = [t for t in targets if t in services and _is_router(services[t])]
        if verb != "rollback" or not routers:
            return [Check("verb_supported", "not_met",
                          "the demo driver does rollback on a `role: router` service only; the colours run on "
                          "the docker driver", None, None, src)]
        out: list[Check] = []
        try:
            view = await self._view(cfg.flip_timeout_s)
            out.append(Check("platform_reachable", "met", f"GET /active answers; the active colour is declared",
                             view["colour"], None, src))
        except DriverError as exc:
            out.append(Check("platform_reachable", "not_met", str(exc), None, None, src))
        missing = [c for c, sid in cfg.colors.items()
                   if not getattr(services.get(sid), "health", None)]
        absent = [sid for sid in cfg.colors.values() if sid not in services]
        if absent or missing:
            out.append(Check("colours_declared", "not_met",
                             "every colour needs a declared service with a `health` URL (the rollback probes it); "
                             "missing: " + ", ".join(sorted(_echo(s) for s in absent)
                                                     + sorted(_echo(cfg.colors[c]) for c in missing)),
                             None, None, src))
        else:
            out.append(Check("colours_declared", "met", "every colour is a declared service with a health URL",
                             len(cfg.colors), None, src))
        if not self._key:
            out.append(Check("credential_present", "not_met", f"env var {cfg.key_env} is not set", None, None, src))
            out.append(Check("forbidden_call_refused", "not_checked", "no key to try the forbidden call with",
                             None, None, src))
            return out
        out.append(Check("credential_present", "met", f"env var {cfg.key_env} is set", None, None, src))
        # POST /deploy needs the chaos role. With a bad body, even a key that could deploy changes nothing (400).
        try:
            r = await self._call("POST", cfg.admin_url + "/deploy", "/deploy", cfg.flip_timeout_s,
                                 headers={"X-Platform-Key": self._key}, json={"color": "none"})
        except DriverError as exc:
            out.append(Check("forbidden_call_refused", "not_checked", str(exc), None, None, src))
            return out
        grant = ("least grant: read GET /active and /ledger; write only POST /switch-back "
                 "(the key cannot deploy)")
        if r.status_code == 403:
            out.append(Check("forbidden_call_refused", "met", f"POST /deploy was refused with 403; {grant}",
                             403, 403, src))
        elif r.status_code == 401:
            out.append(Check("forbidden_call_refused", "not_met",
                             "POST /deploy answered 401: the platform does not know this key at all", 401, 403, src))
        else:
            out.append(Check("forbidden_call_refused", "not_met",
                             f"POST /deploy answered {r.status_code}, not 403: this key may reach deploy; "
                             "make a key without the chaos role", r.status_code, 403, src))
        return out


DemoDriver = Driver
