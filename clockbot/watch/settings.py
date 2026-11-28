"""Which built-in rule watches which target, and with what numbers (map 1.2, 1.3, 3.1).

`targets(profile)` is a pure function of a loaded profile. Whether a rule is on, and its numbers, come only from the loader's
`effective_settings(profile, rule, service)`; a rule has a target exactly when that call answers something other than None.
What this module adds is the list of places a rule can look at:

* a service rule (ServiceDown, SlowResponses, CrashLooping, MemoryHigh, OutOfMemory) gets one target per service it can apply to
  (a service with `health` for SlowResponses; not an `external` service without `health` for ServiceDown; not an `external`
  service for the runtime rules);
* CustomerCheckFailing gets one target per group of `impact` lines (by the service the reading belongs to);
* DiskFilling and DiskFillingSoon get one target per disk, from the union of the builtin source's `disks`, the folders of
  compress_logs actions and the disk readings named in `when` and `impact` lines;
* WatcherBlind gets the one target `app`.

The order is fixed: the rules in table order, then services in file order, then disks in order of first appearance.
"""
from __future__ import annotations

from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Mapping

from clockbot.profile.rules import RULE_NAMES, RULES, effective_settings
from clockbot.profile.schema import DISK_READING_RE, Condition, Disk, norm_disk_path

APP = "app"                       # the app-wide target
_RUNTIME_RULES = ("CrashLooping", "MemoryHigh", "OutOfMemory")  # an external service has no runtime readings


@dataclass(frozen=True)
class Target:
    """One place a rule watches.

    rule         the rule's name in the closed table
    target       a service id, `app`, or `disk:<path>`
    service      the service id the alert is about, or None
    fingerprint  `<builtin source id>/<Rule>/<target>`
    severity     the rule's severity from the table
    settings     every setting of the rule with its effective number (read-only)
    health       whether the service has a `health` URL (False when there is no service)
    lines        CustomerCheckFailing only: the group's impact lines (the loader's Condition objects); `()` otherwise
    disk         the two disk rules only: the loader's Disk (`.path` without a trailing `/`, `.from_`); None otherwise
    """
    rule: str
    target: str
    service: str | None
    fingerprint: str
    severity: str
    settings: Mapping[str, Any]
    health: bool
    lines: tuple[Condition, ...] = ()
    disk: Disk | None = None

    def __post_init__(self):
        if not isinstance(self.settings, MappingProxyType):
            object.__setattr__(self, "settings", MappingProxyType(dict(self.settings)))
        if not isinstance(self.lines, tuple):
            object.__setattr__(self, "lines", tuple(self.lines))

    def __hash__(self):
        return hash(self.fingerprint)


def _answer(profile, rule: str, service: str | None, declared: bool):
    """The loader's answer for a rule. With `declared`, a rule answered `off` gives the table's defaults instead of None:
    the caller wants every target the file declares, on or off (see `switched_off`)."""
    settings = effective_settings(profile, rule, service)
    if settings is None and declared:
        return {k: v["default"] for k, v in RULES[rule]["settings"].items()}
    return settings


def _builtin(profile):
    return next((s for s in profile.alerts.sources if s.kind == "builtin"), None)


def _make(profile, rule, target, service, settings, lines=(), disk=None) -> Target:
    source = _builtin(profile)  # a rule answered `on`, so the file has a builtin source
    health = service is not None and profile.services[service].health is not None
    return Target(rule=rule, target=target, service=service, fingerprint=f"{source.id}/{rule}/{target}",
                  severity=RULES[rule]["severity"], settings=MappingProxyType(dict(settings)), health=health,
                  lines=tuple(lines), disk=disk)


def _service_can_have(rule: str, svc) -> bool:
    """The exclusions of map 1.3 and loader rule 3.2.6."""
    external = svc.platform.kind == "external"
    if rule == "SlowResponses":
        return svc.health is not None
    if rule == "ServiceDown":
        return not (external and svc.health is None)
    if rule in _RUNTIME_RULES:
        return not external
    return True


def _service_targets(profile, rule: str, declared: bool) -> list[Target]:
    out = []
    for sid, svc in profile.services.items():
        if not _service_can_have(rule, svc):
            continue
        settings = _answer(profile, rule, sid, declared)
        if settings is not None:
            out.append(_make(profile, rule, sid, sid, settings))
    return out


# ---- CustomerCheckFailing: the impact lines, grouped by service (R3) ---------------------------------------------------------------
def _line_service(profile, reading: str) -> str | None:
    """The service a reading belongs to: a declared reading's own `service:` key when it has one, else the `<svc>.` prefix of
    the reading's name (a built-in reading, or a declared reading's id). The loader treats the two as one fact. A disk
    reading and a name with neither belong to none."""
    if DISK_READING_RE.fullmatch(reading):
        return None
    declared = profile.readings.get(reading)
    if declared is not None and declared.service is not None:
        return declared.service
    head, dot, _ = reading.partition(".")
    return head if dot and head in profile.services else None


def _customer_targets(profile, declared: bool) -> list[Target]:
    settings = _answer(profile, "CustomerCheckFailing", None, declared)
    if settings is None or not profile.impact:
        return []
    only = next(iter(profile.services)) if len(profile.services) == 1 else None
    groups: dict[str | None, list[Condition]] = {}
    for line in profile.impact:
        sid = _line_service(profile, line.reading)
        groups.setdefault(sid if sid is not None else only, []).append(line)
    out = [_make(profile, "CustomerCheckFailing", sid, sid, settings, lines=groups[sid])
           for sid in profile.services if sid in groups]
    if None in groups:
        out.append(_make(profile, "CustomerCheckFailing", APP, None, settings, lines=groups[None]))
    return out


# ---- DiskFilling and DiskFillingSoon: the union of disks (R6, R7, loader rule 3.2.9) -----------------------------------------------
def _disk_union(profile) -> tuple[dict[str, Disk], dict[str, list[str]]]:
    """(path -> Disk in order of first appearance, path -> the services of compress_logs actions on that folder)."""
    disks: dict[str, Disk] = {}
    folder_services: dict[str, list[str]] = {}

    def add(path: str, disk: Disk | None = None) -> None:
        key = norm_disk_path(path)
        if key in disks:
            return
        if disk is None:
            disk = Disk.model_construct(path=key, from_=None)
        elif disk.path != key:
            disk = disk.model_copy(update={"path": key})
        disks[key] = disk

    builtin = _builtin(profile)
    for d in (builtin.disks if builtin is not None else ()):
        add(d.path, d)
    for action in profile.actions.values():
        if action.verb != "compress_logs":
            continue
        for sid in action.targets:
            key = norm_disk_path(action.folder_for(sid))
            add(key)
            if sid not in folder_services.setdefault(key, []):
                folder_services[key].append(sid)
    for action in profile.actions.values():
        for line in action.when:
            m = DISK_READING_RE.fullmatch(line.reading)
            if m:
                add(m.group(1))
    for line in profile.impact:
        m = DISK_READING_RE.fullmatch(line.reading)
        if m:
            add(m.group(1))
    return disks, folder_services


def _disk_targets(profile, rule: str, union, declared: bool) -> list[Target]:
    settings = _answer(profile, rule, None, declared)
    if settings is None:
        return []
    disks, folder_services = union()
    out = []
    for path, disk in disks.items():
        # DiskFilling names the one service a compress_logs action on the folder would act on; DiskFillingSoon names none
        mine = folder_services.get(path, [])
        service = mine[0] if rule == "DiskFilling" and len(mine) == 1 else None
        out.append(_make(profile, rule, f"disk:{path}", service, settings, disk=disk))
    return out


# ---- the list ------------------------------------------------------------------------------------------------------------------------
def _all(profile, declared: bool) -> list[Target]:
    cache: list = []

    def union():
        if not cache:
            cache.append(_disk_union(profile))
        return cache[0]

    out: list[Target] = []
    for rule in RULE_NAMES:
        if "service" in RULES[rule]["where"]:
            out += _service_targets(profile, rule, declared)
        elif rule == "CustomerCheckFailing":
            out += _customer_targets(profile, declared)
        elif rule in ("DiskFilling", "DiskFillingSoon"):
            out += _disk_targets(profile, rule, union, declared)
        elif rule == "WatcherBlind":
            settings = _answer(profile, rule, None, declared)
            if settings is not None:
                out.append(_make(profile, rule, APP, None, settings))
        else:
            raise ValueError(f"the rule `{rule}` is in the table but `clockbot.watch.settings` has no way to find its "
                             "targets; add its target rule here")
    seen: set[tuple[str, str]] = set()
    for t in out:
        if (t.rule, t.target) in seen:
            raise ValueError(f"two {t.rule} targets are both named `{t.target}`, so they would share the fingerprint "
                             f"{t.fingerprint}")
        seen.add((t.rule, t.target))
    return out


def targets(profile) -> list[Target]:
    """Every (rule, target) the profile's built-in rules watch, in the fixed order. Only targets whose rule is on."""
    return _all(profile, False)


def switched_off(profile) -> list[str]:
    """The fingerprints of targets the file declares whose rule is switched off for them, in the order `targets` would give
    them. A target the file no longer declares (a removed service, a disk nobody names) is in neither list. A file with no
    builtin source has no builtin fingerprints, so the answer is `[]`."""
    if _builtin(profile) is None:
        return []
    on = {t.fingerprint for t in targets(profile)}
    return [t.fingerprint for t in _all(profile, True) if t.fingerprint not in on]
