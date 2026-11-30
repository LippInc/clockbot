"""The app view: the agent's one read-only picture of the app's setup file.

The agent never reads `clockbot.yaml`. It asks the ops API for the view (`GET /v1/profile`): ids, verbs, modes,
targets, runbooks with their phases, the `when` lines, impact and recovery lines, the declared readings and the
owner's own prose. It never holds a URL, an argv, a request body, a header or an environment variable name.

Everything the agent offers, tries and checks comes from here, keyed by id:
- a fix key is `<action id>`, or `<action id>:<target>` for an action with two or more targets;
- a reading name is a declared reading id, or `<service>.<built-in>` for a service that has that built-in;
- owner prose (`app.description`, an action's `description`, a reading's `label`, a service's `aka`) is shown to
  the model in one place and is never parsed into a key, an enum or a parameter. It is checked here with the
  loader's own rule (`owner_text_problem`), so a view that slipped past the loader is refused, never shown.

A view is a snapshot: a reload of the setup file gives a new sha, and `current()` fetches a new view instead of
editing the old one in place.
"""
from __future__ import annotations

import copy
from typing import Any

from ..profile.ownertext import owner_text_problem

# The built-in readings of the contract (section 5): `up` and `latency_s` for a service with a health URL, the
# runtime ones for every service Clockbot's driver runs (not an external one).
PROBE_READINGS = ("up", "latency_s")
RUNTIME_READINGS = ("running", "starts_10m", "oom", "memory_ratio", "last_change_at", "clockbot_restarts_1h")
LOG_KINDS = ("docker", "systemd")          # the services whose log tail the ops API serves (/v1/logs/{service})
PHASES = ("any", "firing", "resolved")
FALLBACKS = ("generated", "none")
UNTRUSTED_KINDS = ("log_text", "http_body")
TEMPLATE = "{service}"                     # a `when` line of a multi-target action reads the target's own reading
REQUIRED = ("sha256", "app", "services", "actions", "runbooks", "runbook_fallback", "impact", "recovery", "readings",
            "verb_order")
# The plain words of each verb. The action id is always named, so two actions of one verb never read alike.
VERB_WORDS = {
    "rollback": "roll {target} back to its previous release ({id})",
    "restart": "restart {target}",
    "start": "start {target} if it crashed ({id})",
    "compress_logs": "compress the rotated logs of {target}",
    "set_switch": "switch {target} to {id}",
    "run_action": "run {id}",
    "scale": "scale {target}",
    "page": "page with {id}",
}


APP_NAME_MAX = 64  # app.name is shown to the model as a heading: one short line of owner text


class ViewError(ValueError):
    """The view cannot be used as it is: the message names the field and the limit."""


def _need(cond: bool, what: str) -> None:
    if not cond:
        raise ViewError(f"the app view from the ops API is not usable: {what}")


class AppView:
    """The G1 view of `GET /v1/profile`, with the agent's questions about it. Build it with `AppView(view_dict)` or
    `await AppView.fetch(ops)`."""

    def __init__(self, data: dict):
        _need(isinstance(data, dict), "it is not a JSON object")
        missing = [k for k in REQUIRED if k not in data]
        _need(not missing, f"it has no {', '.join(missing)}")
        self.data = copy.deepcopy(data)
        d = self.data
        _need(isinstance(d["sha256"], str) and d["sha256"], "sha256 is not a string")
        self.sha256: str = d["sha256"]
        self.app: dict = d["app"]
        _need(isinstance(self.app, dict) and isinstance(self.app.get("name"), str), "app.name is missing")
        self.services: dict[str, dict] = d["services"]
        self.actions: dict[str, dict] = d["actions"]
        self.runbooks: dict[str, list] = d["runbooks"]
        self.runbook_fallback: str = d["runbook_fallback"]
        _need(self.runbook_fallback in FALLBACKS, f"runbook_fallback {self.runbook_fallback!r} is not one of "
                                                 f"{', '.join(FALLBACKS)}")
        self.impact_lines: list[dict] = list(d["impact"] or [])
        self.recovery: dict[str, list] = dict(d["recovery"] or {})
        self.readings: dict[str, dict] = dict(d["readings"] or {})
        self.verb_order: list[str] = list(d["verb_order"])
        for sid, s in self.services.items():
            _need(isinstance(s, dict), f"service {sid} is not an object")
        for aid, a in self.actions.items():
            _need(isinstance(a, dict) and isinstance(a.get("targets"), list), f"action {aid} has no target list")
            for t in a["targets"]:
                _need(t in self.services, f"action {aid} targets {t}, which is not a service of the view")
            _need(a.get("verb") in VERB_WORDS, f"action {aid} has the verb {a.get('verb')!r}, which this agent "
                                               f"does not know (it knows {', '.join(VERB_WORDS)})")
        for alert, entries in self.runbooks.items():
            for e in entries:
                _need(isinstance(e, (list, tuple)) and len(e) == 2 and e[0] in self.actions and e[1] in PHASES,
                      f"runbook {alert} has the entry {e!r}; an entry is [action id, any|firing|resolved]")
        self._owner_text()
        self._offered = self._offered_keys()
        for key in self._offered:
            aid = key.split(":", 1)[0]
            _need(not self.actions[aid].get("params"),
                  f"action {aid} is offered and has a choice parameter ({', '.join(self.actions[aid]['params'])}); "
                  f"this agent offers an action only by its id and target, so give it no choice parameter or keep it "
                  f"out of every runbook")

    def _owner_text(self) -> None:
        """G16, again on the agent side: owner prose that the loader would refuse is never shown to a model."""
        name = self.app["name"]
        _need(len(name) <= APP_NAME_MAX, f"app.name is {len(name)} characters; the limit is {APP_NAME_MAX}")
        fields = [("app.name", name), ("app.description", self.app.get("description") or "")]
        fields += [(f"actions.{aid}.description", a.get("description") or "") for aid, a in self.actions.items()]
        fields += [(f"readings.{rid}.label", r.get("label") or "") for rid, r in self.readings.items()]
        fields += [(f"services.{sid}.aka", w) for sid, s in self.services.items() for w in (s.get("aka") or [])]
        for where, text in fields:
            _need(isinstance(text, str), f"{where} is not text")
            why = owner_text_problem(text) if text else None
            _need(why is None, f"{where}: {why}")

    # ---- fetching -------------------------------------------------------------------------------------------
    @classmethod
    async def fetch(cls, ops: Any) -> "AppView":
        """The view the ops API holds now (`GET /v1/profile`). A route that cannot be read raises: there is no
        fallback to a legacy route and no default view."""
        return cls(await ops.profile())

    async def current(self, ops: Any) -> "AppView":
        """This view while the ops API's file has the same sha (`/v1/state`), else a fresh view."""
        state = await ops.state()
        sha = ((state or {}).get("profile") or {}).get("sha256")
        if sha == self.sha256:
            return self
        return await AppView.fetch(ops)

    async def reloaded(self, ops: Any) -> str | None:
        """The ops API's sha when it differs from this view's (the file was reloaded), else None. A state route that
        cannot be read answers None: the sha is compared again at the next step."""
        try:
            state = await ops.state()
        except Exception:
            return None
        sha = ((state or {}).get("profile") or {}).get("sha256")
        return sha if isinstance(sha, str) and sha and sha != self.sha256 else None

    # ---- services -------------------------------------------------------------------------------------------
    def has_health(self, service: str) -> bool:
        return bool((self.services.get(service) or {}).get("health"))

    def is_external(self, service: str) -> bool:
        s = self.services.get(service) or {}
        return bool(s.get("external")) or s.get("kind") == "external"

    def has_logs(self, service: str) -> bool:
        return (self.services.get(service) or {}).get("logs") in LOG_KINDS

    def members(self, service: str | None) -> list[str]:
        return list((self.services.get(service or "") or {}).get("members") or [])

    def depends_on(self, service: str | None) -> list[str]:
        return list((self.services.get(service or "") or {}).get("depends_on") or [])

    def all_depends_on(self, service: str | None) -> set[str]:
        """All services `service` depends on directly or through a chain of declared `depends_on`."""
        if not service:
            return set()
        deps: set[str] = set()
        stack = list(self.depends_on(service))
        while stack:
            cur = stack.pop()
            if cur == service or cur in deps:
                continue
            deps.add(cur)
            stack.extend(self.depends_on(cur))
        return deps

    def parents(self, member: str) -> list[str]:
        """The services that name `member` as one of their members."""
        return [sid for sid, s in self.services.items() if member in (s.get("members") or [])]

    def log_services(self) -> list[str]:
        return [sid for sid in self.services if self.has_logs(sid)]

    def health_services(self) -> list[str]:
        return [sid for sid in self.services if self.has_health(sid)]

    def incident_services(self, service: str | None) -> list[str]:
        """The services an incident on `service` reads: the service, its members and its dependencies."""
        if not service or service not in self.services:
            return []
        return list(dict.fromkeys([service] + self.members(service) + self.depends_on(service)))

    # ---- readings ---------------------------------------------------------------------------------------------
    def reading_service(self, name: str) -> str:
        """The service a reading is about: the declared one, else its id up to the first dot."""
        decl = self.readings.get(name) or {}
        return decl.get("service") or name.split(".", 1)[0]

    def reading_kind(self, name: str) -> str:
        """promql | probe | log_count | log_text | http_body for a declared reading; probe for a built-in `up` or
        `latency_s`; runtime for the other built-ins."""
        decl = self.readings.get(name)
        if decl:
            return str(decl.get("kind"))
        return "probe" if name.rsplit(".", 1)[-1] in PROBE_READINGS else "runtime"

    def reading_trust(self, name: str) -> str:
        decl = self.readings.get(name)
        if decl:
            kind_says = "UNTRUSTED" if decl.get("kind") in UNTRUSTED_KINDS else "TRUSTED"
            return "UNTRUSTED" if "UNTRUSTED" in (decl.get("trust"), kind_says) else "TRUSTED"
        return "TRUSTED"

    def builtins(self, service: str) -> list[str]:
        out = []
        if self.has_health(service):
            out += [f"{service}.{r}" for r in PROBE_READINGS]
        if service in self.services and not self.is_external(service):
            out += [f"{service}.{r}" for r in RUNTIME_READINGS]
        return out

    def readable_of(self, service: str) -> list[str]:
        """The readings of one service: its declared ones in file order, then its built-ins."""
        declared = [rid for rid in self.readings if self.reading_service(rid) == service]
        return list(dict.fromkeys(declared + self.builtins(service)))

    def readable(self) -> list[str]:
        """Every reading name the ops API answers for this view: the impact readings first, then each service's
        readings in file order, then any other declared reading. No name twice."""
        names = [ln["reading"] for ln in self.impact_lines]
        for sid in self.services:
            names += self.readable_of(sid)
        names += list(self.readings)
        return list(dict.fromkeys(names))

    def liveness_reading(self, service: str, resolved: dict | None) -> str | None:
        """The reading that says a service is alive: for a service with members, the member its driver resolves to
        now stands in for it. `<t>.up` with a health URL, else `<t>.running`; None when no such reading exists (an
        external service with no health URL, or a service with members when no member is known)."""
        t = service
        if self.members(service):
            member = (resolved or {}).get(service)
            if member not in self.members(service):
                return None
            t = member
        if self.has_health(t):
            return f"{t}.up"
        if t in self.services and not self.is_external(t):
            return f"{t}.running"
        return None

    # ---- actions and keys --------------------------------------------------------------------------------------
    def _listed(self) -> set[str]:
        return {e[0] for entries in self.runbooks.values() for e in entries}

    def _offered_keys(self) -> list[str]:
        listed = self._listed()
        out: list[str] = []
        for aid, a in self.actions.items():
            if a.get("verb") == "page" or a.get("offered") is False:
                continue
            generated = self.runbook_fallback == "generated" and bool(a["targets"]) and a.get("verb") in self.verb_order
            if aid not in listed and not generated:
                continue
            targets = list(dict.fromkeys(a["targets"]))
            out.extend(f"{aid}:{t}" for t in targets) if len(targets) >= 2 else out.append(aid)
        return out

    def offered_keys(self) -> list[str]:
        """The keys the agent may name to fix something, in file order (the loader's `offered_keys_of` rule)."""
        return list(self._offered)

    def offered(self, action_id: str) -> bool:
        return any(k == action_id or k.startswith(action_id + ":") for k in self._offered)

    def multi(self, action_id: str) -> bool:
        return len(dict.fromkeys(self.actions[action_id]["targets"])) >= 2

    def key_of(self, action_id: str, params: dict | None) -> str:
        """`<id>` for an action with at most one target, `<id>:<target>` for one with two or more."""
        params = params or {}
        if action_id in self.actions and self.multi(action_id) and "service" in params:
            return f"{action_id}:{params['service']}"
        return action_id

    def parse_key(self, key: str) -> tuple[str, dict]:
        """(action id, params) of an offered key; params are {} or {"service": target}. A key the view does not
        offer (an unknown id or target, a target on a one-target action, any other shape) raises ViewError."""
        if not isinstance(key, str) or key not in self._offered:
            raise ViewError(f"{key!r} is not a fix this app offers")
        aid, _, target = key.partition(":")
        return aid, ({"service": target} if target else {})

    def target_of(self, action_id: str, params: dict | None) -> str | None:
        """The one service a run of the action acts on: the `service` param, or the action's only target."""
        targets = self.actions[action_id]["targets"]
        if (params or {}).get("service"):
            return params["service"]
        return targets[0] if len(targets) == 1 else None

    def targets_of_key(self, key: str) -> tuple[str, str | None]:
        aid, params = self.parse_key(key)
        return aid, self.target_of(aid, params)

    def words(self, action_id: str, params: dict | None = None) -> str:
        """An action in plain words, from its verb (code-written; never the owner's description)."""
        a = self.actions.get(action_id)
        if a is None:
            return action_id
        target = self.target_of(action_id, params) or ", ".join(a["targets"]) or action_id
        return VERB_WORDS[a["verb"]].format(target=target, id=action_id)

    def when_words(self, action_id: str, target: str | None = None) -> str:
        """The action's own `when` lines in words, `{service}` filled with the target."""
        lines = [f"{self._fill(c['reading'], target)} {c['op']} {c['value']}"
                 for c in self.actions[action_id].get("when") or []]
        return "; ".join(lines) if lines else "its runbook lists it"

    @staticmethod
    def _fill(reading: str, target: str | None) -> str:
        return reading.replace(TEMPLATE, target) if target and TEMPLATE in reading else reading

    def check_readings(self, key: str) -> list[str]:
        """The readings an offered fix's own `when` and `already` lines read, `{service}` filled with its target. It
        takes an offered key (`<action id>`, or `<action id>:<target>` for an action with two or more targets); the
        bare id of an action with two or more targets is no key, and raises ViewError naming its keys."""
        if key not in self._offered:
            aid = str(key).partition(":")[0]
            keys = [k for k in self._offered if k.startswith(aid + ":")]
            if keys and aid == key:
                raise ViewError(f"{key!r} has {len(keys)} targets, so it is no key: name one of {', '.join(keys)}")
            raise ViewError(f"{key!r} is not a fix this app offers")
        aid, params = self.parse_key(key)
        a = self.actions[aid]
        target = self.target_of(aid, params)
        lines = list(a.get("when") or []) + ([a["already"]] if a.get("already") else [])
        return list(dict.fromkeys(self._fill(c["reading"], target) for c in lines))

    # ---- runbooks ---------------------------------------------------------------------------------------------
    def runbook_entries(self, alert: str, service: str | None, phase: str | None = None) -> list[tuple[str, str]]:
        """(action id, any|firing|resolved) for an alert on a service: the alert's own runbook as listed, else (with
        `runbook_fallback: generated`) every action that targets the service in verb order, file order inside a verb,
        all `any`; else []. No service (in an app with more than one) or an undeclared one is page only. `phase`
        keeps that phase's entries and the `any` ones."""
        if service is None and len(self.services) == 1:
            service = next(iter(self.services))
        if service is None or service not in self.services:
            return []
        if alert in self.runbooks:
            entries = [(e[0], e[1]) for e in self.runbooks[alert]]
        elif self.runbook_fallback == "none":
            return []
        else:
            rank = {v: i for i, v in enumerate(self.verb_order)}
            mine = sorted((rank[a["verb"]], i, aid) for i, (aid, a) in enumerate(self.actions.items())
                          if service in a["targets"] and a.get("verb") in rank)
            entries = [(aid, "any") for _, _, aid in mine]
        return [e for e in entries if phase is None or e[1] in ("any", phase)]

    def holding_pairs(self) -> list[tuple[str, str]]:
        """(A, U): an action whose undo U some runbook lists as a `resolved` entry. When A ran and verified, the
        incident holds until that alert resolves and U runs."""
        on_resolve = {e[0] for entries in self.runbooks.values() for e in entries if e[1] == "resolved"}
        return [(aid, a["undo"]) for aid, a in self.actions.items() if a.get("undo") and a["undo"] in on_resolve]

    def resolved_by(self, undo: str) -> list[str]:
        """The alerts whose runbook lists `undo` as a `resolved` entry."""
        return [alert for alert, entries in self.runbooks.items() if any(e[0] == undo and e[1] == "resolved"
                                                                          for e in entries)]


def alert_service(alert: dict) -> str | None:
    """The service an alert is about: its top-level `service`, else its `service` label."""
    svc = alert.get("service") or (alert.get("labels") or {}).get("service")
    return str(svc) if svc else None

