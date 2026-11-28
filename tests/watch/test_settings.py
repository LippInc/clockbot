"""P5-2: which rule watches which target, with what numbers (`clockbot.watch.settings.targets`).

Every expected list below is written by hand from the map's rules (1.2, 1.3, 3.1, 3.2) as literal data. None of it is
produced by running the code under test. The numbers in `DEFAULT_*` are the committed defaults table typed out again; a
test checks that they equal the loader's `RULES`, so a typing slip here is caught.

Each check that guards a known-bad has a twin that feeds the checker a known-bad answer and expects it to fail.
"""
from __future__ import annotations

import ast
import dataclasses
import subprocess
import sys
from pathlib import Path
from types import MappingProxyType

import pytest

from clockbot.profile import ProfileError, load
from clockbot.profile.rules import RULE_NAMES, RULES, effective_settings

from clockbot.watch import Target, switched_off, targets
from clockbot.watch import settings as settings_module

ROOT = Path(__file__).resolve().parents[2]
FILES = ROOT / "tests" / "profile" / "files"
GOOD = ROOT / "tests" / "profile" / "good"
SANDBOX_FIXTURE = ROOT / "tests" / "profile" / "fixtures" / "sandbox" / "clockbot.yaml"

# ---- the numbers, typed out by hand from the map (3.1 table) ---------------------------------------------------------------------------
DEFAULT_SERVICE_DOWN = {"for_s": 20}
DEFAULT_SLOW = {"above_s": 2.0, "for_s": 60}
DEFAULT_CUSTOMER = {"for_s": 60}
DEFAULT_CRASH = {"starts": 3}
DEFAULT_MEMORY = {"above": 0.90, "for_s": 120}
DEFAULT_DISK = {"above": 0.90, "for_s": 60}
DEFAULT_SOON = {"hours": 4, "above": 0.80, "for_s": 3600}
SEVERITY = {"ServiceDown": "critical", "SlowResponses": "warning", "CustomerCheckFailing": "critical",
            "CrashLooping": "critical", "MemoryHigh": "warning", "DiskFilling": "warning",
            "DiskFillingSoon": "warning", "OutOfMemory": "warning", "WatcherBlind": "critical"}
TABLE_ORDER = ["ServiceDown", "SlowResponses", "CustomerCheckFailing", "CrashLooping", "MemoryHigh", "DiskFilling",
               "DiskFillingSoon", "OutOfMemory", "WatcherBlind"]


def E(rule, target, service, settings, health=False, lines=(), disk=None, source="builtin"):
    """One expected target as a plain tuple: (rule, target, service, fingerprint, severity, settings, health, lines, disk).
    The fingerprint is the map's `<builtin source id>/<Rule>/<target>` (1.2)."""
    return (rule, target, service, f"{source}/{rule}/{target}", SEVERITY[rule], dict(settings), health, tuple(lines), disk)


def shape(t) -> tuple:
    """A real Target as the same plain tuple."""
    return (t.rule, t.target, t.service, t.fingerprint, t.severity, dict(t.settings), t.health,
            tuple((l.reading, l.op, l.value, l.for_s) for l in t.lines),
            None if t.disk is None else (t.disk.path, t.disk.from_))


def shapes(profile) -> list[tuple]:
    return [shape(t) for t in targets(profile)]


def names(profile, rule) -> list[str]:
    return [t.target for t in targets(profile) if t.rule == rule]


# ---- small file builders for the synthetic cases ------------------------------------------------------------------------------------
def svc(sid, health=True, rules="", kind="docker"):
    plat = "{kind: external}" if kind == "external" else "{kind: process, port: 8080}" if kind == "process" \
        else "{kind: docker, project: notes, service: %s}" % sid
    parts = [f"platform: {plat}"]
    if health:
        parts.append(f'health: "http://{sid}:8000/healthz"')
    if rules:
        parts.append(f"rules: {rules}")
    return f"  {sid}: {{{', '.join(parts)}}}\n"


def doc(services, impact=(), alerts="", actions=(), extra=""):
    text = "version: 1\napp: {name: notes}\nservices:\n" + "".join(services)
    if impact:
        text += "impact:\n" + "".join(f"  - {line}\n" for line in impact)
    if alerts:
        text += f"alerts: {alerts}\n"
    if actions:
        text += "actions:\n" + "".join(f"  {a}\n" for a in actions)
    return text + extra


def read(tmp_path, text, name="clockbot.yaml"):
    p = tmp_path / name
    p.write_bytes(text.encode("utf-8"))
    return load(p)


def up(sid, op="==", value=1):
    return f'{{reading: {sid}.up, op: "{op}", value: {value}}}'


def disk_line(path, op="<", value=0.9):
    return f'{{reading: "disk.{path}.used_ratio", op: "{op}", value: {value}}}'


def compress(name, folder, targets_=("web",)):
    return f'{name}: {{verb: compress_logs, targets: [{", ".join(targets_)}], folder: {folder}, ratio: 0.8, mode: watch}}'


def fix_when(name, path, targets_=("web",)):
    return (f'{name}: {{verb: run_action, targets: [{", ".join(targets_)}], argv: [/usr/local/bin/fix], '
            f'when: [{disk_line(path, ">", 0.5)}], mode: watch}}')


# ======================================================================================================================================
# The golden lists: every good file of map 3.3 and every x_good file on this base
# ======================================================================================================================================
WEB_UP = (("web.up", ">=", 1, 0),)

GOLDEN = {
    # web: health, SlowResponses above_s 3.0, MemoryHigh above 0.93, OutOfMemory off. worker: no health. No alerts key.
    FILES / "x_good_no_alerts.yaml": [
        E("ServiceDown", "web", "web", DEFAULT_SERVICE_DOWN, True),
        E("ServiceDown", "worker", "worker", DEFAULT_SERVICE_DOWN, False),
        E("SlowResponses", "web", "web", {"above_s": 3.0, "for_s": 60}, True),
        E("CustomerCheckFailing", "web", "web", DEFAULT_CUSTOMER, True, lines=WEB_UP),
        E("CrashLooping", "web", "web", DEFAULT_CRASH, True),
        E("CrashLooping", "worker", "worker", DEFAULT_CRASH, False),
        E("MemoryHigh", "web", "web", {"above": 0.93, "for_s": 120}, True),
        E("MemoryHigh", "worker", "worker", DEFAULT_MEMORY, False),
        E("OutOfMemory", "worker", "worker", {}, False),
        E("WatcherBlind", "app", None, {}),
    ],
    FILES / "x_good_rules_on.yaml": [
        E("ServiceDown", "web", "web", DEFAULT_SERVICE_DOWN, True),
        E("ServiceDown", "worker", "worker", DEFAULT_SERVICE_DOWN, False),
        E("SlowResponses", "web", "web", DEFAULT_SLOW, True),
        E("CustomerCheckFailing", "web", "web", DEFAULT_CUSTOMER, True, lines=WEB_UP),
        E("CrashLooping", "web", "web", DEFAULT_CRASH, True),
        E("CrashLooping", "worker", "worker", DEFAULT_CRASH, False),
        E("MemoryHigh", "web", "web", DEFAULT_MEMORY, True),
        E("MemoryHigh", "worker", "worker", DEFAULT_MEMORY, False),
        E("OutOfMemory", "web", "web", {}, True),
        E("OutOfMemory", "worker", "worker", {}, False),
        E("WatcherBlind", "app", None, {}),
    ],
    # builtin rules {MemoryHigh: off, WatcherBlind: off}: no MemoryHigh for anyone, no WatcherBlind.
    FILES / "x_good_bare_off.yaml": [
        E("ServiceDown", "web", "web", DEFAULT_SERVICE_DOWN, True),
        E("ServiceDown", "worker", "worker", DEFAULT_SERVICE_DOWN, False),
        E("SlowResponses", "web", "web", DEFAULT_SLOW, True),
        E("CustomerCheckFailing", "web", "web", DEFAULT_CUSTOMER, True, lines=WEB_UP),
        E("CrashLooping", "web", "web", DEFAULT_CRASH, True),
        E("CrashLooping", "worker", "worker", DEFAULT_CRASH, False),
        E("OutOfMemory", "web", "web", {}, True),
        E("OutOfMemory", "worker", "worker", {}, False),
    ],
    FILES / "x_good_free_hours_with_rules_off.yaml": [],      # builtin `rules: off`
    SANDBOX_FIXTURE: [],                                      # builtin `rules: "off"`, graded alerts stay Alertmanager's
    FILES / "x_good_kit_disk.yaml": [
        E("ServiceDown", "web", "web", DEFAULT_SERVICE_DOWN, True),
        E("ServiceDown", "worker", "worker", DEFAULT_SERVICE_DOWN, False),
        E("SlowResponses", "web", "web", DEFAULT_SLOW, True),
        E("CustomerCheckFailing", "web", "web", DEFAULT_CUSTOMER, True, lines=WEB_UP),
        E("CrashLooping", "web", "web", DEFAULT_CRASH, True),
        E("CrashLooping", "worker", "worker", DEFAULT_CRASH, False),
        E("MemoryHigh", "web", "web", DEFAULT_MEMORY, True),
        E("MemoryHigh", "worker", "worker", DEFAULT_MEMORY, False),
        E("DiskFilling", "disk:/var/log/notes", None, DEFAULT_DISK, disk=("/var/log/notes", None)),
        E("DiskFilling", "disk:/", None, DEFAULT_DISK, disk=("/", "kit")),
        E("DiskFillingSoon", "disk:/var/log/notes", None, DEFAULT_SOON, disk=("/var/log/notes", None)),
        E("DiskFillingSoon", "disk:/", None, DEFAULT_SOON, disk=("/", "kit")),
        E("OutOfMemory", "web", "web", {}, True),
        E("OutOfMemory", "worker", "worker", {}, False),
        E("WatcherBlind", "app", None, {}),
    ],
    # The low and high bounds of every setting. WatcherBlind is off. web has start_s 0 (no effect on targets).
    FILES / "x_good_bounds.yaml": [
        E("ServiceDown", "web", "web", {"for_s": 0}, True),
        E("ServiceDown", "worker", "worker", {"for_s": 600}, False),
        E("SlowResponses", "web", "web", {"above_s": 0.1, "for_s": 600}, True),
        E("CustomerCheckFailing", "web", "web", {"for_s": 0}, True, lines=WEB_UP),
        E("CrashLooping", "web", "web", {"starts": 2}, True),
        E("CrashLooping", "worker", "worker", {"starts": 20}, False),
        E("MemoryHigh", "web", "web", {"above": 0.96, "for_s": 600}, True),
        E("MemoryHigh", "worker", "worker", {"above": 0.01, "for_s": 0}, False),
        E("DiskFilling", "disk:/var/log/notes", None, {"above": 0.99, "for_s": 600}, disk=("/var/log/notes", None)),
        E("DiskFillingSoon", "disk:/var/log/notes", None, {"hours": 24, "above": 0.01, "for_s": 7200},
          disk=("/var/log/notes", None)),
        E("OutOfMemory", "web", "web", {}, True),
        E("OutOfMemory", "worker", "worker", {}, False),
    ],
    FILES / "x_good_bounds_low.yaml": [
        E("ServiceDown", "web", "web", DEFAULT_SERVICE_DOWN, True),
        E("ServiceDown", "worker", "worker", DEFAULT_SERVICE_DOWN, False),
        E("SlowResponses", "web", "web", {"above_s": 7.99, "for_s": 0}, True),
        E("CustomerCheckFailing", "web", "web", DEFAULT_CUSTOMER, True, lines=WEB_UP),
        E("CrashLooping", "web", "web", DEFAULT_CRASH, True),
        E("CrashLooping", "worker", "worker", DEFAULT_CRASH, False),
        E("MemoryHigh", "web", "web", DEFAULT_MEMORY, True),
        E("MemoryHigh", "worker", "worker", DEFAULT_MEMORY, False),
        E("DiskFilling", "disk:/var/log/notes", None, {"above": 0.5, "for_s": 60}, disk=("/var/log/notes", None)),
        E("DiskFillingSoon", "disk:/var/log/notes", None, {"hours": 1, "above": 0.8, "for_s": 600},
          disk=("/var/log/notes", None)),
        E("OutOfMemory", "web", "web", {}, True),
        E("OutOfMemory", "worker", "worker", {}, False),
        E("WatcherBlind", "app", None, {}),
    ],
    # ---- the contract's good files (tests/profile/good) ------------------------------------------------------------------------
    # one service, two impact lines for it
    GOOD / "01_docker_single.yaml": [
        E("ServiceDown", "web", "web", DEFAULT_SERVICE_DOWN, True),
        E("SlowResponses", "web", "web", DEFAULT_SLOW, True),
        E("CustomerCheckFailing", "web", "web", DEFAULT_CUSTOMER, True,
          lines=(("web.up", "==", 1, 0), ("web.latency_s", "<", 1.5, 0))),
        E("CrashLooping", "web", "web", DEFAULT_CRASH, True),
        E("MemoryHigh", "web", "web", DEFAULT_MEMORY, True),
        E("OutOfMemory", "web", "web", {}, True),
        E("WatcherBlind", "app", None, {}),
    ],
    GOOD / "02_depends_on.yaml": [],                          # builtin `rules: off`
    # two systemd units with health; one impact line for api
    GOOD / "03_systemd.yaml": [
        E("ServiceDown", "api", "api", DEFAULT_SERVICE_DOWN, True),
        E("ServiceDown", "queue", "queue", DEFAULT_SERVICE_DOWN, True),
        E("SlowResponses", "api", "api", DEFAULT_SLOW, True),
        E("SlowResponses", "queue", "queue", DEFAULT_SLOW, True),
        E("CustomerCheckFailing", "api", "api", DEFAULT_CUSTOMER, True, lines=(("api.up", "==", 1, 0),)),
        E("CrashLooping", "api", "api", DEFAULT_CRASH, True),
        E("CrashLooping", "queue", "queue", DEFAULT_CRASH, True),
        E("MemoryHigh", "api", "api", DEFAULT_MEMORY, True),
        E("MemoryHigh", "queue", "queue", DEFAULT_MEMORY, True),
        E("OutOfMemory", "api", "api", {}, True),
        E("OutOfMemory", "queue", "queue", {}, True),
        E("WatcherBlind", "app", None, {}),
    ],
    GOOD / "06_enum_params.yaml": [
        E("ServiceDown", "web", "web", DEFAULT_SERVICE_DOWN, True),
        E("ServiceDown", "api", "api", DEFAULT_SERVICE_DOWN, True),
        E("SlowResponses", "web", "web", DEFAULT_SLOW, True),
        E("SlowResponses", "api", "api", DEFAULT_SLOW, True),
        E("CustomerCheckFailing", "web", "web", DEFAULT_CUSTOMER, True, lines=(("web.up", "==", 1, 0),)),
        E("CrashLooping", "web", "web", DEFAULT_CRASH, True),
        E("CrashLooping", "api", "api", DEFAULT_CRASH, True),
        E("MemoryHigh", "web", "web", DEFAULT_MEMORY, True),
        E("MemoryHigh", "api", "api", DEFAULT_MEMORY, True),
        E("OutOfMemory", "web", "web", {}, True),
        E("OutOfMemory", "api", "api", {}, True),
        E("WatcherBlind", "app", None, {}),
    ],
    # three services (db has a tcp health, so it has health), a second alert source beside the builtin one
    GOOD / "07_runbooks.yaml": [
        E("ServiceDown", "web", "web", DEFAULT_SERVICE_DOWN, True),
        E("ServiceDown", "api", "api", DEFAULT_SERVICE_DOWN, True),
        E("ServiceDown", "db", "db", DEFAULT_SERVICE_DOWN, True),
        E("SlowResponses", "web", "web", DEFAULT_SLOW, True),
        E("SlowResponses", "api", "api", DEFAULT_SLOW, True),
        E("SlowResponses", "db", "db", DEFAULT_SLOW, True),
        E("CustomerCheckFailing", "web", "web", DEFAULT_CUSTOMER, True, lines=(("web.up", "==", 1, 0),)),
        E("CrashLooping", "web", "web", DEFAULT_CRASH, True),
        E("CrashLooping", "api", "api", DEFAULT_CRASH, True),
        E("CrashLooping", "db", "db", DEFAULT_CRASH, True),
        E("MemoryHigh", "web", "web", DEFAULT_MEMORY, True),
        E("MemoryHigh", "api", "api", DEFAULT_MEMORY, True),
        E("MemoryHigh", "db", "db", DEFAULT_MEMORY, True),
        E("OutOfMemory", "web", "web", {}, True),
        E("OutOfMemory", "api", "api", {}, True),
        E("OutOfMemory", "db", "db", {}, True),
        E("WatcherBlind", "app", None, {}),
    ],
    # `web.errors` is a declared reading whose id prefix is the service `web`: both lines belong to web
    GOOD / "08_every_reading_kind.yaml": [
        E("ServiceDown", "web", "web", DEFAULT_SERVICE_DOWN, True),
        E("SlowResponses", "web", "web", DEFAULT_SLOW, True),
        E("CustomerCheckFailing", "web", "web", DEFAULT_CUSTOMER, True,
          lines=(("web.up", "==", 1, 0), ("web.errors", "<", 1, 0))),
        E("CrashLooping", "web", "web", DEFAULT_CRASH, True),
        E("MemoryHigh", "web", "web", DEFAULT_MEMORY, True),
        E("OutOfMemory", "web", "web", {}, True),
        E("WatcherBlind", "app", None, {}),
    ],
    GOOD / "10_boundaries_high.yaml": [
        E("ServiceDown", "web", "web", DEFAULT_SERVICE_DOWN, True),
        E("SlowResponses", "web", "web", DEFAULT_SLOW, True),
        E("CustomerCheckFailing", "web", "web", DEFAULT_CUSTOMER, True,
          lines=(("web.up", "==", 1, 0), ("web.latency_s", "<", 1.5, 0), ("web.latency_s", "<=", 2, 0),
                 ("web.memory_ratio", ">", 0.1, 0), ("web.memory_ratio", ">=", 0.2, 0), ("web.oom", "!=", 1, 0))),
        E("CrashLooping", "web", "web", DEFAULT_CRASH, True),
        E("MemoryHigh", "web", "web", DEFAULT_MEMORY, True),
        E("OutOfMemory", "web", "web", {}, True),
        E("WatcherBlind", "app", None, {}),
    ],
}


@pytest.mark.parametrize("path", list(GOLDEN), ids=lambda p: p.name)
def test_golden_every_good_file_yields_its_hand_written_target_list(path):
    assert shapes(load(path)) == GOLDEN[path]


def test_the_golden_set_holds_every_x_good_file_on_this_base_and_the_sandbox_fixture():
    on_disk = {p for p in FILES.glob("x_good_*.yaml")}
    assert on_disk <= set(GOLDEN), sorted(p.name for p in on_disk - set(GOLDEN))
    assert SANDBOX_FIXTURE in GOLDEN


def test_the_golden_numbers_typed_here_equal_the_loaders_table():
    typed = {"ServiceDown": DEFAULT_SERVICE_DOWN, "SlowResponses": DEFAULT_SLOW, "CustomerCheckFailing": DEFAULT_CUSTOMER,
             "CrashLooping": DEFAULT_CRASH, "MemoryHigh": DEFAULT_MEMORY, "DiskFilling": DEFAULT_DISK,
             "DiskFillingSoon": DEFAULT_SOON, "OutOfMemory": {}, "WatcherBlind": {}}
    for rule, nums in typed.items():
        assert nums == {k: v["default"] for k, v in RULES[rule]["settings"].items()}, rule
        assert SEVERITY[rule] == RULES[rule]["severity"], rule
    assert TABLE_ORDER == list(RULE_NAMES)


def test_a_wrong_golden_list_is_caught():
    """Known-bad for the golden check itself: one number off, or one target missing, is not equal."""
    path = FILES / "x_good_rules_on.yaml"
    wrong = list(GOLDEN[path])
    assert shapes(load(path)) == wrong
    changed = list(wrong)
    changed[2] = E("SlowResponses", "web", "web", {"above_s": 2.5, "for_s": 60}, True)
    assert shapes(load(path)) != changed
    assert shapes(load(path)) != wrong[:-1]


# ======================================================================================================================================
# Precedence: code default, then the builtin source's map, then the service's map
# ======================================================================================================================================
def _by_target(profile, rule):
    return {t.target: dict(t.settings) for t in targets(profile) if t.rule == rule}


def check_precedence(tmp_path):
    def build(app_rules="", web_rules="", worker_rules=""):
        alerts = "{sources: [{id: builtin, kind: builtin, rules: %s}]}" % app_rules if app_rules else ""
        return read(tmp_path, doc([svc("web", rules=web_rules), svc("worker", rules=worker_rules)], alerts=alerts))

    # the code default alone
    assert _by_target(build(), "ServiceDown") == {"web": {"for_s": 20}, "worker": {"for_s": 20}}
    # the app map beats the code default
    assert _by_target(build("{ServiceDown: {for_s: 50}}"), "ServiceDown") == {"web": {"for_s": 50}, "worker": {"for_s": 50}}
    # the service map beats the app map (an app map must not override a service map)
    got = _by_target(build("{ServiceDown: {for_s: 50}}", "{ServiceDown: {for_s: 5}}"), "ServiceDown")
    assert got == {"web": {"for_s": 5}, "worker": {"for_s": 50}}
    # a service `off` takes the rule away from that service only (and must not leave it on)
    got = _by_target(build("{ServiceDown: {for_s: 50}}", "{ServiceDown: off}"), "ServiceDown")
    assert got == {"worker": {"for_s": 50}}
    assert _by_target(build(web_rules="{OutOfMemory: off}"), "OutOfMemory") == {"worker": {}}
    # app `off` takes it from every service, a service `on` puts it back for that service with the code default
    assert _by_target(build("{ServiceDown: off}"), "ServiceDown") == {}
    assert _by_target(build("{ServiceDown: off}", "{ServiceDown: on}"), "ServiceDown") == {"web": {"for_s": 20}}
    # each setting is taken from the nearest level that sets it
    got = _by_target(build("{MemoryHigh: {above: 0.93}}", "{MemoryHigh: {for_s: 300}}"), "MemoryHigh")
    assert got == {"web": {"above": 0.93, "for_s": 300}, "worker": {"above": 0.93, "for_s": 120}}


def test_precedence_is_code_then_app_then_service(tmp_path):
    check_precedence(tmp_path)


def test_known_bad_a_service_off_that_leaves_the_rule_on_is_caught(tmp_path, monkeypatch):
    real = effective_settings

    def service_off_ignored(profile, rule, service=None):
        return real(profile, rule, None)       # the service's own map is never read

    monkeypatch.setattr(settings_module, "effective_settings", service_off_ignored)
    with pytest.raises(AssertionError):
        check_precedence(tmp_path)


def test_known_bad_an_app_map_that_overrides_a_service_map_is_caught(tmp_path, monkeypatch):
    real = effective_settings

    def app_wins(profile, rule, service=None):
        mine = real(profile, rule, service)
        return mine if service is None or mine is None else real(profile, rule, None)

    monkeypatch.setattr(settings_module, "effective_settings", app_wins)
    with pytest.raises(AssertionError):
        check_precedence(tmp_path)


def test_every_target_carries_exactly_the_answer_effective_settings_gives():
    for path in GOLDEN:
        p = load(path)
        for t in targets(p):
            service = t.service if "service" in RULES[t.rule]["where"] else None
            assert dict(t.settings) == p.rule_settings(t.rule, service) == effective_settings(p, t.rule, service), (path.name, t.fingerprint)


def test_targets_asks_effective_settings_and_nothing_else(tmp_path, monkeypatch):
    """Everything is off when effective_settings says None, whatever the file says: the on/off answer is the loader's alone."""
    p = load(FILES / "x_good_kit_disk.yaml")
    assert targets(p)
    monkeypatch.setattr(settings_module, "effective_settings", lambda profile, rule, service=None: None)
    assert targets(p) == []


# ======================================================================================================================================
# `rules: off` on the builtin source, and a file with no builtin source
# ======================================================================================================================================
def test_rules_off_on_the_builtin_source_gives_the_answer_effective_settings_gives():
    """File: tests/profile/files/x_good_free_hours_with_rules_off.yaml (builtin `rules: off`, `free_hours: accept`).
    effective_settings answers None for every rule, so there is no target at all, WatcherBlind included."""
    p = load(FILES / "x_good_free_hours_with_rules_off.yaml")
    assert p.alerts.sources[0].rules == "off"
    for rule in RULE_NAMES:
        for sid in (None, "web", "worker"):
            assert effective_settings(p, rule, sid) is None
    assert targets(p) == []


def test_a_file_with_no_builtin_source_gives_the_answer_effective_settings_gives(tmp_path):
    """File: written here, an alertmanager source only (no builtin source), with impact lines and a disk reading so
    that every rule would have something to watch. effective_settings answers None for every rule: no target."""
    text = doc([svc("web"), svc("worker")],
               impact=[up("web"), disk_line("/var/log/x")],
               alerts="{sources: [{id: am, kind: alertmanager, secret_env: AM_TOKEN, service_label: service}]}",
               actions=[compress("cl", "/var/log/x")])
    p = read(tmp_path, text)
    assert not [s for s in p.alerts.sources if s.kind == "builtin"]
    for rule in RULE_NAMES:
        for sid in (None, "web", "worker"):
            assert effective_settings(p, rule, sid) is None
    assert targets(p) == []


def test_a_file_with_no_alerts_key_has_the_builtin_source_all_on(tmp_path):
    p = read(tmp_path, doc([svc("web")]))
    assert [(t.rule, t.target) for t in targets(p)] == [
        ("ServiceDown", "web"), ("SlowResponses", "web"), ("CrashLooping", "web"), ("MemoryHigh", "web"),
        ("OutOfMemory", "web"), ("WatcherBlind", "app")]


# ======================================================================================================================================
# Impact grouping (R3)
# ======================================================================================================================================
def ccf(profile):
    return [(t.target, t.service, t.health, [(l.reading, l.value) for l in t.lines]) for t in targets(profile)
            if t.rule == "CustomerCheckFailing"]


def test_one_service_every_line_belongs_to_it(tmp_path):
    p = read(tmp_path, doc([svc("web")], impact=[up("web"), '{reading: web.latency_s, op: "<", value: 1.5}']))
    assert ccf(p) == [("web", "web", True, [("web.up", 1), ("web.latency_s", 1.5)])]


def test_several_services_each_group_holds_its_own_lines_in_service_file_order(tmp_path):
    # the impact lists worker first; the targets follow the services' file order (web, worker)
    p = read(tmp_path, doc([svc("web"), svc("worker"), svc("db")],
                           impact=[up("worker"), up("web"), '{reading: worker.latency_s, op: "<", value: 2}']))
    assert ccf(p) == [("web", "web", True, [("web.up", 1)]),
                      ("worker", "worker", True, [("worker.up", 1), ("worker.latency_s", 2)])]


def test_lines_with_no_service_join_the_one_service_of_a_one_service_app(tmp_path):
    p = read(tmp_path, doc([svc("web")], impact=[up("web"), disk_line("/var/log/x")]))
    assert ccf(p) == [("web", "web", True, [("web.up", 1), ("disk./var/log/x.used_ratio", 0.9)])]


def test_lines_with_no_service_in_a_one_service_app_with_only_such_lines(tmp_path):
    p = read(tmp_path, doc([svc("web", health=False)], impact=[disk_line("/var/log/x")]))
    assert ccf(p) == [("web", "web", False, [("disk./var/log/x.used_ratio", 0.9)])]


def test_lines_with_no_service_in_a_two_service_app_form_target_app_with_no_service(tmp_path):
    p = read(tmp_path, doc([svc("web"), svc("worker")], impact=[up("web"), disk_line("/var/log/x")]))
    assert ccf(p) == [("web", "web", True, [("web.up", 1)]),
                      ("app", None, False, [("disk./var/log/x.used_ratio", 0.9)])]
    only = read(tmp_path, doc([svc("web"), svc("worker")], impact=[disk_line("/a"), disk_line("/b")]), "b.yaml")
    assert ccf(only) == [("app", None, False, [("disk./a.used_ratio", 0.9), ("disk./b.used_ratio", 0.9)])]
    t = [t for t in targets(only) if t.rule == "CustomerCheckFailing"][0]
    assert t.fingerprint == "builtin/CustomerCheckFailing/app" and t.settings == {"for_s": 60}


def test_a_declared_reading_belongs_to_the_service_its_id_prefix_names(tmp_path):
    readings = ("readings:\n  web.ready: {probe: \"http://web:8000/ready\"}\n"
                "  ready: {probe: \"http://web:8000/ready\"}\n"
                "  other.ready: {probe: \"http://web:8000/ready\"}\n")
    impact = [up("web"), '{reading: ready, op: "==", value: 1}', '{reading: web.ready, op: "==", value: 1}',
              '{reading: other.ready, op: "==", value: 1}']
    # two services: web gets web.up and web.ready; `ready` and `other.ready` (prefix is no service) go to app
    p = read(tmp_path, doc([svc("web"), svc("worker")], impact=impact, extra=readings))
    assert ccf(p) == [("web", "web", True, [("web.up", 1), ("web.ready", 1)]),
                      ("app", None, False, [("ready", 1), ("other.ready", 1)])]
    # one service: all four are web's
    q = read(tmp_path, doc([svc("web")], impact=impact, extra=readings), "one.yaml")
    assert ccf(q) == [("web", "web", True, [("web.up", 1), ("ready", 1), ("web.ready", 1), ("other.ready", 1)])]


def test_no_impact_lines_means_no_customer_check_target(tmp_path):
    p = read(tmp_path, doc([svc("web"), svc("worker")]))
    assert ccf(p) == []
    assert "CustomerCheckFailing" not in {t.rule for t in targets(p)}


def test_customer_check_follows_its_app_wide_setting_and_off(tmp_path):
    lines = [up("web")]
    on = read(tmp_path, doc([svc("web")], impact=lines,
                            alerts="{sources: [{id: builtin, kind: builtin, rules: {CustomerCheckFailing: {for_s: 30}}}]}"))
    assert [dict(t.settings) for t in targets(on) if t.rule == "CustomerCheckFailing"] == [{"for_s": 30}]
    off = read(tmp_path, doc([svc("web")], impact=lines,
                             alerts="{sources: [{id: builtin, kind: builtin, rules: {CustomerCheckFailing: off}}]}"), "off.yaml")
    assert ccf(off) == []


def test_a_lines_own_for_s_is_kept_on_the_line(tmp_path):
    p = read(tmp_path, doc([svc("web")], impact=['{reading: web.up, op: ">=", value: 1, for_s: 45}']))
    t = [t for t in targets(p) if t.rule == "CustomerCheckFailing"][0]
    assert [(l.reading, l.op, l.value, l.for_s) for l in t.lines] == [("web.up", ">=", 1, 45)]


def test_a_service_named_app_is_refused_by_the_loader_so_no_fingerprint_can_collide(tmp_path):
    """Service `app` would share builtin/CustomerCheckFailing/app with the app-wide group; the loader (round 8) refuses it."""
    with pytest.raises(ProfileError, match="reserved"):
        read(tmp_path, doc([svc("app"), svc("web"), svc("worker")], impact=[up("app"), disk_line("/var/log/x")]))


def test_two_targets_with_one_name_are_still_refused_by_targets_as_an_invariant(tmp_path, monkeypatch):
    """The loader keeps the names apart; `targets` still refuses a (rule, target) it would list twice, naming both."""
    p = read(tmp_path, doc([svc("web")], impact=[up("web")]))
    real = settings_module._customer_targets
    monkeypatch.setattr(settings_module, "_customer_targets", lambda profile, declared: real(profile, declared) * 2)
    with pytest.raises(ValueError, match="two CustomerCheckFailing targets are both named `web`"):
        targets(p)


# ======================================================================================================================================
# The disk union (R6, R7, loader rule 3.2.9)
# ======================================================================================================================================
def disks_of(profile, rule="DiskFilling"):
    return [(t.target, t.service, (t.disk.path, t.disk.from_)) for t in targets(profile) if t.rule == rule]


def check_no_duplicate_disk(target_list):
    seen = [(t.rule, t.target) for t in target_list if t.rule in ("DiskFilling", "DiskFillingSoon")]
    assert len(seen) == len(set(seen)), f"a disk target appears twice: {seen}"


def disks_alert(*entries, rules="on", kit=False):
    return "{sources: [{id: builtin, kind: builtin, rules: %s, disks: [%s]}]}" % (rules, ", ".join(entries))


def test_the_same_path_from_disks_and_a_compress_logs_folder_is_one_target(tmp_path):
    p = read(tmp_path, doc([svc("web")], alerts=disks_alert('"/var/log/x"'), actions=[compress("cl", "/var/log/x")]))
    assert disks_of(p) == [("disk:/var/log/x", "web", ("/var/log/x", None))]
    assert disks_of(p, "DiskFillingSoon") == [("disk:/var/log/x", None, ("/var/log/x", None))]
    check_no_duplicate_disk(targets(p))


def test_known_bad_two_disk_targets_for_one_path_is_caught(tmp_path):
    p = read(tmp_path, doc([svc("web")], alerts=disks_alert('"/var/log/x"')))
    one = [t for t in targets(p) if t.rule == "DiskFilling"]
    assert len(one) == 1 and one[0].target == "disk:/var/log/x"
    with pytest.raises(AssertionError):
        check_no_duplicate_disk(targets(p) + one)


def test_one_disk_when_the_three_sources_spell_the_path_with_and_without_a_trailing_slash(tmp_path):
    p = read(tmp_path, doc([svc("web")],
                           impact=[disk_line("/var/log/x")],
                           alerts=disks_alert('"/var/log/x/"'),
                           actions=[compress("cl", '"/var/log/x/"'), fix_when("fx", "/var/log/x")]))
    assert disks_of(p) == [("disk:/var/log/x", "web", ("/var/log/x", None))]
    check_no_duplicate_disk(targets(p))
    for n, (in_disks, in_folder) in enumerate([("/var/log/x/", "/var/log/x"), ("/var/log/x", "/var/log/x/")]):
        q = read(tmp_path, doc([svc("web")], alerts=disks_alert(f'"{in_disks}"'),
                               actions=[compress("cl", f'"{in_folder}"')]), f"q{n}.yaml")
        assert [t[0] for t in disks_of(q)] == ["disk:/var/log/x"], (in_disks, in_folder)
        check_no_duplicate_disk(targets(q))
    # the loader refuses a reading name that is not in normal form, so only `disks` and folders carry a trailing slash
    for bad in ("/var/log/x/", "/var/log/x//"):
        with pytest.raises(ProfileError, match="normal form"):
            read(tmp_path, doc([svc("web")], impact=[disk_line(bad)]), "bad.yaml")


def test_the_root_path_keeps_its_slash_and_a_double_slash_is_the_root(tmp_path):
    p = read(tmp_path, doc([svc("web")], alerts=disks_alert('"/"'), actions=[compress("cl", '"//"')]))
    assert disks_of(p) == [("disk:/", "web", ("/", None))]
    q = read(tmp_path, doc([svc("web")], impact=[disk_line("/")]), "q.yaml")
    assert disks_of(q) == [("disk:/", None, ("/", None))]


def test_a_kit_entry_keeps_its_from_when_a_folder_names_the_same_path(tmp_path):
    p = read(tmp_path, doc([svc("web")], alerts=disks_alert("{path: /var/log/x/, from: kit}"),
                           actions=[compress("cl", "/var/log/x")], extra='prometheus: {url: "http://prometheus:9090"}\n'))
    assert disks_of(p) == [("disk:/var/log/x", "web", ("/var/log/x", "kit"))]


def test_a_disks_entry_is_never_given_a_service_unless_a_compress_logs_action_names_the_folder(tmp_path):
    p = read(tmp_path, doc([svc("web")], alerts=disks_alert('"/data"')))
    assert disks_of(p) == [("disk:/data", None, ("/data", None))]
    q = read(tmp_path, doc([svc("web")], impact=[disk_line("/data")]), "q.yaml")
    assert disks_of(q) == [("disk:/data", None, ("/data", None))]


def test_the_service_of_a_disk_is_the_single_target_service_of_a_compress_logs_action_on_it(tmp_path):
    two = [svc("web"), svc("worker")]
    # one action, two targets, one folder: not a single service
    a = read(tmp_path, doc(two, actions=[compress("cl", "/var/log/x", ("web", "worker"))]))
    assert disks_of(a) == [("disk:/var/log/x", None, ("/var/log/x", None))]
    # one action, a folder map: each folder has its own service
    b = read(tmp_path, doc(two, actions=['cl: {verb: compress_logs, targets: [web, worker], folder: {web: /a, worker: "/b/"}, '
                                         'ratio: 0.8, mode: watch}']), "b.yaml")
    assert disks_of(b) == [("disk:/a", "web", ("/a", None)), ("disk:/b", "worker", ("/b", None))]
    # two actions on one folder with the same single service: still that service
    c = read(tmp_path, doc(two, actions=[compress("c1", "/var/log/x"), compress("c2", "/var/log/x/")]), "c.yaml")
    assert disks_of(c) == [("disk:/var/log/x", "web", ("/var/log/x", None))]
    # two actions on one folder with different services: not a single service
    d = read(tmp_path, doc(two, actions=[compress("c1", "/var/log/x", ("web",)), compress("c2", "/var/log/x", ("worker",))]), "d.yaml")
    assert disks_of(d) == [("disk:/var/log/x", None, ("/var/log/x", None))]


def test_disk_service_health_follows_that_service(tmp_path):
    p = read(tmp_path, doc([svc("web", health=False)], actions=[compress("cl", "/var/log/x")]))
    t = [t for t in targets(p) if t.rule == "DiskFilling"][0]
    assert (t.service, t.health) == ("web", False)
    q = read(tmp_path, doc([svc("web")], actions=[compress("cl", "/var/log/x")]), "q.yaml")
    t = [t for t in targets(q) if t.rule == "DiskFilling"][0]
    assert (t.service, t.health) == ("web", True)


def test_disks_come_in_order_of_first_appearance_disks_then_folders_then_when_then_impact(tmp_path):
    p = read(tmp_path, doc([svc("web")],
                           impact=[disk_line("/i1"), disk_line("/d2"), disk_line("/w1")],
                           alerts=disks_alert('"/d1"', '"/d2"'),
                           actions=[compress("cl", "/f1"), compress("cl2", "/d1/"), fix_when("fx", "/w1"),
                                    fix_when("fy", "/w0")]))
    assert [t[0] for t in disks_of(p)] == ["disk:/d1", "disk:/d2", "disk:/f1", "disk:/w1", "disk:/w0", "disk:/i1"]
    assert [t[0] for t in disks_of(p, "DiskFillingSoon")] == [t[0] for t in disks_of(p)]


def test_each_disk_rule_follows_its_own_on_off_and_numbers(tmp_path):
    only_soon = read(tmp_path, doc([svc("web")], alerts=disks_alert('"/data"', rules="{DiskFilling: off}")))
    assert names(only_soon, "DiskFilling") == [] and names(only_soon, "DiskFillingSoon") == ["disk:/data"]
    both = read(tmp_path, doc([svc("web")], alerts=disks_alert('"/data"', rules="{DiskFilling: {above: 0.8}, DiskFillingSoon: {hours: 6}}")), "b.yaml")
    assert _by_target(both, "DiskFilling") == {"disk:/data": {"above": 0.8, "for_s": 60}}
    assert _by_target(both, "DiskFillingSoon") == {"disk:/data": {"hours": 6, "above": 0.8, "for_s": 3600}}
    none = read(tmp_path, doc([svc("web")]), "n.yaml")
    assert names(none, "DiskFilling") == [] and names(none, "DiskFillingSoon") == []


# ======================================================================================================================================
# One Target per (rule, target), each with its fingerprint
# ======================================================================================================================================
def check_unique_with_fingerprints(target_list, source="builtin"):
    keys = [(t.rule, t.target) for t in target_list]
    assert len(keys) == len(set(keys)), f"two targets for one (rule, target): {keys}"
    prints = [t.fingerprint for t in target_list]
    assert len(prints) == len(set(prints)), f"two targets with one fingerprint: {prints}"
    for t in target_list:
        assert t.fingerprint == f"{source}/{t.rule}/{t.target}", t


@pytest.mark.parametrize("path", list(GOLDEN), ids=lambda p: p.name)
def test_one_target_per_rule_and_target_each_with_its_fingerprint(path):
    check_unique_with_fingerprints(targets(load(path)))


def test_known_bad_two_targets_with_one_fingerprint_is_caught():
    one = targets(load(FILES / "x_good_rules_on.yaml"))
    check_unique_with_fingerprints(one)
    with pytest.raises(AssertionError):
        check_unique_with_fingerprints(one + [one[0]])
    twin = dataclasses.replace(one[1], rule=one[0].rule, target=one[0].target, fingerprint=one[0].fingerprint)
    with pytest.raises(AssertionError):
        check_unique_with_fingerprints(one + [twin])
    wrong = dataclasses.replace(one[0], fingerprint="builtin/ServiceDown/other")
    with pytest.raises(AssertionError):
        check_unique_with_fingerprints([wrong])


def test_the_fingerprint_starts_with_the_builtin_sources_own_id(tmp_path):
    p = read(tmp_path, doc([svc("web")], impact=[up("web")], alerts="{sources: [{id: core, kind: builtin}]}",
                           actions=[compress("cl", "/var/log/x")]))
    ts = targets(p)
    assert ts
    check_unique_with_fingerprints(ts, "core")
    assert {t.fingerprint for t in ts if t.rule in ("ServiceDown", "DiskFilling", "WatcherBlind")} == {
        "core/ServiceDown/web", "core/DiskFilling/disk:/var/log/x", "core/WatcherBlind/app"}


# ======================================================================================================================================
# Exclusions
# ======================================================================================================================================
def exclusion_profile(tmp_path):
    return read(tmp_path, doc(
        [svc("web"), svc("worker", health=False), svc("db", kind="external"), svc("ext", health=False, kind="external"),
         svc("proc", health=False, kind="process")],
        impact=[up("web"), up("db")],
        alerts=disks_alert('"/data"'),
        actions=[compress("cl", "/data")]))


# What each rule may target here, written by hand from the map (1.3, 3.2):
#   web: docker with health.  worker: docker without health.  db: external with health.  ext: external without health.
#   proc: a process without health.
EXPECTED_EXCLUSIONS = {
    "ServiceDown": ["web", "worker", "db", "proc"],            # not ext: external with no health
    "SlowResponses": ["web", "db"],                            # health only
    "CustomerCheckFailing": ["web", "db"],                     # one group per service with lines
    "CrashLooping": ["web", "worker", "proc"],                 # not db or ext: external
    "MemoryHigh": ["web", "worker", "proc"],
    "DiskFilling": ["disk:/data"],                             # app-only: never a service target
    "DiskFillingSoon": ["disk:/data"],
    "OutOfMemory": ["web", "worker", "proc"],
    "WatcherBlind": ["app"],
}


def check_exclusions(target_list):
    got = {rule: [t.target for t in target_list if t.rule == rule] for rule in TABLE_ORDER}
    assert got == EXPECTED_EXCLUSIONS


def test_exclusions_slow_needs_health_service_down_and_runtime_rules_skip_externals(tmp_path):
    check_exclusions(targets(exclusion_profile(tmp_path)))


def test_known_bad_a_slow_responses_target_for_a_service_with_no_health_is_caught(tmp_path):
    real = targets(exclusion_profile(tmp_path))
    template = next(t for t in real if t.rule == "SlowResponses")
    bad = dataclasses.replace(template, target="worker", service="worker", health=False, fingerprint="builtin/SlowResponses/worker")
    with pytest.raises(AssertionError):
        check_exclusions(real + [bad])


@pytest.mark.parametrize("rule, target, service", [
    ("ServiceDown", "ext", "ext"), ("CrashLooping", "db", "db"), ("MemoryHigh", "db", "db"), ("OutOfMemory", "ext", "ext"),
    ("DiskFilling", "web", "web"), ("DiskFillingSoon", "web", "web"), ("WatcherBlind", "web", "web"),
    ("CustomerCheckFailing", "worker", "worker"),
])
def test_known_bad_each_excluded_target_is_caught(tmp_path, rule, target, service):
    real = targets(exclusion_profile(tmp_path))
    bad = dataclasses.replace(real[0], rule=rule, target=target, service=service, fingerprint=f"builtin/{rule}/{target}")
    with pytest.raises(AssertionError):
        check_exclusions(real + [bad])


def test_health_flag_is_the_services_health(tmp_path):
    by = {(t.rule, t.target): t.health for t in targets(exclusion_profile(tmp_path))}
    assert by[("ServiceDown", "web")] is True and by[("ServiceDown", "worker")] is False
    assert by[("ServiceDown", "db")] is True and by[("ServiceDown", "proc")] is False
    assert by[("WatcherBlind", "app")] is False
    # the /data folder is compress_logs'd on web (which has health), so DiskFilling has service web; DiskFillingSoon has none
    assert by[("DiskFilling", "disk:/data")] is True and by[("DiskFillingSoon", "disk:/data")] is False


def test_off_is_allowed_on_an_external_service_and_removes_nothing_else(tmp_path):
    p = read(tmp_path, doc([svc("db", kind="external", rules="{ServiceDown: off, OutOfMemory: off}"), svc("web")]))
    assert names(p, "ServiceDown") == ["web"] and names(p, "OutOfMemory") == ["web"]


def test_an_app_wide_setting_never_gives_an_external_service_a_runtime_rule(tmp_path):
    p = read(tmp_path, doc([svc("db", kind="external"), svc("web")],
                           alerts="{sources: [{id: builtin, kind: builtin, rules: {MemoryHigh: {above: 0.8}, CrashLooping: {starts: 5}, OutOfMemory: on}}]}"))
    assert names(p, "MemoryHigh") == ["web"] and names(p, "CrashLooping") == ["web"] and names(p, "OutOfMemory") == ["web"]
    assert names(p, "ServiceDown") == ["db", "web"] and names(p, "SlowResponses") == ["db", "web"]


# ======================================================================================================================================
# The Target type
# ======================================================================================================================================
def test_target_is_frozen_and_its_settings_and_lines_cannot_change():
    p = load(FILES / "x_good_kit_disk.yaml")
    ts = targets(p)
    web = next(t for t in ts if t.rule == "CustomerCheckFailing")
    with pytest.raises(dataclasses.FrozenInstanceError):
        web.rule = "ServiceDown"
    with pytest.raises(TypeError):
        web.settings["for_s"] = 1
    assert isinstance(web.settings, MappingProxyType) and isinstance(web.lines, tuple)
    hash(web)


def test_every_target_has_every_setting_of_its_rule_and_the_right_extras():
    for path in GOLDEN:
        for t in targets(load(path)):
            assert isinstance(t, Target)
            assert set(t.settings) == set(RULES[t.rule]["settings"]), t.fingerprint
            assert t.severity == RULES[t.rule]["severity"]
            assert (t.rule == "CustomerCheckFailing") == bool(t.lines)
            assert (t.rule in ("DiskFilling", "DiskFillingSoon")) == (t.disk is not None)
            if t.disk is not None:
                assert t.target == f"disk:{t.disk.path}"
            assert isinstance(t.health, bool)


def test_order_is_table_order_then_services_in_file_order_then_disks_in_order_of_first_appearance():
    p = load(FILES / "x_good_kit_disk.yaml")
    keys = [(t.rule, t.target) for t in targets(p)]
    order = {name: i for i, name in enumerate(TABLE_ORDER)}
    assert [order[r] for r, _ in keys] == sorted(order[r] for r, _ in keys)
    assert [k for k in keys if k[0] == "MemoryHigh"] == [("MemoryHigh", "web"), ("MemoryHigh", "worker")]
    assert [k for k in keys if k[0] == "DiskFilling"] == [("DiskFilling", "disk:/var/log/notes"), ("DiskFilling", "disk:/")]


def submodules_loaded(root, package):
    """The submodules of `package` that importing it loads, found in a fresh interpreter."""
    code = ("import sys; sys.path.insert(0, %r); import %s; "
            "print(sorted(m for m in sys.modules if m.startswith(%r)))" % (str(root), package, package + "."))
    out = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, text=True, check=True).stdout.strip()
    return ast.literal_eval(out)


def test_watch_package_exports_target_and_targets_without_importing_another_watch_module():
    assert submodules_loaded(ROOT, "clockbot.watch") == ["clockbot.watch.settings"]
    import clockbot.watch as w
    assert w.Target is settings_module.Target and w.targets is settings_module.targets


def test_known_bad_the_import_check_sees_a_package_that_loads_a_sibling_module(tmp_path):
    pkg = tmp_path / "fakepkg"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("from . import settings, triggers\n")
    (pkg / "settings.py").write_text("X = 1\n")
    (pkg / "triggers.py").write_text("Y = 1\n")
    assert submodules_loaded(tmp_path, "fakepkg") == ["fakepkg.settings", "fakepkg.triggers"] != ["fakepkg.settings"]


# ======================================================================================================================================
# switched_off: targets the file declares whose rule is off for them (a reload tells rule_off from target_gone)
# ======================================================================================================================================
def check_switched_off(fn, tmp_path):
    two = [svc("web", rules="{ServiceDown: off}"), svc("worker", health=False)]
    a = read(tmp_path, doc(two, alerts="{sources: [{id: builtin, kind: builtin, rules: {SlowResponses: off}}]}"))
    # web's ServiceDown is off for web; SlowResponses is off app-wide, and worker (no health) never had one
    assert fn(a) == ["builtin/ServiceDown/web", "builtin/SlowResponses/web"]
    assert "builtin/ServiceDown/web" not in {t.fingerprint for t in targets(a)}
    assert "builtin/ServiceDown/worker" in {t.fingerprint for t in targets(a)}
    # web removed from the file: its fingerprints are in neither list
    b = read(tmp_path, doc([svc("worker", health=False)],
                           alerts="{sources: [{id: builtin, kind: builtin, rules: {SlowResponses: off}}]}"), "b.yaml")
    assert fn(b) == []
    assert not [t for t in targets(b) if t.target == "web"]


def test_switched_off_lists_declared_targets_whose_rule_is_off_and_a_removed_service_is_in_neither(tmp_path):
    check_switched_off(switched_off, tmp_path)


def test_known_bad_a_switched_off_that_also_returns_the_enabled_targets_is_caught(tmp_path):
    def with_enabled(profile):
        return [t.fingerprint for t in targets(profile)] + switched_off(profile)

    with pytest.raises(AssertionError):
        check_switched_off(with_enabled, tmp_path)


def test_switched_off_for_whole_rule_families_by_hand():
    # builtin `rules: off`: everything the file declares (web has health, worker has none; one impact line for web)
    assert switched_off(load(FILES / "x_good_free_hours_with_rules_off.yaml")) == [
        "builtin/ServiceDown/web", "builtin/ServiceDown/worker", "builtin/SlowResponses/web",
        "builtin/CustomerCheckFailing/web", "builtin/CrashLooping/web", "builtin/CrashLooping/worker",
        "builtin/MemoryHigh/web", "builtin/MemoryHigh/worker", "builtin/OutOfMemory/web", "builtin/OutOfMemory/worker",
        "builtin/WatcherBlind/app"]
    # {MemoryHigh: off, WatcherBlind: off}
    assert switched_off(load(FILES / "x_good_bare_off.yaml")) == [
        "builtin/MemoryHigh/web", "builtin/MemoryHigh/worker", "builtin/WatcherBlind/app"]
    # nothing off
    assert switched_off(load(FILES / "x_good_rules_on.yaml")) == []


def test_switched_off_disk_rules_and_a_file_with_no_builtin_source(tmp_path):
    p = read(tmp_path, doc([svc("web")], alerts=disks_alert('"/data/"', rules="{DiskFilling: off}")))
    assert switched_off(p) == ["builtin/DiskFilling/disk:/data"]
    assert names(p, "DiskFilling") == [] and names(p, "DiskFillingSoon") == ["disk:/data"]
    q = read(tmp_path, doc([svc("web")], impact=[up("web")],
                           alerts="{sources: [{id: am, kind: alertmanager, secret_env: AM_TOKEN, service_label: service}]}"),
             "q.yaml")
    assert switched_off(q) == [] and targets(q) == []


@pytest.mark.parametrize("path", list(GOLDEN), ids=lambda p: p.name)
def test_switched_off_never_overlaps_targets_and_lists_each_fingerprint_once(path):
    p = load(path)
    on = [t.fingerprint for t in targets(p)]
    off = switched_off(p)
    assert not set(on) & set(off) and len(off) == len(set(off))


# ======================================================================================================================================
# Round 2: a declared reading's own `service:` (M2), unknown rules (L1), the loader's disk path form (L2)
# ======================================================================================================================================


def test_a_declared_readings_service_key_puts_its_line_on_that_services_target(tmp_path):
    """`errors` has no `<svc>.` prefix but says `service: web`: it belongs to web (runbook and hold-offs), not to an
    app-wide page-only alert. `web.oops` has a prefix `web` but says `service: worker`: the key says whose logs it reads."""
    errors = "  errors: {log_count: ERROR, service: web}\n"
    oops = "  web.oops: {log_count: OOPS, service: worker}\n"
    ready = '  ready: {probe: "http://web:8000/ready"}\n'
    impact = [up("worker"), '{reading: errors, op: "<", value: 1}', '{reading: web.oops, op: "<", value: 1}',
              '{reading: ready, op: "==", value: 1}']
    p = read(tmp_path, doc([svc("web"), svc("worker")], impact=impact, extra="readings:\n" + errors + oops + ready))
    assert p.readings["errors"].service == "web" and p.readings["web.oops"].service == "worker"
    assert ccf(p) == [("web", "web", True, [("errors", 1)]),
                      ("worker", "worker", True, [("worker.up", 1), ("web.oops", 1)]),
                      ("app", None, False, [("ready", 1)])]
    # in a one-service app every line is that service's anyway
    one = read(tmp_path, doc([svc("web")], impact=impact[1:2], extra="readings:\n" + errors), "one.yaml")
    assert ccf(one) == [("web", "web", True, [("errors", 1)])]


def test_an_unknown_rule_is_refused_by_name_not_given_an_app_target(monkeypatch):
    """A rule that is not a service, customer, disk or WatcherBlind rule must not fall into the WatcherBlind branch."""
    future = {"severity": "warning", "where": ["app"], "settings": {}, "fixed": {}}
    monkeypatch.setattr(settings_module, "RULES", {**RULES, "FutureRule": future})
    monkeypatch.setattr(settings_module, "RULE_NAMES", tuple(RULE_NAMES) + ("FutureRule",))
    with pytest.raises(ValueError, match="FutureRule"):
        targets(load(FILES / "x_good_rules_on.yaml"))


@pytest.mark.parametrize("spelling, expected", [
    ("/var/log/x/", "/var/log/x"), ("/var//log/x", "/var/log/x"), ("/var/./log/x", "/var/log/x"), ("//", "/"),
    ("C:/", "C:/"), ("C:/data/", "C:/data")])
def test_disk_targets_use_the_loaders_own_path_form(tmp_path, spelling, expected):
    from clockbot.profile.schema import norm_disk_path
    assert norm_disk_path(spelling) == expected      # the loader's answer, written out by hand here
    p = read(tmp_path, doc([svc("web")], actions=[compress("cl", f'"{spelling}"')]))
    assert disks_of(p) == [(f"disk:{expected}", "web", (expected, None))]


def test_a_folder_spelled_with_a_double_slash_and_a_disks_entry_are_one_disk(tmp_path):
    p = read(tmp_path, doc([svc("web")], alerts=disks_alert('"/var/log/x"'), actions=[compress("cl", '"/var//log/x"')]))
    assert disks_of(p) == [("disk:/var/log/x", "web", ("/var/log/x", None))]
    check_no_duplicate_disk(targets(p))
