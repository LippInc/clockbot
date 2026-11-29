"""The setup check against the running system, and the setup test alert (`python tools/setup.py check --live` and
`check --test-alert <service>`).

Two routes, added by `install(app, token)` with the ops API's own approval-token dependency (the human's key, the one
`/v1/reload` and `/v1/unlock` take); this module has no auth of its own. The origin guard (`origin.py`) covers both
routes like every route that is not `/health` or alert intake: from the app's network they answer 403. Both need a setup
file (legacy mode: 409 `no_profile`).

  POST /v1/setup/check       Read-only, once: each action's driver `check()` (the target exists, the credential can do the
                             verb, and the one forbidden call the driver knows is refused), the action runner's check of
                             each declared command or HTTP call, a driver check for every service no action covers, each
                             health probe, each declared reading's first read (and every reading an impact or `when` line
                             names), each alert source's secret variable (set or not; never its value), the page
                             target's setup, and the month's probe-hours of every free-plan service the free-hours
                             guard covers (a service whose plan no driver can read is named, not hidden). One row per
                             item: `{item, state, detail, fix, source}`, state `ok` | `problem` |
                             `not_checked` | `accepted` (a wide platform key the file accepts with `accept_wide_key: true`:
                             never `ok`). It never runs a step, never calls a driver's `steps()`, never starts a job.
                             One check at a time, and one per CHECK_GAP_S (429 naming the wait): it cannot be used to
                             load the app or the platform. The whole check is bounded at CHECK_BUDGET_S, so the answer
                             comes inside the command's wait; an item not reached reads `not checked: the check ran out
                             of time`, by name.
  POST /v1/setup/test-alert  `{"service": <declared service id>}`. One test alert (`clockbot.alerts.testalert`) through
                             the one door, `AlertIntake.accept` (its `alert` log line, the book, the agent is told), so
                             the agent writes a real incident report and sends one page. The mark makes the runbook gate
                             read it as no alert at all, so it can never release a fix. One test at a time (409 while
                             one is firing) and one per TEST_GAP_S (429). The route resolves it after RESOLVE_AFTER_S.

Readings are read through the readings source's `refresh` (its read-through, the one the verb templates use): the
answers join its samples like any other fresh read. Nothing here changes the app, the platform or the setup file.
"""
from __future__ import annotations

import asyncio
import calendar
import contextvars
import inspect
import os
import time
from dataclasses import dataclass
from typing import Any, Callable

from fastapi import Body, Depends, Request
from fastapi.responses import JSONResponse

from ..alerts import testalert
from ..drivers.base import DriverError
from ..profile.schema import DISK_READING_RE
from ..readings.host import declared_disk_paths, disk_reading_name
from ..watch import freehours
from . import config

OK, PROBLEM, NOT_CHECKED, ACCEPTED = "ok", "problem", "not_checked", "accepted"
CHECK_GAP_S = 30.0          # the least time between two live checks
TEST_GAP_S = 60.0           # the least time between two test alerts
ITEM_TIMEOUT_S = 20.0       # one driver check, or the readings read-through
CHECK_BUDGET_S = 100.0      # the whole check's bound: at least 10 s under the CLI's wait (setup/live.py CHECK_TIMEOUT_S)
RAN_OUT = "the check ran out of time"                    # why an item that was not reached has no answer
CHECK_TIMED_OUT = "the driver's check did not answer within"   # the row of one check that ran past ITEM_TIMEOUT_S
CHECK_FAILED = "the driver's check failed: "                    # the row of one check that raised
OUT_OF_TIME = f"not checked: {RAN_OUT}"                  # what its row says
OUT_OF_TIME_FIX = (f"run the check again: one check is bounded at {CHECK_BUDGET_S:g} s so the answer comes inside the "
                   "command's wait, and this item was not reached; if it keeps happening, the slow item above is the one "
                   "to look at")
FREE_HOURS_LIMIT = 750      # a free plan's instance-hours a month (the free-hours guard's own rule)
PLATFORM_VERBS = ("restart", "start", "rollback", "scale", "compress_logs")   # the verbs a platform driver proves (registry.py)
DECLARED_VERBS = ("set_switch", "run_action")                        # the action runner's
HOLDS_PLATFORM_KEY = ("k8s", "vercel", "render", "railway", "netlify", "cloudflare", "fly", "heroku")

ENV_PLACES = ("the ops API's environment (Docker install: deploy/docker/ops.env, or deploy/docker/.env for "
              "ALERT_WEBHOOK_TOKEN; host install: /etc/clockbot/ops.env), then recreate or restart the ops API")
PROXY_FIX = ("the socket proxy's rule is not the one rendered from this file: re-render it "
             "(docker compose -f deploy/docker/compose.yml up -d --force-recreate proxyconf sockproxy opsapi)")
HEALTH_FIX = ("the probe is made from the ops API, not from your shell: in the Docker install `localhost` is the ops "
              "API's own container, so name the service on the app's network (http://<service>:<port>/<path>); check "
              "the port and the path, and that the service is on APP_NETWORK")
FALLBACK_FIX = "the reason above names what is wrong; change that and run the check again"

_clock: Callable[[], float] = time.monotonic   # the rate limits' clock (tests replace it)
_sleep = asyncio.sleep                          # the test alert's resolve wait (tests replace it)
_deadline: contextvars.ContextVar[float | None] = contextvars.ContextVar("setup_check_deadline", default=None)


class RanOutOfTime(asyncio.TimeoutError):
    """An item hit the whole check's bound (not its own ITEM_TIMEOUT_S)."""


def _bound() -> float:
    """The seconds the next item may take: its own limit, or what is left of the whole check's, the smaller."""
    end = _deadline.get()
    return ITEM_TIMEOUT_S if end is None else max(0.0, min(ITEM_TIMEOUT_S, end - _clock()))


def _out_of_time() -> bool:
    end = _deadline.get()
    return end is not None and _clock() >= end


class _Late:
    """Stands where a service's plan facts would be, when the check ran out of time before it asked."""


LATE = _Late()


@dataclass
class Row:
    item: str
    state: str
    detail: str
    fix: str = ""
    source: str = ""

    def as_dict(self) -> dict:
        return {"item": self.item, "state": self.state, "detail": self.detail, "fix": self.fix, "source": self.source}


@dataclass(frozen=True)
class WatchOnly:
    """What a driver's `check(action, services)` is given for a service no platform action covers: the service as the
    only target and no verb, so the driver proves the target exists and reads, and asks for no write grant."""
    targets: tuple
    verb: None = None
    folder: None = None
    mode: str = "watch"


# ---- the one thing to change, by the driver's check name --------------------------------------------------------
def fix_for(name: str, kind: str, state: str, detail: str) -> str:
    """One sentence an owner can act on, for a check that is not ok. The driver's own reason stays in `detail`; when it
    already names the way out, this points at it."""
    if state in (OK, ACCEPTED):
        return ""
    n = name.lower()
    if n.endswith("forbidden_call_refused"):
        return ("the key reaches more than this app: make a narrower key (the reason says how), or accept this one line "
                "with `accept_wide_key: true` on the service's platform block")
    if kind == "k8s" and n.endswith(("can_patch", "can_scale", "can_list_replicasets")):
        return ("give the platform key this permission: `python -m clockbot.drivers.k8s_rbac clockbot.yaml` prints the "
                "Role and bindings to apply")
    if kind == "systemd" and n.startswith(("restart_allowed", "undeclared_restart_refused", "start_allowed", "undeclared_start_refused", "stop_refused")):
        return ("let the ops user control the unit: `python -m clockbot.drivers.sudoers clockbot.yaml --user <the OS "
                "user that runs the ops API>` prints the grant lines")
    if "refused" in n and kind == "docker":
        return PROXY_FIX
    if n.startswith("inspect_allowed"):
        return PROXY_FIX
    if n.startswith("name_unique"):
        return "remove or rename the other container the reason names; the proxy rule goes by container name"
    if n.startswith("journal_readable"):
        return "let the ops user read the journal (the reason names the group); until then oom is not read after a restart"
    if n.startswith("argv0") or n == "runnable":
        return "point argv[0] at an executable file, by its absolute path on the machine the ops API runs on"
    if n.startswith(("url_env_set", "header_env_set")):
        return f"set that variable in {ENV_PLACES}"
    if n.startswith("secret_too_short"):
        return "use a value of 6 characters or more for that variable"
    if "resolves" in n or n.endswith(("deployment", ".target", "_target")) or "project:" in n or "port" in n:
        if kind == "docker":
            return ("the file's `platform: {project, service}` must be the Compose labels of a running container: "
                    "compare them with `docker compose ls` and `docker compose -p <project> ps`")
        if kind == "systemd":
            return "the file's `platform.unit` must be a loaded unit: compare it with `systemctl status <unit>`"
        return "the service's platform block names something this platform does not have, or the key cannot see it"
    if "read" in n:
        return "give the key read access to what the reason names"
    return FALLBACK_FIX


def _state(check_state: str) -> str:
    return {"met": OK, "not_met": PROBLEM}.get(str(check_state), NOT_CHECKED)


def _why(exc: BaseException) -> str:
    """A failure's words: a driver's own error text (it never holds a secret, contract section 6), else the type only."""
    if isinstance(exc, DriverError):
        return str(exc)[:300] or type(exc).__name__
    return type(exc).__name__


async def _call(fn, *args):
    """A driver or runner method that may be sync or async, bounded by ITEM_TIMEOUT_S. A sync one runs off the loop."""
    if _out_of_time():
        raise RanOutOfTime
    limit = _bound()
    try:
        if inspect.iscoroutinefunction(fn):
            return await asyncio.wait_for(fn(*args), limit)
        out = await asyncio.wait_for(asyncio.to_thread(fn, *args), limit)
        if inspect.isawaitable(out):
            out = await asyncio.wait_for(out, _bound())
        return out
    except asyncio.TimeoutError:
        if limit < ITEM_TIMEOUT_S or _out_of_time():
            raise RanOutOfTime from None
        raise


def _line_service(profile, action, name: str) -> str | None:
    """The service this driver-check line is about: the check name's own segment (`render.api.forbidden_call_refused`
    is api's line), else the action's only target; `None` when the name carries no service and the action has several
    (a bare name like `vercel.forbidden_call_refused` is no one service's line)."""
    parts = name.split(".")
    if len(parts) >= 3 and parts[-1] == "forbidden_call_refused" and parts[-2] in profile.services:
        return parts[-2]
    return action.targets[0] if len(action.targets) == 1 else None


def _wide_key_accepted(profile, service: str | None) -> bool:
    return (service is not None and service in profile.services
            and bool(getattr(profile.services[service].platform, "accept_wide_key", False)))


async def _driver_rows(label: str, kind: str, fn, action, profile) -> list[Row]:
    """The rows of one `check(action, services)` call. A check that raises or times out is one not_checked row."""
    src = f"{kind} driver check"
    try:
        checks = await _call(fn, action, profile.services)
    except RanOutOfTime:
        return [Row(f"{label}: {kind} check", NOT_CHECKED, OUT_OF_TIME, OUT_OF_TIME_FIX, src)]
    except asyncio.TimeoutError:
        return [Row(f"{label}: {kind} check", NOT_CHECKED, f"{CHECK_TIMED_OUT} {ITEM_TIMEOUT_S:g} s",
                    "the platform did not answer in time; run the check again, and if it stays slow look at the "
                    "platform's own status", src)]
    except Exception as exc:  # noqa: BLE001  (one driver's failure is one row, never a 500)
        return [Row(f"{label}: {kind} check", NOT_CHECKED, f"{CHECK_FAILED}{_why(exc)}", FALLBACK_FIX, src)]
    rows = []
    for c in checks or []:
        name, detail = str(getattr(c, "name", "?")), str(getattr(c, "detail", "") or "")
        state = _state(getattr(c, "state", NOT_CHECKED))
        if state == PROBLEM and name.endswith("forbidden_call_refused") \
                and _wide_key_accepted(profile, _line_service(profile, action, name)):
            state, detail = ACCEPTED, detail + " (accepted in the setup file: accept_wide_key: true)"
        rows.append(Row(f"{label}: {name}", state, detail, fix_for(name, kind, state, detail),
                        str(getattr(c, "source", "") or src)))
    # A line that could not be checked because its target did not resolve asks for the same change, not another one.
    failed = {r.item.rsplit(":", 1)[-1] for r in rows if r.state == PROBLEM and ":" in r.item.split(": ", 1)[-1]}
    for r in rows:
        name = r.item.split(": ", 1)[-1]
        if r.state == NOT_CHECKED and ":" in name and name.rsplit(":", 1)[-1] in failed:
            r.fix = f"it follows from the PROBLEM line for {name.rsplit(':', 1)[-1]} above: fix that one first"
    return rows


async def driver_rows(profile, drivers: dict, runner) -> list[Row]:
    """Every action's check, then a check for each service no platform action covers. Rows a second action repeats
    word for word (a driver's forbidden-call probes, asked once per action) are shown once."""
    rows: list[Row] = []
    covered: set[str] = set()
    for aid, a in profile.actions.items():
        if a.verb in PLATFORM_VERBS:
            kinds = list(dict.fromkeys(profile.services[t].platform.kind for t in a.targets))
            for kind in kinds:
                d = drivers.get(kind)
                if d is None:
                    rows.append(Row(f"{aid}: {kind} check", PROBLEM, f"this ops API has no driver for platform kind {kind}",
                                    "this install cannot act on that platform; see the install's page for the kinds it "
                                    "carries", "ops API"))
                    continue
                rows += await _driver_rows(aid, kind, d.check, a, profile)
            covered.update(a.targets)
        elif a.verb in DECLARED_VERBS:
            if runner is None or not callable(getattr(runner, "check", None)):
                rows.append(Row(f"{aid}: action runner", NOT_CHECKED, "no action runner in this ops API", FALLBACK_FIX,
                                "ops API"))
                continue
            from ..actions.run import ActionTarget
            rows += await _driver_rows(aid, "action", runner.check, ActionTarget(aid, a), profile)
    for sid, svc in profile.services.items():
        kind = svc.platform.kind
        if sid in covered:
            continue
        if kind == "external":
            rows.append(Row(f"{sid}: platform", OK, "external: Clockbot only watches it (no platform to check)", "",
                            "setup file"))
            continue
        d = drivers.get(kind)
        if d is None or not callable(getattr(d, "check", None)):
            rows.append(Row(f"{sid}: platform", NOT_CHECKED, f"this ops API has no driver for platform kind {kind}, so "
                            "nothing proves the service exists", "nothing to change if Clockbot only probes its health "
                            "URL; to read its state, run Clockbot where it has that platform's driver", "ops API"))
            continue
        rows += await _driver_rows(sid, kind, d.check, WatchOnly((sid,)), profile)
    out, seen = [], set()
    for r in rows:
        name = r.item.split(": ", 1)[-1]
        # Only a driver's own probe rows, asked once per action, are the same row word for word. A check that timed
        # out, raised or was not reached is that action's own row: folding it would hide which service went unchecked.
        own = r.detail == OUT_OF_TIME or r.detail.startswith((CHECK_TIMED_OUT, CHECK_FAILED))
        key = (name, r.state, r.detail) if ":" not in name and not own else (r.item, r.state, r.detail)
        if key in seen:
            continue
        seen.add(key)
        out.append(r)
    return out


# ---- readings ----------------------------------------------------------------------------------------------------
def reading_names(profile) -> list[str]:
    """Every reading the check reads: each service's health pair, each declared reading, each reading an impact,
    `when`, `already` or `confirm` line names, and each disk the readings package reads on this machine."""
    names: list[str] = []

    def add(n: str | None) -> None:
        if n and n not in names:
            names.append(n)
    for sid, svc in profile.services.items():
        if svc.health:
            add(f"{sid}.up")
            add(f"{sid}.latency_s")
    for rid in profile.readings:
        add(rid)
    for line in profile.impact:
        add(line.reading)
    for a in profile.actions.values():
        for line in getattr(a, "when", ()) or ():
            add(line.reading)
        for extra in (getattr(a, "already", None), getattr(a, "confirm", None)):
            add(getattr(extra, "reading", None))
    for path in declared_disk_paths(profile):
        add(disk_reading_name(path))
    return names


async def read_all(readings, registry, names: list[str], now: float) -> dict:
    """name -> a reading answer (anything with `state`, `value`, `why`). The ops API's own readings come from the
    registry; the rest through the source's read-through when it has one, else its `read`."""
    out: dict = {}
    rest = []
    for n in names:
        own = registry.own_reading(n) if registry is not None and callable(getattr(registry, "own_reading", None)) else None
        if own is not None:
            out[n] = own
        else:
            rest.append(n)
    if not rest:
        return out
    if readings is None:
        out.update({n: _NoAnswer("no readings source") for n in rest})
        return out
    if _out_of_time():
        return {**out, **{n: _NoAnswer(RAN_OUT) for n in rest}}
    refresh = getattr(readings, "refresh", None)
    limit = _bound()
    try:
        if callable(refresh):
            got = refresh(rest, now)
            got = await asyncio.wait_for(got, limit) if inspect.isawaitable(got) else got
            out.update(got or {})
        else:
            for n in rest:
                v = readings.read(n)
                out[n] = await v if inspect.isawaitable(v) else v
    except Exception as exc:  # noqa: BLE001  (every reading left reads not_checked, naming why)
        why = ((RAN_OUT if limit < ITEM_TIMEOUT_S else "timeout") if isinstance(exc, asyncio.TimeoutError)
               else type(exc).__name__)
        for n in rest:
            out.setdefault(n, _NoAnswer(why))
    for n in rest:
        out.setdefault(n, _NoAnswer("the readings source gave no answer for it"))
    return {n: out[n] for n in names if n in out}


@dataclass
class _NoAnswer:
    why: str
    state: str = "not_checked"
    value: Any = None


def _num(v) -> str:
    if isinstance(v, float):
        return f"{v:.4g}"
    return str(v)


def in_container() -> bool:
    """Is the ops API running inside a Docker container? Docker puts /.dockerenv in every container."""
    return os.path.exists("/.dockerenv")


def reading_rows(profile, got: dict, facts: dict) -> list[Row]:
    rows: list[Row] = []
    done: set[str] = set()
    for sid, svc in profile.services.items():
        if not svc.health:
            continue
        up, lat = got.get(f"{sid}.up"), got.get(f"{sid}.latency_s")
        done.update({f"{sid}.up", f"{sid}.latency_s"})
        item = f"{sid}: health probe"
        if up is None or getattr(up, "state", None) != "ok":
            why = getattr(up, "why", None) or "no answer"
            if why == RAN_OUT or facts.get(sid) is LATE:
                rows.append(Row(item, NOT_CHECKED, OUT_OF_TIME, OUT_OF_TIME_FIX, "probe"))
                continue
            if why == "free_hours" and _unreadable_fact(facts, sid):
                # The guard skips the probe and no driver can say the service's plan: that is a setup problem, not
                # an unknown (HIGH-1) — the service is never probed until the file says `free_hours: accept`.
                rows.append(Row(item, PROBLEM, f"{sid} on {svc.platform.kind.capitalize()}: its plan could not be "
                                "read, so its health is not probed",
                                "add `free_hours: accept` to the builtin alert source (it covers every free-plan service "
                                "in the file) if you accept the probe hours it uses, or see the probe-hours line", "probe"))
                continue
            fix = ("the free-hours guard does not let Clockbot probe this service (see the probe-hours line)"
                   if why == "free_hours" else HEALTH_FIX)
            rows.append(Row(item, NOT_CHECKED, f"the probe did not answer: {why}", fix, "probe"))
        elif getattr(up, "value", None) == 1:
            took = getattr(lat, "value", None) if lat is not None and getattr(lat, "state", None) == "ok" else None
            rows.append(Row(item, OK, "it answered healthy" + (f" in {took:.3g} s" if isinstance(took, (int, float))
                                                                else ""), "", "probe"))
        else:
            # The probe answered but not healthy: the reason is in `up.cause` and `lat.why` (probe.py) — refused,
            # dns, a timeout, or the HTTP status. Name it; "it did not answer healthy" alone is not a reason.
            parts = [str(w) for w in (getattr(up, "cause", None),
                                      getattr(lat, "why", None) if lat is not None
                                      and getattr(lat, "state", None) != "ok" else None) if w]
            rows.append(Row(item, PROBLEM, "it did not answer healthy"
                            + (f" ({', '.join(parts)})" if parts else ""), HEALTH_FIX, "probe"))
    docker_root = in_container()
    for n, v in got.items():
        if n in done:
            continue
        item = f"reading {n}"
        m = DISK_READING_RE.fullmatch(n)
        where = ""
        if m and m.group(1) == "/" and docker_root:
            where = (" (read inside the ops API's container: this is the disk that holds Docker's data-root, "
                     "`docker info --format '{{.DockerRootDir}}'`, not necessarily the host's /)")
        if getattr(v, "state", None) == "ok":
            rows.append(Row(item, OK, f"first read: {_num(getattr(v, 'value', None))}{where}", "",
                            str(getattr(v, "source", "") or "readings")))
        else:
            why = getattr(v, "why", None) or "no answer"
            if why == RAN_OUT:
                rows.append(Row(item, NOT_CHECKED, OUT_OF_TIME, OUT_OF_TIME_FIX,
                                str(getattr(v, "source", "") or "readings")))
                continue
            rows.append(Row(item, NOT_CHECKED, f"first read gave no value: {why}{where}",
                            "every line that names this reading reads not checked, so its action never runs: fix the "
                            "source the reason names (for a promql reading, the `prometheus:` block and the query)",
                            str(getattr(v, "source", "") or "readings")))
    return rows


# ---- alert sources, page, free hours ------------------------------------------------------------------------------
def source_rows(profile, env=os.environ) -> list[Row]:
    rows = []
    for src in profile.alerts.sources:
        if src.kind == "builtin":
            rules = getattr(src, "rules", "on")
            rows.append(Row(f"alert source {src.id}", OK, f"Clockbot's own rules: {rules}", "", "setup file"))
            continue
        var = getattr(src, "secret_env", None)
        if var and env.get(var):
            rows.append(Row(f"alert source {src.id}", OK, f"{src.kind}: its secret {var} is set (its value is never "
                            "shown)", "", "ops API environment"))
        elif var:
            rows.append(Row(f"alert source {src.id}", PROBLEM, f"{src.kind}: {var} is not set, so every alert it sends "
                            "is refused", f"put {var}=<a secret you choose> in {ENV_PLACES}, and give the sender the "
                            "same secret", "ops API environment"))
    return rows


def page_rows(profile, env=os.environ) -> list[Row]:
    page = getattr(profile, "page", None)
    if page is None:
        return [Row("page", OK, "no page: block; pages go to the dashboard's inbox", "", "setup file")]
    try:
        from ..pages.senders import make_sender
        problem = make_sender(page, env).check()
    except Exception as exc:  # noqa: BLE001
        problem = type(exc).__name__
    if problem:
        return [Row("page", PROBLEM, f"{page.kind}: {problem} (nothing was sent)",
                    f"fix the page: block or set its variable in {ENV_PLACES}", "page sender check")]
    return [Row("page", OK, f"{page.kind}: set up (nothing was sent)", "",
                "page sender check")]


def month_hours(now: float) -> int:
    t = time.gmtime(now)
    return calendar.monthrange(t.tm_year, t.tm_mon)[1] * 24


def probe_hours_rows(profile, facts: dict, now: float) -> list[Row]:
    """The month's probe-hours of every free-plan service a driver reports, per workspace: a probe every 10 s keeps a
    free service awake all month, and a free plan's workspace has FREE_HOURS_LIMIT instance-hours. Which services the
    poll probes is the free-hours guard's own decision (`freehours.decide`), with the file's `free_hours`."""
    builtin = next((s for s in profile.alerts.sources if s.kind == "builtin"), None)
    accept = builtin is not None and getattr(builtin, "free_hours", None) == "accept"
    declared = [sid for sid in facts if profile.services.get(sid) is not None and profile.services[sid].health]
    probes = freehours.decide(declared, facts, accept)
    hours = month_hours(now)
    by_ws: dict[str, list[str]] = {}
    rows: list[Row] = []
    for sid in declared:
        f = facts.get(sid)
        if f is LATE:
            rows.append(Row(f"{sid}: probe-hours", NOT_CHECKED, OUT_OF_TIME, OUT_OF_TIME_FIX, "free-hours guard"))
            continue
        if _unreadable_fact(facts, sid):
            words = ("this service's plan could not be read, so the free-hours guard skips its probe: a service whose "
                     "plan cannot be read is not probed; to probe it, add `free_hours: accept` to the builtin alert "
                     "source (it covers every free-plan service in the file)"
                     + ("; the file says it, so the poll probes it" if accept else ""))
            rows.append(Row(f"{sid}: probe-hours", NOT_CHECKED, words, "", "free-hours guard"))
            continue
        if f["free"]:
            by_ws.setdefault(str(f.get("workspace") or "?"), []).append(sid)
    for ws, sids in by_ws.items():
        probed = [s for s in sids if probes.get(s)]
        total = len(probed) * hours
        words = (f"free-plan services in workspace {ws}: {', '.join(sids)}; Clockbot probes {len(probed)} of them every "
                 f"10 s, {total} h of this month's {FREE_HOURS_LIMIT} free hours")
        if total > FREE_HOURS_LIMIT:
            rows.append(Row(f"probe-hours ({ws})", PROBLEM, words,
                            "drop `health` on all but one of them, or move them to a paid plan (`free_hours: accept` "
                            "is what lets Clockbot probe them all)", "free-hours guard"))
        else:
            rows.append(Row(f"probe-hours ({ws})", OK, words, "", "free-hours guard"))
    return rows


async def free_plan_facts(profile, drivers: dict) -> dict:
    """service id -> its driver's `free_plan_facts(service)`, for every service the free-hours guard covers: one with a
    health URL whose driver has `free_plan_facts`, and every render service (the guard skips a render service's probe
    even while no driver can say its plan, so the check must name it, not hide it). A plan that cannot be read is
    `None`; the rows say so."""
    out: dict = {}
    for sid, svc in profile.services.items():
        fn = getattr(drivers.get(svc.platform.kind), "free_plan_facts", None)
        if not svc.health or (svc.platform.kind != "render" and not callable(fn)):
            continue
        if not callable(fn):
            out[sid] = None
            continue
        try:
            out[sid] = await _call(fn, svc)
        except RanOutOfTime:
            out[sid] = LATE
        except Exception:  # noqa: BLE001  (unknown: the row says so)
            out[sid] = None
    return out


def _unreadable_fact(facts: dict, sid: str) -> bool:
    """The guard has no usable plan facts for this service: absent, `None`, or not the `{free: bool}` shape."""
    f = facts.get(sid)
    return not isinstance(f, dict) or not isinstance(f.get("free"), bool)


# ---- the routes -------------------------------------------------------------------------------------------------
def install(app, token: Callable) -> None:
    """Add the two routes to the ops API `app` (as its own routes, like every other one). `token` is the ops API's
    approval-token dependency: both routes are a human's."""
    keyed = [Depends(token)]
    state: dict[str, Any] = {"busy": False, "last_check": None, "last_test": None, "tasks": set()}

    def no_profile() -> JSONResponse:
        return JSONResponse({"reason": "no_profile", "detail": "no setup file is loaded (legacy mode)"}, 409)

    def too_soon(last: float | None, gap: float, what: str) -> JSONResponse | None:
        if last is None:
            return None
        wait = gap - (_clock() - last)
        if wait <= 0:
            return None
        return JSONResponse({"reason": "rate_limited", "detail": f"one {what} per {gap:g} s; try again in "
                             f"{wait:.0f} s", "retry_after_s": round(wait, 1)}, 429,
                            headers={"Retry-After": str(max(1, int(wait + 0.999)))})

    async def setup_check(request: Request):
        st = request.app.state
        profile = getattr(st, "profile", None)
        if profile is None:
            return no_profile()
        if state["busy"]:
            return JSONResponse({"reason": "busy", "detail": "a setup check is running; one at a time"}, 429,
                                headers={"Retry-After": str(int(CHECK_GAP_S))})
        late = too_soon(state["last_check"], CHECK_GAP_S, "setup check")
        if late is not None:
            return late
        state["busy"], state["last_check"] = True, _clock()
        began = _clock()
        bound = _deadline.set(began + CHECK_BUDGET_S)   # every item below is bounded by what is left of this
        try:
            registry = getattr(st, "registry", None)
            env = getattr(registry, "env", None)
            drivers = dict(getattr(env, "drivers", None) or {})
            runner = getattr(env, "runner", None)
            now = env.clock() if env is not None else time.time()
            rows = await driver_rows(profile, drivers, runner)
            facts = await free_plan_facts(profile, drivers)
            rows += reading_rows(profile, await read_all(getattr(st, "readings", None), registry,
                                                        reading_names(profile), now), facts)
            rows += source_rows(profile)
            rows += page_rows(profile)
            rows += probe_hours_rows(profile, facts, now)
        finally:
            _deadline.reset(bound)
            state["busy"] = False
        counts = {s: sum(1 for r in rows if r.state == s) for s in (OK, PROBLEM, NOT_CHECKED, ACCEPTED)}
        log = getattr(st, "log", None)
        if log is not None:
            log.append("setup_check", sha256=profile.sha256, **counts)
        return {"sha256": profile.sha256, "rows": [r.as_dict() for r in rows], "counts": counts,
                "took_s": round(_clock() - began, 2)}

    async def setup_test_alert(request: Request, body: dict = Body(default_factory=dict)):
        st = request.app.state
        profile = getattr(st, "profile", None)
        intake = getattr(st, "intake", None)
        if profile is None or intake is None:
            return no_profile()
        if not isinstance(body, dict) or set(body) != {"service"}:
            return JSONResponse({"reason": "bad_body", "detail": "the body is {\"service\": \"<a declared service "
                                 "id>\"} and nothing else"}, 422)
        service = body["service"]
        if not isinstance(service, str) or service not in profile.services:
            return JSONResponse({"reason": "unknown_service", "detail": "name one of the setup file's services",
                                 "services": sorted(profile.services)}, 422)
        registry = getattr(st, "registry", None)
        clock = getattr(getattr(registry, "env", None), "clock", None) or time.time
        now = clock()
        running = [a for a in intake.book.firing(now) if testalert.is_test(a)]
        if running:
            return JSONResponse({"reason": "test_running", "detail": "a test alert is still firing; one at a time",
                                 "key": running[0].key}, 409)
        # LOW-4: each test alert pages once, so the route caps test alerts at the test pages' own budget —
        # a looped --test-alert can never starve the real incidents' page budget (config's `page`).
        log = getattr(st, "log", None)
        limit, window = config.BUDGETS["test_page"]
        stamps = [e["ts"] for e in log.entries(now - window) if e["kind"] == "test_alert_sent"] \
            if log is not None else []
        if len(stamps) >= limit:
            wait = window - (now - min(stamps))
            return JSONResponse({"reason": "test_alert_budget",
                                 "detail": f"{len(stamps)} test alerts in the last hour; at most {limit} an hour "
                                           "(a test page never draws on the real incidents' page budget)"},
                                429, headers={"Retry-After": str(max(1, int(wait + 0.999)))})
        late = too_soon(state["last_test"], TEST_GAP_S, "test alert")
        if late is not None:
            return late
        state["last_test"] = _clock()
        alert = testalert.make(service, now)
        intake.accept([alert], now)
        if log is not None:
            log.append("test_alert_sent", key=alert.key, service=service)

        async def resolve_later() -> None:
            await _sleep(testalert.RESOLVE_AFTER_S)
            t = clock()
            intake.accept([testalert.resolved(alert, t)], t)
        task = asyncio.create_task(resolve_later())
        state["tasks"].add(task)
        task.add_done_callback(state["tasks"].discard)
        return {"status": "sent", "key": alert.key, "alertname": alert.name, "service": service,
                "resolves_in_s": testalert.RESOLVE_AFTER_S}

    app.add_api_route("/v1/setup/check", setup_check, methods=["POST"], dependencies=keyed)
    app.add_api_route("/v1/setup/test-alert", setup_test_alert, methods=["POST"], dependencies=keyed)
