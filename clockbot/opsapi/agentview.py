"""The agent's read side in profile mode: what the agent learns about the app, from the setup file in force.

One router, built by `build_router(agent_key)` (the same agent-key dependency the other agent routes use; this
module has no auth of its own). It is included only when a setup file is loaded, and before any route of the
same path that answers for the built-in table, so the agent is never shown anything but the app it is plugged
into. Nothing here changes anything; every route reads.

Routes
  GET /v1/profile                 the sanitised setup file (`profile_view`): ids, verbs, modes, enum params,
                                  runbooks, impact lines, readings. Never a URL, an argv, a body, a header or an
                                  environment variable name.
  GET /v1/readings?name=..        `{name: {value, state, source, at, trust[, why][, series]}}`, unknown name 404.
  GET /v1/services                per service: driver state (TRUSTED numbers only), the health reading, the
                                  member the driver resolves to (only a declared member), a short error word.
  GET /v1/logs/{service}          the tail of a service declared `logs: docker|systemd`; every other service 404.
  GET /v1/probe/{service}         the health reading of a service that declares a health URL; others 404.
  GET /v1/folders                 TRUSTED largest-files listing of each compress folder and declared disk.
  GET /v1/summary                 the app's name, impact lines, then each service's liveness, the `already`
                                  switches, and `errors` (reading id -> a short word, for each reading that did not
                                  answer). No key, like the dashboard's read of the built-in table was; it carries no
                                  owner prose but the name and the reading labels.

The seam (set by the app in profile mode): `app.state.profile` (a loaded `Profile`), `app.state.readings` (an
object with `read(name) -> Value`, sync or async), `app.state.drivers` (service id -> that service's driver). Optional:
`app.state.lockdown` (its `.state` is echoed by the summary). `app.state.registry` is not read here.
"""
from __future__ import annotations

import asyncio
import inspect
import math
import os
import re
import shutil
import time
from typing import Any, Callable

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse

from .. import secretshape
from ..drivers import logshape
from ..profile import VERB_ORDER
from ..profile.schema import DISK_READING_RE, SERVICE_READINGS, default_unit
from ..readings import mounts
from ..readings.host import declared_disk_paths, disk_reading_name

DRIVER_TIMEOUT_S = 5.0        # one driver call (state, resolve, logs)
FOLDER_TIMEOUT_S = 3.0        # one folder listing (a dead mount must not hang the answer)
FOLDER_SCAN_MAX = 5000        # directory entries looked at per folder
FOLDER_FILES_SHOWN = 10       # largest files listed per folder; the rest are counted
LOG_TAIL_MAX = 1000
LOG_LINE_CHARS = 2000
READINGS_MAX_NAMES = 50
SERIES_POINTS = 120
SERIES_MIN_S, SERIES_MAX_S = 60, 900
TEXT_CHARS = 2000
STATE_KEY_RE = re.compile(r"[a-z][a-z0-9_]{0,47}")
LOG_KINDS = ("docker", "systemd")
HEALTH_READINGS = ("up", "latency_s", "tls_days")  # the built-ins a health URL gives; the rest of SERVICE_READINGS are runtime

_clock: Callable[[], float] = time.time   # tests replace it


# ---- secrets in text that is served -------------------------------------------------------------------------
# Log lines and text readings are an app's own words: a key can sit in them. They go through the repo's one masking rule
# (`secretshape.mask_lines`, the one the drivers end their log tails in), after `logshape.clean_line` has taken terminal
# escapes, control characters and invisible characters out of each line (`mask_lines` does not: an escape inside a
# secret would hide it from the rule). Masking twice gives what masking once gives.
MASK = secretshape.MASK
# Served text is cut to MASK_READ times its served length BEFORE masking, then masked, then cut to length: masking a
# whole 5 MB line ran 3.2 s on the event loop (review LOW-6), and a secret that crosses the final cut is still whole
# (or at least as long as the served line) when the rule reads it.
MASK_READ = 2


def mask_lines(lines: list[str]) -> list[str]:
    """Every line cleaned (`logshape.clean_line`), then masked by `secretshape.mask_lines` (a private key's lines go
    whole). The one door every served log line and text reading goes through."""
    return secretshape.mask_lines([logshape.clean_line(line) for line in lines])


def mask_text(text: str) -> str:
    """A served string, line by line (a line break stays a line break)."""
    return "\n".join(mask_lines(text.split("\n")))


# ---- the view of the setup file -----------------------------------------------------------------------------
def _cond(c: Any, with_for: bool = True) -> dict:
    out = {"reading": c.reading, "op": c.op, "value": c.value}
    if with_for:
        out["for_s"] = c.for_s
    return out


def _logs_kind(logs: str | None) -> str | None:
    """`docker`, `systemd` or `file`; None when the file declares no log source."""
    if logs is None:
        return None
    return "file" if logs.startswith("file:") else logs      # a file path is never shown


def _service_view(svc: Any) -> dict:
    out = {"kind": svc.platform.kind, "health": svc.health is not None, "logs": _logs_kind(svc.logs),
           "depends_on": list(svc.depends_on), "members": list(svc.members),
           "external": svc.platform.kind == "external", "aka": list(svc.aka)}
    return out


def _action_view(a: Any) -> dict:
    out = {"verb": a.verb, "targets": list(a.targets), "mode": a.mode,
           "params": {n: list(p.enum) for n, p in a.params.items() if p.enum is not None},
           "params_one_of": [dict(x) for x in a.params_one_of],
           "undo": a.undo, "reversible": a.reversible,
           "when": [_cond(c) for c in a.when],
           "already": _cond(a.already, with_for=False) if a.already is not None else None,
           "budget": a.budget, "degrades": a.degrades, "cause": a.cause, "description": a.description,
           "offered": a.offered}
    return out


def _reading_view(rid: str, r: Any) -> dict:
    prefix = rid.partition(".")[0] if "." in rid else None
    return {"kind": r.kind, "trust": r.trust, "service": r.service or prefix, "label": r.label, "unit": r.unit}


def profile_view(profile: Any) -> dict:
    """What `GET /v1/profile` answers: the setup file as the agent may know it. Pure; a function of the profile.
    It names ids, verbs, modes, enum lists, runbooks, readings and owner prose, and never carries a URL, an
    argv, a request body, a header, a folder path or an environment variable name.

    A reading's `service` is its declared service, or else the id's prefix (the part before the first `.`). It names
    the reading's subject and may be a group that is not a service (`client.success_ratio` -> `client`): a consumer
    checks `services` before treating it as one. A service's `logs` is `docker`, `systemd` or `file`, and null when
    the file declares none."""
    out: dict = {
        "sha256": profile.sha256,
        "app": {"name": profile.app.name, "description": profile.app.description, "hold_s": profile.app.hold_s},
        "services": {sid: _service_view(s) for sid, s in profile.services.items()},
        "actions": {aid: _action_view(a) for aid, a in profile.actions.items()},
        "runbooks": {alert: [[a, p] for a, p in zip(ids, profile.runbook_phases.get(alert) or ("any",) * len(ids))]
                     for alert, ids in profile.runbooks.items()},
        "runbook_fallback": profile.runbook_fallback,
        "impact": [_cond(c) for c in profile.impact],
        "recovery": {alert: [_cond(c) for c in conds] for alert, conds in profile.recovery.items()},
    }
    out["readings"] = {rid: _reading_view(rid, r) for rid, r in profile.readings.items()}
    # `start` is in the closed order only for a file that has a start action: a file without one shows the agent the order it always did
    used = {a.verb for a in profile.actions.values()}
    out["verb_order"] = [v for v in VERB_ORDER if v != "start" or v in used]
    return out


# ---- reading values -----------------------------------------------------------------------------------------
def _unit(name: str, reading: Any = None) -> str:
    explicit = getattr(reading, "unit", None)
    if explicit:
        return explicit
    tail = name.rsplit(".", 1)[-1]
    if tail in ("up", "running", "oom"):
        return "flag"
    return default_unit(name)   # the suffix rule (`_ratio`, `_bytes`, `_per_s`, `_s`, `_seconds`, else a count) has one home: the loader


def _jsonable_number(v: Any) -> Any:
    return int(v) if isinstance(v, bool) else v


def value_dict(v: Any, name: str, trust: str = "TRUSTED") -> dict:
    """One reading's answer as `{value, state, source, at, trust[, why][, basis]}`. A value that is not a finite number
    or bounded text reads not_checked: nothing here invents a number."""
    state = getattr(v, "state", None)
    val = getattr(v, "value", None)
    t = getattr(getattr(v, "trust", None), "value", getattr(v, "trust", None)) or trust
    at = getattr(v, "at", None)
    out = {"value": None, "state": "not_checked", "source": str(getattr(v, "source", "") or "readings"),
           "at": at if isinstance(at, (int, float)) and not isinstance(at, bool) and math.isfinite(at) else _clock(),
           "trust": str(t)}
    why = getattr(v, "why", None)
    if state == "ok":
        if isinstance(val, (int, float)) and math.isfinite(val):
            out.update(value=_jsonable_number(val), state="ok")
            basis = getattr(v, "basis", None)
            if isinstance(basis, str) and basis:
                out["basis"] = basis[:120]       # what the number is a fraction of, when its name does not say
        elif isinstance(val, str):
            out.update(value=mask_text(val[:MASK_READ * TEXT_CHARS])[:TEXT_CHARS], state="ok")
        elif isinstance(val, (list, tuple)) and all(isinstance(x, str) for x in val):
            out.update(value=[x[:500] for x in mask_lines([x[:MASK_READ * 500] for x in val[:20]])], state="ok")
        else:
            why = "not a number or text"
    elif why is None:
        why = "not checked"
    if why and (out["state"] != "ok" or out["source"] == "writable"):   # a writable reading says why it reads 0
        out["why"] = str(why)[:120]
    return out


async def _settle(result: Any) -> Any:
    return await result if inspect.isawaitable(result) else result


async def _read(readings: Any, name: str, trust: str = "TRUSTED") -> dict:
    try:
        return value_dict(await _settle(readings.read(name)), name, trust)
    except Exception as exc:       # a dead source is not_checked, whatever way it dies
        return {"value": None, "state": "not_checked", "source": "readings", "at": _clock(), "trust": trust,
                "why": type(exc).__name__}


_ERROR_WORD = re.compile(r"[A-Za-z][A-Za-z0-9]{0,39}")


def _error_kind(vd: dict) -> str:
    """The short word for a reading that did not answer: the exception class name when the source raised (the
    `why` of such an answer), else `not_checked`. Never a sentence, never a message."""
    why = vd.get("why")
    return why if isinstance(why, str) and _ERROR_WORD.fullmatch(why) else "not_checked"


def trusted_number(vd: dict) -> float | int | None:
    """The number of a TRUSTED, answered, numeric reading; None for anything else."""
    v = vd.get("value")
    if vd.get("state") == "ok" and vd.get("trust") == "TRUSTED" and isinstance(v, (int, float)) \
            and not isinstance(v, bool) and math.isfinite(v):
        return v
    return None


def known_reading(profile: Any, name: str) -> tuple[bool, Any, str]:
    """(known, the declared Reading or None, its trust). The names a profile has: declared readings, the
    built-ins of a declared service, and the host disks the file declares."""
    r = profile.readings.get(name)
    if r is not None:
        return True, r, r.trust
    svc, sep, tail = name.partition(".")
    if sep and svc in profile.services and tail in SERVICE_READINGS:
        s = profile.services[svc]
        # the same two rules as the view's own: probe readings need a health URL, runtime readings a platform
        if (s.health is not None) if tail in HEALTH_READINGS else (s.platform.kind != "external"):
            return True, None, "TRUSTED"
        return False, None, "TRUSTED"
    m = DISK_READING_RE.fullmatch(name)
    if m and m.group(1) in declared_disk_paths(profile):
        return True, None, "TRUSTED"
    return False, None, "TRUSTED"


def _holds(op: str, value: float, limit: float) -> bool:
    return {"==": value == limit, "!=": value != limit, "<": value < limit, "<=": value <= limit,
            ">": value > limit, ">=": value >= limit}[op]


# ---- driver calls -------------------------------------------------------------------------------------------
async def _call(fn: Callable, *args: Any) -> Any:
    """A driver method that may be sync or async, under one deadline. A sync one runs off the event loop."""
    if inspect.iscoroutinefunction(fn):
        res = await asyncio.wait_for(fn(*args), DRIVER_TIMEOUT_S)
    else:
        res = await asyncio.wait_for(asyncio.to_thread(fn, *args), DRIVER_TIMEOUT_S)
    if inspect.isawaitable(res):
        res = await asyncio.wait_for(res, DRIVER_TIMEOUT_S)
    return res


def _error_word(exc: BaseException) -> str:
    """Only the kind of failure, never a message: a driver's text may hold what a platform said."""
    return "timeout" if isinstance(exc, (asyncio.TimeoutError, TimeoutError)) else type(exc).__name__


def _trusted_state(raw: Any) -> dict:
    """The numbers of a driver's `state()`: finite numbers (a bool as 0 or 1) under id-shaped keys. Text is
    never carried."""
    out: dict = {}
    if not isinstance(raw, dict):
        return out
    for k, v in raw.items():
        if not (isinstance(k, str) and STATE_KEY_RE.fullmatch(k)):
            continue
        if isinstance(v, bool):
            out[k] = int(v)
        elif isinstance(v, (int, float)) and math.isfinite(v):
            out[k] = v
    return out


async def _resolved_member(driver: Any, svc: Any) -> tuple[str | None, str | None]:
    """(member id, error word). Set only when the driver names one of the service's declared members."""
    if not svc.members or driver is None:
        return None, None
    try:
        got = await _call(driver.resolve, svc)
    except Exception as exc:
        return None, _error_word(exc)
    return (got, None) if isinstance(got, str) and got in svc.members else (None, None)


# ---- the folder listing -------------------------------------------------------------------------------------
_safe_name: Callable[[Any], str] | None = None


def _load_safe_name() -> Callable[[Any], str]:
    """The collector's own name filter (the one the agent's evidence uses), imported once and on first need:
    its first call pulls the agent's brain module in, which takes seconds, so it never runs on the event loop
    nor under a folder deadline."""
    global _safe_name
    if _safe_name is None:
        from ..agent.collector import safe_name
        safe_name("app.log")
        _safe_name = safe_name
    return _safe_name


def _scan_folder(path: str) -> dict:
    """Largest files of one folder and the volume under it. Reads only; runs on a thread."""
    from ..drivers.hostfiles import rotated_files
    safe_name = _load_safe_name()

    out: dict = {"size_bytes": None, "used_ratio": None, "files": [], "more_files": 0, "more_bytes": 0,
                 "truncated": False, "error": None}
    if mounts.refusal(path) is not None:     # the Docker install: a folder the owner did not mount is the container's own
        out["error"] = "not a mounted folder"
        return out
    try:
        usage = shutil.disk_usage(path)
        if usage.total > 0:
            out["size_bytes"] = usage.total
            out["used_ratio"] = round(1 - usage.free / usage.total, 6)
    except OSError as exc:
        out["error"] = type(exc).__name__
    try:
        rotated = set(rotated_files(path))
    except Exception:
        rotated = set()
    rows: list[tuple[str, int]] = []
    try:
        with os.scandir(path) as it:
            for i, e in enumerate(it):
                if i >= FOLDER_SCAN_MAX:
                    out["truncated"] = True
                    break
                try:
                    if e.is_file(follow_symlinks=False):
                        rows.append((e.name, e.stat(follow_symlinks=False).st_size))
                except OSError:
                    continue
    except OSError as exc:
        out["error"] = out["error"] or type(exc).__name__
        return out
    # A name the secret rule calls secret-shaped (a long hex run, a key prefix) is never shown, whatever `safe_name`
    # makes of it: the file is counted with the rest, with no name.
    hidden = [r for r in rows if secretshape.secret_rule(r[0]) is not None]
    rows = [r for r in rows if secretshape.secret_rule(r[0]) is None]
    rows.sort(key=lambda r: (-r[1], r[0]))
    out["files"] = [{"name": safe_name(n), "bytes": b, "rotated": n in rotated} for n, b in rows[:FOLDER_FILES_SHOWN]]
    out["more_files"] = max(len(rows) - FOLDER_FILES_SHOWN, 0) + len(hidden)
    out["more_bytes"] = sum(b for _, b in rows[FOLDER_FILES_SHOWN:]) + sum(b for _, b in hidden)
    return out


def _folder_users(profile: Any) -> dict[str, tuple[list[str], list[str]]]:
    """folder path -> (target services, action ids) of the compress actions that use it."""
    users: dict[str, tuple[list[str], list[str]]] = {}
    for aid, a in profile.actions.items():
        if a.verb != "compress_logs":
            continue
        for t in a.targets:
            f = a.folder_for(t)
            if f:
                svcs, acts = users.setdefault(f, ([], []))
                if t not in svcs:
                    svcs.append(t)
                if aid not in acts:
                    acts.append(aid)
    return users


# ---- the router ---------------------------------------------------------------------------------------------
def build_router(agent_key: Callable) -> APIRouter:
    """The router. `agent_key` is the ops API's own agent-key dependency; every route but the summary uses it."""
    router = APIRouter()
    keyed = [Depends(agent_key)]

    def state_of(request: Request) -> tuple[Any, Any, dict]:
        st = request.app.state
        profile = getattr(st, "profile", None)
        if profile is None:
            raise HTTPException(404, "no setup file is loaded")
        return profile, getattr(st, "readings", None), getattr(st, "drivers", None) or {}

    async def read(readings: Any, name: str, trust: str = "TRUSTED") -> dict:
        if readings is None:
            return {"value": None, "state": "not_checked", "source": "readings", "at": _clock(), "trust": trust,
                    "why": "no readings source"}
        return await _read(readings, name, trust)

    @router.get("/v1/profile", dependencies=keyed)
    async def get_profile(request: Request):
        profile, _, _ = state_of(request)
        return profile_view(profile)

    @router.get("/v1/readings", dependencies=keyed)
    async def get_readings(request: Request, name: list[str] = Query(default=[]), range_s: int = 0):
        profile, readings, _ = state_of(request)
        if not name:
            return JSONResponse({"detail": "no_names", "reason": "no_names"}, 400)
        if len(name) > READINGS_MAX_NAMES:
            return JSONResponse({"detail": "too_many_names", "reason": "too_many_names",
                                 "max": READINGS_MAX_NAMES}, 400)
        known = [known_reading(profile, n) for n in name]
        if not all(k[0] for k in known):
            return JSONResponse({"detail": "unknown_reading", "reason": "unknown_reading",
                                 "unknown_count": sum(1 for k in known if not k[0])}, 404)
        out: dict = {}
        for n, (_, _, trust) in zip(name, known):
            out[n] = await read(readings, n, trust)
        if range_s:
            span = min(max(range_s, SERIES_MIN_S), SERIES_MAX_S)
            for n in out:
                out[n]["series"] = _series(readings, n, span)
        return out

    @router.get("/v1/services", dependencies=keyed)
    async def get_services(request: Request):
        profile, readings, drivers = state_of(request)

        async def row(sid: str, svc: Any) -> dict:
            kind = svc.platform.kind
            driver = drivers.get(sid)       # the app keys its drivers by service id
            out = {"service": sid, "kind": kind, "state": {}, "probe": None, "resolved": None, "error": None}
            if svc.health is not None:
                out["probe"] = {"up": await read(readings, f"{sid}.up"),
                                "latency_s": await read(readings, f"{sid}.latency_s")}
            if kind == "external":
                return out
            if driver is None:
                out["error"] = "no driver"
                return out
            try:
                out["state"] = _trusted_state(await _call(driver.state, svc))
            except Exception as exc:
                out["error"] = _error_word(exc)
            member, err = await _resolved_member(driver, svc)
            out["resolved"] = member
            out["error"] = out["error"] or err
            return out

        rows = await asyncio.gather(*(row(sid, s) for sid, s in profile.services.items()))
        return {"services": list(rows)}

    @router.get("/v1/logs/{service}", dependencies=keyed)
    async def get_logs(request: Request, service: str, tail: int = 200):
        profile, _, drivers = state_of(request)
        svc = profile.services.get(service)
        if svc is None or svc.logs not in LOG_KINDS:
            raise HTTPException(404, "unknown service")
        tail = max(1, min(tail, LOG_TAIL_MAX))
        fn = getattr(drivers.get(service), "logs", None)
        if fn is None:
            raise HTTPException(503, "logs_unavailable")
        try:
            lines = await _call(fn, svc, tail)
        except Exception as exc:
            raise HTTPException(503, f"logs_unavailable: {_error_word(exc)}")
        lines = [str(x) for x in (lines if isinstance(lines, (list, tuple)) else [])][-tail:]
        lines = [x[:LOG_LINE_CHARS] for x in mask_lines([x[:MASK_READ * LOG_LINE_CHARS] for x in lines])]
        return {"service": service, "lines": lines}

    @router.get("/v1/probe/{service}", dependencies=keyed)
    async def get_probe(request: Request, service: str):
        profile, readings, _ = state_of(request)
        svc = profile.services.get(service)
        if svc is None or svc.health is None:
            raise HTTPException(404, "unknown service")
        up = await read(readings, f"{service}.up")
        lat = await read(readings, f"{service}.latency_s")
        up_n, lat_n = trusted_number(up), trusted_number(lat)
        return {"service": service, "ok": None if up_n is None else bool(up_n >= 1), "status": None,
                "latency_ms": None if lat_n is None else round(lat_n * 1000, 1),
                "error": None if up_n is not None else up.get("why", "not checked"),
                "up": up, "latency_s": lat}

    @router.get("/v1/folders", dependencies=keyed)
    async def get_folders(request: Request):
        profile, _, _ = state_of(request)
        users = _folder_users(profile)
        await asyncio.to_thread(_load_safe_name)

        async def one(path: str) -> dict:
            try:
                info = await asyncio.wait_for(asyncio.to_thread(_scan_folder, path), FOLDER_TIMEOUT_S)
            except (asyncio.TimeoutError, TimeoutError):
                info = {"size_bytes": None, "used_ratio": None, "files": [], "more_files": 0, "more_bytes": 0,
                        "truncated": False, "error": "timeout"}
            svcs, acts = users.get(path, ([], []))
            return {"reading": disk_reading_name(path), "services": svcs, "actions": acts, **info}

        return {"folders": list(await asyncio.gather(*(one(p) for p in declared_disk_paths(profile))))}

    @router.get("/v1/summary")
    async def get_summary(request: Request):
        profile, readings, drivers = state_of(request)
        signals: list[dict] = []
        seen: set[str] = set()
        errors: dict[str, str] = {}     # reading id -> a short word, for each reading that did not answer

        async def signal(name: str, limit: dict | None) -> None:
            if name in seen:
                return
            seen.add(name)
            _, decl, trust = known_reading(profile, name)
            vd = await read(readings, name, trust)
            if vd.get("state") != "ok":
                errors[name] = _error_kind(vd)
            num = trusted_number(vd)
            holds = None if num is None or limit is None else _holds(limit["op"], num, limit["value"])
            label = getattr(decl, "label", None) or name
            signals.append({"name": name, "label": label, "value": num, "state": "ok" if num is not None
                            else "not_checked", "unit": _unit(name, decl), "limit": limit, "holds": holds})

        for c in profile.impact:
            await signal(c.reading, {"op": c.op, "value": c.value})
        for sid, svc in profile.services.items():
            if svc.members or (svc.platform.kind == "external" and svc.health is None):
                continue        # a service that stands for its members is shown through them
            await signal(f"{sid}.up" if svc.health is not None else f"{sid}.running", {"op": "==", "value": 1})

        switches: dict = {}
        for aid, a in profile.actions.items():
            if a.already is not None:
                known, decl, trust = known_reading(profile, a.already.reading)
                vd = await read(readings, a.already.reading, trust) if known else None
                if vd is not None and vd.get("state") != "ok":
                    errors.setdefault(a.already.reading, _error_kind(vd))
                switches[aid] = trusted_number(vd) if vd is not None else None

        async def resolve(sid: str, svc: Any) -> tuple[str, str | None]:
            member, _ = await _resolved_member(drivers.get(sid), svc)
            return sid, member

        pairs = await asyncio.gather(*(resolve(sid, s) for sid, s in profile.services.items() if s.members))
        lock = getattr(getattr(request.app.state, "lockdown", None), "state", None)
        return {"app": profile.app.name, "at": _clock(), "lockdown": lock, "errors": errors, "signals": signals,
                "switches": switches, "resolved": {sid: m for sid, m in pairs if m is not None}}

    return router


def _series(readings: Any, name: str, span_s: int) -> list | None:
    """The reading's own samples of the last `span_s` seconds as `[at, number]` pairs (TRUSTED numbers only),
    thinned to at most SERIES_POINTS; None when the source keeps no history."""
    rings = getattr(readings, "rings", None)
    if rings is None:
        return None
    try:
        samples = rings.ring(name).since(_clock() - span_s)
    except Exception:
        return None
    pts = []
    for at, v in samples:
        n = trusted_number(value_dict(v, name))
        if n is not None:
            pts.append([at, n])
    if len(pts) > SERIES_POINTS:
        last = len(pts) - 1       # first and newest sample kept, the rest evenly spread
        pts = [pts[round(i * last / (SERIES_POINTS - 1))] for i in range(SERIES_POINTS)]
    return pts
