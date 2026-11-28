"""Stepped jobs: every mutating op is a list of short steps with a cancel check between them.

A kill sets the cancel token and cancels the task. A step that has not started never starts.
Waits inside a step (health probes, the gap between probes) wake on the token at once. The one
thing a kill cannot undo is a single request already on the wire; the longest such request is
the container restart (stop timeout plus start), stated in SAFETY.md.
"""
from __future__ import annotations

import asyncio
import gzip
import os
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import Awaitable, Callable

import httpx

from . import config
from .oplog import Lockdown, OpsLog
from .telemetry import SourceError, Telemetry, rotated_files


class Cancelled(Exception):
    pass


class StepFailed(Exception):
    pass


def _is_driver_error(exc: BaseException) -> bool:
    """A `DriverError` of the drivers' shared base (contract section 6), matched by its class name: this module
    must not import the drivers package."""
    return any(c.__name__ == "DriverError" for c in type(exc).__mro__)


class CancelToken:
    def __init__(self) -> None:
        self._ev = asyncio.Event()

    def cancel(self) -> None:
        self._ev.set()

    @property
    def cancelled(self) -> bool:
        return self._ev.is_set()

    def check(self) -> None:
        if self._ev.is_set():
            raise Cancelled()

    async def sleep(self, seconds: float) -> None:
        try:
            await asyncio.wait_for(self._ev.wait(), seconds)
        except asyncio.TimeoutError:
            return
        raise Cancelled()


@dataclass
class Step:
    name: str
    fn: Callable[[CancelToken], Awaitable[dict]]


class JobRunner:
    def __init__(self, log: OpsLog, lockdown: Lockdown):
        self.log = log
        self.lockdown = lockdown
        self.current: dict | None = None
        self.results: dict[str, dict] = {}

    @property
    def busy(self) -> bool:
        return self.current is not None

    def start(self, job_id: str, op: str, params: dict, steps: list[Step]) -> asyncio.Task:
        token = CancelToken()
        state = {"job_id": job_id, "op": op, "params": params, "status": "running", "steps": [],
                 "pending": [s.name for s in steps], "result": {}}
        self.results[job_id] = state
        task = asyncio.create_task(self._run(state, steps, token))
        self.current = {"job_id": job_id, "task": task, "token": token, "state": state}
        return task

    async def _run(self, state: dict, steps: list[Step], token: CancelToken) -> dict:
        job_id, op, params = state["job_id"], state["op"], state["params"]
        try:
            for step in steps:
                token.check()
                if self.lockdown.locked:
                    raise Cancelled()
                out = await step.fn(token)
                state["steps"].append({"step": step.name, "ok": True, **(out or {})})
                state["pending"].remove(step.name)
                self.log.append("step_done", job_id=job_id, op=op, step=step.name, detail=out or {})
            state["status"] = "done"
        except (Cancelled, asyncio.CancelledError):
            state["status"] = "cancelled"
        except (StepFailed, SourceError, httpx.HTTPError, OSError) as exc:
            state["status"] = "failed"
            state["error"] = str(exc)
        except Exception as exc:
            # A driver's own error carries text written for this (it names why and never holds a secret);
            # anything else is recorded by its type only, so no stray text reaches the record.
            state["status"] = "failed"
            state["error"] = str(exc) if _is_driver_error(exc) else type(exc).__name__
        finally:
            if state["status"] == "running":  # a job never stays running, whatever ended it
                state["status"] = "failed"
                state.setdefault("error", "the job ended unexpectedly")
            self.log.append("job_finished", job_id=job_id, op=op, params=params, status=state["status"],
                            cancelled_steps=list(state["pending"]) if state["status"] == "cancelled" else [],
                            error=state.get("error"))
            if self.current and self.current["job_id"] == job_id:
                self.current = None
        return state

    async def kill(self) -> dict | None:
        cur = self.current
        if not cur:
            return None
        cur["token"].cancel()
        cur["task"].cancel()
        await asyncio.wait([cur["task"]], timeout=3.0)
        return {"job_id": cur["job_id"], "op": cur["state"]["op"], "cancelled_steps": cur["state"]["pending"]}


# ---- the steps of each op ---------------------------------------------------------------------

def _platform_headers(tel: Telemetry) -> dict:
    return {"X-Platform-Key": tel.s.platform_key}


def switch_back_steps(tel: Telemetry, plan: dict, idem: str) -> list[Step]:
    svc, color = plan["to_service"], plan["to_color"]

    def probe_step(i: int) -> Step:
        async def fn(token: CancelToken) -> dict:
            if i > 1:
                await token.sleep(config.SWITCH_PROBE_GAP_S)
            p = await tel.probe(svc)
            if not p.ok:
                raise StepFailed(f"{svc} failed health probe {i} of {config.SWITCH_PROBES}")
            return {"probe": p.as_dict()}
        return Step(f"probe_previous_{i}", fn)

    async def flip(token: CancelToken) -> dict:
        token.check()
        r = await tel.http.post(f"{tel.s.platform_url}/switch-back", headers=_platform_headers(tel),
                                json={"to_color": color, "idempotency_key": idem}, timeout=5.0)
        if r.status_code != 200:
            raise StepFailed(f"platform refused the switch: {r.status_code} {r.text[:200]}")
        return {"ledger": r.json()}

    async def confirm(token: CancelToken) -> dict:
        active = await tel.active()
        if active.get("color") != color:
            raise StepFailed(f"active color is {active.get('color')} after the switch")
        return {"active": active}

    return [probe_step(i) for i in range(1, config.SWITCH_PROBES + 1)] + [Step("flip", flip), Step("confirm", confirm)]


def restart_steps(tel: Telemetry, service: str) -> list[Step]:
    box: dict = {}

    async def find(token: CancelToken) -> dict:
        c = await tel.container(service)
        box["id"] = c["id"]
        return {"container": c}

    async def restart(token: CancelToken) -> dict:
        token.check()
        await tel.restart(box["id"])
        return {}

    async def wait_healthy(token: CancelToken) -> dict:
        for i in range(config.RESTART_HEALTH_WAIT_S):
            p = await tel.probe(service)
            if p.ok:
                return {"healthy_after_s": i, "probe": p.as_dict()}
            await token.sleep(1.0)
        raise StepFailed(f"{service} not healthy {config.RESTART_HEALTH_WAIT_S} s after the restart")

    return [Step("find_container", find), Step("restart", restart), Step("wait_healthy", wait_healthy)]


def _gzip_one(src: Path) -> dict:
    dst = src.with_name(src.name + ".gz")
    if dst.exists():
        return {"file": src.name, "skipped": "compressed copy exists"}
    tmp = src.with_name(src.name + ".gz.tmp")
    before = src.stat().st_size
    crc = 0
    try:
        with src.open("rb") as fin, gzip.open(tmp, "wb", compresslevel=6) as fout:
            while chunk := fin.read(256 * 1024):
                crc = zlib.crc32(chunk, crc)
                fout.write(chunk)
        check = 0
        with gzip.open(tmp, "rb") as fchk:
            while chunk := fchk.read(256 * 1024):
                check = zlib.crc32(chunk, check)
        if check != crc:
            raise StepFailed(f"{src.name}: compressed copy does not match")
        os.replace(tmp, dst)
        src.unlink()
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return {"file": src.name, "bytes_before": before, "bytes_after": dst.stat().st_size}


def compress_steps(tel: Telemetry, plan: dict) -> list[Step]:
    folder = Path(plan["folder"])
    allowed = {p.name for p in rotated_files(folder)} & set(plan["files"])

    async def compress(token: CancelToken) -> dict:
        done = []
        for p in rotated_files(folder):  # re-listed: only files still present and still allowlisted
            if p.name not in allowed:
                continue
            token.check()
            done.append(await asyncio.to_thread(_gzip_one, p))
        freed = sum(d.get("bytes_before", 0) - d.get("bytes_after", 0) for d in done)
        return {"files": done, "bytes_freed": freed}

    async def measure(token: CancelToken) -> dict:
        d = tel.disk()
        return {"used_ratio_after": d["used_ratio"]}

    return [Step("compress", compress), Step("measure", measure)]


def set_flag_steps(tel: Telemetry, name: str, value: str, idem: str, reason: str) -> list[Step]:
    async def put(token: CancelToken) -> dict:
        token.check()
        r = await tel.http.put(f"{tel.s.platform_url}/flags/{name}", headers=_platform_headers(tel),
                               json={"value": value, "reason": reason[:200], "idempotency_key": idem}, timeout=5.0)
        if r.status_code != 200:
            raise StepFailed(f"platform refused the flag: {r.status_code} {r.text[:200]}")
        return {"ledger": r.json()}

    async def confirm(token: CancelToken) -> dict:
        flags = await tel.flags()
        if flags.get(name) != value:
            raise StepFailed(f"{name} is {flags.get(name)} after the change")
        return {"flags": flags}

    return [Step("set", put), Step("confirm", confirm)]

