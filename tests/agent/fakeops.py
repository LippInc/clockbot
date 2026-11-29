"""A scripted stand-in for the ops API, for agent tests. State is plain data a test edits; every call is logged."""
from __future__ import annotations

import asyncio
from typing import Any, Callable

from clockbot.agent.opsclient import OpResult, SourceDown


class FakeClock:
    def __init__(self, t: float = 1_800_000_000.0):
        self.t = t

    def __call__(self) -> float:
        return self.t

    async def sleep(self, s: float) -> None:
        self.t += s
        await asyncio.sleep(0)


def check_body(op: str, params: dict, checks: list[dict], lockdown: bool = False) -> dict:
    return {"op": op, "params": params, "would_run": bool(checks) and all(c["state"] == "met" for c in checks)
            and not lockdown, "lockdown": lockdown, "checks": checks, "plan": {}}


def chk(name: str, state: str, detail: str = "", source: str = "prometheus", value: Any = None) -> dict:
    return {"name": name, "state": state, "detail": detail or f"{name} {state}", "value": value, "threshold": None,
            "source": source}


class FakeOps:
    def __init__(self, clock: FakeClock):
        self.clock = clock
        self.active = "green"
        self.flag_values = {"log_level": "info", "degraded_mode": "off", "recommendations": "on"}
        self.metrics: dict[tuple[str, str | None], Any] = {}   # (name, color) -> value or callable(clock) -> value
        self.down: set[str] = set()                            # source names that raise SourceDown
        self.probes: dict[str, bool] = {"shop-blue": True, "shop-green": True, "payments": True}
        self.disk_data: dict = {"size_bytes": 100, "used_bytes": 10, "used_ratio": 0.1,
                                "folders": {"shop-blue": [{"name": "app.log"}], "shop-green": [{"name": "app.log"}]}}
        self.ledger_entries: list[dict] = []
        self.oplog_entries: list[dict] = []
        self.live_alerts = {"firing": [], "recently_resolved": []}
        # op key -> list of check dicts (or callable returning them); missing = not met by runbook gate
        self.check_rules: dict[str, Callable[[], list[dict]] | list[dict]] = {}
        self.on_run: dict[str, Callable[[dict], Any]] = {}     # op -> effect; may be async
        self.run_status: dict[str, str] = {}                  # op -> forced status (default done)
        self.refusal_checks: dict[str, list[dict]] = {}       # op -> checks a "refused" run_op lists
        self.lockdown = False
        self.lockdown_at: float | None = None             # when the latch was set (the ops API's "at")
        self.calls: list[tuple] = []
        self.pages: list[dict] = []
        self.anchors: list[dict] = []
        self.approvals: dict[str, dict] = {}
        self.approval_answer: str | None = None                # None = nobody answers (denied at the deadline)
        self.run_approvals: list[str | None] = []              # the approval id each run_op carried
        self.withdrawn: list[tuple[str, str]] = []
        self.log_lines: dict[str, list[str]] = {}               # service -> raw docker log lines

    def _down(self, source: str):
        if source in self.down:
            raise SourceDown(source, "connection refused")

    async def flags(self):
        self.calls.append(("flags",))
        self._down("flags")
        return {"flags": dict(self.flag_values), "active": {"color": self.active, "version": "v1", "since": 0}}

    async def services(self):
        self._down("containers")
        return {"services": [{"service": s, "container": {"status": "running", "restart_count": 0}, "probe": {"ok": ok}}
                             for s, ok in self.probes.items()]}

    async def ledger(self, since=None):
        self._down("ledger")
        return {"entries": list(self.ledger_entries)}

    async def disk(self):
        self._down("disk")
        return dict(self.disk_data)

    async def oplog(self, since=None):
        self._down("oplog")
        return {"epoch": "e-test", "entries": list(self.oplog_entries)}

    async def metric(self, name, color=None, range_s=0):
        self.calls.append(("metric", name, color))
        self._down("metrics")
        self._down(f"metrics:{name}")
        v = self.metrics.get((name, color), self.metrics.get((name, None)))
        if callable(v):
            v = v(self.clock())
        return {"name": name, "color": color, "value": v}

    async def logs(self, service, tail=200):
        self._down(f"logs:{service}")
        return {"service": service, "lines": list(self.log_lines.get(service, []))}

    async def probe(self, service):
        self.calls.append(("probe", service))
        self._down(f"probe:{service}")
        return {"ok": self.probes.get(service, False), "status": 200, "latency_ms": 3.0}

    async def alerts(self):
        self._down("alerts")
        return self.live_alerts

    async def state(self):
        return {"lockdown": {"locked": self.lockdown, "at": self.lockdown_at}}

    async def check(self, op, params):
        from clockbot.agent.rules import op_key
        key = op_key(op, params)
        self.calls.append(("check", key))
        rule = self.check_rules.get(key)
        if rule is None:
            checks = [chk("runbook_allows", "not_met", "not in the runbook", "alertmanager+runbooks")]
        else:
            checks = [chk("runbook_allows", "met", "listed", "alertmanager+runbooks")] + list(rule() if callable(rule) else rule)
        return OpResult(200, check_body(op, params, checks, self.lockdown))

    async def run_op(self, op, params, incident_id, idempotency_key, reason, approval_id=None, wait_s=45.0):
        from clockbot.agent.rules import op_key
        self.calls.append(("run_op", op_key(op, params), idempotency_key))
        self.run_approvals.append(approval_id)
        effect = self.on_run.get(op_key(op, params)) or self.on_run.get(op)
        if effect:
            res = effect(params)
            if asyncio.iscoroutine(res):
                await res
        status = self.run_status.get(op_key(op, params), "done")
        if status == "refused":
            body = {"status": "refused", "reason": "precondition_not_met", "detail": "a precondition is not met"}
            if op_key(op, params) in self.refusal_checks:  # the real ops API lists the checks it refused on
                body["checks"] = self.refusal_checks[op_key(op, params)]
            return OpResult(409, body)
        return OpResult(200, {"job_id": "job-1", "op": op, "params": params, "status": status, "steps": []})

    async def page(self, incident_id, kind, title, lines, idempotency_key, source=None):
        self.pages.append({"incident_id": incident_id, "kind": kind, "title": title, "lines": lines,
                           "key": idempotency_key, "source": source})
        return OpResult(200, {"status": "sent"})

    async def anchor(self, incident_id, seq, digest):
        self.anchors.append({"incident_id": incident_id, "seq": seq, "hash": digest})
        return OpResult(200, {"ok": True})

    async def request_approval(self, incident_id, op, params, question, pick, readings):
        aid = f"ap-{len(self.approvals):08x}"
        self.approvals[aid] = {"id": aid, "incident_id": incident_id, "op": op, "params": params, "question": question,
                               "status": "pending", "decided_by": None, "expires_at": self.clock() + 600}
        return OpResult(200, dict(self.approvals[aid]))

    async def withdraw_approval(self, aid, incident_id):
        self.withdrawn.append((aid, incident_id))
        return OpResult(200, {"status": "withdrawn"})

    async def approval(self, aid):
        self._down("approvals")
        a = self.approvals[aid]
        if a["status"] == "pending" and self.approval_answer:
            a.update(status=self.approval_answer, decided_by="on-call")
        elif a["status"] == "pending" and self.clock() >= a["expires_at"]:
            a.update(status="denied", decided_by="timeout")
        return dict(a)

    def ran(self) -> list[str]:
        return [c[1] for c in self.calls if c[0] == "run_op"]


# ---- profile mode (part 7) ------------------------------------------------------------------------------------
# The ops API as a profile-mode agent sees it: the app view, readings by name, services with the member each one
# serves through, logs only where the file declares them, checks and ops by action id. It is lane TA's sealed
# `ViewOps` (tests/agent/p7kit.py), so the builder's tests and the sealed tests run on one stand-in. The legacy
# `FakeOps` above stays until lanes B and C move their tests to the view.
from .p7kit import FakeClock as ViewClock, ViewOps, view_dict  # noqa: E402


class ProfileOps(ViewOps):
    """`ViewOps` with the impact readings of the view holding (every impact line met), unless `healthy=False`."""

    def __init__(self, view: dict | str = "sandbox", clock: Any = None, healthy: bool = True):
        data = view_dict(view) if isinstance(view, str) else view
        super().__init__(data, clock or ViewClock())
        if healthy:
            for line in data["impact"]:
                v = line["value"]
                op = line["op"]
                self.values[line["reading"]] = v if op in ("==", ">=", "<=") else (v * 0.2 if op in ("<",) else v + 1)
        self.approval_answer: str | None = None   # None = nobody answers (denied at the deadline)
        self.withdrawn: list[tuple[str, str]] = []
        self.refusal_checks: dict[str, list[dict]] = {}  # key -> the checks a refused run lists

    async def run_op(self, op, params, incident_id, idempotency_key, reason, approval_id=None, wait_s=45.0):
        r = await super().run_op(op, params, incident_id, idempotency_key, reason, approval_id, wait_s)
        key = self.key(op, params)
        if r.body.get("status") == "refused" and key in self.refusal_checks:
            r.body["checks"] = self.refusal_checks[key]
        return r

    async def withdraw_approval(self, aid, incident_id):
        self.withdrawn.append((aid, incident_id))
        return OpResult(200, {"status": "withdrawn"})

    async def approval(self, aid):
        a = self.approvals[aid]
        if a["status"] == "pending" and self.approval_answer:
            a.update(status=self.approval_answer, decided_by="on-call")
        return await super().approval(aid)
