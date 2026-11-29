"""The agent's only hands: a small client for the ops API.

Reads are retried twice. Mutating calls always carry an idempotency key, so a retry after a timeout
returns the first result instead of running the op twice (the ops API stores results by key).
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any

import httpx

READINGS_PER_CALL = 50  # the ops API reads at most this many names per call


class SourceDown(Exception):
    """A read failed. Callers record the source as failed: never as fine."""

    def __init__(self, source: str, detail: str):
        super().__init__(f"{source}: {detail}")
        self.source, self.detail = source, detail


OP_WAIT_S = 45.0   # how long one op call waits for its job to end; a job still running then comes back as `running`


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

    async def get(self, path: str, source: str, params: Any = None) -> Any:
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

    # ---- reads: the app view and its readings (profile mode) ----------------------------------
    async def profile(self) -> dict:
        """The app view (`GET /v1/profile`): ids, verbs, runbooks, readings; never a URL or an env name."""
        return await self.get("/v1/profile", "profile")

    async def readings(self, names, range_s: int = 0) -> dict:
        """{name: value dict} for reading names of the view (`GET /v1/readings`, at most READINGS_PER_CALL a call).
        A name the ops API does not know makes the call fail (404 unknown_reading): ask only for `view.readable()`."""
        names = list(dict.fromkeys(names))
        out: dict = {}
        for i in range(0, len(names), READINGS_PER_CALL):
            chunk = names[i:i + READINGS_PER_CALL]
            params: list = [("name", n) for n in chunk] + ([("range_s", range_s)] if range_s else [])
            got = await self.get("/v1/readings", "readings", params)
            if not isinstance(got, dict):
                raise SourceDown("readings", "the answer is not an object")
            out.update(got)
        return out

    async def folders(self) -> dict:
        """The ops API's TRUSTED folder listing (`GET /v1/folders`): one entry per compress folder or declared disk."""
        return await self.get("/v1/folders", "disk")

    async def disk(self) -> dict:
        """The folder listing in the shape the collector reads: {size_bytes, used_ratio, folders: {service: [{name,
        bytes, rotated}]}, more: {service: {files, bytes}}, errors: {service: error}, safe_names: True}. The names
        were already passed through the collector's `safe_name` by the ops API (`safe_names`), so they are never
        filtered twice. The volume numbers are the fullest folder's."""
        raw = await self.folders()
        entries = [e for e in (raw.get("folders") or []) if isinstance(e, dict)] if isinstance(raw, dict) else []
        if not entries:
            raise SourceDown("disk", "the ops API lists no folder")
        folders: dict[str, list] = {}
        more: dict[str, dict] = {}
        errors: dict[str, str] = {}
        for e in entries:
            files = [f for f in (e.get("files") or []) if isinstance(f, dict)]
            for owner in (e.get("services") or [e.get("reading") or "folder"]):
                owner = str(owner)
                folders.setdefault(owner, []).extend(files)
                m = more.setdefault(owner, {"files": 0, "bytes": 0})
                for k, src in (("files", "more_files"), ("bytes", "more_bytes")):
                    n = e.get(src)
                    m[k] += n if isinstance(n, int) and not isinstance(n, bool) and n > 0 else 0
                if e.get("error"):
                    errors[owner] = str(e["error"])[:80]
        read = [e for e in entries if isinstance(e.get("used_ratio"), (int, float))]
        top = max(read, key=lambda e: e["used_ratio"]) if read else entries[0]
        return {"size_bytes": top.get("size_bytes"), "used_ratio": top.get("used_ratio"), "folders": folders,
                "more": more, "errors": errors, "safe_names": True}

    # ---- reads: the legacy routes (lane B's brain still calls them until it moves to the view) -------------
    async def metric(self, name: str, color: str | None = None, range_s: int = 0) -> dict:
        params = {k: v for k, v in (("color", color), ("range_s", range_s or None)) if v}
        return await self.get(f"/v1/metrics/{name}", f"metrics:{name}", params)

    async def services(self) -> dict:
        return await self.get("/v1/services", "services")

    async def logs(self, service: str, tail: int = 200) -> dict:
        return await self.get(f"/v1/logs/{service}", f"logs:{service}", {"tail": tail})

    async def ledger(self, since: float | None = None) -> dict:
        return await self.get("/v1/ledger", "ledger", {"since": since} if since else None)

    async def flags(self) -> dict:
        return await self.get("/v1/flags", "flags")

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
                     approval_id: str | None = None, wait_s: float = OP_WAIT_S) -> OpResult:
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

    async def page(self, incident_id: str, kind: str, title: str, lines: list[str], idempotency_key: str,
                   source: str | None = None) -> OpResult:
        body = {"incident_id": incident_id, "kind": kind, "title": title[:200],
                "lines": [ln[:500] for ln in lines[:80]], "idempotency_key": idempotency_key}
        if source is not None:
            body["source"] = source
        return await self.post("/v1/page", body)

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
