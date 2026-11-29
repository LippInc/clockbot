"""Preconditions for every mutating op, computed by the ops API from trusted telemetry only.

Whatever the agent cited, an op runs only when every check here is "met". Each check has
three results: met, not_met, not_checked. A source that failed or returned no data gives
not_checked, which blocks the op like not_met but is reported differently (the report must
never say "ruled out" when the truth is "could not look").
"""
from __future__ import annotations

import asyncio
from dataclasses import asdict, dataclass
from datetime import datetime

from . import config
from .oplog import AlertBook, OpsLog
from .telemetry import SourceError, Telemetry, rotated_files

MET, NOT_MET, NOT_CHECKED = "met", "not_met", "not_checked"


@dataclass
class Check:
    name: str
    state: str
    detail: str
    value: object = None
    threshold: object = None
    source: str = ""

    def as_dict(self) -> dict:
        return asdict(self)


def all_met(checks: list[Check]) -> bool:
    # all([]) is True; an op with no checks must never run.
    return bool(checks) and all(c.state == MET for c in checks)


def _ts(iso: str | None) -> float | None:
    if not iso:
        return None
    try:
        return datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


async def _q(tel: Telemetry, name: str, color: str | None) -> tuple[float | None, str | None]:
    try:
        return await tel.query(name, color), None
    except SourceError as exc:
        return None, str(exc)


def runbook_gate(op: str, params: dict, alerts: AlertBook, runbooks: dict) -> Check:
    firing = alerts.firing()
    resolved = alerts.recently_resolved(config.ALERT_RECENT_S)
    allowed_by = sorted({a["alertname"] for a in firing
                         if a["alertname"] in runbooks and runbooks[a["alertname"]].allows(op, params)}
                        | {a["alertname"] for a in resolved
                           if a["alertname"] in runbooks and runbooks[a["alertname"]].allows(op, params, resolved=True)})
    seen = sorted({a["alertname"] for a in firing} | {a["alertname"] + " (resolved)" for a in resolved})
    if allowed_by:
        return Check("runbook_allows", MET, f"listed in the runbook of {', '.join(allowed_by)}", allowed_by,
                     source="alertmanager+runbooks")
    if not seen:
        return Check("runbook_allows", NOT_MET, "no alert is firing or recently resolved", [], source="alertmanager")
    return Check("runbook_allows", NOT_MET, f"not in the runbook of {', '.join(seen)}", seen,
                 source="alertmanager+runbooks")


def budget_check(op: str, params: dict, log: OpsLog, budgets: dict) -> list[Check]:
    limit, window = budgets[op]
    service = params.get("service") if op == "restart_service" else None
    used = log.attempts(op, window, service)
    who = f" on {service}" if service else ""
    checks = [Check("budget", MET if used < limit else NOT_MET,
                    f"{used} of {limit} {op}{who} in the last {window // 60} min", used, limit, "ops job log")]
    if op != "page":
        today = log.mutations_today()
        checks.append(Check("day_cap", MET if today < config.DAY_MUTATION_CAP else NOT_MET,
                            f"{today} of {config.DAY_MUTATION_CAP} changes in 24 h", today,
                            config.DAY_MUTATION_CAP, "ops job log"))
    return checks


async def switch_back(tel: Telemetry, alerts: AlertBook, params: dict) -> tuple[list[Check], dict]:
    checks: list[Check] = []
    plan: dict = {}
    try:
        ledger = await tel.ledger()
        active = await tel.active()
    except SourceError as exc:
        return [Check("deploy_in_window", NOT_CHECKED, f"deploy ledger unreadable ({exc})", source="platform")], plan
    deploys = [e for e in ledger if e.get("kind") == "deploy"]
    if not deploys:
        return [Check("deploy_in_window", NOT_MET, "no deploy in the ledger", None, source="platform ledger")], plan
    d = deploys[-1]
    onsets = [_ts(a.get("starts_at")) for a in alerts.firing() if a["labels"].get("service") == "shop"]
    onsets = [o for o in onsets if o is not None]
    onset = min(onsets) if onsets else tel.clock()
    age = onset - float(d.get("ts", 0))
    in_window = -30 <= age <= config.DEPLOY_WINDOW_S
    checks.append(Check("deploy_in_window", MET if in_window else NOT_MET,
                        f"deploy {d.get('id')} ({d.get('from_version')} to {d.get('to_version')}) "
                        f"{age:.0f} s before the alert began", round(age, 1), config.DEPLOY_WINDOW_S,
                        "platform ledger"))
    still = active.get("color") == d.get("to_color")
    checks.append(Check("deploy_still_active", MET if still else NOT_MET,
                        f"active color is {active.get('color')}, the deploy went to {d.get('to_color')}",
                        active.get("color"), d.get("to_color"), "platform"))
    ratio, err = await _q(tel, "error_ratio_5xx", active.get("color"))
    if ratio is None:
        checks.append(Check("errors_on_new_version", NOT_CHECKED,
                            f"5xx share unknown ({err or 'no data'})", None, config.ERROR_RATIO_5XX_MIN, "prometheus"))
    else:
        checks.append(Check("errors_on_new_version", MET if ratio > config.ERROR_RATIO_5XX_MIN else NOT_MET,
                            f"5xx share on {active.get('color')} is {ratio:.1%}", round(ratio, 4),
                            config.ERROR_RATIO_5XX_MIN, "prometheus"))
    prev = d.get("from_color")
    svc = f"shop-{prev}"
    if svc not in config.SHOP_SERVICES:
        checks.append(Check("previous_version_healthy", NOT_MET, f"unknown previous color {prev}", prev))
        return checks, plan
    p = await tel.probe(svc)
    checks.append(Check("previous_version_healthy", MET if p.ok else NOT_MET,
                        f"{svc} health probe {'passed' if p.ok else 'failed'} ({p.error or p.status})",
                        p.as_dict(), source="probe"))
    plan = {"to_color": prev, "to_service": svc, "deploy_id": d.get("id"), "from_version": d.get("to_version"),
            "to_version": d.get("from_version")}
    return checks, plan


async def _memory_check(tel: Telemetry, service: str) -> Check:
    color = config.INVENTORY[service]["color"]
    ratio, err = await _q(tel, "memory_ratio", color)
    if ratio is None:
        return Check("memory_high", NOT_CHECKED, f"memory share unknown ({err or 'no data'})", None,
                     config.MEMORY_HIGH_RATIO, "prometheus")
    if ratio > config.MEMORY_HIGH_RATIO:
        return Check("memory_high", MET, f"{service} memory at {ratio:.0%} of its limit", round(ratio, 3),
                     config.MEMORY_HIGH_RATIO, "prometheus")
    growth, gerr = await _q(tel, "memory_growth_bytes_per_s", color)
    if ratio > config.MEMORY_GROWING_RATIO and growth is not None and growth > config.MEMORY_GROWING_BYTES_PER_S:
        return Check("memory_high", MET, f"{service} memory at {ratio:.0%} and growing {growth / 1e3:.0f} KB/s",
                     round(ratio, 3), config.MEMORY_GROWING_RATIO, "prometheus")
    flat = "growth unknown" if growth is None else f"growing {growth / 1e3:.0f} KB/s"
    return Check("memory_high", NOT_MET, f"{service} memory at {ratio:.0%} of its limit, {flat}", round(ratio, 3),
                 config.MEMORY_HIGH_RATIO, "prometheus")


async def restart_service(tel: Telemetry, alerts: AlertBook, params: dict) -> tuple[list[Check], dict]:
    service = params["service"]
    return [await _memory_check(tel, service)], {"service": service}


async def compress_logs(tel: Telemetry, alerts: AlertBook, params: dict) -> tuple[list[Check], dict]:
    service = params["service"]
    folder = tel.s.log_root / config.INVENTORY[service]["color"]
    try:
        d = tel.disk()
    except SourceError as exc:
        return [Check("log_volume_full", NOT_CHECKED, f"disk unreadable ({exc})", source="disk")], {}
    ratio = d["used_ratio"]
    checks = []
    if ratio is None:
        checks.append(Check("log_volume_full", NOT_CHECKED, "volume size unknown", source="disk"))
    else:
        checks.append(Check("log_volume_full", MET if ratio > config.LOG_VOLUME_FULL_RATIO else NOT_MET,
                            f"log volume {ratio:.0%} full", round(ratio, 3), config.LOG_VOLUME_FULL_RATIO, "disk"))
    files = rotated_files(folder)
    from clockbot.drivers.hostfiles import all_tiny_reason    # a cycle if imported at load: hostfiles imports opsapi
    why = None if files else all_tiny_reason(str(folder), service)    # None, or: they are all under TINY_BYTES
    checks.append(Check("rotated_files_present", MET if files else NOT_MET,
                        why or f"{len(files)} rotated files in the {folder.name} folder", len(files), 1, "disk"))
    return checks, {"service": service, "folder": str(folder), "files": [p.name for p in files]}


async def _payments_failing(tel: Telemetry) -> Check:
    probes = []
    for i in range(3):
        probes.append(await tel.probe("payments"))
        if i < 2:
            await asyncio.sleep(0.3)
    failed = sum(1 for p in probes if not p.ok)
    return Check("dependency_failing", MET if failed >= 2 else NOT_MET,
                 f"payments probe failed {failed} of 3 (timeout {config.PROBE_TIMEOUT_S:.0f} s counts as failing)",
                 [p.as_dict() for p in probes], 2, "probe")


async def set_flag(tel: Telemetry, alerts: AlertBook, params: dict, log: OpsLog) -> tuple[list[Check], dict]:
    name, value = params["name"], params["value"]
    checks: list[Check] = []
    try:
        flags = await tel.flags()
    except SourceError as exc:
        return [Check("flag_differs", NOT_CHECKED, f"flags unreadable ({exc})", source="platform")], {}
    current = flags.get(name)
    checks.append(Check("flag_differs", MET if current != value else NOT_MET,
                        f"{name} is {current}", current, value, "platform"))
    if (name, value) == ("degraded_mode", "on"):
        checks.append(await _payments_failing(tel))
    elif (name, value) == ("degraded_mode", "off"):
        up, err = await _q(tel, "payments_up_min_1m", None)
        p = await tel.probe("payments")
        if up is None:
            checks.append(Check("dependency_healthy_window", NOT_CHECKED, f"payments history unknown ({err or 'no data'})",
                                None, 1, "prometheus"))
        else:
            ok = up >= 1 and p.ok
            checks.append(Check("dependency_healthy_window", MET if ok else NOT_MET,
                                f"payments up for the last minute: {'yes' if up >= 1 else 'no'}, probe now: "
                                f"{'ok' if p.ok else 'failed'}", {"up_min_1m": up, "probe": p.as_dict()}, 1,
                                "prometheus+probe"))
    elif (name, value) == ("recommendations", "off"):
        try:
            active = (await tel.active()).get("color")
        except SourceError as exc:
            return checks + [Check("leak_recurred", NOT_CHECKED, f"active color unknown ({exc})")], {}
        svc = f"shop-{active}"
        if svc not in config.SHOP_SERVICES:
            return checks + [Check("leak_recurred", NOT_MET, f"unknown active color {active}")], {}
        checks.append(await _memory_check(tel, svc))
        prior = log.last_finished("restart_service", svc, 3600)
        checks.append(Check("leak_recurred", MET if prior else NOT_MET,
                            f"{svc} was restarted {tel.clock() - prior['ts']:.0f} s ago" if prior
                            else f"no restart of {svc} in the last hour", prior and prior.get("job_id"),
                            source="ops job log"))
    return checks, {"name": name, "value": value, "old": current}
