"""Check a claimed incident against live, trusted telemetry before anyone is woken.

An intake item that claims one of our services is broken gets that service's trusted readings first:
its liveness reading, and the alerts firing for it. A claim about the app as a whole gets the setup file's
impact lines. Each reading carries its value and threshold, like the verifier's. Which readings exist for
a service comes from the app view (the setup file), never from a table here. One failing reading makes the service RED. A
service is UNKNOWN when one of its key readings could not be taken or came back empty, never
healthy; so is a service with no readings at all (one the app does not declare). Any other reading with no data is listed as not
checked and does not change the verdict. Reads only: nothing here changes anything.
"""
from __future__ import annotations

import asyncio
import math
import operator
from dataclasses import dataclass, field
from typing import Any

from ..agent.opsclient import SourceDown

RED, HEALTHY, UNKNOWN = "RED", "HEALTHY", "UNKNOWN"
PASS, FAIL, NODATA = "pass", "fail", "unknown"
STATE_WORDS = {PASS: "ok", FAIL: "failing", NODATA: "no data"}
OPS = {"<": operator.lt, "<=": operator.le, ">": operator.gt, ">=": operator.ge, "==": operator.eq, "!=": operator.ne}

# What a person is told for a service. The app's services are shown by their id; Clockbot's own has words.
SERVICE_WORDS = {"clockbot": "Clockbot's own services (ops API and monitoring)"}
APP_IMPACT = "an impact line of the app"


@dataclass(frozen=True)
class Spec:
    name: str
    op: str
    threshold: float
    source: str
    words: str
    named: bool = True   # a reading the ops API answers by name; False: asked another way (alerts, the ops API itself)


# Clockbot's own two readings: the ops API answers, and monitoring (the alert list) answers.
CLOCKBOT_SPECS = (Spec("ops_api", "==", 1, "ops API", "ops API answers", False),
                  Spec("monitoring", "==", 1, "alerts", "monitoring answers", False))


def specs_for(service: str, view, resolved: dict | None = None) -> tuple[tuple[Spec, ...], frozenset[str]]:
    """(the readings to take, the key ones) for one claimed service, from the view. A service the app does not
    declare has none: nothing is asked and the answer is UNKNOWN."""
    if service == "clockbot":
        return CLOCKBOT_SPECS, frozenset(s.name for s in CLOCKBOT_SPECS)
    if view is None:
        return (), frozenset()
    services = getattr(view, "services", None) or {}
    if service in services:
        specs, key = [], set()
        live = view.liveness_reading(service, resolved or {})
        if live:
            kind = "health probe" if live.endswith(".up") else "runtime"
            specs.append(Spec(live, "==", 1, kind, f"{service} is alive" if kind == "runtime" else f"{service} answers its health check"))
            key.add(live)
        if service == str((getattr(view, "app", None) or {}).get("name") or ""):   # the app and a service share a name
            lines = getattr(view, "impact_lines", None) or []
            specs += [Spec(x["reading"], x["op"], x["value"], "readings", f"impact line {x['reading']}") for x in lines]
            key |= {x["reading"] for x in lines}
        specs.append(Spec(f"{service} alerts", "==", 0, "alerts", f"alerts firing for {service}", False))
        return tuple(specs), frozenset(key)
    app_name = str((getattr(view, "app", None) or {}).get("name") or "")
    if app_name and service == app_name:
        lines = getattr(view, "impact_lines", None) or []
        specs = tuple(Spec(x["reading"], x["op"], x["value"], "readings", f"impact line {x['reading']}") for x in lines)
        return specs + (Spec("app alerts", "==", 0, "alerts", "alerts firing for the app", False),),             frozenset(s.name for s in specs)
    return (), frozenset()


@dataclass
class Reading:
    name: str
    op: str
    threshold: float
    source: str
    words: str
    value: float | None
    state: str
    error: str = ""

    def line(self) -> str:
        return reading_line(self.as_dict())

    def as_dict(self) -> dict:
        return {"name": self.name, "op": self.op, "threshold": self.threshold, "source": self.source,
                "words": self.words, "value": self.value, "state": self.state, "error": self.error}


@dataclass
class ServiceCheck:
    service: str
    readings: list[Reading] = field(default_factory=list)
    key: frozenset = frozenset()   # the readings a verdict cannot do without (liveness, or the impact lines)

    @property
    def verdict(self) -> str:
        if not self.readings:  # all([]) is True: no readings can never mean healthy
            return UNKNOWN
        if any(r.state == FAIL for r in self.readings):
            return RED
        have = {r.name for r in self.readings if r.state == PASS}
        if not self.key or not self.key <= have:
            return UNKNOWN  # a key reading is missing: monitoring cannot tell
        return HEALTHY

    @property
    def label(self) -> str:
        """How strong the verdict is: the kinds of trusted source behind it (two slices of one count once)."""
        want = {RED: FAIL, HEALTHY: PASS}.get(self.verdict)
        kinds = {r.source for r in self.readings if r.state == want}
        return "CONFIRMED" if len(kinds) >= 2 else "ONE SOURCE" if kinds else "UNVERIFIED"

    def as_dict(self) -> dict:
        return {"service": self.service, "verdict": self.verdict, "label": self.label,
                "readings": [r.as_dict() for r in self.readings]}


def reading_line(d: dict) -> str:
    """One reading in words, with its value and threshold: 'customer requests that succeed: 0.41 (needs >= 0.99),
    failing, prometheus'. Built only from our own words and numbers."""
    v = d.get("value")
    shown = "no data" if not isinstance(v, (int, float)) else f"{v:.4g}"
    return (f"{d.get('words')}: {shown} (needs {d.get('op')} {float(d.get('threshold', 0)):g}), "
            f"{STATE_WORDS.get(d.get('state'), 'no data')}, {d.get('source')}")


def _number(v: Any) -> float | None:
    if isinstance(v, bool) or not isinstance(v, (int, float)) or math.isnan(v) or math.isinf(v):
        return None
    return float(v)


def overall(checks: list[ServiceCheck]) -> str:
    verdicts = [c.verdict for c in checks]
    if not verdicts:
        return UNKNOWN
    if RED in verdicts:
        return RED
    if UNKNOWN in verdicts:
        return UNKNOWN
    return HEALTHY


async def check_service(ops, service: str, view=None) -> ServiceCheck:
    """The claimed service's trusted readings, taken from the view's own list. Reads only."""
    resolved: dict = {}
    members = ((getattr(view, "services", None) or {}).get(service) or {}).get("members") if view is not None else None
    if members:   # the member the service's driver resolves to now stands in for it (never a guessed name)
        try:
            for row in (await ops.services()).get("services") or []:
                if isinstance(row, dict) and row.get("service") == service and row.get("resolved"):
                    resolved[service] = row["resolved"]
        except SourceDown:
            pass
    specs, key = specs_for(service, view, resolved)
    names = [x.name for x in specs if x.named]
    answers: dict = {}
    names_error = ""
    if names:
        try:
            if not hasattr(ops, "readings"):
                raise SourceDown("readings", "this ops client has no readings route")
            answers = await ops.readings(names)
        except SourceDown as exc:
            names_error = exc.detail
    out = []
    for spec in specs:
        if spec.name in names:
            ans = answers.get(spec.name) if isinstance(answers, dict) else None
            value = _number(ans.get("value")) if isinstance(ans, dict) and ans.get("state") == "ok" else None
            err = names_error or ("" if value is not None else str((ans or {}).get("why") or "no data"))
            source = str((ans or {}).get("source") or spec.source)
        else:
            value, err = await _read_other(ops, spec, service, view)
            source = spec.source
        if value is None:
            out.append(Reading(spec.name, spec.op, spec.threshold, source, spec.words, None, NODATA, err or "no data"))
        else:
            state = PASS if OPS[spec.op](value, spec.threshold) else FAIL
            out.append(Reading(spec.name, spec.op, spec.threshold, source, spec.words, value, state))
    return ServiceCheck(service, out, key)


async def check_services(ops, services: list[str], view=None) -> list[ServiceCheck]:
    return list(await asyncio.gather(*(check_service(ops, s, view) for s in services)))


async def _read_other(ops, spec: Spec, service: str, view):
    """(value, error) for a reading that is not a named reading: Clockbot's own two, and the alerts firing."""
    try:
        if spec.name == "ops_api":
            try:
                await ops.state()
                return 1.0, ""
            except SourceDown as exc:
                return 0.0, exc.detail  # it was asked and did not answer: that is the reading
        live = await ops.alerts()
        if spec.name == "monitoring":
            return 1.0, ""
        firing = [a for a in live.get("firing", []) if isinstance(a, dict)]
        if spec.name != "app alerts":
            firing = [a for a in firing if a.get("service") == service]   # the alert's own `service` field
        return float(len(firing)), ""
    except SourceDown as exc:
        return None, exc.detail
