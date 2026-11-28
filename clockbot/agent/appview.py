"""STUB appview (A1 owns it; drop at merge). The read-only picture of the setup file, from `GET /v1/profile`.

This is lane C's stand-in so its code imports and its tests run before A1's file lands: the constructor takes the
dict `clockbot.opsapi.agentview.profile_view` returns, and the methods carry the signatures of the map's section 3.
Lane C reads these names only: `app`, `services`, `actions`, `runbooks`, `readings`, `impact_lines`, `words`,
`holding_pairs`, `liveness_reading`, `readable`, `check_readings`, `runbook_entries`.
"""
from __future__ import annotations

from typing import Any

BUILTIN_ALWAYS = ("running", "starts_10m", "oom", "memory_ratio", "last_change_at", "clockbot_restarts_1h")


class AppView:
    def __init__(self, view: dict):
        self.sha256 = view.get("sha256", "")
        self.app = dict(view.get("app") or {})
        self.services = dict(view.get("services") or {})
        self.actions = dict(view.get("actions") or {})
        self.runbooks = dict(view.get("runbooks") or {})
        self.runbook_fallback = view.get("runbook_fallback", "generated")
        self.impact_lines = [dict(x) for x in view.get("impact") or []]
        self.recovery = dict(view.get("recovery") or {})
        self.readings = dict(view.get("readings") or {})
        self.verb_order = list(view.get("verb_order") or [])

    @classmethod
    async def fetch(cls, ops) -> "AppView":
        return cls(await ops.profile())

    async def current(self, ops) -> "AppView":
        state = await ops.state()
        sha = ((state or {}).get("profile") or {}).get("sha256")
        return self if sha == self.sha256 else await AppView.fetch(ops)

    # ---- keys ---------------------------------------------------------------------------------------------
    def key_of(self, action: str, params: dict) -> str:
        svc = (params or {}).get("service")
        return f"{action}:{svc}" if svc else action

    def parse_key(self, key: str) -> tuple[str, dict]:
        action, sep, target = str(key).partition(":")
        a = self.actions.get(action)
        if a is None or (sep and (not target or target not in a["targets"] or len(a["targets"]) < 2)):
            raise ValueError(f"unknown key {key!r}")
        if not sep and len(a["targets"]) > 1:
            raise ValueError(f"unknown key {key!r}")
        return action, ({"service": target} if sep else {})

    def offered_keys(self) -> list[str]:
        out = []
        for aid, a in self.actions.items():
            if a.get("offered") is False:
                continue
            out += [f"{aid}:{t}" for t in a["targets"]] if len(a["targets"]) > 1 else [aid]
        return out

    # ---- readings -----------------------------------------------------------------------------------------
    def readable(self) -> list[str]:
        names: list[str] = [x["reading"] for x in self.impact_lines]
        for sid, s in self.services.items():
            if s.get("health"):
                names += [f"{sid}.up", f"{sid}.latency_s"]
            if not s.get("external"):
                names += [f"{sid}.{n}" for n in BUILTIN_ALWAYS]
            names += [r for r, d in self.readings.items() if d.get("service") == sid or r.startswith(sid + ".")]
        names += list(self.readings)
        return list(dict.fromkeys(names))

    def liveness_reading(self, service: str, resolved: dict | None) -> str | None:
        target = (resolved or {}).get(service) or service
        s = self.services.get(target)
        if s is None:
            return None
        if s.get("health"):
            return f"{target}.up"
        return None if s.get("external") else f"{target}.running"

    def check_readings(self, action: str) -> list[str]:
        a = self.actions.get(action) or {}
        names = [c["reading"] for c in a.get("when") or []]
        if a.get("already"):
            names.append(a["already"]["reading"])
        return list(dict.fromkeys(names))

    def runbook_entries(self, alert: str, service: str | None, phase: str | None = None) -> list[tuple[str, str]]:
        if service is None and len(self.services) == 1:
            service = next(iter(self.services))
        if service is None or service not in self.services:
            return []
        if alert in self.runbooks:
            out = [(a, p) for a, p in self.runbooks[alert]]
        elif self.runbook_fallback == "none":
            out = []
        else:
            rank = {v: i for i, v in enumerate(self.verb_order)}
            mine = sorted((rank[a["verb"]], i, aid) for i, (aid, a) in enumerate(self.actions.items())
                          if service in a["targets"] and a["verb"] in rank)
            out = [(aid, "any") for _, _, aid in mine]
        return [(a, p) for a, p in out if phase is None or p in ("any", phase)]

    def holding_pairs(self) -> list[tuple[str, str]]:
        resolved = {a for entries in self.runbooks.values() for a, p in entries if p == "resolved"}
        return [(aid, a["undo"]) for aid, a in self.actions.items() if a.get("undo") in resolved]

    # ---- words --------------------------------------------------------------------------------------------
    def words(self, action: str, params: dict | None = None) -> str:
        params = params or {}
        a: Any = self.actions.get(action)
        if a is None:
            return action
        target = params.get("service") or (a["targets"][0] if a["targets"] else "")
        verb = a["verb"]
        if verb == "rollback":
            return f"roll {target} back to its previous release"
        if verb == "restart":
            return f"restart {target}"
        if verb == "compress_logs":
            return f"compress the rotated logs of {target}"
        if verb == "set_switch":
            return f"switch {action} on"
        if verb == "scale":
            return f"scale {target}"
        return f"run {action}"

