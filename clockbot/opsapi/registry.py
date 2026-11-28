"""The action registry: what the ops API runs, read from the setup file (contract section 9).

`build(profile, drivers, env)` makes one `Entry` per action id in the file: its verb, targets, mode, the params
check (`clockbot.profile.check_request`, the one home of the param rules), the verb's precondition template and
the driver of each target's platform kind. Nothing in a request can add an action, a target or a param value.

A driver (contract section 6) is any object with `resolve(service)`, `state(service)`, `steps(verb, target,
params)` and `check(action)`; each may be sync or async. A driver supplies steps and readings; it never decides:
every decision is a template in `verbs.py` plus the runbook gate here.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any

from ..profile import Profile, ProfileError, Reason, check_request
from ..profile.schema import Action, Alertmanager
from . import config
from .oplog import AlertBook
from .preconditions import MET, NOT_MET, Check
from .readings import settle
from .readings import Reader
from .verbs import TEMPLATES, Env, Prepared, parse_budget

MODES = ("watch", "ask", "auto")


def default_drivers() -> dict[str, Any]:
    """The drivers production has today, by platform kind: none yet (the Docker driver arrives with part 6a).
    A profile whose actions need a kind that is not here fails at start, naming the kind."""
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
    def runs_jobs(self) -> bool:
        return self.verb in TEMPLATES


class Registry:
    def __init__(self, profile: Profile, entries: dict[str, Entry], env: Env):
        self.profile = profile
        self.entries = entries
        self.env = env

    def get(self, action_id: str) -> Entry | None:
        return self.entries.get(action_id)

    def declaration(self, entry: Entry) -> str:
        return declaration_hash(self.profile, entry.id)

    def declarations(self) -> dict[str, str]:
        """action id -> declaration hash, for every action of the file in force."""
        return {aid: declaration_hash(self.profile, aid) for aid in self.entries}

    async def prepare(self, entry: Entry, params: dict) -> Prepared:
        """Run the verb's template. The runbook gate and the budget are added by `gate` and `budget_checks`."""
        return await TEMPLATES[entry.verb](self.env, entry, params)

    def steps(self, entry: Entry, prepared: Prepared) -> Any:
        svc = entry.service_of(prepared.step_params)
        return self.env.driver_for(svc).steps(entry.verb, prepared.target, prepared.step_params)

    def alert_service(self, alert: dict) -> str | None:
        return alert_service(self.profile, alert)

    def gate(self, entry: Entry, params: dict, alerts: AlertBook) -> Check:
        """`runbook_allows`: a firing alert, or one resolved inside ALERT_RECENT_S, names the service this run
        acts on, and the file's runbook for (alert, service) lists this action."""
        if not entry.targets:
            return Check("runbook_allows", NOT_MET, f"{entry.id} acts on no service, so no alert can release it", [],
                         source="setup file")
        svc = entry.service_of(params)
        firing = alerts.firing()
        resolved = alerts.recently_resolved(config.ALERT_RECENT_S)
        allowed_by, seen = set(), set()
        for a, tag in [(x, "") for x in firing] + [(x, " (resolved)") for x in resolved]:
            at = self.alert_service(a)
            seen.add(f"{a['alertname']}{tag}" + (f" on {at}" if at else " (no service)"))
            if at == svc and entry.id in self.profile.runbook_for(a["alertname"], at):
                allowed_by.add(a["alertname"])
        if allowed_by:
            names = sorted(allowed_by)
            return Check("runbook_allows", MET, f"the setup file lists {entry.id} for {', '.join(names)} on {svc}",
                         names, source="alertmanager+setup file")
        if not seen:
            return Check("runbook_allows", NOT_MET, "no alert is firing or recently resolved", [],
                         source="alertmanager")
        return Check("runbook_allows", NOT_MET,
                     f"no alert on {svc} lists {entry.id}: " + ", ".join(sorted(seen)), sorted(seen),
                     source="alertmanager+setup file")

    def budget_checks(self, entry: Entry, log) -> list[Check]:
        limit, window = parse_budget(entry.action.budget, entry.verb)
        used = log.attempts(entry.id, window, action=True)
        span = f"{window // 3600} h" if window < 86400 else "24 h"
        today = log.mutations_today()
        return [Check("budget", MET if used < limit else NOT_MET,
                      f"{used} of {limit} {entry.id} in the last {span}", used, limit, "ops job log"),
                Check("day_cap", MET if today < config.DAY_MUTATION_CAP else NOT_MET,
                      f"{today} of {config.DAY_MUTATION_CAP} changes in 24 h", today, config.DAY_MUTATION_CAP,
                      "ops job log")]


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


def build(profile: Profile, drivers: dict[str, Any], reader: Reader, clock, log) -> Registry:
    """One entry per action. An action on a platform kind that has no driver fails the build with a reason
    naming the kind (a `ProfileError`, like every other refusal of the file)."""
    reasons: list[Reason] = []
    entries: dict[str, Entry] = {}
    for aid, a in profile.actions.items():
        missing = sorted({profile.services[t].platform.kind for t in a.targets} - set(drivers))
        if a.verb in TEMPLATES and missing:
            reasons.append(Reason(f"actions.{aid}", None,
                                  f"{aid}: no driver for platform kind `{missing[0]}`"
                                  + (f" (and `{'`, `'.join(missing[1:])}`)" if len(missing) > 1 else "")
                                  + f"; this ops API has drivers for: {', '.join(sorted(drivers)) or 'none'}"))
        entries[aid] = Entry(aid, a.verb, a.mode, a, tuple(a.targets))
    if reasons:
        raise ProfileError(reasons)
    return Registry(profile, entries, Env(reader, clock, log, profile, dict(drivers)))


async def steps_for(registry: Registry, entry: Entry, prepared: Prepared) -> list:
    return list(await settle(registry.steps(entry, prepared)))
