"""The verb templates (contract section 1): the code that decides whether an action of each verb may run.

A template reads only TRUSTED readings, through the injected readings source (`Reader`), and the runtime
state a driver reports with `driver.state(service)`; `resolve` and `state` are given the profile's `Service` object
(`profile.services[id]`, which carries the platform block), never the id, and a sync driver method is called
through `asyncio.to_thread`, never on the event loop (contract section 6, settled 15:00 UTC). The setup file supplies thresholds and targets; it never
supplies logic. A reading that is not_checked (dead source, untrusted, not a number) makes its check NOT_MET
with the reason "not checked", never MET. A driver supplies steps and readings; it never decides.

Keys a driver's `state(service)` may carry (all optional; a missing key reads as "not known"):
  acting            true while the platform is changing the service itself (restart policy mid-restart,
                    rollout in progress)
  release_at, previous_release_live_s, previous_release_pinned, previous_release_available,
  previous_release_id   the release readings a rollback is judged on (contract section 6)
  replicas          the current replica count
"""
from __future__ import annotations

import asyncio
import inspect
import operator
import re
from dataclasses import dataclass, field
from typing import Any

from . import config
from .preconditions import MET, NOT_CHECKED, NOT_MET, Check
from .readings import Reader, Reading, settle

# The fixed thresholds of the templates that the file does not set (the file sets trigger values of `when`
# lines, the `ratio` of compress_logs and the replica bounds of scale).
RESTART_STARTS_10M_LIMIT = 3          # 3 starts in 10 minutes = crash-looping
ROLLBACK_PREVIOUS_LIVE_S = 600        # the previous release must have been live 10 minutes or more
DEFAULT_BUDGETS = {                   # when the action declares no budget: (count, window in seconds)
    "restart": (2, 3600), "rollback": (2, 3600), "scale": (2, 3600), "set_switch": (8, 3600),
    "compress_logs": (3, 3600), "run_action": (2, 3600), "page": (30, 3600),
}
WINDOW_S = {"h": 3600, "day": 86400}
# A release id as a driver reports it: a revision, a version, a commit or a digest (`sha256:...`). No space, no
# control character, at most 253 characters (a Kubernetes name).
RELEASE_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:@/+=-]{0,252}")

OPS = {"==": operator.eq, "!=": operator.ne, "<": operator.lt, "<=": operator.le, ">": operator.gt,
       ">=": operator.ge}


def parse_budget(text: str | None, verb: str) -> tuple[int, int]:
    """`"<n>/h"` or `"<n>/day"` to (n, window seconds); the verb's default when the action declares none."""
    if not text:
        return DEFAULT_BUDGETS[verb]
    n, unit = text.split("/")
    return int(n), WINDOW_S[unit]


@dataclass
class Env:
    """What a template may touch: readings, a clock, the job log and the driver of each service."""
    reader: Reader
    clock: Any
    log: Any
    profile: Any
    drivers: dict = field(default_factory=dict)  # platform kind -> driver

    def driver_for(self, service: str):
        return self.drivers[self.profile.services[service].platform.kind]


@dataclass
class Prepared:
    checks: list
    plan: dict              # JSON-able: logged with the job
    target: Any = None      # what the driver's resolve() returned; kept out of the log
    step_params: dict = field(default_factory=dict)


async def call_driver(fn, *args):
    """Call a driver method that may be async (new drivers) or sync (called off the event loop). A sync method that
    hands back an awaitable is awaited."""
    if inspect.iscoroutinefunction(fn):
        return await fn(*args)
    return await settle(await asyncio.to_thread(fn, *args))


async def _driver_state(env: Env, service: str) -> dict | None:
    try:
        st = await call_driver(env.driver_for(service).state, env.profile.services[service])
    except Exception:
        return None
    return dict(st) if isinstance(st, dict) else None


async def _resolve(env: Env, service: str) -> tuple[Any, Check]:
    try:
        target = await call_driver(env.driver_for(service).resolve, env.profile.services[service])
    except Exception as exc:
        target = exc
    if target is None or isinstance(target, Exception):
        why = str(target)[:160] if isinstance(target, Exception) else "no target"
        return None, Check("target_resolves", NOT_MET, f"the driver cannot resolve {service} ({why})",
                           source="driver")
    return target, Check("target_resolves", MET, f"{service} resolves on its platform", source="driver")


def _not_checked(names: list[str], reads: dict[str, Reading]) -> str:
    return "not checked: " + ", ".join(f"{n} ({reads[n].why.removeprefix('not checked').lstrip(': ') or 'no reading'})"
                                       for n in names)


async def _reads(env: Env, names: list[str]) -> dict[str, Reading]:
    return {n: await env.reader.get(n) for n in names}


def _num(v: object) -> str:
    return f"{v:g}" if isinstance(v, (int, float)) else str(v)


def _single(name: str, r: Reading, op: str, limit: float, say: str, source: str = "readings") -> Check:
    """One check: the reading compares against the limit, or it is not checked."""
    if not r.usable:
        return Check(name, NOT_MET, f"{r.name}: {r.why}", None, limit, source)
    ok = OPS[op](r.value, limit)
    return Check(name, MET if ok else NOT_MET, f"{say} ({r.name} is {_num(r.value)})", r.value, limit, source)


# ---- restart -------------------------------------------------------------------------------------------
async def restart(env: Env, entry, params: dict) -> Prepared:
    svc = entry.service_of(params)
    target, resolved = await _resolve(env, svc)
    names = [f"{svc}.up", f"{svc}.memory_ratio", f"{svc}.oom"]
    reads = await _reads(env, names)
    up, mem, oom = (reads[n] for n in names)
    failing = []
    if up.usable and up.value == 0:
        failing.append(f"{svc} is down")
    if mem.usable and mem.value >= config.MEMORY_HIGH_RATIO:
        failing.append(f"memory at {mem.value:.0%} of its limit")
    if oom.usable and oom.value == 1:
        failing.append("an out-of-memory kill was seen")
    if failing:
        trigger = Check("trigger", MET, "; ".join(failing), failing, config.MEMORY_HIGH_RATIO, "readings")
    else:
        dead = [n for n in names if not reads[n].usable]
        trigger = Check("trigger", NOT_MET,
                        _not_checked(dead, reads) + "; no other trigger reads failing" if dead
                        else f"no trigger reads failing ({svc} up, memory {mem.value:.0%}, no OOM)", None,
                        config.MEMORY_HIGH_RATIO, "readings")
    starts = await env.reader.get(f"{svc}.starts_10m")
    loop = _single("not_crash_looping", starts, "<", RESTART_STARTS_10M_LIMIT,
                   f"fewer than {RESTART_STARTS_10M_LIMIT} starts in 10 minutes")
    deps = list(env.profile.services[svc].depends_on)
    dreads = await _reads(env, [f"{d}.up" for d in deps])
    bad = [n for n, r in dreads.items() if not (r.usable and r.value == 1)]
    if not deps:
        dep = Check("dependencies_healthy", MET, f"{svc} declares no dependency", [], source="readings")
    elif bad:
        dead = [n for n in bad if not dreads[n].usable]
        why = _not_checked(dead, dreads) if dead else "not healthy: " + ", ".join(bad)
        dep = Check("dependencies_healthy", NOT_MET, why, bad, source="readings")
    else:
        dep = Check("dependencies_healthy", MET, "every dependency is up: " + ", ".join(deps), deps,
                    source="readings")
    state = await _driver_state(env, svc)
    if state is None:
        idle = Check("platform_idle", NOT_MET, "not checked: the driver could not report the platform's state",
                     source="driver")
    elif state.get("acting"):
        idle = Check("platform_idle", NOT_MET, f"the platform is already changing {svc}", True, source="driver")
    else:
        idle = Check("platform_idle", MET, f"the platform is not changing {svc}", False, source="driver")
    return Prepared([resolved, trigger, loop, dep, idle], {"service": svc}, target, dict(params))


# ---- rollback ------------------------------------------------------------------------------------------
def _key(state: dict | None, name: str):
    """A release key of driver.state(), or None when the driver left it out (so that check reads not checked)."""
    v = state.get(name) if state else None
    return None if isinstance(v, bool) or not isinstance(v, (int, float)) else v


def _release_id(state: dict | None, name: str) -> str | None:
    v = state.get(name) if state else None
    return v if isinstance(v, str) and RELEASE_ID_RE.fullmatch(v) else None


def _flag(name: str, v, say_yes: str, say_no: str) -> Check:
    if v is None:
        return Check(name, NOT_MET, f"not checked: the driver did not report {name}", None, 1, "driver")
    return Check(name, MET if v == 1 else NOT_MET, say_yes if v == 1 else say_no, v, 1, "driver")


async def rollback(env: Env, entry, params: dict) -> Prepared:
    """Release keys of `driver.state()` (contract section 6): `release_at`, `previous_release_live_s`,
    `previous_release_pinned` (1/0), `previous_release_available` (1/0), and `previous_release_id` (the
    release the steps are checked against). A key the driver left out reads NOT_MET "not checked"."""
    svc = entry.service_of(params)
    target, resolved = await _resolve(env, svc)
    state = await _driver_state(env, svc)
    up = await env.reader.get(f"{svc}.up")
    checks = [resolved]
    at = _key(state, "release_at")
    if at is None:
        checks.append(Check("deploy_in_window", NOT_MET, "not checked: the driver did not report release_at", None,
                            config.DEPLOY_WINDOW_S, "driver"))
    else:
        age = env.clock() - at
        checks.append(Check("deploy_in_window", MET if 0 <= age <= config.DEPLOY_WINDOW_S else NOT_MET,
                            f"the current release of {svc} went live {age:.0f} s ago", round(age, 1),
                            config.DEPLOY_WINDOW_S, "driver"))
    live = _key(state, "previous_release_live_s")
    if live is None:
        checks.append(Check("previous_live_long_enough", NOT_MET,
                            "not checked: the driver did not report previous_release_live_s", None,
                            ROLLBACK_PREVIOUS_LIVE_S, "driver"))
    else:
        checks.append(Check("previous_live_long_enough", MET if live >= ROLLBACK_PREVIOUS_LIVE_S else NOT_MET,
                            f"the previous release was live {live:g} s", live, ROLLBACK_PREVIOUS_LIVE_S, "driver"))
    checks.append(_flag("previous_release_pinned", _key(state, "previous_release_pinned"),
                        "the previous release is an immutable version", "the previous release is a moving tag"))
    checks.append(_flag("previous_release_available", _key(state, "previous_release_available"),
                        "the platform can still go back to it on this plan",
                        "the platform cannot go back to it on this plan"))
    checks.append(Check("failing_now", MET if up.usable and up.value == 0 else NOT_MET,
                        f"{svc} is down" if up.usable and up.value == 0
                        else (f"{up.name}: {up.why}" if not up.usable else f"{svc} is up"),
                        up.value, 0, "readings"))
    # Healthy before the release, where this process has samples from before it (history only reaches back as far
    # as the ops API has been reading); with none there is nothing to compare, which is not a block.
    before = [v for t, v in env.reader.history.get(f"{svc}.up", ()) if at is not None and t < at]
    if before:
        ok = all(v == 1 for v in before)
        checks.append(Check("healthy_before", MET if ok else NOT_MET,
                            f"{svc} was up in every sample before the release" if ok
                            else f"{svc} was not up before the release", None, 1, "readings"))
    prev = _release_id(state, "previous_release_id")
    if prev is None:
        checks.append(Check("previous_release_id", NOT_MET,
                            "not checked: the driver did not report an id-shaped previous_release_id, so there is "
                            "nothing to roll back to that a check saw", None, None, "driver"))
    else:
        checks.append(Check("previous_release_id", MET, f"the previous release is {prev}", prev, None, "driver"))
    sp, plan = dict(params), {"service": svc}
    current = _release_id(state, "release_id")
    for key, val in (("release_id", current), ("previous_release_id", prev)):
        if val is not None:
            sp[key] = val
            plan[key] = val
    return Prepared(checks, plan, target, sp)


# ---- scale ---------------------------------------------------------------------------------------------
async def scale(env: Env, entry, params: dict) -> Prepared:
    svc = entry.service_of(params)
    a = entry.action
    target, resolved = await _resolve(env, svc)
    mem = await env.reader.get(f"{svc}.memory_ratio")
    saturated = _single("saturation_high", mem, ">=", config.MEMORY_HIGH_RATIO,
                        f"{svc} is saturated (memory at or over {config.MEMORY_HIGH_RATIO:.0%})")
    state = await _driver_state(env, svc)
    now = state.get("replicas") if state else None
    lo, hi = (1 if a.min_replicas is None else a.min_replicas), a.max_replicas
    asked = params.get("replicas")
    want = int(asked) if isinstance(asked, str) and asked.isascii() and asked.isdigit() else None
    plan: dict = {"service": svc}
    sp = dict(params)
    if want is None:
        room = Check("room_to_scale", NOT_MET, "not checked: the request names no replicas count", None, hi, "request")
    elif not isinstance(now, int) or isinstance(now, bool):
        room = Check("room_to_scale", NOT_MET, "not checked: the replica count is not known", None, hi, "driver")
    elif not lo <= want <= hi:
        room = Check("room_to_scale", NOT_MET, f"{want} replicas is outside the allowed {lo} to {hi}", want, hi,
                     "request")
    elif want == now:
        room = Check("room_to_scale", NOT_MET, f"{svc} already has {now} replicas", now, hi, "driver")
    else:
        room = Check("room_to_scale", MET, f"{now} replicas now, {want} asked, allowed {lo} to {hi}", now, hi,
                     "driver")
    if want is not None:
        plan["to_replicas"] = want
        sp = {**params, "replicas": want, "min_replicas": lo, "max_replicas": hi}
        if isinstance(now, int) and not isinstance(now, bool):
            plan["from_replicas"] = now
    return Prepared([resolved, saturated, room], plan, target, sp)


# ---- set_switch and run_action ---------------------------------------------------------------------------
def _fill(node, params: dict):
    """Put a request param into a command or a body only where the file wrote the whole token `{name}`."""
    if isinstance(node, str):
        if len(node) > 2 and node[0] == "{" and node[-1] == "}" and node[1:-1] in params:
            return params[node[1:-1]]
        return node
    if isinstance(node, list):
        return [_fill(x, params) for x in node]
    if isinstance(node, dict):
        return {k: _fill(v, params) for k, v in node.items()}
    return node


def action_spec(entry, params: dict) -> dict:
    """The fixed words of an action, with request params filled in, as a driver's steps() receives them."""
    a = entry.action
    spec: dict = {"id": entry.id, "undo": a.undo}
    if a.argv is not None:
        spec["argv"] = _fill(list(a.argv), params)
    if a.http is not None:
        h = a.http
        spec["http"] = {"method": h.method, "url": h.url, "url_env": h.url_env, "body": _fill(h.body, params)}
    if a.folder is not None:
        spec["folder"], spec["ratio"] = a.folder, a.ratio
    return spec


async def _when(env: Env, entry) -> list[Check]:
    checks = []
    for c in entry.action.when:
        r = await env.reader.get(c.reading)
        name = f"when {c.reading} {c.op} {_num(c.value)}"
        if not r.usable:
            checks.append(Check(name, NOT_MET, f"{c.reading}: {r.why}", None, c.value, "readings"))
            continue
        ok = OPS[c.op](r.value, c.value)
        detail = f"{c.reading} is {_num(r.value)}"
        state = MET if ok else NOT_MET
        if ok and c.for_s:
            # The reading passes now; has it passed for the whole span? Only the samples this process took can
            # say. Too few samples is "could not look", not "ruled out": not_checked, which blocks like not_met.
            verdict, why = env.reader.judge_held(c.reading, lambda v, c=c: OPS[c.op](v, c.value), c.for_s)
            detail += f"; {why}"
            if verdict != "met":
                state = NOT_MET if verdict == "not_met" else NOT_CHECKED
        checks.append(Check(name, state, detail, r.value, c.value, "readings"))
    return checks


async def switch_or_run(env: Env, entry, params: dict) -> Prepared:
    svc = entry.service_of(params)
    target, resolved = await _resolve(env, svc)
    checks = [resolved, *await _when(env, entry)]
    spec = action_spec(entry, params)
    return Prepared(checks, {"service": svc, "action": spec}, target, {**params, "_action": spec})


# ---- compress_logs ---------------------------------------------------------------------------------------
async def compress_logs(env: Env, entry, params: dict) -> Prepared:
    svc = entry.service_of(params)
    a = entry.action
    target, resolved = await _resolve(env, svc)
    used = await env.reader.get(f"disk.{a.folder}.used_ratio")
    full = _single("folder_disk_over_ratio", used, ">", a.ratio, f"the folder's disk use is over {a.ratio:.0%}")
    spec = action_spec(entry, params)
    return Prepared([resolved, full], {"service": svc, "action": spec}, target, {**params, "_action": spec})


TEMPLATES = {"restart": restart, "rollback": rollback, "scale": scale, "set_switch": switch_or_run,
             "run_action": switch_or_run, "compress_logs": compress_logs}
