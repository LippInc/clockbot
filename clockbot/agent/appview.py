"""STUB of lane A1's app view (A1 owns this file; the lead drops this stub at merge and A1's file wins).

Only what lane B's code and lane TB's tests call, with the signatures the lead fixed (launch answer 2): the
constructor `AppView(view_dict)`, the async classmethod `AppView.fetch(ops)`, and `sha256`, `offered_keys()`,
`key_of`, `parse_key`, `words`, `readable()`, `check_readings(key)`; plus the G1 fields B's renderer reads as
attributes: `app`, `services`, `actions`, `readings`, `runbooks`, `runbook_fallback`, `impact_lines`,
`verb_order`.
"""
from __future__ import annotations

from typing import Any

_RUNTIME = ("running", "starts_10m", "oom", "memory_ratio", "last_change_at", "clockbot_restarts_1h")
_HEALTH = ("up", "latency_s")


class AppView:
    def __init__(self, view: dict):
        self._v = view
        self.sha256: str = view["sha256"]
        self.app: dict = view["app"]
        self.services: dict = view["services"]
        self.actions: dict = view["actions"]
        self.readings: dict = view.get("readings") or {}
        self.runbooks: dict = view.get("runbooks") or {}
        self.runbook_fallback: str = view.get("runbook_fallback", "generated")
        self.impact_lines: list = list(view.get("impact") or [])
        self.verb_order: list = list(view.get("verb_order") or [])

    @classmethod
    async def fetch(cls, ops: Any) -> "AppView":
        return cls(await ops.profile())

    # ---- keys --------------------------------------------------------------------------------------------
    def offered_keys(self) -> list[str]:
        listed = {e[0] for entries in self.runbooks.values() for e in entries}
        out: list[str] = []
        for aid, a in self.actions.items():
            if a.get("verb") == "page" or a.get("offered") is False:
                continue
            generated = (self.runbook_fallback == "generated" and bool(a.get("targets"))
                         and a.get("verb") in self.verb_order)
            if aid not in listed and not generated:
                continue
            targets = list(dict.fromkeys(a.get("targets") or []))
            if len(targets) >= 2:
                out += [f"{aid}:{t}" for t in targets]
            else:
                out.append(aid)
        return out

    def key_of(self, action: str, params: dict) -> str:
        svc = (params or {}).get("service")
        key = f"{action}:{svc}" if svc and len(self.actions.get(action, {}).get("targets") or []) >= 2 else action
        self.parse_key(key)
        return key

    def parse_key(self, key: str) -> tuple[str, dict]:
        if key not in self.offered_keys():
            raise ValueError(f"{key!r} is not a key this app offers")
        aid, _, target = key.partition(":")
        return aid, ({"service": target} if target else {})

    def words(self, action: str, params: dict) -> str:
        a = self.actions[action]
        target = (params or {}).get("service") or (a.get("targets") or [action])[0]
        verb = a.get("verb")
        if verb == "rollback":
            return f"roll {target} back to its previous release"
        if verb == "restart":
            return f"restart {target}"
        if verb == "compress_logs":
            return f"compress the rotated logs of {target}"
        if verb == "set_switch":
            return f"set the switch {action}"
        if verb == "scale":
            return f"scale {target}"
        return f"run {action}"

    def check_readings(self, key: str) -> list[str]:
        aid, params = self.parse_key(key)
        svc = params.get("service")
        out = [c["reading"].replace("{service}", svc) if svc else c["reading"]
               for c in self.actions[aid].get("when") or []]
        return list(dict.fromkeys(out))

    # ---- readings ----------------------------------------------------------------------------------------
    def readable(self) -> list[str]:
        out = [c["reading"] for c in self.impact_lines]
        for sid, s in self.services.items():
            out += [rid for rid, r in self.readings.items() if r.get("service") == sid]
            if s.get("health"):
                out += [f"{sid}.{n}" for n in _HEALTH]
            if not s.get("external"):
                out += [f"{sid}.{n}" for n in _RUNTIME]
        out += list(self.readings)
        return list(dict.fromkeys(out))
