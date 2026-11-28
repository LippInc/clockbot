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
import stat
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import Awaitable, Callable

import httpx

from . import config, gzname
from .oplog import Lockdown, OpsLog
from .telemetry import SourceError, Telemetry, rotated_files


class Cancelled(Exception):
    """A step stopped because of a kill. `result` (optional, a dict) is what the step had already done when the
    kill landed (its call answered, its confirm poll was stopped): the job record keeps it."""

    def __init__(self, text: str = "", result: dict | None = None):
        super().__init__(text)    # the text alone: the result never lands in str(exc)
        self.result = result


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
    """One step of a job. A driver's step may also carry `longest_wait_s`: the worst-case time from a kill to the
    step stopping its own work (contract section 6); a kill waits that long, plus a second, for it to stop."""
    name: str
    fn: Callable[[CancelToken], Awaitable[dict]]


OUTPUT_CHARS = 4000      # the cap on any text of a step's result that the record keeps
KILL_WAIT_DEFAULT_S = 0.0  # a step that declares no longest_wait_s is taken to stop at once
KILL_WAIT_SLACK_S = 1.0    # the wait after the declared time, before the task itself is cancelled
KILL_TASK_SLACK_S = 0.5    # how long a task cancel is given to end the step before the kill reads "not confirmed"
KILLED_NOTE = "started, not finished; it may have taken effect"
KILL_CONFIRMED, KILL_NOT_CONFIRMED = "killed", "kill sent, not confirmed"
KILL_TOO_LATE_NOTE = "the job ended by itself before the kill took effect"
CANCELLED_AFTER_EFFECT = "cancelled_after_effect"
STEP_CANCELLED_ITSELF = "step_cancelled_itself"


def _clip(node, depth: int = 0):
    """A step result as the record keeps it: text cut to OUTPUT_CHARS, nesting and long lists bounded."""
    if isinstance(node, str):
        return node[:OUTPUT_CHARS]
    if depth >= 4:
        return "<too deep>"
    if isinstance(node, dict):
        return {str(k)[:80]: _clip(v, depth + 1) for k, v in list(node.items())[:50]}
    if isinstance(node, (list, tuple)):
        return [_clip(v, depth + 1) for v in list(node)[:50]]
    return node


def kill_wait_s(step) -> float:
    """What a kill waits for this step: its declared `longest_wait_s` (0 when it declares none) plus the slacks."""
    wait = getattr(step, "longest_wait_s", None)
    return (KILL_WAIT_DEFAULT_S if wait is None else float(wait)) + KILL_WAIT_SLACK_S + KILL_TASK_SLACK_S


def worst_kill_wait_s(steps) -> float:
    """The longest a kill can take on a job made of these steps: a client that asks for the answer waits this long."""
    return max((kill_wait_s(s) for s in steps), default=0.0)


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
                 "pending": [s.name for s in steps], "result": {}, "running_step": None,
                 "kill_wait_s": worst_kill_wait_s(steps)}
        self.results[job_id] = state
        task = asyncio.create_task(self._run(state, steps, token))
        self.current = {"job_id": job_id, "task": task, "token": token, "state": state}
        return task

    async def _run(self, state: dict, steps: list[Step], token: CancelToken) -> dict:
        job_id, op, params = state["job_id"], state["op"], state["params"]
        killed: list[str] = []
        state["killed_steps"] = killed
        try:
            for step in steps:
                token.check()
                if self.lockdown.locked:
                    raise Cancelled()
                state["running_step"] = step
                out = _clip(await step.fn(token) or {})
                state["running_step"] = None
                late = self._late(state)
                state["steps"].append({**out, "step": step.name, "ok": True, **late})
                state["pending"].remove(step.name)
                self.log.append("step_done", job_id=job_id, op=op, step=step.name, detail=out, **late)
            state["status"] = "done"
        except asyncio.CancelledError as exc:
            if token.cancelled:  # a kill asked for it
                self._killed(state, exc, killed)
            else:                # nobody asked: the step (or something under it) cancelled itself
                state["status"] = "failed"
                state["error"] = state["why"] = STEP_CANCELLED_ITSELF
                self._failed_step(state, exc, why=STEP_CANCELLED_ITSELF)
        except Cancelled as exc:
            self._killed(state, exc, killed)
        except (StepFailed, SourceError, httpx.HTTPError, OSError) as exc:
            state["status"] = "failed"
            state["error"] = str(exc)
            self._failed_step(state, exc)
        except Exception as exc:
            # A driver's own error carries text written for this (it names why and never holds a secret);
            # anything else is recorded by its type only, so no stray text reaches the record.
            state["status"] = "failed"
            state["error"] = str(exc) if _is_driver_error(exc) else type(exc).__name__
            self._failed_step(state, exc)
        finally:
            if state["status"] == "running":  # a job never stays running, whatever ended it
                state["status"] = "failed"
                state.setdefault("error", "the job ended unexpectedly")
            state["running_step"] = None
            self.log.append("job_finished", job_id=job_id, op=op, params=params, status=state["status"],
                            cancelled_steps=list(state["pending"]) if state["status"] == "cancelled" else [],
                            killed_steps=killed, error=state.get("error"),
                            **({"why": state["why"]} if state.get("why") else {}),
                            **({"killed_late": True} if state.get("killed_late") else {}))
            if self.current and self.current["job_id"] == job_id:
                self.current = None
        return state

    def _killed(self, state: dict, exc: BaseException | None, killed: list[str]) -> None:
        """A step stopped by a kill. It had started, so it is never "not run". Its own words win (a driver says
        what may still happen); with a `result` (its call had answered) the step is `cancelled_after_effect` and
        keeps that result, cut like every other output."""
        state["status"] = "cancelled"
        ran = state["running_step"]
        if ran is None:
            return
        # Only a Cancelled's own text is the note; a task cancel has none (its text is not a driver's words).
        text = str(exc) if isinstance(exc, Cancelled) else ""
        note = _clip(text) if text else KILLED_NOTE
        result = getattr(exc, "result", None)
        rec: dict = {"step": ran.name, "ok": False, "killed": True, "note": note}
        extra: dict = {}
        if isinstance(result, dict):
            out = _clip(result)
            rec = {**out, **rec, "status": CANCELLED_AFTER_EFFECT}
            extra = {"status": CANCELLED_AFTER_EFFECT, "result": out}
        killed.append(ran.name)
        state["pending"].remove(ran.name)
        state["steps"].append(rec)
        self.log.append("step_killed", job_id=state["job_id"], op=state["op"], step=ran.name, detail=note, **extra)

    def _failed_step(self, state: dict, exc: BaseException | None, why: str | None = None) -> None:
        """The step that failed keeps what it reported (its `.result`), cut like every other output; the step's own
        word for `step` and `ok` is never taken."""
        ran = state["running_step"]
        if ran is None:
            return
        result = getattr(exc, "result", None)
        out = _clip(result) if isinstance(result, dict) else {}
        outcome = getattr(exc, "outcome", None)
        if isinstance(outcome, str) and outcome:   # a step may name how it ended (the actions runner does)
            out["outcome"] = _clip(outcome)
        if "outcome" in out and isinstance(out["outcome"], str):
            state["outcome"] = out["outcome"]
        late = self._late(state)
        more = {"why": why} if why else {}
        if ran.name in state["pending"]:   # it is recorded now: not "pending" any more (steps that never ran stay)
            state["pending"].remove(ran.name)
        state["steps"].append({**out, "step": ran.name, "ok": False, **more, **late})
        self.log.append("step_failed", job_id=state["job_id"], op=state["op"], step=ran.name, detail=out,
                        **more, **late)

    @staticmethod
    def _late(state: dict) -> dict:
        """A step that ended after its kill had already answered "not confirmed" is recorded as it ended, plus
        `killed_late` (on the step and on the job)."""
        if state.get("kill_unconfirmed"):
            state["killed_late"] = True
            return {"killed_late": True}
        return {}

    async def kill(self) -> dict | None:
        """Stop the running job (contract z18): cancel its token, wait for the running step to stop on its own, at
        most its `longest_wait_s` plus a second, and only then cancel the task. `result` follows the job's record:
        "killed" when the record says cancelled, "done" or "failed" (with a note) when the job ended by itself
        inside the wait, "kill sent, not confirmed" when the job has not stopped; a step that finishes later is
        recorded as it ended with `killed_late`."""
        cur = self.current
        if not cur:
            return None
        state = cur["state"]
        ran = state["running_step"]
        wait = getattr(ran, "longest_wait_s", None)
        bound = (KILL_WAIT_DEFAULT_S if wait is None else float(wait)) + KILL_WAIT_SLACK_S
        cur["token"].cancel()
        await asyncio.wait([cur["task"]], timeout=bound)
        if not cur["task"].done():
            cur["task"].cancel()
            await asyncio.wait([cur["task"]], timeout=KILL_TASK_SLACK_S)
        confirmed = cur["task"].done()
        # What was killed and what was cancelled is read from the record after the wait, so the answer agrees with
        # the job: a step that finished inside the wait is finished, not killed.
        if confirmed:
            killed = list(state["killed_steps"])
            cancelled = list(state["pending"]) if state["status"] == "cancelled" else []
        else:
            state["kill_unconfirmed"] = True
            killed = [ran.name] if ran is not None and state["running_step"] is ran else []
            cancelled = [n for n in state["pending"] if n not in killed]
        out = {"job_id": cur["job_id"], "op": state["op"], "cancelled_steps": cancelled, "killed_steps": killed,
               "confirmed": confirmed, "job_status": state["status"]}
        if not confirmed:
            out["result"] = KILL_NOT_CONFIRMED
        elif state["status"] == "cancelled":   # the record says the kill stopped it ("killed", or killed after effect)
            out["result"] = KILL_CONFIRMED
        else:                                  # the job ended by itself inside the wait: the answer says so
            out["result"] = state["status"]
            out["note"] = KILL_TOO_LATE_NOTE
        return out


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


def _lexists(p: Path) -> bool:
    return os.path.lexists(p)


def _is_complete_copy(src: Path, gz: Path) -> bool:
    """True only when `gz` is a regular file (not a link) that decompresses, whole, to exactly the bytes of `src`: the same
    byte count and CRC32 (`gzname`), and `src` did not change while it was read. The `.gz` is only read."""
    try:
        if not stat.S_ISREG(gz.lstat().st_mode):
            return False
        with gz.open("rb") as f:
            theirs = gzname.gz_digest(f.read)
        if theirs is None:
            return False
        before = src.stat()
        with src.open("rb") as f:
            mine = gzname.plain_digest(f.read)
        after = src.stat()
    except OSError:
        return False
    return (mine == theirs and mine[0] == before.st_size == after.st_size
            and before.st_mtime_ns == after.st_mtime_ns)


def _gzip_one(src: Path) -> dict:
    """gzip one rotated log. The rule for a `.gz` already there (an app that rotates by renaming makes the same names
    again) is gzname's, and the product driver (clockbot/drivers/hostfiles.py) follows it too: a complete copy means an
    earlier compress was cut off, so the original goes (`finished an earlier compress`); any other `.gz` is never
    overwritten, appended to or deleted, and the file is compressed to `<name>.<UTC stamp>[-2..-9].gz`."""
    dst = src.with_name(src.name + ".gz")
    if not _lexists(dst):
        return _gzip_to(src, dst, later=False)
    if _is_complete_copy(src, dst):
        size = src.stat().st_size
        src.unlink()
        return {"file": src.name, "finished": gzname.FINISHED, "bytes_freed": size}
    for name in gzname.later_gz_names(src.name):
        new = src.with_name(name)
        tmp = src.with_name(name + ".tmp")
        if _lexists(new) or _lexists(tmp):
            continue
        try:
            os.close(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))   # ours now: nobody's file is truncated
        except FileExistsError:
            continue
        return _gzip_to(src, new, later=True)
    return {"file": src.name, "skipped": gzname.NO_FREE_NAME}


def _gzip_to(src: Path, dst: Path, later: bool) -> dict:
    tmp = dst.with_name(dst.name + ".tmp")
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
        if later:
            try:
                os.link(tmp, dst)            # never overwrites: a name that appeared meanwhile stays what it is
            except FileExistsError:
                return {"file": src.name, "skipped": f"{dst.name} appeared while compressing; it was not overwritten"}
            tmp.unlink()
        else:
            os.replace(tmp, dst)
        src.unlink()
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    out = {"file": src.name, "bytes_before": before, "bytes_after": dst.stat().st_size}
    if later:
        out["copy"] = dst.name
    return out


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
        freed = sum(d["bytes_freed"] if "bytes_freed" in d else d.get("bytes_before", 0) - d.get("bytes_after", 0)
                    for d in done)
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

