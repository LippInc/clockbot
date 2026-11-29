"""The ops API: the only component with power over the demo stack.

It exposes a closed list of operations with validated parameters, computes every
precondition itself from trusted telemetry, runs each change as a stepped job that a kill can
cancel between steps, and writes its own job log. The agent can ask; this service decides.

Profile mode (`CLOCKBOT_PROFILE=<path>`): the actions, templates and gate come from the setup file (`registry.py`,
`verbs.py`); the templates read the readings source given as `readings` (W1: without one the start is refused, naming
why), whose poll this app runs for as long as it lives (amendment (z23)); alerts come in on
`POST /v1/alerts/in/{source_id}` with that source's own secret, and `/v1/alerts/webhook` is an alias for the file's
one alertmanager source (none or several: 404 naming why). Legacy mode (unset or `legacy`) is today's built-in table,
unchanged; with `CLOCKBOT_PROFILE_SHADOW=<path>` it also logs the file's decision beside each legacy one
(`shadow.py`), and legacy keeps deciding.

What profile mode puts on `app.state` for the agent's read side (`agentview.py`), and only in profile mode:
`profile` (the loaded `clockbot.profile.Profile`), `registry` (the `registry.Registry` in force), `readings` (the
readings source object in force: a reload may replace the one passed as `readings`), `drivers` (dict: service id -> that
service's platform driver object).

Profile mode also carries the built-in alert rules (P5-7). Every alert, whatever its source, is kept through the one
door `clockbot.alerts.intake.AlertIntake` (its `alert` log line first, then the book, then the agent is told); the
built-in rules' `Watcher` (`clockbot.watch.watcher`) hangs on the readings poll as a tick hook, and is built only when
the readings source carries tick hooks (else the start logs `watch_not_started`). A restart restores the log's firing
built-in alerts; a reload goes through `Watcher.reload` (a rule switched off or a target gone is withdrawn, a source
the file outgrows is replaced and its poll restarted); the free-hours guard sets the probe skip at start. `app.state`
also holds `intake`, `watcher` (None without one) and `ledger` (the Clockbot jobs the service track reads).
"""
from __future__ import annotations

import asyncio
import contextlib
import hmac
import json
import logging
import os
import re
import secrets
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable, Literal

import httpx
from fastapi import Body, Depends, FastAPI, Header, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from ..alerts.adapters import ADAPTERS
from ..alerts.book import AlertBook as FileAlertBook
from ..alerts.intake import AlertIntake
from ..alerts.replay import ReplayGuard
from ..alerts.views import agent_view
from ..pages import PageRecord, SendResult, make_sender
from ..pages.record import SIGNATURE_LINE
from ..profile import Profile, ProfileError, Reason, load as load_profile
from ..readings import ReadingsSource
from ..runbooks import load_runbooks
from ..watch import freehours
from ..watch.watcher import JobLedger, Watcher
from . import config, jobs, outbound, pagemask, preconditions as pre, registry as reg, shadow as shadow_mod
from .approvals import Approvals
from .oplog import AlertBook, Lockdown, OpsLog
from .origin import install as guard_origin
from .readings import NoReadings, Reader, settle
from .telemetry import QUERIES, SourceError, Telemetry
from .verbs import RCheck

from .agentview import build_router


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class NoParams(_Strict):
    pass


class ServiceParams(_Strict):
    service: Literal["shop-blue", "shop-green"]


class FlagParams(_Strict):
    name: Literal["log_level", "degraded_mode", "recommendations"]
    value: str

    @model_validator(mode="after")
    def _allowed(self):
        if (self.name, self.value) not in config.FLAG_CHANGES:
            raise ValueError(f"{self.name}={self.value} is not an allowed change")
        return self


OP_PARAMS = {"switch_back": NoParams, "restart_service": ServiceParams, "compress_logs": ServiceParams,
             "set_flag": FlagParams}


class OpRequest(_Strict):
    params: dict = Field(default_factory=dict)
    incident_id: str = Field(pattern=r"^inc-[a-z0-9-]{1,60}$")
    idempotency_key: str = Field(pattern=r"^[A-Za-z0-9._:-]{8,100}$")
    approval_id: str | None = Field(default=None, pattern=r"^ap-[0-9a-f]{8}$")
    reason: str = Field(default="", max_length=300)
    wait_s: float = Field(default=30.0, ge=0, le=60)


class CheckRequest(_Strict):
    params: dict = Field(default_factory=dict)


class PageRequest(_Strict):
    incident_id: str = Field(pattern=r"^inc-[a-z0-9-]{1,60}$")
    kind: Literal["fyi", "decision", "your_turn"]
    title: str = Field(max_length=200)
    lines: list[str] = Field(max_length=80)
    idempotency_key: str = Field(pattern=r"^[A-Za-z0-9._:-]{8,100}$")
    source: Literal["incident", "intake"] = "incident"  # intake pages have their own budget


class ApprovalRequest(_Strict):
    incident_id: str = Field(pattern=r"^inc-[a-z0-9-]{1,60}$")
    op: str
    params: dict = Field(default_factory=dict)
    question: str = Field(max_length=500)
    pick: str = Field(max_length=500)
    readings: list[dict] = Field(default_factory=list, max_length=4)


class Decision(_Strict):
    decision: Literal["approve", "deny"]
    by: str = Field(default="on-call", pattern=r"^[A-Za-z0-9 ._:-]{1,40}$")


class Actor(_Strict):
    by: str = Field(default="dashboard", pattern=r"^[A-Za-z0-9 ._:-]{1,40}$")
    reason: str = Field(default="", max_length=200)


class Anchor(_Strict):
    incident_id: str = Field(pattern=r"^inc-[a-z0-9-]{1,60}$")
    seq: int = Field(ge=0)
    hash: str = Field(pattern=r"^[0-9a-f]{64}$")


class HarnessReset(_Strict):
    epoch: str = Field(pattern=r"^e-[A-Za-z0-9-]{1,60}$")


ACTOR_BY = re.compile(r"[A-Za-z0-9 ._:-]{1,40}")
ACTOR_REASON_MAX = 200
ACTOR_KEYS = {"by", "reason"}
BODY_READ_S = 1.0  # the most a kill or a lockdown waits for its body before locking anyway


async def read_actor(request: Request, default_by: str) -> tuple[str, str, list[str]]:
    """`(by, reason, problems)` of a kill or lockdown body, leniently (contract z31): these two routes need no key
    and lock first, so a body that is not JSON, not an object, has extra keys, a bad `by`, an over-long `reason`
    or a lone surrogate never refuses them. The bad text is dropped and only its kind is named."""
    problems: list[str] = []
    try:
        raw = await asyncio.wait_for(request.body(), BODY_READ_S)
    except Exception:  # a slow or broken sender: lock anyway
        return default_by, "", ["body_unreadable"]
    by, reason = default_by, ""
    if not raw.strip():
        return by, reason, problems
    try:
        doc = json.loads(raw)
    except (ValueError, RecursionError):
        return by, reason, ["body_not_json"]
    if not isinstance(doc, dict):
        return by, reason, ["body_not_an_object"]
    if set(doc) - ACTOR_KEYS:
        problems.append("extra_keys")
    if "by" in doc:
        v = doc["by"]
        if isinstance(v, str) and ACTOR_BY.fullmatch(v):
            by = v
        else:
            problems.append("by")
    if "reason" in doc:
        v = doc["reason"]
        ok = isinstance(v, str) and len(v) <= ACTOR_REASON_MAX
        if ok:
            try:
                v.encode("utf-8")      # a lone surrogate cannot be written to a log or an answer
            except UnicodeError:
                ok = False
        if ok:
            reason = v
        else:
            problems.append("reason")
    return by, reason, problems


def _invalid_note(problems: list[str]) -> dict:
    """What the kill and lockdown answers add when the body was not good: the kinds, never the text."""
    if not problems:
        return {}
    return {"invalid_body": problems,
            "detail": "the request body was not valid and was ignored; the lock is set"}


def _same(a: str, b: str) -> bool:
    return bool(b) and hmac.compare_digest(a.encode(), b.encode())


# The agent did not accept the connection at all. A read timeout or an HTTP status reply means it is there.
AGENT_ABSENT = (httpx.ConnectError, httpx.ConnectTimeout)


def untaken_page(alertname: str, fingerprint: str) -> tuple[str, str, list[str]]:
    """Incident id, title and lines for a firing alert the agent never took. Only the alert name and the
    fingerprint go in, never annotation or other label text."""
    name, fp = alertname[:80], fingerprint[:64]
    short = "".join(c for c in fp.lower() if c.isascii() and c.isalnum())[:12] or "unknown"
    title = f"Clockbot did not take alert {name}"
    lines = ["The agent could not be reached, so nothing was done. Look at this alert yourself.",
             f"Alert {name}, fingerprint {fp}. The ops API tried twice, {config.AGENT_RETRY_WAIT_S:g} s apart.",
             SIGNATURE_LINE]
    return f"unrouted-{short}", title, lines


@dataclass
class _Op:
    """One runnable action as run_op and /v1/check see it, whether it comes from today's built-in table
    (`mode` is None: no mode gate) or from the setup file."""
    id: str
    verb: str | None
    mode: str | None
    parse: Callable[[dict], dict]                              # raises ValidationError or ParamsRefused
    evaluate: Callable[..., Awaitable[tuple[list, dict, Any]]]  # (params, key=None) -> checks (gate first), plan, extra
    steps: Callable[[dict, dict, Any, Any], Awaitable[list]]       # params, plan, extra, request -> steps
    declaration: str | None = None                             # hash of the action's declaration (None: legacy)
    bind: Callable[[dict], "_Op"] | None = None                # an alias op (A1): the member these params pick
    action: str | None = None                                  # the file's action id, when it is not `id` (A1)
    touches: Callable[[dict], tuple[str, ...]] | None = None    # params -> the services a job of it acts on

    def bound(self, params: dict) -> "_Op":
        return self.bind(params) if self.bind is not None else self


def _clean(node: Any) -> Any:
    """A refusal's text with every lone surrogate replaced by U+FFFD: a request can carry one, UTF-8 cannot, and
    an answer that echoes it would end in a 500."""
    if isinstance(node, str):
        return node.encode("utf-8", "replace").decode("utf-8")
    if isinstance(node, dict):
        return {_clean(k): _clean(v) for k, v in node.items()}
    if isinstance(node, (list, tuple)):
        return [_clean(v) for v in node]
    return node


_LOC_WORDS = {"body", "query", "path", "header", "cookie"}


def _safe_loc(err: dict) -> list:
    """Where a validation error is, without a name the sender chose: a list position, a part of the request, or a
    declared field of one of the request models stays; an unexpected key becomes `<unexpected key>`, any other
    unknown name `<key>`."""
    fields = {n for m in (OpRequest, CheckRequest, PageRequest, ApprovalRequest, Decision, Actor, Anchor,
                          HarnessReset) for n in m.model_fields}
    parts = list(err.get("loc", ()))
    out = []
    for i, p in enumerate(parts):
        if isinstance(p, int) or p in _LOC_WORDS or p in fields:
            out.append(p)
        elif err.get("type") == "extra_forbidden" and i == len(parts) - 1:
            out.append("<unexpected key>")
        else:
            out.append("<key>")
    return out


def _refusal_detail(exc: Exception) -> Any:
    if isinstance(exc, UnicodeError):  # pydantic cannot hold a lone surrogate and says so with this
        return ["a request value holds a lone surrogate (U+D800 to U+DFFF), which is not valid text"]
    if isinstance(exc, reg.ParamsRefused):
        return _clean(exc.reasons)
    return _clean(exc.errors(include_url=False, include_context=False))  # type: ignore[attr-defined]


def _profile_path() -> str:
    """CLOCKBOT_PROFILE: the setup file's path, or "" for today's built-in table (unset or `legacy`)."""
    v = os.environ.get("CLOCKBOT_PROFILE", "").strip()
    return "" if v in ("", "legacy") else v


def _shadow_path() -> str:
    """CLOCKBOT_PROFILE_SHADOW: a setup file whose decisions are logged beside legacy's, or "" for none."""
    return os.environ.get("CLOCKBOT_PROFILE_SHADOW", "").strip()


NO_READINGS = ("a setup file is loaded, but no readings source was given: every template decides on TRUSTED "
               "readings, so the ops API will not start without one (pass `readings=` to create_app; the launcher "
               "builds the readings package's ReadingsSource)")


def _source_secrets(profile: Profile) -> dict[str, str]:
    """Each alert source's secret, read once from the env var the file names (never logged, never echoed)."""
    out = {}
    for src in profile.alerts.sources:
        env = getattr(src, "secret_env", None)
        out[src.id] = os.environ.get(env, "") if env else ""
    return out


def _resolve_after(profile: Profile) -> dict[str, float]:
    return {src.id: float(getattr(src, "resolve_after_s", 900)) for src in profile.alerts.sources}


def _replay_window_s(profile: Profile) -> float:
    return float(max([getattr(src, "max_skew_s", 0) or 0 for src in profile.alerts.sources] + [900]))


def _service_drivers(profile: Profile, drivers: dict) -> dict:
    """service id -> the driver object of its platform kind, for every service whose kind has one."""
    return {sid: drivers[svc.platform.kind] for sid, svc in profile.services.items() if svc.platform.kind in drivers}


SWEEP_S = 15.0           # how often the file's alert book is swept for alerts nobody repeated (rules on or off)
FREE_HOURS_EVERY_S = 600.0  # the free-hours guard reads the plan facts at start and every 10 minutes (map 4.6)
FACTS_TIMEOUT_S = 5.0


def _watchable(readings: Any) -> bool:
    """Can the built-in rules run on this readings source? Only the readings package's own `ReadingsSource` (or a
    subclass) carries what they need: the tick hooks, the probe skip, and the constructor inputs `Watcher.reload`
    builds a replacement from. A fake that answers any attribute does not count."""
    return isinstance(readings, ReadingsSource)


def _builtin_source(profile: Profile):
    return next((x for x in profile.alerts.sources if x.kind == "builtin"), None)


def _free_hours_services(profile: Profile, drivers: dict) -> list[str]:
    """The services the free-hours guard may skip: a probe (`health`) on Render, or on any platform whose driver
    can say its plan (`free_plan_facts`). A service on another platform is never affected."""
    out = []
    for sid, svc in profile.services.items():
        driver = drivers.get(svc.platform.kind)
        if svc.health and (svc.platform.kind == "render" or callable(getattr(driver, "free_plan_facts", None))):
            out.append(sid)
    return out


def _free_hours_skip(profile: Profile, drivers: dict, facts: dict) -> dict[str, str]:
    """`{service id: "free_hours"}` for every service the guard does not let the poll probe, from the plan facts
    read so far. A fact that was not read leaves the service skipped until it is (`freehours.decide`)."""
    builtin = _builtin_source(profile)
    accept = builtin is not None and getattr(builtin, "free_hours", None) == "accept"
    decided = freehours.decide(_free_hours_services(profile, drivers), facts, accept)
    return {sid: "free_hours" for sid, probe in decided.items() if not probe}


async def _free_plan_facts(profile: Profile, drivers: dict) -> dict:
    """Each guarded service's `free_plan_facts(service)`, read from its platform driver (sync or async); a driver
    without it, a failure or a timeout leaves that service out (unknown)."""
    out: dict = {}
    for sid in _free_hours_services(profile, drivers):
        fn = getattr(drivers.get(profile.services[sid].platform.kind), "free_plan_facts", None)
        if not callable(fn):
            continue
        try:
            out[sid] = await asyncio.wait_for(settle(fn(profile.services[sid])), FACTS_TIMEOUT_S)
        except Exception as exc:  # noqa: BLE001  (unknown means not probed; the kind of failure is all that is said)
            logging.getLogger(__name__).warning("free-hours facts of %s: %s", sid, type(exc).__name__)
    return out


def _touched(action_targets: tuple[str, ...], params: dict) -> tuple[str, ...]:
    """The services a job acts on: the action's only target, the one the request's `service` names, else every target."""
    if len(action_targets) > 1 and params.get("service") in action_targets:
        return (params["service"],)
    return tuple(action_targets)


def _load_file(path: Path) -> Profile:
    """Load the setup file. A file that cannot be opened is one reason that names the file, never its folder."""
    try:
        with open(path, "rb"):
            pass
    except OSError as exc:
        raise ProfileError([Reason("", None, f"cannot read the setup file {path.name}: "
                                              f"{exc.strerror or type(exc).__name__}")]) from None
    return load_profile(path)


def create_app(settings: config.Settings | None = None, http: httpx.AsyncClient | None = None,
               clock=time.time, runbooks: dict | None = None,
               sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
               drivers: dict | None = None, readings: Any = None, actions: Any = None,
               page_http: httpx.AsyncClient | None = None) -> FastAPI:
    """`readings` is the readings source (contract section 5; required with a setup file, W1). `actions` replaces the
    action runner the registry would build (tests); production leaves it None. `page_http` is the client a page's
    outside send uses; None builds it from CLOCKBOT_OPS_EGRESS (`outbound.page_client`: through the ops egress proxy
    when that is set). `http`, the client of the probes and the agent calls, never carries a page."""
    s = settings or config.Settings.from_env()
    try:
        page_client = page_http if page_http is not None else outbound.page_client(os.environ)
    except outbound.EgressSettingError as exc:
        raise ProfileError([Reason("", None, str(exc))]) from None
    # httpx and httpcore log every request's URL (query string included) at INFO: nothing of the kind may reach
    # a log (contract z27), whatever the root level is.
    for noisy in ("httpx", "httpcore"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    s.data_dir.mkdir(parents=True, exist_ok=True)
    client = http or httpx.AsyncClient()
    tel = Telemetry(s, client, clock)
    log = OpsLog(s.data_dir, clock)
    lockdown = Lockdown(s.data_dir, clock)
    alerts = AlertBook(clock)
    approvals = Approvals(s.data_dir, clock)
    runner = jobs.JobRunner(log, lockdown)
    books = runbooks if runbooks is not None else load_runbooks(s.runbook_dir)
    reader = Reader(readings if readings is not None else NoReadings(clock), clock)
    driver_table = drivers if drivers is not None else reg.default_drivers()
    # The setup file in force (None = today's built-in table). A broken or missing file raises ProfileError
    # here, before the app exists: there is never a silent fallback to the built-in table.
    cur: dict[str, Any] = {"path": None, "profile": None, "registry": None, "secrets": {}, "sender": None}

    def page_sender(profile: Profile | None):
        """The sender for the file's `page:` block (env values are read at each send), None for local only."""
        cfg = getattr(profile, "page", None) if profile is not None else None
        return make_sender(cfg, os.environ, http=page_client) if cfg is not None else None
    book = FileAlertBook()           # profile mode's alert book (clockbot.alerts): per-source expiry, Alert records
    replay = ReplayGuard(900.0)
    shadow: shadow_mod.Shadow | None = None
    if _profile_path():
        path = Path(_profile_path())
        profile = _load_file(path)
        if _shadow_path():
            raise ProfileError([Reason("", None, "CLOCKBOT_PROFILE_SHADOW compares a setup file with the built-in "
                                                 "table, so it needs CLOCKBOT_PROFILE=legacy; unset one of them")])
        if readings is None:
            raise ProfileError([Reason("", None, NO_READINGS)])
        cur.update(path=path, profile=profile,
                   registry=reg.build(profile, driver_table, reader, clock, log, runner=actions),
                   secrets=_source_secrets(profile), sender=page_sender(profile))
        alerts.expire_after_s = reg.alert_expiry_s(profile)
        book = FileAlertBook(_resolve_after(profile))
        replay = ReplayGuard(_replay_window_s(profile))
        log.append("config_loaded", sha256=profile.sha256, mode_table=profile.mode_table(), why="start",
                   name=path.name)
    elif _shadow_path():
        if readings is None:
            raise ProfileError([Reason("", None, "shadow mode: " + NO_READINGS)])
        shadow = shadow_mod.Shadow.start(Path(_shadow_path()), driver_table, readings, clock, log,
                                         s.data_dir / shadow_mod.SHADOW_FILE, _load_file)
    op_lock = asyncio.Lock()
    idem: dict[str, dict] = {}
    background: set[asyncio.Task] = set()

    # What the poll runs on: the readings source in profile (or shadow) mode. A reload may replace it (the watcher
    # builds a new one when the file changes what a source computes once, `Watcher.reload`), so it is read from here.
    poll: dict[str, Any] = {"src": readings if (cur["profile"] is not None or shadow is not None) else None,
                            "stop": None, "task": None, "live": False}
    watcher: Watcher | None = None  # the built-in rules (profile mode, a source that carries tick hooks), set below
    job_ledger = JobLedger(clock)  # the Clockbot jobs the service track reads: a job's start is not a crash
    free: dict[str, Any] = {"facts": {}, "skip": {}}  # the free-hours guard: the plan facts read so far, its skip

    def start_poll() -> None:
        run = getattr(poll["src"], "run", None) if poll["src"] is not None else None
        if not callable(run):
            return
        stop = asyncio.Event()

        async def go() -> None:
            try:
                await settle(run(stop))
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001  (the poll's own loop logs its ticks; this is its end)
                logging.getLogger(__name__).warning("readings poll stopped: %s", type(exc).__name__)
        poll["stop"], poll["task"] = stop, asyncio.create_task(go())

    async def stop_poll() -> None:
        stop, task = poll["stop"], poll["task"]
        poll["stop"] = poll["task"] = None
        if task is None:
            return
        stop.set()
        done, _ = await asyncio.wait({task}, timeout=2.0)
        if not done:
            task.cancel()
            await asyncio.wait({task}, timeout=1.0)

    def apply_free_hours() -> None:
        """Set the probe skip from the plan facts read so far; one `probe_refused` line for each service that is
        newly not probed. Unknown facts mean not probed (map 4.6)."""
        if watcher is None:
            return
        skip = _free_hours_skip(cur["profile"], driver_table, free["facts"])
        for sid in sorted(set(skip) - set(free["skip"])):
            log.append("probe_refused", service=sid, why="free_hours")
        free["skip"] = skip
        watcher.set_probe_skip(skip)

    async def free_hours_loop() -> None:
        while True:
            try:
                free["facts"] = await _free_plan_facts(cur["profile"], driver_table)
                apply_free_hours()
            except Exception as exc:  # noqa: BLE001
                logging.getLogger(__name__).warning("free-hours guard: %s", type(exc).__name__)
            await asyncio.sleep(FREE_HOURS_EVERY_S)

    async def sweep_loop() -> None:
        """Expire the file's alerts nobody repeated, with the rules on or off (the watcher also sweeps each tick)."""
        while True:
            await asyncio.sleep(SWEEP_S)
            try:
                intake.sweep(clock())
            except Exception as exc:  # noqa: BLE001
                logging.getLogger(__name__).warning("alert sweep: %s", type(exc).__name__)

    @contextlib.asynccontextmanager
    async def lifespan(_app):
        """With a setup file (or a shadow file) the readings poll runs whatever `rules` says (amendment (z23)): the
        templates read its samples. In profile mode the alert book is also swept every SWEEP_S, and the free-hours
        guard reads the plan facts at start and every FREE_HOURS_EVERY_S. All of it stops with the app."""
        poll["live"] = True
        start_poll()
        extra = [asyncio.create_task(sweep_loop())] if cur["profile"] is not None else []
        if watcher is not None:
            extra.append(asyncio.create_task(free_hours_loop()))
        try:
            yield
        finally:
            poll["live"] = False
            for t in extra:
                t.cancel()
            await stop_poll()
            if extra:
                await asyncio.wait(extra, timeout=1.0)
            if page_http is None:
                await page_client.aclose()

    app = FastAPI(title="Clockbot ops API", docs_url=None, redoc_url=None, lifespan=lifespan)
    guard_origin(app)  # CLOCKBOT_OPS_TRUSTED_ALIAS: the app network gets /health and alert intake only (origin.py)

    @app.exception_handler(RequestValidationError)
    async def validation_failed(request: Request, exc: RequestValidationError) -> JSONResponse:
        """A body that does not validate is a 422 that names where and why, never what was sent: FastAPI's own
        handler echoes the input, and a lone surrogate in it cannot be encoded (a 500)."""
        rows = [{"loc": _safe_loc(e), "msg": str(e.get("msg", "")), "type": str(e.get("type", ""))}
                for e in exc.errors()]
        return JSONResponse({"detail": _clean(rows)}, 422)
    app.state.log, app.state.lockdown, app.state.alerts, app.state.runner = log, lockdown, alerts, runner
    app.state.approvals, app.state.tel = approvals, tel

    def seam() -> None:
        """The agent's read side (agentview.py) reads these, in profile mode only (see the module docstring)."""
        app.state.profile = cur["profile"]
        app.state.registry = cur["registry"]
        app.state.readings = poll["src"] if cur["profile"] is not None else readings
        app.state.drivers = _service_drivers(cur["profile"], driver_table)

    def agent_key(x_agent_key: str = Header(default="")) -> None:
        if not _same(x_agent_key, s.agent_key):
            raise HTTPException(401, "agent key required")

    if cur["profile"] is not None:
        seam()
        # The agent's read side (agentview.py): a hard import, so a base without it does not start, and included
        # here, before the legacy routes below, so that its routes answer every path both define (the first route
        # registered for a path answers it): /v1/services, /v1/logs/{service}, /v1/probe/{service}.
        app.include_router(build_router(agent_key))

    def fire_and_forget(coro) -> None:
        t = asyncio.create_task(coro)
        background.add(t)
        t.add_done_callback(background.discard)

    async def post_agent(path: str, payload: dict) -> None:
        await client.post(f"{s.agent_url}{path}", json=payload, headers={"X-Agent-Key": s.agent_key}, timeout=3.0)

    async def tell_agent(path: str, payload: dict) -> None:
        try:
            await post_agent(path, payload)
        except httpx.HTTPError:
            log.append("agent_unreachable", path=path)

    async def hand_alerts_to_agent(changed: list[dict]) -> None:
        """Forward changed alerts. If the agent twice refuses the connection, a person is paged for each
        firing one, since the agent will never hear of it again (only status changes are forwarded)."""
        path, payload = "/intake/alerts", {"alerts": changed}
        for attempt in (1, 2):
            try:
                await post_agent(path, payload)
                return
            except AGENT_ABSENT:
                if attempt == 1:
                    await sleep(config.AGENT_RETRY_WAIT_S)
                    continue
                log.append("agent_unreachable", path=path)
                await page_untaken(changed)
            except httpx.HTTPError:
                log.append("agent_unreachable", path=path)  # it is there; it will see the alert's next change
                return

    untaken_paged: dict[str, float] = {}  # fingerprint -> when its "not taken" page went out

    def still_firing(a: dict) -> bool:
        if cur["profile"] is not None:  # the file's book: the same source and fingerprint, firing now
            return book.status(a.get("key", ""), clock()) == "firing"
        return alerts.by_fp.get(a["fingerprint"], {}).get("status") == "firing"

    async def page_untaken(changed: list[dict]) -> None:
        for a in changed:
            fp = a["fingerprint"]
            if a["status"] != "firing" or not still_firing(a):
                continue  # resolved alerts never page, nor one that resolved during the retry wait
            last = untaken_paged.get(fp)
            if last is not None and clock() - last < config.UNTAKEN_PAGE_GAP_S:
                continue
            used, limit = page_budget("incident")
            if used >= limit:
                continue  # the failed delivery is already logged as agent_unreachable
            incident_id, title, lines = untaken_page(a["alertname"], fp)
            started = begin_page(incident_id, "your_turn", title, lines, f"{incident_id}-{int(clock())}", "incident")
            untaken_paged[fp] = clock()
            await finish_page(started)
            log.append("agent_unreachable_paged", fingerprint=fp, alertname=a["alertname"],
                       incident_id=incident_id)

    # The one door into the file's alert book (plan rule 7): every alert of every source, the built-in rules
    # included, is kept by `intake.accept`, which writes its `alert` log line first and then tells the agent.
    intake = AlertIntake(book, log, lambda views: fire_and_forget(hand_alerts_to_agent(views)))
    app.state.intake = intake

    # The built-in rules (map v2 section 4.1): with a setup file and a readings source that carries tick hooks, the
    # watcher joins the rules to the poll. A restart puts the log's firing built-in alerts back (no forward: M3
    # forwards each once, on fresh samples); the free-hours skip is set before the first tick. With `rules: off`
    # `attach` registers nothing (the poll still runs, so every template reads live readings: H7).
    if cur["profile"] is not None:
        if _watchable(poll["src"]):
            watcher = Watcher(cur["profile"], poll["src"], intake, job_ledger, clock)
            try:
                watcher.restore(log.entries(), clock())
            except Exception as exc:  # noqa: BLE001  (a lost restore is re-fired by the rules on fresh samples)
                log.append("watch_restore_failed", error=type(exc).__name__)
            apply_free_hours()
            watcher.attach()
        else:
            log.append("watch_not_started", why="the readings source is not the readings package's ReadingsSource (it has no "
                       "tick hooks), so the built-in rules cannot run on it")
    app.state.watcher, app.state.ledger = watcher, job_ledger

    # ---- auth -----------------------------------------------------------------------------
    def approval_token(x_approval_token: str = Header(default="")) -> None:
        if not _same(x_approval_token, s.approval_token):
            raise HTTPException(401, "approval token required")

    def harness_key(x_harness_key: str = Header(default="")) -> None:
        if not _same(x_harness_key, s.harness_key):
            raise HTTPException(401, "harness key required")

    def refuse(op: str, reason: str, detail: str, status: int, **extra) -> JSONResponse:
        log.append("refused", op=op, reason=reason, detail=detail, **extra)
        return JSONResponse({"status": "refused", "op": op, "reason": reason, "detail": detail, **extra}, status)

    # ---- reads ----------------------------------------------------------------------------
    @app.get("/health")
    async def health():
        return {"ok": True}

    @app.get("/v1/state")
    async def state():
        job = runner.current
        out = {"lockdown": lockdown.state, "epoch": log.epoch,
               "running_job": job and {"job_id": job["job_id"], "op": job["state"]["op"],
                                       "pending": job["state"]["pending"],
                                       "kill_wait_s": job["state"]["kill_wait_s"]}}
        if cur["profile"] is not None:
            out["profile"] = {"sha256": cur["profile"].sha256, "name": cur["path"].name,
                              "mode_table": cur["profile"].mode_table()}
        return out

    # Read-only, no key: what the dashboard shows of the shop. Each reading fails on its own (None plus the
    # reason), so one dead source never blanks the panel. Nothing here can change anything.
    SUMMARY_SIGNALS = ("client_success_ratio", "client_checkout_p95_s", "payments_up")
    SUMMARY_ACTIVE = ("error_ratio_5xx", "memory_ratio", "log_volume_ratio")
    SERIES = ("client_success_ratio", "client_checkout_p95_s")

    @app.get("/v1/summary")
    async def summary(range_s: int = 0):
        out: dict = {"at": clock(), "lockdown": lockdown.state, "signals": {}, "errors": {}, "series": {}}
        try:
            out["active"] = (await tel.active()).get("color")
        except SourceError as exc:
            out["active"] = None
            out["errors"]["platform"] = str(exc)[:200]
        try:
            out["flags"] = await tel.flags()
        except SourceError as exc:
            out["flags"] = None
            out["errors"]["flags"] = str(exc)[:200]
        for name in SUMMARY_SIGNALS + SUMMARY_ACTIVE:
            color = out["active"] if name in SUMMARY_ACTIVE else None
            if name in SUMMARY_ACTIVE and color not in ("blue", "green"):
                out["signals"][name] = None
                continue
            try:
                out["signals"][name] = await tel.query(name, color)
            except (SourceError, ValueError) as exc:
                out["signals"][name] = None
                out["errors"][name] = str(exc)[:200]
        if range_s:
            for name in SERIES:
                try:
                    out["series"][name] = await tel.query_range(name, None, min(max(range_s, 60), 900))
                except (SourceError, ValueError) as exc:
                    out["errors"][f"{name} series"] = str(exc)[:200]
        return out

    @app.get("/v1/services", dependencies=[Depends(agent_key)])
    async def services():
        out = []
        for name in config.INVENTORY:
            item = {"service": name, "kind": config.INVENTORY[name]["kind"]}
            try:
                item["container"] = await tel.container(name)
            except SourceError as exc:
                item["container_error"] = str(exc)
            if config.INVENTORY[name]["health"]:
                item["probe"] = (await tel.probe(name)).as_dict()
            out.append(item)
        return {"services": out}

    @app.get("/v1/logs/{service}", dependencies=[Depends(agent_key)])
    async def logs(service: str, tail: int = 200):
        if service not in config.LOG_SERVICES:
            raise HTTPException(404, "unknown service")
        tail = max(1, min(tail, 1000))
        try:
            return {"service": service, "lines": await tel.logs(service, tail)}
        except SourceError as exc:
            raise HTTPException(503, str(exc))

    @app.get("/v1/metrics/{name}", dependencies=[Depends(agent_key)])
    async def metric(name: str, color: str | None = None, range_s: int = 0):
        if name not in QUERIES:
            raise HTTPException(404, "unknown query")
        try:
            value = await tel.query(name, color)
            series = await tel.query_range(name, color, min(max(range_s, 60), 900)) if range_s else None
        except ValueError as exc:
            raise HTTPException(400, str(exc))
        except SourceError as exc:
            raise HTTPException(503, str(exc))
        return {"name": name, "color": color, "value": value, "series": series, "at": clock()}

    @app.get("/v1/ledger", dependencies=[Depends(agent_key)])
    async def ledger(since: float | None = None):
        try:
            return {"entries": await tel.ledger(since)}
        except SourceError as exc:
            raise HTTPException(503, str(exc))

    @app.get("/v1/flags", dependencies=[Depends(agent_key)])
    async def flags():
        try:
            return {"flags": await tel.flags(), "active": await tel.active()}
        except SourceError as exc:
            raise HTTPException(503, str(exc))

    @app.get("/v1/disk", dependencies=[Depends(agent_key)])
    async def disk():
        try:
            return tel.disk()
        except SourceError as exc:
            raise HTTPException(503, str(exc))

    @app.get("/v1/probe/{service}", dependencies=[Depends(agent_key)])
    async def probe(service: str):
        if service not in config.INVENTORY or not config.INVENTORY[service]["health"]:
            raise HTTPException(404, "unknown service")
        return (await tel.probe(service)).as_dict()

    @app.get("/v1/oplog")
    async def oplog(since: float | None = None):
        return {"epoch": log.epoch, "entries": log.entries(since)}

    @app.get("/v1/alerts", dependencies=[Depends(agent_key)])
    async def list_alerts():
        if cur["profile"] is not None:
            now = clock()
            return {"firing": [agent_view(a, book.entry(a.key)) for a in book.firing(now)],
                    "recently_resolved": [agent_view(a, book.entry(a.key))
                                          for a in book.recently_resolved(config.ALERT_RECENT_S, now)]}
        return {"firing": alerts.firing(), "recently_resolved": alerts.recently_resolved(config.ALERT_RECENT_S)}

    # ---- preconditions --------------------------------------------------------------------
    async def evaluate_legacy(op: str, params: dict) -> tuple[list[pre.Check], dict, Any]:
        if op == "switch_back":
            checks, plan = await pre.switch_back(tel, alerts, params)
        elif op == "restart_service":
            checks, plan = await pre.restart_service(tel, alerts, params)
        elif op == "compress_logs":
            checks, plan = await pre.compress_logs(tel, alerts, params)
        else:
            checks, plan = await pre.set_flag(tel, alerts, params, log)
        return [pre.runbook_gate(op, params, alerts, books), *checks,
                *pre.budget_check(op, params, log, s.budgets)], plan, None

    def parse_legacy(op: str, raw: dict) -> dict:
        return OP_PARAMS[op].model_validate(raw).model_dump()

    async def steps_legacy(op: str, params: dict, plan: dict, req: "OpRequest") -> list:
        if op == "switch_back":
            return jobs.switch_back_steps(tel, plan, req.idempotency_key)
        if op == "restart_service":
            return jobs.restart_steps(tel, params["service"])
        if op == "compress_logs":
            return jobs.compress_steps(tel, plan)
        return jobs.set_flag_steps(tel, params["name"], params["value"], req.idempotency_key, req.reason)

    def lookup(op: str) -> _Op | None:
        """The action of this id: the setup file's when one is loaded, else today's built-in four. With a file, an
        alias op (A1) is found too; its handle is bound to one member once the params are parsed (`_Op.bound`)."""
        registry: reg.Registry | None = cur["registry"]
        if registry is None:
            if op not in OP_PARAMS:
                return None
            return _Op(op, None, None, lambda raw: parse_legacy(op, raw),
                       lambda params, key=None: evaluate_legacy(op, params),
                       lambda params, plan, extra, req: steps_legacy(op, params, plan, req))
        entry = registry.get(op)
        if entry is not None:
            return file_op(registry, entry, op, entry.parse_params, registry.declaration(entry))
        group = registry.alias(op)
        if group is None:
            return None
        declaration = registry.alias_declaration(group)

        def parse(raw: dict) -> dict:
            group.pick(raw)
            return dict(raw)

        def bind(params: dict) -> _Op:
            member = group.pick(params)
            return file_op(registry, member, op, parse, declaration, member_params={})

        first = group.members[0]
        return _Op(op, first.verb, first.mode, parse, None, None, declaration, bind=bind)  # type: ignore[arg-type]

    def file_op(registry: reg.Registry, entry: reg.Entry, op: str, parse, declaration: str,
                member_params: dict | None = None) -> _Op:
        """The handle of one file action, answering to `op` (its id, or its alias op with the alias's params)."""
        def own(params: dict) -> dict:
            return params if member_params is None else member_params

        async def evaluate(params: dict, key: str | None = None) -> tuple[list, dict, Any]:
            p = own(params)
            if not entry.runs_jobs:  # a `page` action: pages go through /v1/page, never through an op
                note = RCheck("page_action", pre.NOT_MET, "page actions are sent through /v1/page, not run here")
                return [registry.gate(entry, p, book), note], {}, None
            prepared = await registry.prepare(entry, p, key)
            return [registry.gate(entry, p, book), *prepared.checks,
                    *registry.budget_checks(entry, log, p)], prepared.plan, prepared

        async def steps(params: dict, plan: dict, prepared: Any, req: "OpRequest") -> list:
            return await reg.steps_for(registry, entry, prepared)

        return _Op(op, entry.verb, entry.mode, parse, evaluate, steps, declaration,
                   action=entry.id if entry.id != op else None,
                   touches=lambda params: _touched(entry.targets, own(params)))

    async def shadow_compare(op: str, params: dict, checks: list, would_run: bool) -> None:
        if shadow is not None:
            await shadow.compare(op, params, checks, would_run, alerts, lockdown.locked)

    @app.post("/v1/check/{op}", dependencies=[Depends(agent_key)])
    async def check(op: str, body: dict = Body(default_factory=dict)):
        handle = lookup(op)
        if handle is None:
            raise HTTPException(404, "unknown op")
        try:
            params = handle.parse(CheckRequest.model_validate(body).params)
            handle = handle.bound(params)
        except (ValidationError, reg.ParamsRefused, UnicodeError) as exc:
            raise HTTPException(422, _refusal_detail(exc))
        checks, plan, _ = await handle.evaluate(params)
        # would_run: the evidence is met, nothing is locked down and the mode lets the action run at all. A watch
        # action only reports; an ask action would run once a human approves it (`needs_approval`).
        out = {"op": op, "params": params,
               "would_run": pre.all_met(checks) and not lockdown.locked and handle.mode != "watch",
               "lockdown": lockdown.locked, "checks": [c.as_dict() for c in checks], "plan": plan}
        await shadow_compare(op, params, checks, out["would_run"])
        if handle.mode is not None:
            out.update(mode=handle.mode, verb=handle.verb)
            if handle.action:
                out["action"] = handle.action
        if handle.mode == "ask":
            out["needs_approval"] = True
        return out

    # ---- mutating ops ---------------------------------------------------------------------
    def op_refused(handle: _Op, reason: str, detail: str, req: "OpRequest", params: dict, checks: list,
                   **extra) -> JSONResponse:
        """A refusal from the mode gate: logged as `op_refused` with the action and the evaluated checks."""
        rows = [c.as_dict() for c in checks]
        log.append("op_refused", action=handle.id, verb=handle.verb, mode=handle.mode, reason=reason, detail=detail,
                   params=params, incident_id=req.incident_id, checks=rows, **extra)
        return JSONResponse({"status": "refused", "op": handle.id, "reason": reason, "detail": detail,
                             "incident_id": req.incident_id, "checks": rows, **extra}, 409)

    @app.post("/v1/ops/{op}", dependencies=[Depends(agent_key)])
    async def run_op(op: str, body: dict = Body(default_factory=dict)):
        handle = lookup(op)
        if handle is None:
            return refuse(op[:40], "unknown_op", "not on the op list", 404)
        try:
            req = OpRequest.model_validate(body)
            params = handle.parse(req.params)
            handle = handle.bound(params)
        except (ValidationError, reg.ParamsRefused, UnicodeError) as exc:
            return refuse(op, "bad_params", json.dumps(_refusal_detail(exc))[:500], 422)
        if req.idempotency_key in idem:
            prior = idem[req.idempotency_key]
            if prior.get("job_id") in runner.results:
                prior = {**prior, **_job_view(runner.results[prior["job_id"]])}
            return JSONResponse(prior, prior.get("_status", 200))
        async with op_lock:
            if req.idempotency_key in idem:
                # A retry that arrived while the first request was still being checked: never a second run.
                prior = idem[req.idempotency_key]
                if prior.get("job_id") in runner.results:
                    prior = {**prior, **_job_view(runner.results[prior["job_id"]])}
                return JSONResponse(prior, prior.get("_status", 200))
            if lockdown.locked:
                return refuse(op, "lockdown", "locked down; a human must unlock", 409, incident_id=req.incident_id)
            if runner.busy:
                return refuse(op, "busy", "another change is running", 409, incident_id=req.incident_id)
            # A reload may have swapped the file while this request waited for the lock: it is judged by the
            # file in force now (the action, its params, its mode), never by the one it queued under.
            handle = lookup(op)
            if handle is None:
                return refuse(op[:40], "unknown_op", "not on the op list", 404)
            try:
                params = handle.parse(req.params)
                handle = handle.bound(params)
            except (ValidationError, reg.ParamsRefused, UnicodeError) as exc:
                return refuse(op, "bad_params", json.dumps(_refusal_detail(exc))[:500], 422)
            checks, plan, extra = await handle.evaluate(params, req.idempotency_key)
            await shadow_compare(op, params, checks, pre.all_met(checks) and not lockdown.locked)
            # The mode gate: before any job, and before any approval is looked at.
            if handle.mode == "watch":
                return op_refused(handle, "mode_watch", "this action is in watch mode: it only reports what it "
                                  "would do", req, params, checks,
                                  allow_cmd=f"python tools/setup.py allow {op} ask")
            if handle.mode == "ask" and not req.approval_id:
                return op_refused(handle, "approval_required", "this action runs only with a human's approval",
                                  req, params, checks)
            if req.approval_id:
                # An approval adds a human yes; it releases the runbook gate and nothing else. Every other check
                # (evidence, budget, day cap) must read met now, or the approval stays unused.
                ok, why = approvals.usable(req.approval_id, op, params, handle.declaration)
                if not ok:
                    return refuse(op, "approval_invalid", why, 409, incident_id=req.incident_id)
                gate = checks[0]
                row = RCheck if handle.mode is not None else pre.Check  # profile lines carry reading/source_kind
                checks = [row("runbook_allows", pre.MET, f"released by approval {req.approval_id}"
                              f" (alert gate: {gate.detail})", gate.value, source="approvals"),
                          *checks[1:],
                          row("approved", pre.MET, f"approved by a human: {req.approval_id}", req.approval_id,
                              source="approvals")]
            if not pre.all_met(checks):
                return refuse(op, "precondition_not_met", "a precondition is not met", 409,
                              incident_id=req.incident_id, checks=[c.as_dict() for c in checks])
            if op == "switch_back" and not plan and handle.mode is None:
                return refuse(op, "precondition_not_met", "no switch target", 409, incident_id=req.incident_id)
            try:
                job_steps = await handle.steps(params, plan, extra, req)
            except Exception as exc:
                return refuse(op, "driver_error", f"the driver could not build the steps ({type(exc).__name__})",
                              502, incident_id=req.incident_id)
            if req.approval_id:
                ok, why = approvals.consume(req.approval_id, op, params, handle.declaration)
                if not ok:
                    return refuse(op, "approval_invalid", why, 409, incident_id=req.incident_id)
            job_id = f"job-{secrets.token_hex(4)}"
            more = {"verb": handle.verb, "mode": handle.mode} if handle.mode is not None else {}
            if handle.action:
                more["action"] = handle.action  # A1: the file's action the alias op ran
            log.append("job_started", job_id=job_id, op=op, params=params, incident_id=req.incident_id,
                       idempotency_key=req.idempotency_key, approval_id=req.approval_id, reason=req.reason,
                       plan=plan, checks=[c.as_dict() for c in checks], **more)
            task = runner.start(job_id, op, params, job_steps)
            if watcher is not None and handle.touches is not None:
                # Every Clockbot job is in the ledger from its start to whatever ends it (done, failed, killed,
                # cancelled): the service track reads it, so a start inside the job is not a crash.
                for sid in handle.touches(params):
                    rec = job_ledger.begin(sid, clock())
                    task.add_done_callback(lambda _t, rec=rec: job_ledger.end(rec, clock()))
            idem[req.idempotency_key] = {"job_id": job_id, "op": op, "params": params,
                                         "checks": [c.as_dict() for c in checks]}
        await asyncio.wait([task], timeout=req.wait_s)  # never cancels the job; only a kill does
        view = {**idem[req.idempotency_key], **_job_view(runner.results[job_id])}
        return view

    def _job_view(state: dict) -> dict:
        return {"status": state["status"], "steps": state["steps"], "pending": state["pending"],
                "error": state.get("error"), **({"killed_late": True} if state.get("killed_late") else {}),
                **({"why": state["why"]} if state.get("why") else {}),
                **({"outcome": state["outcome"]} if state.get("outcome") else {})}

    @app.get("/v1/jobs/{job_id}", dependencies=[Depends(agent_key)])
    async def job(job_id: str):
        st = runner.results.get(job_id)
        if not st:
            raise HTTPException(404, "unknown job")
        return {"job_id": job_id, "op": st["op"], "params": st["params"], **_job_view(st)}

    # ---- pages (a notification, never a mutation: allowed in lockdown too) -----------------
    pages_path = s.data_dir / "pages.jsonl"

    def pages_sent(source: str, window_s: float) -> int:
        """Pages started in the window from one source: a real incident's pages and intake's never mix."""
        return sum(1 for e in log.entries(log.clock() - window_s) if e["kind"] == "job_started"
                   and e.get("op") == "page" and not e.get("verb")
                   and (e.get("params") or {}).get("source", "incident") == source)

    def page_budget(source: str) -> tuple[int, int]:
        """(pages used, limit) for one source in its budget window."""
        budget = "intake_page" if source == "intake" else "page"
        limit, window = s.budgets.get(budget, config.BUDGETS[budget])
        return pages_sent(source, window), limit

    def write_record(record: dict) -> None:
        with pages_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(record) + "\n")

    def begin_page(incident_id: str, kind: str, title: str, lines: list[str], key: str, source: str) -> dict:
        """The part of a page that can never fail on the network: the `job_started` line (what the budget counts) and
        the local record in pages.jsonl, which the dashboard shows from now on. No await: a caller checks the budget
        and calls this with nothing in between. The caller then awaits `finish_page` with what this returns.
        The title and lines are cleaned and masked here, before the record is stored: the dashboard copy and the copy that is
        sent are the same masked text (`pagemask`: the senders' cleaning, the ops API's own secrets by value, then the shapes)."""
        title, lines = pagemask.mask_page(
            title, lines, pagemask.known_secrets(s, cur["profile"], cur["secrets"]))
        params = {"kind": kind, "source": "intake"} if source == "intake" else {"kind": kind}
        entry = log.append("job_started", op="page", job_id=f"page-{secrets.token_hex(4)}",
                           incident_id=incident_id, params=params, idempotency_key=key)
        record = {"ts": entry["ts"], "incident_id": incident_id, "kind": kind, "title": title,
                  "lines": lines, "sink": "local on-call sink", "signed": "Clockbot (an AI agent)"}
        sender = cur["sender"]
        if sender is None:  # no `page:` block (or legacy mode): the local sink is the whole page
            record["delivery"] = {"status": "local_only", "sink": None}
        else:
            record["delivery"] = {"status": "sending", "sink": sender.kind}
        write_record(record)
        return {"entry": entry, "record": record, "sender": sender, "key": key, "source": source}

    async def finish_page(started: dict) -> dict:
        """The outside send (the file's sink, bounded by the senders' own deadlines: 10 s an attempt, 25 s in all,
        one retry at most), then the final record and the `job_finished` line, whose status follows it: `done` when
        the sink took the page or there is none, `failed` with the sender's reason. Returns the `/v1/page` answer.
        A send that is cancelled still writes its final record (`failed`, `cancelled`)."""
        entry, record, sender = started["entry"], started["record"], started["sender"]
        result: SendResult | None = None
        if sender is not None:
            try:
                result = await sender.send(PageRecord(
                    incident_id=record["incident_id"], kind=record["kind"], title=record["title"],
                    lines=tuple(record["lines"]), key=started["key"], source=started["source"], at=record["ts"]))
            finally:
                if result is None:  # cancelled mid-send (the app is stopping)
                    result = SendResult(status="failed", sink=sender.kind, why="cancelled")
                delivery = {"status": result.status, "sink": result.sink, "why": result.why,
                            "http_status": result.http_status, "attempts": result.attempts,
                            "took_s": round(result.took_s, 3)}
                record = {**record, "delivery": delivery}
                write_record(record)  # the same incident's line again: /v1/pages shows the latest one
        delivery = record["delivery"]
        failed = delivery["status"] == "failed"
        log.append("job_finished", op="page", job_id=entry["job_id"], status="failed" if failed else "done",
                   params={"kind": record["kind"]}, sink=delivery["sink"], delivery=delivery["status"],
                   **({"why": delivery["why"]} if failed else {}))
        # "sent": a person was reached through the file's sink, or the local sink is the only one (no `page:` block).
        # "send_failed": the page is in the local record and the dashboard, but the sink did not take it; the agent
        # does not count it as a page the human has (its repeat-page backstop), so a later hand-over pages again.
        return {"status": "send_failed" if failed else "sent", "page": record, "delivery": delivery}

    sending: dict[str, asyncio.Task] = {}  # idempotency key -> the send still running for it

    @app.post("/v1/page", dependencies=[Depends(agent_key)])
    async def page(req: PageRequest):
        if req.idempotency_key in idem:
            return idem[req.idempotency_key]
        if req.idempotency_key in sending:  # a repeat while the first is still sending: its answer, never a second send
            return await asyncio.shield(sending[req.idempotency_key])
        used, limit = page_budget(req.source)
        if used >= limit:
            words = "intake pages" if req.source == "intake" else "pages"
            return refuse("page", "budget", f"{used} {words} in the last hour", 409, incident_id=req.incident_id)
        started = begin_page(req.incident_id, req.kind, req.title, req.lines, req.idempotency_key, req.source)
        key = req.idempotency_key
        task = asyncio.create_task(finish_page(started))
        sending[key] = task

        def done(t: asyncio.Task) -> None:
            sending.pop(key, None)
            if not t.cancelled() and t.exception() is None:
                idem[key] = t.result()
        task.add_done_callback(done)
        # shielded: a caller that goes away (or times out) does not cut the send short; the key then answers its result
        return await asyncio.shield(task)

    @app.get("/v1/pages")
    async def pages():
        if not pages_path.exists():
            return {"pages": []}
        latest: dict[str, dict] = {}
        for line in pages_path.read_text(encoding="utf-8").splitlines():
            try:
                p = json.loads(line)
            except ValueError:
                continue
            latest[p["incident_id"]] = p  # one page per incident, updated in place
        return {"pages": sorted(latest.values(), key=lambda p: p["ts"], reverse=True)}

    # ---- approvals ------------------------------------------------------------------------
    @app.post("/v1/approvals", dependencies=[Depends(agent_key)])
    async def ask(req: ApprovalRequest):
        handle = lookup(req.op)
        if handle is None:
            raise HTTPException(404, "unknown op")
        try:
            params = handle.parse(req.params)
            handle = handle.bound(params)
        except (ValidationError, reg.ParamsRefused, UnicodeError) as exc:
            raise HTTPException(422, _refusal_detail(exc))
        a = approvals.create(req.incident_id, req.op, params, req.question, req.pick, req.readings,
                             handle.declaration)
        log.append("approval_requested", approval_id=a["id"], op=req.op, params=params, incident_id=req.incident_id)
        return a

    @app.get("/v1/approvals")
    async def list_approvals():
        return {"pending": approvals.pending()}

    @app.get("/v1/approvals/{aid}")
    async def get_approval(aid: str):
        a = approvals.get(aid)
        if not a:
            raise HTTPException(404, "unknown approval")
        return a

    @app.post("/v1/approvals/{aid}/withdraw", dependencies=[Depends(agent_key)])
    async def withdraw(aid: str, body: dict = Body(default_factory=dict)):
        a = approvals.withdraw(aid, str(body.get("incident_id") or ""))
        if not a:
            raise HTTPException(409, "not a pending request of that incident")
        log.append("approval_withdrawn", approval_id=aid, incident_id=a["incident_id"])
        return a

    @app.post("/v1/approvals/{aid}/decide", dependencies=[Depends(approval_token)])
    async def decide(aid: str, d: Decision):
        a = approvals.decide(aid, d.decision, d.by)
        if not a:
            raise HTTPException(409, "not pending")
        log.append("approval_decided", approval_id=aid, decision=d.decision, by=d.by)
        return a

    # ---- kill switch and lockdown ---------------------------------------------------------
    def void_approvals(by: str) -> None:
        """Every approval nobody has used, pending or approved, is voided, with one audit line each."""
        voided = approvals.void_unused(by)
        for aid, was in voided:
            log.append("approval_voided", approval_id=aid, was=was, by=by)
        pending = [aid for aid, was in voided if was == "pending"]
        if pending:
            log.append("approvals_denied", by=by, approval_ids=pending)

    @app.post("/v1/kill")
    async def kill(request: Request):
        by, reason, bad = await read_actor(request, "dashboard")
        t_kill = clock()
        lockdown.lock(by, reason or "kill switch")   # first: nothing about the body can stop this line
        note = {"invalid_body": bad} if bad else {}
        log.append("kill", by=by, reason=reason, at=t_kill, **note)
        void_approvals("kill switch")
        cancelled = await runner.kill()
        log.append("kill_done", by=by, cancelled=cancelled)
        fire_and_forget(tell_agent("/control/kill", {"by": by, "at": t_kill}))
        return {"locked": True, "at": t_kill, "cancelled": cancelled, **_invalid_note(bad)}

    @app.post("/v1/lockdown")
    async def lock(request: Request):
        by, reason, bad = await read_actor(request, "dashboard")
        lockdown.lock(by, reason or "lockdown")
        log.append("lockdown", by=by, reason=reason, **({"invalid_body": bad} if bad else {}))
        void_approvals("lockdown")
        return {"locked": True, **_invalid_note(bad)}

    @app.post("/v1/unlock", dependencies=[Depends(approval_token)])
    async def unlock(a: Actor = Body(default_factory=Actor)):
        lockdown.unlock(a.by)
        log.append("unlock", by=a.by)
        return {"locked": False}

    # ---- the setup file: reload ----------------------------------------------------------
    @app.post("/v1/reload", dependencies=[Depends(approval_token)])
    async def reload_profile():
        """Read the same file again. Refused while a job runs; a broken file keeps the old table. The alert
        book, idempotency keys, budget history (the job log) and the readings history all stay."""
        if cur["profile"] is None:
            return JSONResponse({"reason": "no_profile", "detail": "no setup file is loaded (legacy mode)"}, 409)
        async with op_lock:
            if runner.busy:
                return JSONResponse({"reason": "busy"}, 409)
            try:
                profile = _load_file(cur["path"])
                registry = reg.build(profile, driver_table, reader, clock, log, runner=actions)
                sender = page_sender(profile)
            except ProfileError as exc:
                rows = [{"path": r.path, "line": r.line, "message": r.message} for r in exc.reasons]
                log.append("config_reload_refused", reasons=rows, name=cur["path"].name)
                return JSONResponse({"reason": "profile_invalid", "reasons": rows}, 422)
            previous = cur["profile"].sha256
            cur.update(profile=profile, registry=registry, secrets=_source_secrets(profile), sender=sender)
            alerts.expire_after_s = reg.alert_expiry_s(profile)
            book.set_resolve_after(_resolve_after(profile))  # the book (and its alerts) stays; each source's expiry follows the file
            watch_error = None
            if watcher is not None:
                # The watcher applies the new file to the rules (a rule switched off or a target gone is withdrawn at
                # once, no resolve) and to the readings source: a source that reads the file once at construction is
                # rebuilt. A new source replaces the old one for the poll and for every template, and the old run()
                # stops before anything else can tick it: the two share their rings until it has.
                try:
                    new_src = watcher.reload(profile, clock())
                    if new_src is not poll["src"]:
                        await stop_poll()
                        poll["src"] = reader.source = new_src
                        if poll["live"]:
                            start_poll()
                    free["facts"] = {sid: f for sid, f in free["facts"].items() if sid in profile.services}
                    apply_free_hours()
                except Exception as exc:  # noqa: BLE001  (the file is in force; the rules may be half-applied)
                    watch_error = type(exc).__name__
                    log.append("watch_reload_failed", error=watch_error)
            # A source the new file no longer lists answers 404 from now on, so its open alerts can never resolve:
            # each is withdrawn at once (the line first, then the book), not left to release a fix until it expires.
            # (A removed built-in source was withdrawn above by the watcher, with its own reason.)
            kept_sources = {src.id for src in profile.alerts.sources}
            for gone in [a for a in book.firing(clock()) if a.source not in kept_sources]:
                try:
                    intake.withdraw(gone.key, "source_gone", clock())
                except Exception as exc:  # noqa: BLE001  (the file is in force; the sweep still expires it)
                    logging.getLogger(__name__).warning("source_gone withdraw: %s", type(exc).__name__)
            seam()
            log.append("config_loaded", sha256=profile.sha256, previous_sha256=previous,
                       mode_table=profile.mode_table(), why="reload", name=cur["path"].name)
            # An approval is a yes to one declaration: any whose action, target services or undo action changed
            # (or whose action is gone) is voided now, pending ones too, so a later yes cannot revive it.
            for aid, was in approvals.void_stale(registry.declarations()):
                log.append("approval_voided", approval_id=aid, was=was, by="reload", why="declaration_changed")
        return {"sha256": profile.sha256, "previous_sha256": previous, "mode_table": profile.mode_table(),
                **({"watch_failed": watch_error} if watch_error else {})}

    # ---- alerts from the file's sources (profile mode) --------------------------------------
    async def take_alerts(src, request: Request) -> JSONResponse | dict:
        """One body from one declared source: its adapter (auth with the source's own secret, parse), the replay
        guard for signed bodies, the book, one `alert` log line per change, then the agent is told. A refused body
        changes nothing and is answered with the refusal's name only."""
        if src.kind == "builtin":
            return JSONResponse({"detail": "the builtin source has no route: Clockbot raises its alerts itself"}, 404)
        adapter = ADAPTERS.get(src.kind)
        if adapter is None:
            return JSONResponse({"detail": f"alert sources of kind {src.kind} are not served by this ops API yet"}, 404)
        raw = await request.body()
        now = clock()
        info = {**src.model_dump(mode="json", by_alias=True), "id": src.id, "services": list(cur["profile"].services)}
        parsed = adapter.parse(raw, dict(request.headers), info, cur["secrets"].get(src.id, ""), now)
        if parsed.refusal:
            status = 401 if parsed.refusal == "bad_signature" else 413 if parsed.refusal == "too_large" else 400
            return JSONResponse({"refused": parsed.refusal}, status)
        if parsed.replay_key and replay.seen(f"{src.id}:{parsed.replay_key}", now):
            return {"received": len(parsed.alerts), "changed": 0, "replayed": True}
        changed = intake.accept(parsed.alerts, now)
        return {"received": len(parsed.alerts), "changed": len(changed), **(parsed.reply or {})}

    @app.post("/v1/alerts/in/{source_id}")
    async def alerts_in(source_id: str, request: Request):
        profile = cur["profile"]
        if profile is None:
            return JSONResponse({"detail": "no setup file is loaded (legacy mode): alerts come in on "
                                           "/v1/alerts/webhook"}, 404)
        src = next((x for x in profile.alerts.sources if x.id == source_id), None)
        if src is None:
            return JSONResponse({"detail": "unknown alert source"}, 404)
        return await take_alerts(src, request)

    # ---- alerts from Alertmanager ---------------------------------------------------------
    @app.post("/v1/alerts/webhook")
    async def webhook(request: Request, authorization: str = Header(default="")):
        if cur["profile"] is not None:
            # With a file this route is an alias for the file's one alertmanager source (p5-common point 14).
            ams = [x for x in cur["profile"].alerts.sources if x.kind == "alertmanager"]
            if len(ams) != 1:
                why = ("the setup file declares no alertmanager source" if not ams else
                       f"the setup file declares {len(ams)} alertmanager sources, so this route cannot tell which")
                return JSONResponse({"detail": f"{why}; post to /v1/alerts/in/<source id> instead"}, 404)
            return await take_alerts(ams[0], request)
        if not _same(authorization, f"Bearer {s.webhook_token}" if s.webhook_token else ""):
            raise HTTPException(401, "webhook token required")
        try:
            payload = await request.json()
        except ValueError:
            raise HTTPException(400, "not json")
        if not isinstance(payload, dict):
            raise HTTPException(400, "not an alert payload")
        changed = alerts.ingest(payload)
        for a in changed:
            named = {"service": cur["registry"].alert_service(a)} if cur["registry"] is not None else {}
            log.append("alert", alertname=a["alertname"], status=a["status"], fingerprint=a["fingerprint"],
                       starts_at=a["starts_at"], **named)
        if changed:
            fire_and_forget(hand_alerts_to_agent(changed))
        return {"received": len(payload.get("alerts", []) or []), "changed": len(changed)}

    # ---- audit anchors (so a rewritten agent log is caught) -------------------------------
    anchors_path = s.data_dir / "anchors.jsonl"

    @app.post("/v1/audit/anchor", dependencies=[Depends(agent_key)])
    async def anchor(a: Anchor):
        with anchors_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"ts": clock(), **a.model_dump()}) + "\n")
        log.append("anchor", incident_id=a.incident_id, seq=a.seq)  # the grader reads closes from the job log
        return {"ok": True}

    @app.get("/v1/audit/anchors/{incident_id}")
    async def get_anchors(incident_id: str):
        if not anchors_path.exists():
            return {"anchors": []}
        rows = [json.loads(x) for x in anchors_path.read_text(encoding="utf-8").splitlines() if x.strip()]
        return {"anchors": [r for r in rows if r["incident_id"] == incident_id]}

    # ---- harness (never reachable with the agent's key) -----------------------------------
    @app.post("/harness/reset", dependencies=[Depends(harness_key)])
    async def harness_reset(r: HarnessReset):
        cancelled = await runner.kill()
        log.new_epoch(r.epoch)
        alerts.clear()
        book.clear()
        if watcher is not None:
            watcher.reset()  # the tracker's episodes and the forecast history go with the epoch
        approvals.clear()
        lockdown.unlock("harness")
        idem.clear()
        untaken_paged.clear()
        log.append("harness_reset", epoch=r.epoch, cancelled=cancelled)
        try:
            resp = await client.post(f"{s.agent_url}/control/reset", json={"epoch": r.epoch},
                                     headers={"X-Agent-Key": s.agent_key}, timeout=10.0)
            agent_ok = resp.status_code == 200
        except httpx.HTTPError:
            agent_ok = False
        if not agent_ok:
            return JSONResponse({"ok": False, "epoch": r.epoch, "error": "agent did not confirm the reset"}, 503)
        return {"ok": True, "epoch": r.epoch}

    return app
