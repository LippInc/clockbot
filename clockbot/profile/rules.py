"""The closed table of Clockbot's built-in alert rules (amendment (x)).

Every default, range and fixed number is the committed table `evals/p5-defaults.json`; a test loads that file,
checks its sha256 and asserts that `RULES` equals it. A setup file can only set a rule's own settings inside the
ranges below; it can never add a rule or a setting. Nothing here reads the file system or the network.
"""
from __future__ import annotations

import hashlib
import json
import math
from types import MappingProxyType

from .schema import FrozenList

_RULES = {'ServiceDown': {'severity': 'critical',
                 'where': ['service', 'app'],
                 'settings': {'for_s': {'default': 20, 'lo': 0, 'hi': 600, 'lo_open': False, 'hi_open': False}},
                 'fixed': {'b_window_s': 120, 'b_ticks': 12, 'b_min_down': 6, 'clear_hold_s': 60}},
 'SlowResponses': {'severity': 'warning',
                   'where': ['service', 'app'],
                   'settings': {'above_s': {'default': 2.0, 'lo': 0, 'hi': 8, 'lo_open': True, 'hi_open': True},
                                'for_s': {'default': 60, 'lo': 0, 'hi': 600, 'lo_open': False, 'hi_open': False}},
                   'fixed': {'b_min_fraction': 0.5,
                             'b_needs_slow_tick': True,
                             'b_needs_down_tick': True,
                             'clear_ratio': 0.75,
                             'clear_hold_s': 60,
                             'release_holdoff_max_s': 600}},
 'CustomerCheckFailing': {'severity': 'critical',
                          'where': ['app'],
                          'settings': {'for_s': {'default': 60,
                                                 'lo': 0,
                                                 'hi': 600,
                                                 'lo_open': False,
                                                 'hi_open': False}},
                          'fixed': {'clear_hold_s': 60, 'release_holdoff_max_s': 600}},
 'CrashLooping': {'severity': 'critical',
                  'where': ['service', 'app'],
                  'settings': {'starts': {'default': 3, 'lo': 2, 'hi': 20, 'lo_open': False, 'hi_open': False}},
                  'fixed': {'clear_hold_s': 60}},
 'MemoryHigh': {'severity': 'warning',
                'where': ['service', 'app'],
                'settings': {'above': {'default': 0.9, 'lo': 0, 'hi': 0.97, 'lo_open': True, 'hi_open': True},
                             'for_s': {'default': 120, 'lo': 0, 'hi': 600, 'lo_open': False, 'hi_open': False}},
                'fixed': {'ceiling': 0.97,
                          'rise_min': 0.02,
                          'rise_window_s': 600,
                          'clear_margin': 0.1,
                          'clear_hold_s': 120,
                          'flat_clear_s': 600}},
 'DiskFilling': {'severity': 'warning',
                 'where': ['app'],
                 'settings': {'above': {'default': 0.9, 'lo': 0, 'hi': 1, 'lo_open': True, 'hi_open': True},
                              'for_s': {'default': 60, 'lo': 0, 'hi': 600, 'lo_open': False, 'hi_open': False}},
                 'fixed': {'clear_margin': 0.05, 'clear_hold_s': 300}},
 'DiskFillingSoon': {'severity': 'warning',
                     'where': ['app'],
                     'settings': {'hours': {'default': 4, 'lo': 1, 'hi': 24, 'lo_open': False, 'hi_open': False},
                                  'above': {'default': 0.8, 'lo': 0, 'hi': 1, 'lo_open': True, 'hi_open': True},
                                  'for_s': {'default': 3600,
                                            'lo': 600,
                                            'hi': 7200,
                                            'lo_open': False,
                                            'hi_open': False}},
                     'fixed': {'sample_every_s': 60,
                               'history_s': 21600,
                               'min_history_s': 3600,
                               'max_gap_s': 300,
                               'clear_factor': 2}},
 'OutOfMemory': {'severity': 'warning', 'where': ['service', 'app'], 'settings': {}, 'fixed': {'clear_hold_s': 600}},
 'WatcherBlind': {'severity': 'critical',
                  'where': ['app'],
                  'settings': {},
                  'fixed': {'fire_hold_s': 20, 'fire_ticks': 3, 'clear_hold_s': 60, 'startup_holdoff_max_s': 120}}}

_SERVICE_KEYS = {'start_s': {'default': 120, 'lo': 0, 'hi': 600, 'lo_open': False, 'hi_open': False}}


def _freeze(x):
    if isinstance(x, dict):
        return MappingProxyType({k: _freeze(v) for k, v in x.items()})
    if isinstance(x, list):
        return FrozenList(_freeze(v) for v in x)
    return x


def _thaw(x):
    if isinstance(x, (dict, MappingProxyType)):
        return {k: _thaw(v) for k, v in x.items()}
    if isinstance(x, (list, tuple)):
        return [_thaw(v) for v in x]
    return x


RULES = _freeze(_RULES)                # rule name -> severity, where, settings, fixed numbers (read-only)
SERVICE_KEYS = _freeze(_SERVICE_KEYS)  # the per-service keys that are not rules (`start_s`)
RULE_NAMES: tuple[str, ...] = tuple(_RULES)  # the eight rules and WatcherBlind, in table order
RULE_LIST = ", ".join(RULE_NAMES[:-1]) + " and " + RULE_NAMES[-1]


def defaults_sha256(rules=None, service_keys=None) -> str:
    """The table's own hash: sha256 of the sorted, compact JSON of {"rules", "service_keys"} (UTF-8)."""
    text = json.dumps({"rules": _thaw(RULES if rules is None else rules),
                       "service_keys": _thaw(SERVICE_KEYS if service_keys is None else service_keys)},
                      sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


_HINTS = {("SlowResponses", "above_s"): "a slower answer reads as down"}


def _number(x) -> str:
    return str(int(x)) if float(x) == int(x) else str(x)


def limit_words(rule: str, key: str) -> str:
    """The whole limit of one setting, in words (amendment (b))."""
    spec = RULES[rule]["settings"][key]
    lo, hi = _number(spec["lo"]), _number(spec["hi"])
    whole = isinstance(spec["default"], int)
    if spec["lo_open"] and spec["hi_open"]:
        words = f"a number above {lo} and below {hi}"
    else:
        words = f"{'a whole number' if whole else 'a number'} from {lo} to {hi}"
    hint = _HINTS.get((rule, key))
    if hint is None and key == "above" and "ceiling" in RULES[rule]["fixed"]:
        hint = f"{_number(RULES[rule]['fixed']['ceiling'])} is the fixed ceiling"
    return words + (f" ({hint})" if hint else "")


def setting_problem(rule: str, key: str, value) -> str | None:
    """Why `value` is not allowed for a setting of a rule, or None. The reason holds the whole limit."""
    spec = RULES[rule]["settings"][key]
    limit = limit_words(rule, key)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or (isinstance(value, float) and not math.isfinite(value)):
        return f"`{key}` must be a number: {limit}"
    if isinstance(spec["default"], int) and not isinstance(value, int):
        return f"`{key}` must be {limit}"
    lo, hi = spec["lo"], spec["hi"]
    low_ok = value > lo if spec["lo_open"] else value >= lo
    high_ok = value < hi if spec["hi_open"] else value <= hi
    if not (low_ok and high_ok):
        return f"`{key}` must be {limit}"
    return None


def effective_settings(profile, rule: str, service: str | None = None) -> dict | None:
    """What a rule runs with: the code default, then the builtin source's `rules`, then the service's `rules`.
    None when the rule is off (or the file has no builtin source). A rule with no settings answers `{}`. An unknown
    rule or service id raises KeyError. This does not say whether the rule can apply to the service (a service with
    no `health` has no SlowResponses, an external one has no runtime rules): the watch side (`settings.targets`)
    decides that."""
    if rule not in RULES:
        raise KeyError(f"no such rule: {rule}")
    if service is not None and service not in profile.services:
        raise KeyError(f"no such service: {service}")
    builtin = next((s for s in profile.alerts.sources if s.kind == "builtin"), None)
    if builtin is None or builtin.rules == "off":
        return None
    entries = [builtin.rules.get(rule) if isinstance(builtin.rules, dict) else None]
    if service is not None and "service" in RULES[rule]["where"] and service in profile.services:
        entries.append(profile.services[service].rules.get(rule))
    settings = {k: v["default"] for k, v in RULES[rule]["settings"].items()}
    on = True
    for entry in entries:
        if entry is None:
            continue
        on = entry != "off"
        if isinstance(entry, dict):
            settings.update(entry)
    return settings if on else None
