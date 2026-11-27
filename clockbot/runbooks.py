"""Runbooks: one YAML file per alert, kept in the repo under version control.

They are trusted configuration. A document that arrives from outside, even one shaped like a
runbook, is intake material and never loaded here. The ops API uses `allows()` as a gate: a
service-changing op runs only if the runbook of an alert that is firing (or just resolved)
lists it.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

import yaml

DEFAULT_DIR = Path(__file__).resolve().parent.parent / "runbooks"


@dataclass(frozen=True)
class AllowedOp:
    op: str
    params: dict = field(default_factory=dict)  # exact values required; empty means any valid params
    when: str = ""

    def matches(self, op: str, params: dict) -> bool:
        return self.op == op and all(params.get(k) == v for k, v in self.params.items())


@dataclass(frozen=True)
class Runbook:
    alert: str
    service: str
    summary: str
    ops: tuple[AllowedOp, ...]
    recovery: dict
    steps: str
    on_resolve: tuple[AllowedOp, ...] = ()

    def allows(self, op: str, params: dict, resolved: bool = False) -> bool:
        pool = self.on_resolve if resolved else self.ops
        return any(a.matches(op, params) for a in pool)


def _ops(raw) -> tuple[AllowedOp, ...]:
    out = []
    for item in raw or []:
        raw_params = item.get("params") or {}
        if any(isinstance(v, bool) for v in raw_params.values()):
            # YAML reads a bare on/off as a boolean; a runbook must quote them.
            raise ValueError(f"runbook op {item.get('op')}: quote on/off values")
        params = {k: str(v) for k, v in raw_params.items()}
        out.append(AllowedOp(op=str(item["op"]), params=params, when=str(item.get("when", ""))))
    return tuple(out)


def load_runbooks(directory: Path | str | None = None) -> dict[str, Runbook]:
    d = Path(directory) if directory else DEFAULT_DIR
    books: dict[str, Runbook] = {}
    for p in sorted(d.glob("*.yaml")):
        raw = yaml.safe_load(p.read_text(encoding="utf-8"))
        rb = Runbook(
            alert=str(raw["alert"]),
            service=str(raw["service"]),
            summary=str(raw.get("summary", "")),
            ops=_ops(raw.get("ops")),
            on_resolve=_ops(raw.get("on_resolve")),
            recovery=dict(raw.get("recovery") or {}),
            steps=str(raw.get("steps", "")),
        )
        if rb.alert in books:
            raise ValueError(f"two runbooks for alert {rb.alert}")
        books[rb.alert] = rb
    return books
