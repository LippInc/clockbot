"""The action registry: what the ops API runs, read from the setup file (contract section 9).

`build(profile, drivers, reader, clock, log)` makes one `Entry` per action id in the file: its verb, targets, mode,
the params check (`clockbot.profile.check_request`, the one home of the param rules), the verb's precondition
template and the driver of each target's platform kind. Nothing in a request can add an action, a target or a param
value.

A platform driver (contract section 6) is any object with `resolve(service)`, `state(service)`, `steps(verb, target,
params)` and `check(action)`; each may be sync or async, and it may have `bind(profile)`, which `build` calls so a
reload reaches it (W3). Declared actions (`set_switch`, `run_action`) never go to a platform driver: the action
runner carries them out, with `target = ActionTarget(action id, action)` built from the file in force (W2).
`compress_logs` runs through the one product helper (`clockbot.drivers.hostfiles`), whatever the target's kind.
A driver supplies steps and readings; it never decides: every decision is a template in `verbs.py` plus the
runbook gate here.

Part 2 picks built here:
- G1, the runbook gate: an alert's own runbook covers the service the alert names, its `members`, and the services
  that list it in `depends_on`; a generated runbook keeps the strict rule (the run must act on the alert's own
  service). R1: an entry `{action, on: firing | resolved}` is released only by an alert in that phase; a plain id by
  a firing or a recently resolved one.
- S1: the request's checked idempotency key reaches every verb's step params, and the reserved body token
  `{idempotency_key}` of a declared action is filled with it.
- B1: `budget_scope: target` counts one budget per target service; `action` (the default) one for the action.
- L1: `<svc>.clockbot_restarts_1h` is answered here, from the ops API's own job log (TRUSTED: its own record).
- A1 (sandbox files only; the loader refuses `alias` elsewhere): a `set_switch` with `alias: {op, params}` also
  answers the older op name `op` with exactly those params. The job log, the budget, approvals and the verdict keys
  use the alias op; `job_started` also names the `action`.
"""
from __future__ import annotations

import hashlib
import inspect
import json
from dataclasses import dataclass, field
from typing import Any

from ..alerts.book import AlertBook as FileAlertBook
from ..alerts.testalert import is_test
from ..profile import Profile, ProfileError, Reason, check_request
from ..profile.schema import IDEMPOTENCY_TOKEN, TRUSTED, Action, Alertmanager
from . import config
from .preconditions import MET, NOT_MET
from .readings import Reader, Value, settle
from .verbs import TEMPLATES, Env, Prepared, RCheck, fill_key, parse_budget

MODES = ("watch", "ask", "auto")
DECLARED_VERBS = ("set_switch", "run_action")  # carried out by the action runner, never a platform driver (W2)
PLATFORM_VERBS = ("restart", "rollback", "scale", "compress_logs")  # need the target's platform driver
L1_WINDOW_S = 3600


def default_drivers() -> dict[str, Any]:
    """The drivers production has today, by platform kind: none built in here. A launcher passes its own (`create_app(
    drivers=...)`). A profile whose actions need a kind that is not here fails at start, naming the kind."""
    return {}


class ParamsRefused(ValueError):
    """The request's params are not allowed for the action; `.reasons` says why (never repeats a value)."""

    def __init__(self, reasons: list[str]):
        self.reasons = reasons
        super().__init__("; ".join(reasons))


def declaration_hash(profile: Profile, action_id: str) -> str:
    """sha256 of what an approval is a yes to (contract z17): the action's entry, the entry of every service it
    targets (its platform block decides which container or release is touched), and the undo action's entry if it
    has one, each as JSON with sorted keys. An approval carries it, so a reload that changes any of them voids
    the approvals asked before it."""
    action = profile.actions[action_id]
    undo = profile.actions.get(action.undo) if action.undo else None
    parts = {"action": [action_id, action.model_dump(mode="json")],
             "services": {t: profile.services[t].model_dump(mode="json") for t in sorted(action.targets)},
             "undo": [action.undo, undo.model_dump(mode="json")] if undo is not None else None}
    text = json.dumps(parts, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class Entry:
    id: str
    verb: str
    mode: str
    action: Action
    targets: tuple[str, ...]

    def parse_params(self, raw: object) -> dict:
        reasons = check_request(self.action, raw)  # type: ignore[arg-type]
        if reasons:
            raise ParamsRefused(reasons)
        return dict(raw)  # type: ignore[arg-type]

    def service_of(self, params: dict) -> str:
        """The one service this run acts on: the `service` param, or the action's only target."""
        return params["service"] if len(self.targets) > 1 else self.targets[0]

    @property
    def op_key(self) -> str:
        """The name the job log, the budget and approvals use: the alias op (A1), else the action id."""
        return self.action.alias.op if self.action.alias is not None else self.id

    @property
    def runs_jobs(self) -> bool:
        return self.verb in TEMPLATES


@dataclass(frozen=True)
class AliasGroup:
    """The actions that answer one alias op (A1), each to one exact set of params."""
    op: str
    members: tuple[Entry, ...]

    def pick(self, raw: object) -> Entry:
        """The member whose alias params equal the request's params exactly; anything else is refused."""
        if isinstance(raw, dict) and all(isinstance(k, str) and isinstance(v, str) for k, v in raw.items()):
            for m in self.members:
                if dict(m.action.alias.params) == raw:
                    return m
        allowed = "; ".join(", ".join(f"{k}={v}" for k, v in sorted(m.action.alias.params.items())) or "(none)"
                            for m in self.members)
        raise ParamsRefused([f"{self.op} takes exactly one of these param sets: {allowed}"])


def _covers(profile: Profile, service: str) -> set[str]:
    """What an alert's own runbook on `service` may act on (G1): the service, its members, and its dependants."""
    out = {service, *profile.services[service].members}
    out.update(sid for sid, s in profile.services.items() if service in s.depends_on)
    return out


class Registry:
    def __init__(self, profile: Profile, entries: dict[str, Entry], env: Env):
        self.profile = profile
        self.entries = entries
        self.env = env
        groups: dict[str, list[Entry]] = {}
        for e in entries.values():
            if e.action.alias is not None:
                groups.setdefault(e.action.alias.op, []).append(e)
        self.aliases = {op: AliasGroup(op, tuple(ms)) for op, ms in groups.items()}

    def get(self, action_id: str) -> Entry | None:
        return self.entries.get(action_id)

    def alias(self, op: str) -> AliasGroup | None:
        return self.aliases.get(op) if op not in self.entries else None

    def declaration(self, entry: Entry) -> str:
        return declaration_hash(self.profile, entry.id)

    def alias_declaration(self, group: AliasGroup) -> str:
        """One hash over every member's declaration: a change to any member voids an approval for the alias op."""
        text = json.dumps(sorted((m.id, self.declaration(m)) for m in group.members), separators=(",", ":"))
        return hashlib.sha256(text.encode("utf-8")).hexdigest()

    def declarations(self) -> dict[str, str]:
        """op -> declaration hash, for every action of the file in force and every alias op."""
        out = {aid: declaration_hash(self.profile, aid) for aid in self.entries}
        out.update({op: self.alias_declaration(g) for op, g in self.aliases.items()})
        return out

    async def prepare(self, entry: Entry, params: dict, key: str | None = None) -> Prepared:
        """Run the verb's template. The runbook gate and the budget are added by `gate` and `budget_checks`. `key`
        is the request's checked idempotency key (S1), None for a check that runs nothing."""
        return await TEMPLATES[entry.verb](self.env, entry, params, key)

    def steps(self, entry: Entry, prepared: Prepared) -> Any:
        sp = dict(prepared.step_params)
        if entry.verb in DECLARED_VERBS:
            from ..actions.run import ActionTarget
            key = sp.pop("idempotency_key", None)
            sp.pop("_action", None)  # the runner takes the request's own params only (it re-checks them)
            return self.env.runner.steps(entry.verb, ActionTarget(entry.id, _with_key(entry, key)), sp)
        if entry.verb == "compress_logs":
            from ..drivers.hostfiles import compress_steps
            return compress_steps(sp["folder"])
        svc = entry.service_of(sp)
        driver = self.env.driver_for(svc)
        kw = {}
        if _takes(driver.steps, "health"):  # the service's declared health address, never a request value
            kw["health"] = self.profile.services[svc].health
        return driver.steps(entry.verb, prepared.target, sp, **kw)

    def alert_service(self, alert: dict) -> str | None:
        return alert_service(self.profile, alert)

    def _gate_alerts(self, alerts, now: float | None, with_source: bool = False) -> list[tuple]:
        """(alert name, the service it names, firing | resolved) for every firing and recently resolved alert, from
        the profile-mode alert book (`clockbot.alerts.AlertBook`, Alert records) or today's book (dict records).
        `with_source` adds the id of the source that sent it (today's book only ever holds Alertmanager's)."""
        if isinstance(alerts, FileAlertBook):
            t = self.env.clock() if now is None else now
            # An alert of a source the loaded file no longer lists (a reload removed it) releases nothing: its
            # recently resolved alerts stay in the book for ALERT_RECENT_S, and the file is the only authority.
            # The setup test alert (`check --test-alert`) is never real: it releases nothing (`testalert.is_test`).
            listed = {src.id for src in self.profile.alerts.sources}
            def row(a, phase):
                return (a.name, a.service, phase) + ((a.source,) if with_source else ())
            return ([row(a, "firing") for a in alerts.firing(t) if a.source in listed and not is_test(a)]
                    + [row(a, "resolved") for a in alerts.recently_resolved(config.ALERT_RECENT_S, t)
                       if a.source in listed and not is_test(a)])

        def legacy(a, phase):
            return (a["alertname"], self.alert_service(a), phase) + (("alertmanager",) if with_source else ())
        return ([legacy(a, "firing") for a in alerts.firing()]
                + [legacy(a, "resolved") for a in alerts.recently_resolved(config.ALERT_RECENT_S)])

    def _test_alerts(self, alerts, now: float | None) -> list[str]:
        """`<name> on <service>` of each setup test alert the book holds as firing or recently resolved: the gate names
        them in its detail, so an owner reads why the test released nothing."""
        if not isinstance(alerts, FileAlertBook):
            return []
        t = self.env.clock() if now is None else now
        held = alerts.firing(t) + alerts.recently_resolved(config.ALERT_RECENT_S, t)
        return sorted({f"{a.name} on {a.service}" for a in held if is_test(a)})

    def releases(self, action_id: str, alert_name: str, service: str | None, phase: str, run_on: str) -> bool:
        """Whether an alert (name, service, phase) releases this action acting on `run_on` (G1, R1, F2)."""
        if service is None and len(self.profile.services) == 1:
            service = next(iter(self.profile.services))
        if service is None or service not in self.profile.services:
            return False
        own = alert_name in self.profile.runbooks
        for aid, on in self.profile.runbook_entries(alert_name, service):
            if aid == action_id and on in ("any", phase):
                return run_on in _covers(self.profile, service) if own else run_on == service
        return False

    def gate(self, entry: Entry, params: dict, alerts, now: float | None = None) -> RCheck:
        """`runbook_allows`: a firing alert, or one resolved inside ALERT_RECENT_S, releases this action for the
        service this run acts on (G1, R1)."""
        if not entry.targets:
            return RCheck("runbook_allows", NOT_MET, f"{entry.id} acts on no service, so no alert can release it", [],
                          source="setup file")
        svc = entry.service_of(params)
        allowed_by, seen, sent_by, released_by = set(), set(), set(), set()
        for name, at, phase, source in self._gate_alerts(alerts, now, with_source=True):
            tag = " (resolved)" if phase == "resolved" else ""
            seen.add(f"{name}{tag}" + (f" on {at}" if at else " (no service)"))
            sent_by.add(source)
            if self.releases(entry.id, name, at, phase, svc):
                allowed_by.add(name)
                released_by.add(source)
        for name in self._test_alerts(alerts, now):
            seen.add(f"{name} (a setup test alert: it releases nothing)")
        if allowed_by:
            names = sorted(allowed_by)
            return RCheck("runbook_allows", MET, f"the setup file lists {entry.id} for {', '.join(names)} on {svc}",
                          names, source="+".join(sorted(released_by)) + "+setup file")
        if not seen:
            return RCheck("runbook_allows", NOT_MET, "no alert is firing or recently resolved", [], source="alert book")
        return RCheck("runbook_allows", NOT_MET, f"no alert releases {entry.id} on {svc}: " + ", ".join(sorted(seen)),
                      sorted(seen), source="+".join(sorted(sent_by)) + "+setup file" if sent_by else "alert book")

    def budget_checks(self, entry: Entry, log, params: dict | None = None, legacy_log: bool = False) -> list[RCheck]:
        """The action's budget (B1: per target service with `budget_scope: target`) and the day cap, from the job
        log. `legacy_log` counts entries today's built-in table wrote too (they carry no `verb`): shadow mode."""
        limit, window = parse_budget(entry.action.budget, entry.verb)
        per_target = entry.action.budget_scope == "target" and len(entry.targets) > 1 and params is not None
        svc = entry.service_of(params) if per_target else None
        used = log.attempts(entry.op_key, window, service=svc, action=not legacy_log)
        span = f"{window // 3600} h" if window < 86400 else "24 h"
        today = log.mutations_today()
        whose = f"{entry.op_key} on {svc}" if svc else entry.op_key
        return [RCheck("budget", MET if used < limit else NOT_MET, f"{used} of {limit} {whose} in the last {span}", used,
                       limit, "ops job log"),
                RCheck("day_cap", MET if today < config.DAY_MUTATION_CAP else NOT_MET,
                       f"{today} of {config.DAY_MUTATION_CAP} changes in 24 h", today, config.DAY_MUTATION_CAP,
                       "ops job log")]

    # ---- L1: the ops API's own readings ------------------------------------------------------------
    def _verb_of(self, e: dict) -> str | None:
        if e.get("verb"):
            return e["verb"]
        a = self.profile.actions.get(e.get("op", ""))
        return a.verb if a is not None else None

    def _service_of(self, e: dict) -> str | None:
        svc = (e.get("plan") or {}).get("service") or (e.get("params") or {}).get("service")
        if svc:
            return svc
        a = self.profile.actions.get(e.get("op", ""))
        return a.targets[0] if a is not None and len(a.targets) == 1 else None

    def restarts_1h(self, service: str) -> int:
        """Restart jobs this ops API ran to the end (`done`) on the service or one of its members in the last hour,
        this epoch (the job log is one file per epoch)."""
        now = self.env.clock()
        covered = {service, *self.profile.services[service].members}
        started: dict[str, str | None] = {}
        n = 0
        for e in self.env.log.entries(now - 2 * L1_WINDOW_S):
            if e["kind"] == "job_started" and self._verb_of(e) == "restart":
                started[e.get("job_id", "")] = self._service_of(e)
            elif (e["kind"] == "job_finished" and e.get("status") == "done" and e.get("ts", 0) >= now - L1_WINDOW_S
                  and started.get(e.get("job_id", "")) in covered):
                n += 1
        return n

    def own_reading(self, name: str):
        """The Value of a reading the ops API keeps itself, or None for every other name."""
        sid, sep, rest = name.partition(".")
        if sep and rest == "clockbot_restarts_1h" and sid in self.profile.services:
            return Value(self.restarts_1h(sid), "ok", "job_log", self.env.clock(), TRUSTED)
        return None


def _takes(fn, name: str) -> bool:
    try:
        return name in inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False


def _with_key(entry: Entry, key: str | None) -> Action:
    """The declaration the runner gets, with `{idempotency_key}` in the http body and in `http.headers` filled with
    the request's key. The profile's own declaration is never changed (a copy is filled)."""
    a = entry.action
    if a.http is None or (a.http.body is None and not a.http.headers):
        return a
    sends_key = (json.dumps(a.http.body).find(json.dumps(IDEMPOTENCY_TOKEN)) >= 0
                 or IDEMPOTENCY_TOKEN in a.http.headers.values())
    if key is None:
        if sends_key:
            from ..drivers.base import DriverRefused
            raise DriverRefused(f"{entry.id} sends the request's idempotency key, and this run has none")
        return a
    body = fill_key(a.http.body, key) if a.http.body is not None else None
    headers = {name: fill_key(v, key) for name, v in a.http.headers.items()}
    return a.model_copy(update={"http": a.http.model_copy(update={"body": body, "headers": headers})})


def alert_expiry_s(profile: Profile) -> float:
    """How long a firing alert counts without the sender repeating it: the `resolve_after_s` of the file's
    alertmanager source (the one the webhook route stands for), whatever number the loader gives it. A file with
    no such source uses the alert package's default."""
    for src in profile.alerts.sources:
        if src.kind == "alertmanager":
            return float(src.resolve_after_s)
    # The webhook route is the alertmanager adapter whatever the file declares, so its alerts take the alertmanager
    # kind's default (the loader's number for that kind), not the generic one.
    return float(Alertmanager.model_fields["resolve_after_s"].default)


def alert_service(profile: Profile, alert: dict) -> str | None:
    """The service an alert names: the label its alertmanager source calls `service_label`, when its value is
    a declared service id. A label that is missing in an app with exactly one service names that service. Any
    other value names none (page only)."""
    label = "service"
    for src in profile.alerts.sources:
        if src.kind == "alertmanager":
            label = src.service_label
            break
    labels = alert.get("labels") or {}
    value = labels.get(label)
    if value is None:
        return next(iter(profile.services)) if len(profile.services) == 1 else None
    return value if value in profile.services else None


def confirm_reader(reader: Reader):
    """The `reader` the action runner polls a `confirm` with (amendment (z25)): a number only when the reading is ok,
    TRUSTED and a number, else None."""
    async def read_confirm(name: str) -> float | None:
        await reader.refresh([name])
        r = await reader.get(name)
        return r.value if r.usable else None
    return read_confirm


def build(profile: Profile, drivers: dict[str, Any], reader: Reader, clock, log, runner: Any = None) -> Registry:
    """One entry per action. An action on a platform kind that has no driver fails the build with a reason naming
    the kind (a `ProfileError`, like every other refusal of the file). Every driver with `bind(profile)` is bound to
    this profile (W3). The reader's own readings (L1) are answered by the new registry from here on."""
    reasons: list[Reason] = []
    entries: dict[str, Entry] = {}
    for aid, a in profile.actions.items():
        missing = sorted({profile.services[t].platform.kind for t in a.targets} - set(drivers))
        if a.verb in PLATFORM_VERBS and missing:
            reasons.append(Reason(f"actions.{aid}", None,
                                  f"{aid}: no driver for platform kind `{missing[0]}`"
                                  + (f" (and `{'`, `'.join(missing[1:])}`)" if len(missing) > 1 else "")
                                  + f"; this ops API has drivers for: {', '.join(sorted(drivers)) or 'none'}"))
        if a.alias is not None:
            # An alias op runs its member with the alias's fixed params only (A1): a member that needs a `service`
            # (two or more targets) or declares params of its own could never be told them. Refused here, loudly.
            if len(a.targets) > 1:
                reasons.append(Reason(f"actions.{aid}.alias", None,
                                      f"{aid}: an alias runs one action on one service, and {aid} has more than one "
                                      f"target ({', '.join(a.targets)}); give each target its own action and alias"))
            if a.params:
                reasons.append(Reason(f"actions.{aid}.alias", None,
                                      f"{aid}: an alias passes only its own fixed params, and {aid} declares params "
                                      f"({', '.join(sorted(a.params))}); fix them in the action, or drop the alias"))
        entries[aid] = Entry(aid, a.verb, a.mode, a, tuple(a.targets))
    if reasons:
        raise ProfileError(reasons)
    seen: set[int] = set()
    for d in drivers.values():
        if id(d) not in seen and callable(getattr(type(d), "bind", None)):
            seen.add(id(d))
            d.bind(profile)
    if runner is None:
        from ..actions.run import ActionRunner
        runner = ActionRunner(reader=confirm_reader(reader))
    registry = Registry(profile, entries, Env(reader, clock, log, profile, dict(drivers), runner))
    reader.own = registry.own_reading
    return registry


async def steps_for(registry: Registry, entry: Entry, prepared: Prepared) -> list:
    return list(await settle(registry.steps(entry, prepared)))
