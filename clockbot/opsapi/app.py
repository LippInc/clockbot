"""The ops API: the only component with power over the demo stack.

It exposes a closed list of operations with validated parameters, computes every
precondition itself from trusted telemetry, runs each change as a stepped job that a kill can
cancel between steps, and writes its own job log. The agent can ask; this service decides.
"""
from __future__ import annotations

import asyncio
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

from ..profile import Profile, ProfileError, Reason, load as load_profile
from ..runbooks import load_runbooks
from . import config, jobs, preconditions as pre, registry as reg
from .approvals import Approvals
from .oplog import AlertBook, Lockdown, OpsLog
from .readings import NoReadings, Reader, settle
from .telemetry import QUERIES, SourceError, Telemetry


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
             f"Alert {name}, fingerprint {fp}. The ops API tried twice, {config.AGENT_RETRY_WAIT_S:g} s apart."]
    return f"unrouted-{short}", title, lines


@dataclass
class _Op:
    """One runnable action as run_op and /v1/check see it, whether it comes from today's built-in table
    (`mode` is None: no mode gate) or from the setup file."""
    id: str
    verb: str | None
    mode: str | None
    parse: Callable[[dict], dict]                              # raises ValidationError or ParamsRefused
    evaluate: Callable[[dict], Awaitable[tuple[list, dict, Any]]]  # checks (the runbook gate first), plan, extra
    steps: Callable[[dict, dict, Any, Any], Awaitable[list]]       # params, plan, extra, request -> steps
    declaration: str | None = None                             # hash of the action's declaration (None: legacy)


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
               drivers: dict | None = None, readings: Any = None) -> FastAPI:
    s = settings or config.Settings.from_env()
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
    cur: dict[str, Any] = {"path": None, "profile": None, "registry": None}
    if _profile_path():
        path = Path(_profile_path())
        profile = _load_file(path)
        cur.update(path=path, profile=profile, registry=reg.build(profile, driver_table, reader, clock, log))
        alerts.expire_after_s = reg.alert_expiry_s(profile)
        log.append("config_loaded", sha256=profile.sha256, mode_table=profile.mode_table(), why="start",
                   name=path.name)
    op_lock = asyncio.Lock()
    idem: dict[str, dict] = {}
    background: set[asyncio.Task] = set()

    app = FastAPI(title="Clockbot ops API", docs_url=None, redoc_url=None)

    @app.exception_handler(RequestValidationError)
    async def validation_failed(request: Request, exc: RequestValidationError) -> JSONResponse:
        """A body that does not validate is a 422 that names where and why, never what was sent: FastAPI's own
        handler echoes the input, and a lone surrogate in it cannot be encoded (a 500)."""
        rows = [{"loc": _safe_loc(e), "msg": str(e.get("msg", "")), "type": str(e.get("type", ""))}
                for e in exc.errors()]
        return JSONResponse({"detail": _clean(rows)}, 422)
    app.state.log, app.state.lockdown, app.state.alerts, app.state.runner = log, lockdown, alerts, runner
    app.state.approvals, app.state.tel = approvals, tel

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
                page_untaken(changed)
            except httpx.HTTPError:
                log.append("agent_unreachable", path=path)  # it is there; it will see the alert's next change
                return

    untaken_paged: dict[str, float] = {}  # fingerprint -> when its "not taken" page went out

    def page_untaken(changed: list[dict]) -> None:
        for a in changed:
            fp = a["fingerprint"]
            if a["status"] != "firing" or alerts.by_fp.get(fp, {}).get("status") != "firing":
                continue  # resolved alerts never page, nor one that resolved during the retry wait
            last = untaken_paged.get(fp)
            if last is not None and clock() - last < config.UNTAKEN_PAGE_GAP_S:
                continue
            used, limit = page_budget("incident")
            if used >= limit:
                continue  # the failed delivery is already logged as agent_unreachable
            incident_id, title, lines = untaken_page(a["alertname"], fp)
            write_page(incident_id, "your_turn", title, lines, f"{incident_id}-{int(clock())}", "incident")
            untaken_paged[fp] = clock()
            log.append("agent_unreachable_paged", fingerprint=fp, alertname=a["alertname"],
                       incident_id=incident_id)

    # ---- auth -----------------------------------------------------------------------------
    def agent_key(x_agent_key: str = Header(default="")) -> None:
        if not _same(x_agent_key, s.agent_key):
            raise HTTPException(401, "agent key required")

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
        """The action of this id: the setup file's when one is loaded, else today's built-in four."""
        registry: reg.Registry | None = cur["registry"]
        if registry is None:
            if op not in OP_PARAMS:
                return None
            return _Op(op, None, None, lambda raw: parse_legacy(op, raw),
                       lambda params: evaluate_legacy(op, params),
                       lambda params, plan, extra, req: steps_legacy(op, params, plan, req))
        entry = registry.get(op)
        if entry is None:
            return None

        async def evaluate(params: dict) -> tuple[list, dict, Any]:
            if not entry.runs_jobs:  # a `page` action: pages go through /v1/page, never through an op
                note = pre.Check("page_action", pre.NOT_MET, "page actions are sent through /v1/page, not run here")
                return [registry.gate(entry, params, alerts), note], {}, None
            prepared = await registry.prepare(entry, params)
            return [registry.gate(entry, params, alerts), *prepared.checks,
                    *registry.budget_checks(entry, log)], prepared.plan, prepared

        async def steps(params: dict, plan: dict, prepared: Any, req: "OpRequest") -> list:
            return await reg.steps_for(registry, entry, prepared)

        return _Op(entry.id, entry.verb, entry.mode, entry.parse_params, evaluate, steps,
                   registry.declaration(entry))

    @app.post("/v1/check/{op}", dependencies=[Depends(agent_key)])
    async def check(op: str, body: dict = Body(default_factory=dict)):
        handle = lookup(op)
        if handle is None:
            raise HTTPException(404, "unknown op")
        try:
            params = handle.parse(CheckRequest.model_validate(body).params)
        except (ValidationError, reg.ParamsRefused, UnicodeError) as exc:
            raise HTTPException(422, _refusal_detail(exc))
        checks, plan, _ = await handle.evaluate(params)
        # would_run: the evidence is met, nothing is locked down and the mode lets the action run at all. A watch
        # action only reports; an ask action would run once a human approves it (`needs_approval`).
        out = {"op": op, "params": params,
               "would_run": pre.all_met(checks) and not lockdown.locked and handle.mode != "watch",
               "lockdown": lockdown.locked, "checks": [c.as_dict() for c in checks], "plan": plan}
        if handle.mode is not None:
            out.update(mode=handle.mode, verb=handle.verb)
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
            except (ValidationError, reg.ParamsRefused, UnicodeError) as exc:
                return refuse(op, "bad_params", json.dumps(_refusal_detail(exc))[:500], 422)
            checks, plan, extra = await handle.evaluate(params)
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
                checks = [pre.Check("runbook_allows", pre.MET, f"released by approval {req.approval_id}"
                                    f" (alert gate: {gate.detail})", gate.value, source="approvals"),
                          *checks[1:],
                          pre.Check("approved", pre.MET, f"approved by a human: {req.approval_id}", req.approval_id,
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
            log.append("job_started", job_id=job_id, op=op, params=params, incident_id=req.incident_id,
                       idempotency_key=req.idempotency_key, approval_id=req.approval_id, reason=req.reason,
                       plan=plan, checks=[c.as_dict() for c in checks], **more)
            task = runner.start(job_id, op, params, job_steps)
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

    def write_page(incident_id: str, kind: str, title: str, lines: list[str], key: str, source: str) -> dict:
        """The one page sink: the job log entries and the page record. The caller checks the budget."""
        params = {"kind": kind, "source": "intake"} if source == "intake" else {"kind": kind}
        entry = log.append("job_started", op="page", job_id=f"page-{secrets.token_hex(4)}",
                           incident_id=incident_id, params=params, idempotency_key=key)
        record = {"ts": entry["ts"], "incident_id": incident_id, "kind": kind, "title": title,
                  "lines": lines, "sink": "local on-call sink", "signed": "Clockbot (an AI agent)"}
        with pages_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(record) + "\n")
        log.append("job_finished", op="page", job_id=entry["job_id"], status="done", params={"kind": kind})
        return record

    @app.post("/v1/page", dependencies=[Depends(agent_key)])
    async def page(req: PageRequest):
        if req.idempotency_key in idem:
            return idem[req.idempotency_key]
        used, limit = page_budget(req.source)
        if used >= limit:
            words = "intake pages" if req.source == "intake" else "pages"
            return refuse("page", "budget", f"{used} {words} in the last hour", 409, incident_id=req.incident_id)
        record = write_page(req.incident_id, req.kind, req.title, req.lines, req.idempotency_key, req.source)
        idem[req.idempotency_key] = {"status": "sent", "page": record}
        return idem[req.idempotency_key]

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
                registry = reg.build(profile, driver_table, reader, clock, log)
            except ProfileError as exc:
                rows = [{"path": r.path, "line": r.line, "message": r.message} for r in exc.reasons]
                log.append("config_reload_refused", reasons=rows, name=cur["path"].name)
                return JSONResponse({"reason": "profile_invalid", "reasons": rows}, 422)
            previous = cur["profile"].sha256
            cur.update(profile=profile, registry=registry)
            alerts.expire_after_s = reg.alert_expiry_s(profile)
            log.append("config_loaded", sha256=profile.sha256, previous_sha256=previous,
                       mode_table=profile.mode_table(), why="reload", name=cur["path"].name)
            # An approval is a yes to one declaration: any whose action, target services or undo action changed
            # (or whose action is gone) is voided now, pending ones too, so a later yes cannot revive it.
            for aid, was in approvals.void_stale(registry.declarations()):
                log.append("approval_voided", approval_id=aid, was=was, by="reload", why="declaration_changed")
        return {"sha256": profile.sha256, "previous_sha256": previous, "mode_table": profile.mode_table()}

    # ---- alerts from Alertmanager ---------------------------------------------------------
    @app.post("/v1/alerts/webhook")
    async def webhook(request: Request, authorization: str = Header(default="")):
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
