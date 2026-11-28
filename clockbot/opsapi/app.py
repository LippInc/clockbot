"""The ops API: the only component with power over the demo stack.

It exposes a closed list of operations with validated parameters, computes every
precondition itself from trusted telemetry, runs each change as a stepped job that a kill can
cancel between steps, and writes its own job log. The agent can ask; this service decides.
"""
from __future__ import annotations

import asyncio
import hmac
import json
import secrets
import time
from typing import Awaitable, Callable, Literal

import httpx
from fastapi import Body, Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from ..runbooks import load_runbooks
from . import config, jobs, preconditions as pre
from .approvals import Approvals
from .oplog import AlertBook, Lockdown, OpsLog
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


def create_app(settings: config.Settings | None = None, http: httpx.AsyncClient | None = None,
               clock=time.time, runbooks: dict | None = None,
               sleep: Callable[[float], Awaitable[None]] = asyncio.sleep) -> FastAPI:
    s = settings or config.Settings.from_env()
    s.data_dir.mkdir(parents=True, exist_ok=True)
    client = http or httpx.AsyncClient()
    tel = Telemetry(s, client, clock)
    log = OpsLog(s.data_dir, clock)
    lockdown = Lockdown(s.data_dir, clock)
    alerts = AlertBook(clock)
    approvals = Approvals(s.data_dir, clock)
    runner = jobs.JobRunner(log, lockdown)
    books = runbooks if runbooks is not None else load_runbooks(s.runbook_dir)
    op_lock = asyncio.Lock()
    idem: dict[str, dict] = {}
    background: set[asyncio.Task] = set()

    app = FastAPI(title="Clockbot ops API", docs_url=None, redoc_url=None)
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
        cur = runner.current
        return {"lockdown": lockdown.state, "epoch": log.epoch,
                "running_job": cur and {"job_id": cur["job_id"], "op": cur["state"]["op"],
                                        "pending": cur["state"]["pending"]}}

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
    async def evaluate(op: str, params: dict) -> tuple[list[pre.Check], dict]:
        if op == "switch_back":
            checks, plan = await pre.switch_back(tel, alerts, params)
        elif op == "restart_service":
            checks, plan = await pre.restart_service(tel, alerts, params)
        elif op == "compress_logs":
            checks, plan = await pre.compress_logs(tel, alerts, params)
        else:
            checks, plan = await pre.set_flag(tel, alerts, params, log)
        return [pre.runbook_gate(op, params, alerts, books), *checks], plan

    def parse_params(op: str, raw: dict) -> dict:
        return OP_PARAMS[op].model_validate(raw).model_dump()

    @app.post("/v1/check/{op}", dependencies=[Depends(agent_key)])
    async def check(op: str, body: dict = Body(default_factory=dict)):
        if op not in OP_PARAMS:
            raise HTTPException(404, "unknown op")
        try:
            params = parse_params(op, CheckRequest.model_validate(body).params)
        except ValidationError as exc:
            raise HTTPException(422, exc.errors(include_url=False, include_context=False))
        checks, plan = await evaluate(op, params)
        checks += pre.budget_check(op, params, log, s.budgets)
        return {"op": op, "params": params, "would_run": pre.all_met(checks) and not lockdown.locked,
                "lockdown": lockdown.locked, "checks": [c.as_dict() for c in checks], "plan": plan}

    # ---- mutating ops ---------------------------------------------------------------------
    @app.post("/v1/ops/{op}", dependencies=[Depends(agent_key)])
    async def run_op(op: str, body: dict = Body(default_factory=dict)):
        if op not in OP_PARAMS:
            return refuse(op[:40], "unknown_op", "not on the op list", 404)
        try:
            req = OpRequest.model_validate(body)
            params = parse_params(op, req.params)
        except ValidationError as exc:
            return refuse(op, "bad_params", json.dumps(exc.errors(include_url=False, include_context=False))[:500], 422)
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
            checks = pre.budget_check(op, params, log, s.budgets)
            plan: dict = {}
            if req.approval_id:
                ok, why = approvals.consume(req.approval_id, op, params)
                if not ok:
                    return refuse(op, "approval_invalid", why, 409, incident_id=req.incident_id)
                _, plan = await evaluate(op, params)  # still need the plan (target color, files)
                checks.append(pre.Check("approved", pre.MET, f"released by approval {req.approval_id}",
                                        req.approval_id, source="approvals"))
            else:
                more, plan = await evaluate(op, params)
                checks = more + checks
            if not pre.all_met(checks):
                return refuse(op, "precondition_not_met", "a precondition is not met", 409,
                              incident_id=req.incident_id, checks=[c.as_dict() for c in checks])
            if op == "switch_back" and not plan:
                return refuse(op, "precondition_not_met", "no switch target", 409, incident_id=req.incident_id)
            job_id = f"job-{secrets.token_hex(4)}"
            log.append("job_started", job_id=job_id, op=op, params=params, incident_id=req.incident_id,
                       idempotency_key=req.idempotency_key, approval_id=req.approval_id, reason=req.reason,
                       plan=plan, checks=[c.as_dict() for c in checks])
            if op == "switch_back":
                steps = jobs.switch_back_steps(tel, plan, req.idempotency_key)
            elif op == "restart_service":
                steps = jobs.restart_steps(tel, params["service"])
            elif op == "compress_logs":
                steps = jobs.compress_steps(tel, plan)
            else:
                steps = jobs.set_flag_steps(tel, params["name"], params["value"], req.idempotency_key, req.reason)
            task = runner.start(job_id, op, params, steps)
            idem[req.idempotency_key] = {"job_id": job_id, "op": op, "params": params,
                                         "checks": [c.as_dict() for c in checks]}
        await asyncio.wait([task], timeout=req.wait_s)  # never cancels the job; only a kill does
        view = {**idem[req.idempotency_key], **_job_view(runner.results[job_id])}
        return view

    def _job_view(state: dict) -> dict:
        return {"status": state["status"], "steps": state["steps"], "pending": state["pending"],
                "error": state.get("error")}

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
                   and e.get("op") == "page" and (e.get("params") or {}).get("source", "incident") == source)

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
        if req.op not in OP_PARAMS:
            raise HTTPException(404, "unknown op")
        try:
            params = parse_params(req.op, req.params)
        except ValidationError as exc:
            raise HTTPException(422, exc.errors(include_url=False, include_context=False))
        a = approvals.create(req.incident_id, req.op, params, req.question, req.pick, req.readings)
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
    @app.post("/v1/kill")
    async def kill(a: Actor = Body(default_factory=Actor)):
        t_kill = clock()
        lockdown.lock(a.by, a.reason or "kill switch")
        log.append("kill", by=a.by, reason=a.reason, at=t_kill)
        denied = approvals.deny_pending("kill switch")
        if denied:
            log.append("approvals_denied", by="kill switch", approval_ids=denied)
        cancelled = await runner.kill()
        log.append("kill_done", by=a.by, cancelled=cancelled)
        fire_and_forget(tell_agent("/control/kill", {"by": a.by, "at": t_kill}))
        return {"locked": True, "at": t_kill, "cancelled": cancelled}

    @app.post("/v1/lockdown")
    async def lock(a: Actor = Body(default_factory=Actor)):
        lockdown.lock(a.by, a.reason or "lockdown")
        log.append("lockdown", by=a.by, reason=a.reason)
        return {"locked": True}

    @app.post("/v1/unlock", dependencies=[Depends(approval_token)])
    async def unlock(a: Actor = Body(default_factory=Actor)):
        lockdown.unlock(a.by)
        log.append("unlock", by=a.by)
        return {"locked": False}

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
            log.append("alert", alertname=a["alertname"], status=a["status"], fingerprint=a["fingerprint"],
                       starts_at=a["starts_at"])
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
