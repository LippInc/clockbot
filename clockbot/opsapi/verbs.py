"""The verb templates (contract section 1): the code that decides whether an action of each verb may run.

A template reads only TRUSTED readings, through the injected readings source (`Reader`), and the runtime
state a driver reports with `driver.state(service)`; `resolve` and `state` are given the profile's `Service` object
(`profile.services[id]`, which carries the platform block), never the id, and a sync driver method is called
through `asyncio.to_thread`, never on the event loop (contract section 6, settled 15:00 UTC). The setup file supplies
thresholds and targets; it never supplies logic. A driver supplies steps and readings; it never decides.

Part 2 rules every template follows:
- Read-through (W1): before judging, a template asks the readings source to read every reading it names fresh,
  at once (`Reader.refresh`), so a decision is taken on this moment's values, not on a poll up to 10 s old.
- A reading that cannot be read (dead source, untrusted, not a number, too old) makes its check `not_checked`
  (N2), which blocks like `not_met` but says "could not look", never "ruled out". A release key the driver left out
  reads the same way.
- `when` on restart and rollback is the trigger (D2, M1, amendment (z10)): the lines replace the built-in trigger,
  and `{service}` in a line's reading is the target this run acts on. Each line is its own check, named by the
  line's `name:` when it has one (a label only: the loader refuses the code's own check names), else
  `when <reading> <op> <value>`.
- With no `when`, restart's built-in trigger is the service down now, an out-of-memory kill seen, MemoryHigh's own
  fire test or memory at its fixed ceiling now, or SlowResponses' fire test (latency over `above_s` held its
  `for_s`); rollback's `failing_now` is the service down now or SlowResponses' fire test (amendment (z20)). The two
  rule tests are the built-in rules' own code (`clockbot.watch.triggers.fire`) on the readings source's view, with
  the rule's numbers from the file or the defaults, so a built-in alert and its fix template never disagree.
- Every check line carries `reading` (the reading it read, or None) and `source_kind` (where that reading comes
  from: probe, promql, runtime, host, log_count, driver, job_log; None when it read none) (G2).

Keys a driver's `state(service)` may carry (all optional; a missing key reads as "not known"):
  acting            true while the platform is changing the service itself (restart policy mid-restart,
                    rollout in progress)
  release_at, release_id, previous_release_id, previous_release_live_s, previous_release_pinned,
  previous_release_available, previous_release_warm   the release readings a rollback is judged on (contract
                    section 6; `previous_release_warm` 1 = the previous release still runs and its health passes now,
                    amendment (z12))
  replicas          the current replica count
"""
from __future__ import annotations

import asyncio
import inspect
import math
import operator
import re
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

from ..profile.rules import RULES
from ..profile.schema import DISK_READING_RE, IDEMPOTENCY_TOKEN, SERVICE_READINGS, SERVICE_TOKEN
from ..readings import mounts
from ..readings.runtime import SourceBusy, run_sync
from ..readings.host import kit_disk_paths
from ..watch import triggers as rule_tests
from . import config
from .crash import crash_verdict
from .preconditions import MET, NOT_CHECKED, NOT_MET, Check
from .readings import Reader, Reading, settle

# The fixed thresholds of the templates that the file does not set (the file sets trigger values of `when`
# lines, the `ratio` of compress_logs, the replica bounds of scale, `min_previous_live_s` and the rules' numbers).
RESTART_STARTS_10M_LIMIT = int(RULES["CrashLooping"]["settings"]["starts"]["default"])  # 3 starts in 10 min = looping
ROLLBACK_PREVIOUS_LIVE_S = 600        # the default of `min_previous_live_s` (amendment (z12))
FOLDER_TIMEOUT_S = 2.0                # the deadline of the folder check (a dead mount hangs a thread, not the loop)
DEFAULT_BUDGETS = {                   # when the action declares no budget: (count, window in seconds)
    "restart": (2, 3600), "rollback": (2, 3600), "scale": (2, 3600), "set_switch": (8, 3600),
    "compress_logs": (3, 3600), "run_action": (2, 3600), "page": (30, 3600), "start": (1, 3600),
}
WINDOW_S = {"h": 3600, "day": 86400}
# A release id as a driver reports it: a revision, a version, a commit or a digest (`sha256:...`). No space, no
# control character, at most 253 characters (a Kubernetes name).
RELEASE_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:@/+=-]{0,252}")
PROBE_BUILTINS = ("up", "latency_s", "tls_days")
OWN_BUILTINS = ("clockbot_restarts_1h",)  # the ops API's own record (L1)

OPS = {"==": operator.eq, "!=": operator.ne, "<": operator.lt, "<=": operator.le, ">": operator.gt,
       ">=": operator.ge}
OPPOSITE = {"==": "!=", "!=": "==", "<": ">=", ">=": "<", "<=": ">", ">": "<="}
_RULE_STATE = {rule_tests.MET: MET, rule_tests.NOT_MET: NOT_MET, rule_tests.NOT_CHECKED: NOT_CHECKED}


@dataclass
class RCheck(Check):
    """A check line of a profile-mode template: `Check` plus the reading it read and that reading's kind (G2)."""
    reading: str | None = None
    source_kind: str | None = None


def parse_budget(text: str | None, verb: str) -> tuple[int, int]:
    """`"<n>/h"` or `"<n>/day"` to (n, window seconds); the verb's default when the action declares none."""
    if not text:
        return DEFAULT_BUDGETS[verb]
    n, unit = text.split("/")
    return int(n), WINDOW_S[unit]


def reading_kind(profile, name: str | None) -> str | None:
    """Where a reading of this name comes from: probe, promql, runtime, host, log_count, log_text, http_body or
    job_log; None for a name that is no reading of this profile. Fixed by the name, never by what came back."""
    if not name:
        return None
    m = DISK_READING_RE.fullmatch(name)
    if m:
        return "promql" if m.group(1) in kit_disk_paths(profile) else "host"
    if name in profile.readings:
        return profile.readings[name].kind
    sid, sep, rest = name.partition(".")
    if sep and sid in profile.services:
        if rest in PROBE_BUILTINS:
            return "probe"
        if rest in OWN_BUILTINS:
            return "job_log"
        if rest in SERVICE_READINGS:
            return "runtime"
        return "driver"  # a driver.state() key (release keys, acting): read from the driver, not the readings
    return None


def rule_numbers(profile, rule: str, service: str | None) -> dict:
    """A built-in rule's numbers for one service: the table's defaults, then the builtin source's `rules`, then the
    service's own `rules` (whether the rule pages or not: the fix template uses the same numbers either way)."""
    out = {k: v["default"] for k, v in RULES[rule]["settings"].items()}
    entries = []
    for src in profile.alerts.sources:
        if src.kind == "builtin" and isinstance(getattr(src, "rules", None), dict):
            entries.append(src.rules.get(rule))
    if service is not None and service in profile.services:
        entries.append(profile.services[service].rules.get(rule))
    for e in entries:
        if isinstance(e, dict):
            out.update({k: v for k, v in e.items() if k in out})
    return out


@dataclass
class Env:
    """What a template may touch: readings, a clock, the job log, the driver of each service and the action runner."""
    reader: Reader
    clock: Any
    log: Any
    profile: Any
    drivers: dict = field(default_factory=dict)  # platform kind -> driver
    runner: Any = None                           # the action runner: the driver of set_switch and run_action (W2)

    def driver_for(self, service: str):
        return self.drivers[self.profile.services[service].platform.kind]

    def kind_of(self, name: str | None) -> str | None:
        return reading_kind(self.profile, name)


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


def _takes_verb(fn) -> bool:
    try:
        return "verb" in inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False


async def _resolve(env: Env, service: str, verb: str | None = None) -> tuple[Any, Check]:
    """The driver's target for `service`. `verb` is passed only to a driver whose `resolve` takes it (the Docker driver
    accepts a crashed container for `restart` and records the declaration the restart step checks)."""
    try:
        fn = env.driver_for(service).resolve
        args = (verb,) if verb is not None and _takes_verb(fn) else ()
        target = await call_driver(fn, env.profile.services[service], *args)
    except Exception as exc:
        target = exc
    if target is None or isinstance(target, Exception):
        why = str(target)[:160] if isinstance(target, Exception) else "no target"
        return None, RCheck("target_resolves", NOT_MET, f"the driver cannot resolve {service} ({why})",
                            source="driver")
    return target, RCheck("target_resolves", MET, f"{service} resolves on its platform", source="driver")


def _num(v: object) -> str:
    return f"{v:g}" if isinstance(v, (int, float)) and not isinstance(v, bool) else str(v)


def _dead(r: Reading) -> str:
    return f"{r.name}: {r.why}"


def _rcheck(env: Env, name: str, state: str, detail: str, reading: str | None, value=None, threshold=None,
            source: str = "readings") -> RCheck:
    return RCheck(name, state, detail, value, threshold, source, reading, env.kind_of(reading) if reading else None)


def _single(env: Env, name: str, r: Reading, op: str, limit: float, say: str, source: str = "readings") -> RCheck:
    """One check: the reading compares against the limit, or it is not checked (N2)."""
    if not r.usable:
        return _rcheck(env, name, NOT_CHECKED, _dead(r), r.name, None, limit, source)
    ok = OPS[op](r.value, limit)
    return _rcheck(env, name, MET if ok else NOT_MET, f"{say} ({r.name} is {_num(r.value)})", r.name, r.value, limit,
                   source)


def _for(name: str, service: str | None) -> str:
    """A `when` reading with `{service}` filled in (restart and rollback only; the loader refuses it elsewhere)."""
    if service is not None and name.startswith(SERVICE_TOKEN + "."):
        return service + name[len(SERVICE_TOKEN):]
    return name


def _line_name(c, reading: str) -> str:
    return c.name if getattr(c, "name", None) else f"when {reading} {c.op} {_num(c.value)}"


def _held_view(env: Env, name: str, op: str, value: float, for_s: float) -> tuple[str, str]:
    """`for_s` proven by the readings source's own `held` (the 4.7 answer MET, NOT_MET or not_checked). Any other
    answer, or a source that raises, is not proof: not_checked."""
    try:
        got = env.reader.view_call("held", name, op, value, for_s, env.clock())
    except Exception as exc:  # noqa: BLE001
        return NOT_CHECKED, f"the readings source could not say whether it held ({type(exc).__name__})"
    state = _RULE_STATE.get(got) if isinstance(got, str) else None
    if state == MET:
        return MET, f"held for {for_s:g} s"
    if state == NOT_MET:
        return NOT_MET, f"it did not hold for the whole {for_s:g} s"
    return NOT_CHECKED, f"not proven over {for_s:g} s: the readings do not cover the whole span"


async def _line(env: Env, c, service: str | None = None) -> RCheck:
    """One `when` line (or `already` / any reading-op-value-for_s line) as a check."""
    reading = _for(c.reading, service)
    name = _line_name(c, reading)
    r = await env.reader.get(reading)
    if not r.usable:
        return _rcheck(env, name, NOT_CHECKED, _dead(r), reading, None, c.value)
    ok = OPS[c.op](r.value, c.value)
    detail = f"{reading} is {_num(r.value)}"
    state = MET if ok else NOT_MET
    for_s = getattr(c, "for_s", 0) or 0
    if ok and for_s:
        if env.reader.has_view("held"):
            state, why = _held_view(env, reading, c.op, c.value, for_s)
        else:
            # A source with no history of its own: only the samples this process took can say. Too few samples is
            # "could not look", not "ruled out": not_checked, which blocks like not_met.
            verdict, why = env.reader.judge_held(reading, lambda v, c=c: OPS[c.op](v, c.value), for_s)
            state = {"met": MET, "not_met": NOT_MET}.get(verdict, NOT_CHECKED)
        detail += f"; {why}"
    return _rcheck(env, name, state, detail, reading, r.value, c.value)


def _when_names(entry, service: str | None) -> list[str]:
    return [_for(c.reading, service) for c in entry.action.when]


def _rule_fire(env: Env, rule: str, service: str, now: Reading | None = None, rules_out=None) -> tuple[str, str]:
    """The built-in rule's own fire test for this service, on the readings source's view (z20). A source that has
    not the view calls, or that raises, reads not_checked: no proof either way. `now` is the reading the test holds
    over a window ending now; when it is fresh and `rules_out(value)` (it is on the safe side of the threshold), the
    test is NOT_MET without asking the view: the newest sample is inside every window the test holds."""
    if now is not None and rules_out is not None:
        if not now.usable:
            return NOT_CHECKED, _dead(now)
        if rules_out(now.value):
            return NOT_MET, ""
    svc = env.profile.services[service]
    target = SimpleNamespace(rule=rule, target=service, service=service, settings=rule_numbers(env.profile, rule, service),
                             health=bool(svc.health), lines=())
    try:
        got = rule_tests.fire(target, env.reader.source, None, env.clock())
    except Exception as exc:  # noqa: BLE001
        return NOT_CHECKED, f"{rule}'s test could not run on this readings source ({type(exc).__name__})"
    state = _RULE_STATE.get(got) if isinstance(got, str) else None
    if state is None:
        return NOT_CHECKED, f"{rule}'s test gave no answer the rules know"
    return state, ""


def _any(parts: list[tuple[str, str, str]]) -> tuple[str, str, str]:
    """Three-valued OR over (state, words, reading): MET if any is MET, else not_checked if any could not look, else
    NOT_MET. Returns (state, the words of the parts that decided it, the reading of the first part that decided it)."""
    states = [p[0] for p in parts]
    state = MET if MET in states else NOT_CHECKED if NOT_CHECKED in states else NOT_MET
    deciding = [p for p in parts if p[0] == state] if state != NOT_MET else parts
    return state, "; ".join(dict.fromkeys(p[1] for p in deciding)), deciding[0][2]


def _slow_part(env: Env, svc: str, latency: Reading) -> tuple[str, str, str] | None:
    """SlowResponses' fire test (latency over `above_s` held `for_s`), for a service with a health address."""
    if not env.profile.services[svc].health:
        return None
    n = rule_numbers(env.profile, "SlowResponses", svc)
    state, why = _rule_fire(env, "SlowResponses", svc, latency, lambda v: v <= n["above_s"])
    say = {MET: f"slower than {_num(n['above_s'])} s for {_num(n['for_s'])} s",
           NOT_MET: f"not slower than {_num(n['above_s'])} s for {_num(n['for_s'])} s"}.get(state, why or "latency not checked")
    return state, say, f"{svc}.latency_s"


def down_reading(env: Env, svc: str) -> str:
    """The reading that says `svc` is down (0) or not (1): ServiceDown's own choice, asked of the watcher's rule
    (`clockbot.watch.triggers._down_reading`, the one home of it): `<svc>.up` for a service with a health address,
    `<svc>.running` for one without, whose `up` is never checked. So a ServiceDown alert and the template that
    answers it read the same thing."""
    svc_def = env.profile.services[svc]
    return rule_tests._down_reading(SimpleNamespace(rule="ServiceDown", target=svc, service=svc,
                                                    health=bool(svc_def.health)))


def _serving_error(svc: str, up: Reading, latency: Reading, running: Reading) -> tuple[str, str, str] | None:
    """The guard on the built-in down part (the probe's shape for an app that serves an error): the process runs
    (`running` is 1, read fresh) and its own health URL was answered with HTTP 500 or 503 (`up` is 0 and `latency_s`
    not checked with exactly that reason -- probe.py: a bad status has no honest latency). The error is then in what
    the process serves, most often a dependency it cannot reach: a restart does not clear it and a crash loop makes
    it worse, so the down part does not count. 502 and 504 are a proxy's answers for a dead or wedged backend, and
    every other not-checked reason (a connect error, a timeout) says nothing was served at all: in those the down
    part counts as before. Fires only on positive evidence -- an unreadable `running` keeps today's behaviour."""
    if not (up.usable and up.value == 0 and not latency.usable and running.usable and running.value == 1):
        return None
    code = re.fullmatch(r"not checked \(http (500|503)\)", latency.why or "")
    if code is None:
        return None
    return (NOT_MET, f"{svc} answers its health check with HTTP {code.group(1)} while it runs: the error is in what "
            "it serves, which a restart alone does not clear (an action's own when lines can say otherwise)", up.name)


async def _builtin_restart_trigger(env: Env, svc: str, state: dict | None = None) -> RCheck:
    """`state` is the driver's state for the service (None when it could not be read): it says which denominator the
    memory reading used (`memory_ratio_of`) and why there is none (`memory_ratio_why`), and those words go into the check."""
    of_host = bool(state) and state.get("memory_ratio_of") == "host"
    why = state.get("memory_ratio_why") if state else None
    why = why[:200] if isinstance(why, str) and why else None
    up, oom, mem, latency, running = [await env.reader.get(n) for n in
                                      (down_reading(env, svc), f"{svc}.oom", f"{svc}.memory_ratio", f"{svc}.latency_s",
                                       f"{svc}.running")]
    ceiling = RULES["MemoryHigh"]["fixed"]["ceiling"]
    numbers = rule_numbers(env.profile, "MemoryHigh", svc)
    parts: list[tuple[str, str, str]] = []

    def now_part(r: Reading, test, yes: str, no: str) -> tuple[str, str, str]:
        if not r.usable:
            return NOT_CHECKED, _dead(r), r.name
        return (MET, yes, r.name) if test(r.value) else (NOT_MET, no, r.name)
    serving = _serving_error(svc, up, latency, running)
    if serving is not None:
        parts.append(serving)
    else:
        parts.append(now_part(up, lambda v: v == 0, f"{svc} is down", f"{svc} is up"))
    parts.append(now_part(oom, lambda v: v == 1, "an out-of-memory kill was seen", "no out-of-memory kill"))
    rule_state, rule_why = _rule_fire(env, "MemoryHigh", svc, mem, lambda v: v < numbers["above"])
    basis = " of the host's memory (the service has no memory limit)" if of_host else ""
    at_ceiling = now_part(mem, lambda v: v >= ceiling, f"memory at {_num(mem.value)}{basis}, at or over the ceiling {ceiling:g}",
                          f"memory under the ceiling {ceiling:g}{basis}")
    if at_ceiling[0] == NOT_CHECKED and why:
        at_ceiling = (NOT_CHECKED, f"{_dead(mem)}: {why}", mem.name)
    parts.append(at_ceiling)
    of_what = " of the host's memory" if of_host else ""   # the no-limit reason is said once, in the ceiling part
    rule_words = {MET: f"memory over {_num(numbers['above'])}{of_what} for {_num(numbers['for_s'])} s and rising",
                  NOT_MET: f"memory not over {_num(numbers['above'])}{of_what} and rising"}.get(rule_state, rule_why)
    if rule_state == NOT_CHECKED and why and not mem.usable:
        rule_words = f"{_dead(mem)}: {why}"
    parts.append((rule_state, rule_words, f"{svc}.memory_ratio"))
    slow = _slow_part(env, svc, latency)
    if slow is not None and serving is None:
        # In the serving-error shape the slow part has nothing to add: latency is not checked because the health
        # URL was answered with a status (no honest latency), which the guard already judged -- keeping its
        # not_checked would turn the whole trigger "could not look" and bury that verdict.
        parts.append(slow)
    state, words, reading = _any(parts)
    return _rcheck(env, "trigger", state, words, reading, None, ceiling)


def _crash_starts(env: Env, svc: str) -> int:
    return int(rule_numbers(env.profile, "CrashLooping", svc)["starts"])


# ---- restart -------------------------------------------------------------------------------------------
async def restart(env: Env, entry, params: dict, key: str | None = None) -> Prepared:
    svc = entry.service_of(params)
    target, resolved = await _resolve(env, svc, "restart")
    deps = list(env.profile.services[svc].depends_on)
    names = (_when_names(entry, svc) if entry.action.when
             else [down_reading(env, svc)] + [f"{svc}.{k}" for k in ("latency_s", "oom", "memory_ratio", "running")])
    await env.reader.refresh(names + [f"{svc}.starts_10m"] + [f"{d}.up" for d in deps])
    state = await _driver_state(env, svc)
    if entry.action.when:
        trigger = [await _line(env, c, svc) for c in entry.action.when]
    else:
        trigger = [await _builtin_restart_trigger(env, svc, state)]
    limit = _crash_starts(env, svc)
    starts = await env.reader.get(f"{svc}.starts_10m")
    loop = _single(env, "not_crash_looping", starts, "<", limit, f"fewer than {limit} starts in 10 minutes")
    dreads = {d: await env.reader.get(f"{d}.up") for d in deps}
    if not deps:
        dep = RCheck("dependencies_healthy", MET, f"{svc} declares no dependency", [], source="readings")
    else:
        dead = [d for d, r in dreads.items() if not r.usable]
        down = [d for d, r in dreads.items() if r.usable and r.value != 1]
        first = f"{(down or dead or deps)[0]}.up"
        if down:
            dep = _rcheck(env, "dependencies_healthy", NOT_MET, "not healthy: " + ", ".join(f"{d}.up" for d in down),
                          first, down)
        elif dead:
            dep = _rcheck(env, "dependencies_healthy", NOT_CHECKED,
                          "; ".join(_dead(dreads[d]) for d in dead), first, dead)
        else:
            dep = _rcheck(env, "dependencies_healthy", MET, "every dependency is up: " + ", ".join(deps), first, deps)
    if state is None:
        idle = _rcheck(env, "platform_idle", NOT_CHECKED, "not checked: the driver could not report the platform's state",
                       f"{svc}.acting", source="driver")
    elif state.get("acting"):
        idle = _rcheck(env, "platform_idle", NOT_MET, f"the platform is already changing {svc}", f"{svc}.acting", True,
                       source="driver")
    else:
        idle = _rcheck(env, "platform_idle", MET, f"the platform is not changing {svc}", f"{svc}.acting", False,
                       source="driver")
    sp = dict(params)
    if key is not None:
        sp["idempotency_key"] = key  # S1: the request's checked key reaches the steps
    return Prepared([resolved, *trigger, loop, dep, idle], {"service": svc}, target, sp)


# ---- rollback ------------------------------------------------------------------------------------------
def _key(state: dict | None, name: str):
    """A release key of driver.state(), or None when the driver left it out (so that check reads not checked)."""
    v = state.get(name) if state else None
    return None if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) else v


def _release_id(state: dict | None, name: str) -> str | None:
    v = state.get(name) if state else None
    return v if isinstance(v, str) and RELEASE_ID_RE.fullmatch(v) else None


def _flag(env: Env, svc: str, name: str, v, say_yes: str, say_no: str) -> RCheck:
    if v is None:
        return _rcheck(env, name, NOT_CHECKED, f"not checked: the driver did not report {name}", f"{svc}.{name}", None, 1,
                       "driver")
    return _rcheck(env, name, MET if v == 1 else NOT_MET, say_yes if v == 1 else say_no, f"{svc}.{name}", v, 1, "driver")


def _history_lines(env: Env, entry, svc: str) -> list[tuple[str, str, float]]:
    """The failing lines `healthy_before` judges (F8): the action's `when` lines, else the built-in failing test's
    lines (down; slower than SlowResponses' `above_s`)."""
    if entry.action.when:
        return [(_for(c.reading, svc), c.op, c.value) for c in entry.action.when]
    lines = [(down_reading(env, svc), "==", 0)]
    if env.profile.services[svc].health:
        lines.append((f"{svc}.latency_s", ">", rule_numbers(env.profile, "SlowResponses", svc)["above_s"]))
    return lines


def _healthy_before(env: Env, entry, svc: str, release_at, live) -> RCheck | None:
    """D4: was the service free of its failing lines while the previous release served, `[release_at - live,
    release_at)`? Only the readings source's own tick samples inside that span count (`count`). No span (a key the
    driver left out), no history call, or no numeric sample inside the span: no check, since there is nothing to
    compare. A failing sample inside the span: NOT_MET (it was failing before the release, so going back cannot help).
    One failing sample is enough, even for a line with `for_s` (stricter than the trigger: errs toward not acting).
    That is on purpose (lead call, review LOW-4): one noisy tick in the previous release's span refuses a rollback
    the line itself would not call failing, and that is kept, because the refusal blocks a risky act."""
    if release_at is None or live is None or live <= 0 or not env.reader.has_view("count"):
        return None
    lo, hi = release_at - live, math.nextafter(release_at, -math.inf)
    bad, seen, first = [], 0, None
    for name, op, value in _history_lines(env, entry, svc):
        try:
            fail = env.reader.view_call("count", name, op, value, lo, hi)
            fine = env.reader.view_call("count", name, OPPOSITE[op], value, lo, hi)
            nf, nok = int(fail[0]), int(fine[0])
        except Exception:  # noqa: BLE001  (a broken history is no history for this line)
            continue
        seen += nf + nok
        first = first or name
        if nf:
            bad.append(f"{name} {op} {_num(value)} in {nf} of {nf + nok} samples")
    if not seen:
        return None
    if bad:
        return _rcheck(env, "healthy_before", NOT_MET, "it was already failing while the previous release served: "
                       + "; ".join(bad), first, None, None)
    return _rcheck(env, "healthy_before", MET, f"{svc} met none of its failing lines in {seen} samples while the "
                   "previous release served", first, seen, None)


async def rollback(env: Env, entry, params: dict, key: str | None = None) -> Prepared:
    """Release keys of `driver.state()` (contract section 6): `release_at`, `previous_release_live_s`,
    `previous_release_pinned` (1/0), `previous_release_available` (1/0), `previous_release_warm` (1/0), and
    `previous_release_id` (the release the steps are checked against). A key the driver left out reads not_checked."""
    svc = entry.service_of(params)
    a = entry.action
    target, resolved = await _resolve(env, svc)
    names = _when_names(entry, svc) if a.when else [down_reading(env, svc), f"{svc}.latency_s"]
    await env.reader.refresh(names)
    state = await _driver_state(env, svc)
    checks = [resolved]
    at = _key(state, "release_at")
    if at is None:
        checks.append(_rcheck(env, "deploy_in_window", NOT_CHECKED, "not checked: the driver did not report release_at",
                              f"{svc}.release_at", None, config.DEPLOY_WINDOW_S, "driver"))
    else:
        age = env.clock() - at
        checks.append(_rcheck(env, "deploy_in_window", MET if 0 <= age <= config.DEPLOY_WINDOW_S else NOT_MET,
                              f"the current release of {svc} went live {age:.0f} s ago", f"{svc}.release_at",
                              round(age, 1), config.DEPLOY_WINDOW_S, "driver"))
    floor = a.min_previous_live_s
    live = _key(state, "previous_release_live_s")
    warm = _key(state, "previous_release_warm")
    if warm == 1:
        checks.append(_rcheck(env, "previous_live_long_enough", MET,
                              f"the previous release still runs and its health passes now (previous_release_warm 1), "
                              f"which waives the {floor} s floor", f"{svc}.previous_release_warm", warm, floor, "driver"))
    elif live is None:
        checks.append(_rcheck(env, "previous_live_long_enough", NOT_CHECKED,
                              "not checked: the driver did not report previous_release_live_s", f"{svc}.previous_release_live_s",
                              None, floor, "driver"))
    else:
        checks.append(_rcheck(env, "previous_live_long_enough", MET if live >= floor else NOT_MET,
                              f"the previous release was live {live:g} s (at least {floor} s needed)",
                              f"{svc}.previous_release_live_s", live, floor, "driver"))
    checks.append(_flag(env, svc, "previous_release_pinned", _key(state, "previous_release_pinned"),
                        "the previous release is an immutable version", "the previous release is a moving tag"))
    checks.append(_flag(env, svc, "previous_release_available", _key(state, "previous_release_available"),
                        "the platform can still go back to it on this plan",
                        "the platform cannot go back to it on this plan"))
    if a.when:
        checks.extend([await _line(env, c, svc) for c in a.when])
    else:
        up, latency = await env.reader.get(down_reading(env, svc)), await env.reader.get(f"{svc}.latency_s")
        parts = [(NOT_CHECKED, _dead(up), up.name) if not up.usable else
                 ((MET, f"{svc} is down", up.name) if up.value == 0 else (NOT_MET, f"{svc} is up", up.name))]
        slow = _slow_part(env, svc, latency)
        if slow is not None:
            parts.append(slow)
        st, words, reading = _any(parts)
        checks.append(_rcheck(env, "failing_now", st, words, reading, up.value if up.usable else None, 0))
    hb = _healthy_before(env, entry, svc, at, live)
    if hb is not None:
        checks.append(hb)
    prev = _release_id(state, "previous_release_id")
    if prev is None:
        checks.append(_rcheck(env, "previous_release_id", NOT_MET,
                              "not checked: the driver did not report an id-shaped previous_release_id, so there is "
                              "nothing to roll back to that a check saw", f"{svc}.previous_release_id", None, None, "driver"))
    else:
        checks.append(_rcheck(env, "previous_release_id", MET, f"the previous release is {prev}",
                              f"{svc}.previous_release_id", prev, None, "driver"))
    sp, plan = dict(params), {"service": svc}
    current = _release_id(state, "release_id")
    for k, val in (("release_id", current), ("previous_release_id", prev)):
        if val is not None:
            sp[k] = val
            plan[k] = val
    if key is not None:
        sp["idempotency_key"] = key  # S1
    return Prepared(checks, plan, target, sp)


# ---- scale ---------------------------------------------------------------------------------------------
async def scale(env: Env, entry, params: dict, key: str | None = None) -> Prepared:
    svc = entry.service_of(params)
    a = entry.action
    target, resolved = await _resolve(env, svc)
    await env.reader.refresh([f"{svc}.memory_ratio"])
    mem = await env.reader.get(f"{svc}.memory_ratio")
    saturated = _single(env, "saturation_high", mem, ">=", config.MEMORY_HIGH_RATIO,
                        f"{svc} is saturated (memory at or over {config.MEMORY_HIGH_RATIO:.0%})")
    state = await _driver_state(env, svc)
    now = state.get("replicas") if state else None
    lo, hi = (1 if a.min_replicas is None else a.min_replicas), a.max_replicas
    asked = params.get("replicas")
    want = int(asked) if isinstance(asked, str) and asked.isascii() and asked.isdigit() else None
    plan: dict = {"service": svc}
    sp = dict(params)
    rn = f"{svc}.replicas"
    if want is None:
        room = RCheck("room_to_scale", NOT_MET, "not checked: the request names no replicas count", None, hi, "request")
    elif not isinstance(now, int) or isinstance(now, bool):
        room = _rcheck(env, "room_to_scale", NOT_CHECKED, "not checked: the replica count is not known", rn, None, hi,
                       "driver")
    elif not lo <= want <= hi:
        room = _rcheck(env, "room_to_scale", NOT_MET, f"{want} replicas is outside the allowed {lo} to {hi}", rn, want,
                       hi, "request")
    elif want == now:
        room = _rcheck(env, "room_to_scale", NOT_MET, f"{svc} already has {now} replicas", rn, now, hi, "driver")
    else:
        room = _rcheck(env, "room_to_scale", MET, f"{now} replicas now, {want} asked, allowed {lo} to {hi}", rn, now, hi,
                       "driver")
    if want is not None:
        plan["to_replicas"] = want
        sp = {**params, "replicas": want, "min_replicas": lo, "max_replicas": hi}
        if isinstance(now, int) and not isinstance(now, bool):
            plan["from_replicas"] = now
    if key is not None:
        sp["idempotency_key"] = key  # S1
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


def fill_key(node, key: str):
    """The reserved token `{idempotency_key}` (S1) replaced by the request's checked key, wherever the file wrote it
    as a whole body value. The key matches `^[A-Za-z0-9._:-]{8,100}$`, so it can never read as another token."""
    if isinstance(node, str):
        return key if node == IDEMPOTENCY_TOKEN else node
    if isinstance(node, (list, tuple)):
        return [fill_key(x, key) for x in node]
    if isinstance(node, dict):
        return {k: fill_key(v, key) for k, v in node.items()}
    return node


def action_spec(entry, params: dict) -> dict:
    """The fixed words of an action, with request params filled in, as the log and the plan show them."""
    a = entry.action
    spec: dict = {"id": entry.id, "undo": a.undo}
    if a.argv is not None:
        spec["argv"] = _fill(list(a.argv), params)
    if a.http is not None:
        h = a.http
        spec["http"] = {"method": h.method, "url": h.url, "url_env": h.url_env, "body": _fill(h.body, params)}
    if a.folder is not None:
        spec["folder"], spec["ratio"] = a.folder_for(entry.service_of(params)), a.ratio
    return spec


async def switch_or_run(env: Env, entry, params: dict, key: str | None = None) -> Prepared:
    """A declared action (W2): its target is the action itself, carried out by the action runner, never by a platform
    driver. `already` (amendment (z14)) is the code check `already_in_place`: met when the switch is not already in the
    state the action would set."""
    svc = entry.service_of(params)
    a = entry.action
    names = [c.reading for c in a.when] + ([a.already.reading] if a.already is not None else [])
    await env.reader.refresh(names)
    resolved = RCheck("target_resolves", MET if svc in a.targets else NOT_MET,
                      f"{svc} is a declared target of {entry.id}; the action runner carries it out", source="setup file")
    checks = [resolved, *[await _line(env, c) for c in a.when]]
    if a.already is not None:
        r = await env.reader.get(a.already.reading)
        if not r.usable:
            checks.append(_rcheck(env, "already_in_place", NOT_CHECKED, _dead(r), r.name, None, a.already.value))
        else:
            same = OPS[a.already.op](r.value, a.already.value)
            checks.append(_rcheck(env, "already_in_place", NOT_MET if same else MET,
                                  f"already in that state ({r.name} is {_num(r.value)})" if same
                                  else f"not yet in that state ({r.name} is {_num(r.value)})",
                                  r.name, r.value, a.already.value))
    spec = action_spec(entry, params)
    sp = {**{k: v for k, v in params.items() if k in a.all_params()}, "_action": spec}  # `_action`: shown, never sent
    if key is not None:
        sp["idempotency_key"] = key  # S1: the registry fills `{idempotency_key}` into the declaration it hands over
    return Prepared(checks, {"service": svc, "action": spec}, None, sp)


# ---- compress_logs ---------------------------------------------------------------------------------------
async def compress_logs(env: Env, entry, params: dict, key: str | None = None) -> Prepared:
    """The folder of this target (amendment (z11)): its disk's used ratio over the declared `ratio`, and rotated files
    present there, counted by the one product helper (`clockbot.drivers.hostfiles.rotated_files`; TRUSTED: the ops
    API's own listing)."""
    from ..drivers.base import DriverError
    from ..drivers.hostfiles import all_tiny_reason, rotated_files
    svc = entry.service_of(params)
    a = entry.action
    folder = a.folder_for(svc)
    if env.profile.services[svc].platform.kind == "docker":
        # The ops API compresses the folder itself (rotated files are not open), so the fix needs the folder, never a
        # running container: a disk fill that stopped the app must not block it. The folder must be one the ops API
        # truly sees and can write (`readings.mounts`).
        target = None
        try:
            # realpath and access on a dead network mount hang: on the readings pool, under a deadline, never the loop
            why = await run_sync(("disk", "folder:" + folder), mounts.folder_problem, folder, timeout_s=FOLDER_TIMEOUT_S)
        except SourceBusy:
            resolved = RCheck("folder_writable", NOT_CHECKED, f"not checked: the last look at {folder} is still running",
                              source="host")
        except (asyncio.TimeoutError, TimeoutError):
            resolved = RCheck("folder_writable", NOT_CHECKED, f"not checked: {folder} did not answer in "
                                                              f"{FOLDER_TIMEOUT_S:g} s", source="host")
        else:
            resolved = RCheck("folder_writable", MET if why is None else NOT_MET,
                              f"{folder} is a folder the ops API can write" if why is None else f"{folder}: {why}",
                              source="host")
    else:
        target, resolved = await _resolve(env, svc)
    disk = f"disk.{folder}.used_ratio"
    await env.reader.refresh([disk])
    used = await env.reader.get(disk)
    full = _single(env, "folder_disk_over_ratio", used, ">", a.ratio, f"the folder's disk use is over {a.ratio:.0%}")
    try:
        files = await asyncio.to_thread(rotated_files, folder)
    except DriverError as exc:
        rot = RCheck("rotated_files_present", NOT_CHECKED, f"not checked: {exc}", None, 1, "host")
    else:
        none_why = None if files else await asyncio.to_thread(all_tiny_reason, folder, svc)
        rot = RCheck("rotated_files_present", MET if files else NOT_MET,
                     f"{len(files)} rotated file(s) to compress in {svc}'s folder" if files
                     else none_why or f"no rotated file to compress in {svc}'s folder", len(files), 1, "host")
    spec = action_spec(entry, params)
    sp = {**params, "_action": spec, "folder": folder}
    if key is not None:
        sp["idempotency_key"] = key
    return Prepared([resolved, full, rot], {"service": svc, "action": spec}, target, sp)


# ---- start ---------------------------------------------------------------------------------------------
async def _start_record(env: Env, svc: str) -> dict | None:
    """The driver's exit record for the service (`start_record`), read now, only for a start's check. None when the
    driver cannot read it (or has no such call): every check that rests on it then reads not checked."""
    try:
        rec = await call_driver(env.driver_for(svc).start_record, env.profile.services[svc])
    except Exception:  # noqa: BLE001  (a record that cannot be read is no record)
        return None
    return dict(rec) if isinstance(rec, dict) else None


async def start(env: Env, entry, params: dict, key: str | None = None) -> Prepared:
    """A crash-only start (never a stop): the service is down now, the platform's own exit record says it crashed, Clockbot
    saw it running, it is not crash-looping and the platform is not already changing it. Built apart from `restart`, whose
    template, ceiling and steps are not touched. The driver's step re-reads the container just before the call (and
    refuses a running one or a record that changed since this check). See `crash.py` for what counts as a crash."""
    svc = entry.service_of(params)
    service = env.profile.services[svc]
    target, resolved = await _resolve(env, svc, "start")
    await env.reader.refresh([f"{svc}.starts_10m"])
    record = await _start_record(env, svc)
    state = await _driver_state(env, svc)
    running = record.get("running") if record else None
    if not isinstance(running, bool):
        down = _rcheck(env, "not_running", NOT_CHECKED, "not checked: the driver could not read whether the service runs",
                       f"{svc}.running", None, 0, "driver")
    elif running:
        down = _rcheck(env, "not_running", NOT_MET, f"{svc} is running, so there is nothing to start", f"{svc}.running", 1,
                       0, "driver")
    else:
        down = _rcheck(env, "not_running", MET, f"{svc} is not running", f"{svc}.running", 0, 0, "driver")
    verdict, words = crash_verdict(record, bool(service.stateful))
    crashed = _rcheck(env, "crashed", verdict, words if verdict != MET else f"{svc} crashed ({words})", f"{svc}.exit_record",
                      None, None, "driver")
    seen = record.get("seen_running") if record else None
    if not isinstance(seen, bool):
        seen_check = _rcheck(env, "seen_running", NOT_CHECKED, "not checked: the driver could not say whether Clockbot "
                             "saw the service running", f"{svc}.seen_running", None, True, "driver")
    elif seen:
        seen_check = _rcheck(env, "seen_running", MET, f"Clockbot saw {svc} running since it started", f"{svc}.seen_running",
                             True, True, "driver")
    else:
        seen_check = _rcheck(env, "seen_running", NOT_MET, f"Clockbot has not seen {svc} running since it started (a "
                             "one-shot, or never started): it is not started on a guess", f"{svc}.seen_running", False,
                             True, "driver")
    limit = _crash_starts(env, svc)
    starts = await env.reader.get(f"{svc}.starts_10m")
    loop = _single(env, "not_crash_looping", starts, "<", limit, f"fewer than {limit} starts in 10 minutes")
    if state is None:
        idle = _rcheck(env, "platform_idle", NOT_CHECKED, "not checked: the driver could not report the platform's state",
                       f"{svc}.acting", source="driver")
    elif state.get("acting"):
        idle = _rcheck(env, "platform_idle", NOT_MET, f"the platform is already changing {svc}", f"{svc}.acting", True,
                       source="driver")
    else:
        idle = _rcheck(env, "platform_idle", MET, f"the platform is not changing {svc}", f"{svc}.acting", False,
                       source="driver")
    sp = dict(params)
    sp["stateful"] = bool(service.stateful)   # the systemd step judges the exit record again with the same rule
    if record and record.get("finished_at") is not None:
        sp["expect_finished_at"] = record["finished_at"]   # the step refuses when the exit record is no longer this one
    if key is not None:
        sp["idempotency_key"] = key
    plan = {"service": svc, **({"crash": words} if verdict == MET else {})}
    return Prepared([resolved, down, crashed, seen_check, loop, idle], plan, target, sp)


TEMPLATES = {"restart": restart, "rollback": rollback, "scale": scale, "set_switch": switch_or_run,
             "run_action": switch_or_run, "compress_logs": compress_logs, "start": start}
