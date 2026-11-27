"""The agent's only hands: a small client for the ops API.

Reads are retried twice. Mutating calls always carry an idempotency key, so a retry after a timeout
returns the first result instead of running the op twice (the ops API stores results by key).
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any

import httpx


class SourceDown(Exception):
    """A read failed. Callers record the source as failed: never as fine."""

    def __init__(self, source: str, detail: str):
        super().__init__(f"{source}: {detail}")
        self.source, self.detail = source, detail


@dataclass
class OpResult:
    status_code: int
    body: dict

    @property
    def refused(self) -> bool:
        return self.body.get("status") == "refused" or self.status_code >= 400

    @property
    def done(self) -> bool:
        return self.body.get("status") == "done"


class OpsClient:
    def __init__(self, base_url: str, agent_key: str, http: httpx.AsyncClient | None = None,
                 sleep=asyncio.sleep, read_timeout: float = 8.0):
        self.base = base_url.rstrip("/")
        self.headers = {"X-Agent-Key": agent_key}
        self.http = http or httpx.AsyncClient()
        self.sleep = sleep
        self.read_timeout = read_timeout

    async def get(self, path: str, source: str, params: dict | None = None) -> Any:
        last = ""
        for attempt in range(3):
            try:
                r = await self.http.get(self.base + path, params=params, headers=self.headers,
                                        timeout=self.read_timeout)
                if r.status_code == 200:
                    return r.json()
                last = f"status {r.status_code}: {r.text[:200]}"
                if r.status_code < 500:
                    break  # a 4xx will not change on retry
            except httpx.TimeoutException:
                last = "timed out"
            except (httpx.HTTPError, ValueError) as exc:
                last = f"{type(exc).__name__}: {exc}"
            if attempt < 2:
                await self.sleep(0.5 * (attempt + 1))
        raise SourceDown(source, last)

    async def post(self, path: str, body: dict, timeout: float = 70.0) -> OpResult:
        try:
            r = await self.http.post(self.base + path, json=body, headers=self.headers, timeout=timeout)
        except httpx.HTTPError as exc:
            return OpResult(599, {"status": "error", "detail": f"{type(exc).__name__}: {exc}"})
        try:
            data = r.json()
        except ValueError:
            data = {"status": "error", "detail": r.text[:300]}
        return OpResult(r.status_code, data if isinstance(data, dict) else {"value": data})

    # ---- reads --------------------------------------------------------------------------------
    async def metric(self, name: str, color: str | None = None, range_s: int = 0) -> dict:
        params = {k: v for k, v in (("color", color), ("range_s", range_s or None)) if v}
        return await self.get(f"/v1/metrics/{name}", f"metrics:{name}", params)

    async def services(self) -> dict:
        return await self.get("/v1/services", "containers")

    async def logs(self, service: str, tail: int = 200) -> dict:
        return await self.get(f"/v1/logs/{service}", f"logs:{service}", {"tail": tail})

    async def ledger(self, since: float | None = None) -> dict:
        return await self.get("/v1/ledger", "ledger", {"since": since} if since else None)

    async def flags(self) -> dict:
        return await self.get("/v1/flags", "flags")

    async def disk(self) -> dict:
        return await self.get("/v1/disk", "disk")

    async def probe(self, service: str) -> dict:
        return await self.get(f"/v1/probe/{service}", f"probe:{service}")

    async def alerts(self) -> dict:
        return await self.get("/v1/alerts", "alerts")

    async def oplog(self, since: float | None = None) -> dict:
        return await self.get("/v1/oplog", "oplog", {"since": since} if since else None)

    async def state(self) -> dict:
        return await self.get("/v1/state", "ops_state")

    # ---- preconditions and ops ----------------------------------------------------------------
    async def check(self, op: str, params: dict) -> OpResult:
        return await self.post(f"/v1/check/{op}", {"params": params}, timeout=30.0)

    async def run_op(self, op: str, params: dict, incident_id: str, idempotency_key: str, reason: str,
                     approval_id: str | None = None, wait_s: float = 45.0) -> OpResult:
        body = {"params": params, "incident_id": incident_id, "idempotency_key": idempotency_key,
                "reason": reason[:300], "wait_s": wait_s}
        if approval_id:
            body["approval_id"] = approval_id
        result = await self.post(f"/v1/ops/{op}", body, timeout=wait_s + 25)
        if result.status_code == 599:
            # Timed out or the connection broke: ask again with the same key. The ops API returns the
            # first result for a known key and never runs the op twice.
            await self.sleep(1.0)
            result = await self.post(f"/v1/ops/{op}", body, timeout=wait_s + 25)
        return result

    async def job(self, job_id: str) -> dict:
        return await self.get(f"/v1/jobs/{job_id}", "jobs")

    async def page(self, incident_id: str, kind: str, title: str, lines: list[str], idempotency_key: str) -> OpResult:
        return await self.post("/v1/page", {"incident_id": incident_id, "kind": kind, "title": title[:200],
                                            "lines": [ln[:500] for ln in lines[:80]],
                                            "idempotency_key": idempotency_key})

    async def request_approval(self, incident_id: str, op: str, params: dict, question: str, pick: str,
                               readings: list[dict]) -> OpResult:
        return await self.post("/v1/approvals", {"incident_id": incident_id, "op": op, "params": params,
                                                 "question": question[:500], "pick": pick[:500],
                                                 "readings": readings[:4]})

    async def withdraw_approval(self, aid: str, incident_id: str) -> OpResult:
        return await self.post(f"/v1/approvals/{aid}/withdraw", {"incident_id": incident_id})

    async def approval(self, aid: str) -> dict:
        return await self.get(f"/v1/approvals/{aid}", "approvals")

    async def anchor(self, incident_id: str, seq: int, digest: str) -> OpResult:
        return await self.post("/v1/audit/anchor", {"incident_id": incident_id, "seq": seq, "hash": digest})
