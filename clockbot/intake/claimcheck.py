"""Check a claimed incident against live, trusted telemetry before anyone is woken.

An intake item that claims one of our services is broken gets that service's trusted readings first:
Prometheus, the health probes, the platform's own state, and the alerts our rules fire. Each reading
carries its value and threshold, like the verifier's. One failing reading makes the service RED. A
service is UNKNOWN when one of its key readings (`KEY`) could not be taken or came back empty, never
healthy; so is a service with no readings at all. Any other reading with no data is listed as not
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
OPS = {"<": operator.lt, "<=": operator.le, ">": operator.gt, ">=": operator.ge, "==": operator.eq}

SERVICE_WORDS = {"shop": "the shop", "payments": "payments", "platform": "the platform (router)",
                 "clockbot": "Clockbot's own services (ops API and monitoring)"}


@dataclass(frozen=True)
class Spec:
    name: str
    op: str
    threshold: float
    source: str
    words: str


# The readings per service. Thresholds are the alert and recovery lines the runbooks already use.
SPECS: dict[str, tuple[Spec, ...]] = {
    "shop": (Spec("client_success_ratio", ">=", 0.99, "prometheus", "customer requests that succeed"),
             Spec("client_checkout_p95_s", "<", 1.0, "prometheus", "customer checkout p95 in seconds"),
             Spec("error_ratio_5xx", "<", 0.05, "prometheus", "5xx share on the active version"),
             Spec("active_liveness", "==", 1, "probe", "active shop liveness probe"),
             Spec("shop_alerts", "==", 0, "alertmanager", "shop alerts firing")),
    "payments": (Spec("payments_up", ">=", 1, "prometheus", "payments seen up by monitoring"),
                 Spec("payments_probe", "==", 1, "probe", "payments health probe"),
                 Spec("payments_p95_s", "<", 1.0, "prometheus", "shop calls to payments p95 in seconds"),
                 Spec("payments_alerts", "==", 0, "alertmanager", "payments alerts firing")),
    "platform": (Spec("platform_active", "==", 1, "platform", "router names an active version"),
                 Spec("platform_probe", "==", 1, "probe", "platform health probe")),
    "clockbot": (Spec("ops_api", "==", 1, "ops API", "ops API answers"),
                 Spec("monitoring", "==", 1, "prometheus", "monitoring answers with data")),
}
ALERT_SERVICE = {"shop_alerts": "shop", "payments_alerts": "payments"}

# The readings a verdict cannot do without: what customers see and whether the service answers at all. Without
# one of these the service is UNKNOWN. The rest (latencies, alert counts) count when they have data and fail,
# and are listed as not checked when they have none.
KEY: dict[str, frozenset[str]] = {
    "shop": frozenset({"client_success_ratio", "active_liveness"}),
    "payments": frozenset({"payments_up", "payments_probe"}),
    "platform": frozenset({"platform_active", "platform_probe"}),
    "clockbot": frozenset({"ops_api", "monitoring"}),
}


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

    @property
    def verdict(self) -> str:
        if not self.readings:  # all([]) is True: no readings can never mean healthy
            return UNKNOWN
        if any(r.state == FAIL for r in self.readings):
            return RED
        have = {r.name for r in self.readings if r.state == PASS}
        if not KEY.get(self.service) or not KEY[self.service] <= have:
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


async def check_service(ops, service: str, alert_services: dict[str, str] | None = None) -> ServiceCheck:
    specs = SPECS.get(service, ())
    if alert_services is None:
        try:
            from ..runbooks import load_runbooks
            alert_services = {n: rb.service for n, rb in load_runbooks().items()}
        except Exception:
            alert_services = {}
    try:
        active = ((await ops.flags()).get("active") or {}).get("color")
        flags_error = ""
    except SourceDown as exc:
        active, flags_error = None, exc.detail
    reads = await asyncio.gather(*(_read(ops, s, active, flags_error, alert_services) for s in specs),
                                 return_exceptions=True)
    out = []
    for spec, got in zip(specs, reads):
        if isinstance(got, BaseException):
            value, err = None, f"{type(got).__name__}"
        else:
            value, err = got
        if value is None:
            out.append(Reading(spec.name, spec.op, spec.threshold, spec.source, spec.words, None, NODATA, err or "no data"))
        else:
            state = PASS if OPS[spec.op](value, spec.threshold) else FAIL
            out.append(Reading(spec.name, spec.op, spec.threshold, spec.source, spec.words, value, state))
    return ServiceCheck(service, out)


async def check_services(ops, services: list[str], alert_services: dict[str, str] | None = None) -> list[ServiceCheck]:
    return list(await asyncio.gather(*(check_service(ops, s, alert_services) for s in services)))


async def _read(ops, spec: Spec, active: str | None, flags_error: str, alert_services: dict[str, str]):
    """(value, error). A failed or empty read is (None, why), never a number."""
    color = active if active in ("blue", "green") else None
    try:
        if spec.name in ("client_success_ratio", "client_checkout_p95_s", "payments_up"):
            return _number((await ops.metric(spec.name)).get("value")), ""
        if spec.name in ("error_ratio_5xx", "payments_p95_s"):
            if not color:
                return None, f"active version unknown ({flags_error or 'no answer'})"
            return _number((await ops.metric(spec.name, color)).get("value")), ""
        if spec.name == "active_liveness":
            if not color:
                return None, f"active version unknown ({flags_error or 'no answer'})"
            return (1.0 if (await ops.probe(f"shop-{color}")).get("ok") is True else 0.0), ""
        if spec.name in ("payments_probe", "platform_probe"):
            target = spec.name.split("_")[0]
            return (1.0 if (await ops.probe(target)).get("ok") is True else 0.0), ""
        if spec.name == "platform_active":
            if flags_error:
                return None, flags_error
            return (1.0 if color else 0.0), ""
        if spec.name in ALERT_SERVICE:
            live = await ops.alerts()
            want = ALERT_SERVICE[spec.name]
            firing = [a for a in live.get("firing", []) if alert_services.get(str(a.get("alertname"))) == want]
            return float(len(firing)), ""
        if spec.name == "ops_api":
            try:
                await ops.state()
                return 1.0, ""
            except SourceDown as exc:
                return 0.0, exc.detail  # it was asked and did not answer: that is the reading
        if spec.name == "monitoring":
            v = _number((await ops.metric("client_success_ratio")).get("value"))
            return (1.0 if v is not None else None), "" if v is not None else "monitoring gave no data"
    except SourceDown as exc:
        return None, exc.detail
    return None, "no such reading"
