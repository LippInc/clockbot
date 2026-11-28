"""The verb templates (contract section 1): the code that decides whether an action of each verb may run.

A template reads only TRUSTED readings, through the injected readings source (`Reader`), and the runtime
state a driver reports with `driver.state(service)`. The setup file supplies thresholds and targets; it never
supplies logic. A reading that is not_checked (dead source, untrusted, not a number) makes its check NOT_MET
with the reason "not checked", never MET. A driver supplies steps and readings; it never decides.

Keys a driver's `state(service)` may carry (all optional; a missing key reads as "not known"):
  acting            true while the platform is changing the service itself (restart policy mid-restart,
                    rollout in progress)
  last_change_kind  what the service's most recent change was: "deploy" for a new release
  previous_release  {live_s, reachable, version, healthy?}: the release a rollback would go back to
  replicas          the current replica count
  rotated_files     how many rotated log files sit in the action's folder
"""
from __future__ import annotations

import operator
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


async def _driver_state(env: Env, service: str) -> dict | None:
    try:
        st = await settle(env.driver_for(service).state(service))
    except Exception:
        return None
    return dict(st) if isinstance(st, dict) else None


async def _resolve(env: Env, service: str) -> tuple[Any, Check]:
    try:
        target = await settle(env.driver_for(service).resolve(service))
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
def _pinned(version: object) -> bool:
    return isinstance(version, str) and bool(version.strip()) and version.strip().lower() != "latest" \
        and not version.strip().lower().endswith(":latest")


async def rollback(env: Env, entry, params: dict) -> Prepared:
    svc = entry.service_of(params)
    target, resolved = await _resolve(env, svc)
    state = await _driver_state(env, svc)
    changed = await env.reader.get(f"{svc}.last_change_at")
    up = await env.reader.get(f"{svc}.up")
    checks = [resolved]
    if not changed.usable:
        checks.append(Check("deploy_in_window", NOT_MET, f"{changed.name}: {changed.why}", None,
                            config.DEPLOY_WINDOW_S, "driver"))
    else:
        age = env.clock() - changed.value
        checks.append(Check("deploy_in_window", MET if 0 <= age <= config.DEPLOY_WINDOW_S else NOT_MET,
                            f"the last change to {svc} was {age:.0f} s ago", round(age, 1),
                            config.DEPLOY_WINDOW_S, "driver"))
    if state is None:
        checks.append(Check("deploy_still_current", NOT_MET,
                            "not checked: the driver could not report the service's state", source="driver"))
        checks.append(Check("previous_release", NOT_MET, "not checked: no release history", source="driver"))
    else:
        kind = state.get("last_change_kind")
        checks.append(Check("deploy_still_current", MET if kind == "deploy" else NOT_MET,
                            f"the service's latest change is {'a deploy' if kind == 'deploy' else repr(kind)}",
                            kind, "deploy", "driver"))
        prev = state.get("previous_release")
        prev = prev if isinstance(prev, dict) else {}
        live = prev.get("live_s")
        checks.append(Check("previous_live_long_enough",
                            MET if isinstance(live, (int, float)) and live >= ROLLBACK_PREVIOUS_LIVE_S else NOT_MET,
                            "the previous release was live " + (f"{live:g} s" if isinstance(live, (int, float))
                                                                else "for a time that is not known"),
                            live, ROLLBACK_PREVIOUS_LIVE_S, "driver"))
        checks.append(Check("previous_reachable", MET if prev.get("reachable") is True else NOT_MET,
                            "the previous release can be reached on this plan" if prev.get("reachable") is True
                            else "the previous release is not known to be reachable on this plan",
                            prev.get("reachable"), True, "driver"))
        checks.append(Check("version_pinned", MET if _pinned(prev.get("version")) else NOT_MET,
                            "the previous release is a pinned version" if _pinned(prev.get("version"))
                            else "the previous release is not a pinned version (or not known)", None,
                            source="driver"))
        if "healthy" in prev:
            checks.append(Check("healthy_before", MET if prev["healthy"] is True else NOT_MET,
                                "the service was healthy before the deploy" if prev["healthy"] is True
                                else "the service was not healthy before the deploy", prev["healthy"], True,
                                "driver"))
    checks.append(Check("failing_now", MET if up.usable and up.value == 0 else NOT_MET,
                        f"{svc} is down" if up.usable and up.value == 0
                        else (f"{up.name}: {up.why}" if not up.usable else f"{svc} is up"),
                        up.value, 0, "readings"))
    return Prepared(checks, {"service": svc}, target, dict(params))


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
    if not isinstance(now, int) or isinstance(now, bool):
        room = Check("room_to_scale", NOT_MET, "not checked: the replica count is not known", None,
                     a.max_replicas, "driver")
        plan: dict = {"service": svc}
        sp = dict(params)
    else:
        room = Check("room_to_scale", MET if now < a.max_replicas else NOT_MET,
                     f"{now} replicas now, at most {a.max_replicas}", now, a.max_replicas, "driver")
        new = min(now + 1, a.max_replicas)
        plan = {"service": svc, "from_replicas": now, "to_replicas": new}
        sp = {**params, "replicas": new, "min_replicas": a.min_replicas, "max_replicas": a.max_replicas}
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
            held, why = env.reader.held(c.reading, lambda v, c=c: OPS[c.op](v, c.value), c.for_s)
            detail += f"; {why}"
            if not held:
                state = NOT_MET if why.startswith("it did not hold") else NOT_CHECKED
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
    state = await _driver_state(env, svc)
    n = state.get("rotated_files") if state else None
    if isinstance(n, int) and not isinstance(n, bool):
        files = Check("rotated_files_present", MET if n >= 1 else NOT_MET, f"{n} rotated files in the folder", n, 1,
                      "driver")
    else:
        files = Check("rotated_files_present", NOT_MET, "not checked: the rotated file count is not known", None, 1,
                      "driver")
    spec = action_spec(entry, params)
    return Prepared([resolved, full, files], {"service": svc, "action": spec}, target, {**params, "_action": spec})


TEMPLATES = {"restart": restart, "rollback": rollback, "scale": scale, "set_switch": switch_or_run,
             "run_action": switch_or_run, "compress_logs": compress_logs}
