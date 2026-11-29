"""Part 5 contract tests for amendment (x): the closed rule table and the setup-file keys.

Written blind: from the design map (sections 1.3, 3.1-3.3), the lead's calls (p5-common.md) and the
defaults table (p5-defaults.json), never from the builder's code. Everything goes through
`clockbot.profile.load` and `ProfileError.reasons`, plus the one name the map gives the table:
`clockbot.profile.rules.RULES`.

How the checks are built:
- Every file in map section 3.3 exists here as `files/xc_bad_*.yaml` and must be refused with a
  reason that names its limit (a refusal alone is not enough: today's loader refuses most of these
  files too, as "unknown key", and that is the wrong reason).
- Every good file the map lists exists as `files/xc_good_*.yaml` and must load.
- Every default and range of the committed table is hit on both sides through the loader.
- The embedded copy of the table is pinned to the committed sha256, and the table's own `RULES` is
  hashed the same way.
"""
from __future__ import annotations

import hashlib
import importlib
import json
from collections.abc import Mapping
from pathlib import Path

import pytest

from clockbot.profile import ProfileError, load

HERE = Path(__file__).parent
FILES = HERE / "files"
REPO = HERE.parents[1]

COMMITTED_SHA256 = "39b65e1131950385b255e199529f870dce1c7efd2a6faa852432de5b2ba8ca65"
RULE_NAMES = ["ServiceDown", "SlowResponses", "CustomerCheckFailing", "CrashLooping", "MemoryHigh",
              "DiskFilling", "DiskFillingSoon", "OutOfMemory", "WatcherBlind"]

# A verbatim copy of build/specs/p5-defaults.json's `rules` and `service_keys` (compact, sorted).
DEFAULTS_JSON = (
    '{"rules":{"CrashLooping":{"fixed":{"clear_hold_s":60},"settings":{"starts":{"default":3,"hi":20,'
    '"hi_open":false,"lo":2,"lo_open":false}},"severity":"critical","where":["service","app"]},"Custo'
    'merCheckFailing":{"fixed":{"clear_hold_s":60,"release_holdoff_max_s":600},"settings":{"for_s":{"'
    'default":60,"hi":600,"hi_open":false,"lo":0,"lo_open":false}},"severity":"critical","where":["ap'
    'p"]},"DiskFilling":{"fixed":{"clear_hold_s":300,"clear_margin":0.05},"settings":{"above":{"defau'
    'lt":0.9,"hi":1,"hi_open":true,"lo":0,"lo_open":true},"for_s":{"default":60,"hi":600,"hi_open":fa'
    'lse,"lo":0,"lo_open":false}},"severity":"warning","where":["app"]},"DiskFillingSoon":{"fixed":{"'
    'clear_factor":2,"history_s":21600,"max_gap_s":300,"min_history_s":3600,"sample_every_s":60},"set'
    'tings":{"above":{"default":0.8,"hi":1,"hi_open":true,"lo":0,"lo_open":true},"for_s":{"default":3'
    '600,"hi":7200,"hi_open":false,"lo":600,"lo_open":false},"hours":{"default":4,"hi":24,"hi_open":f'
    'alse,"lo":1,"lo_open":false}},"severity":"warning","where":["app"]},"MemoryHigh":{"fixed":{"ceil'
    'ing":0.97,"clear_hold_s":120,"clear_margin":0.1,"flat_clear_s":600,"rise_min":0.02,"rise_window_'
    's":600},"settings":{"above":{"default":0.9,"hi":0.97,"hi_open":true,"lo":0,"lo_open":true},"for_'
    's":{"default":120,"hi":600,"hi_open":false,"lo":0,"lo_open":false}},"severity":"warning","where"'
    ':["service","app"]},"OutOfMemory":{"fixed":{"clear_hold_s":600},"settings":{},"severity":"warnin'
    'g","where":["service","app"]},"ServiceDown":{"fixed":{"b_min_down":6,"b_ticks":12,"b_window_s":1'
    '20,"clear_hold_s":60},"settings":{"for_s":{"default":20,"hi":600,"hi_open":false,"lo":0,"lo_open'
    '":false}},"severity":"critical","where":["service","app"]},"SlowResponses":{"fixed":{"b_min_frac'
    'tion":0.5,"b_needs_down_tick":true,"b_needs_slow_tick":true,"clear_hold_s":60,"clear_ratio":0.75'
    ',"release_holdoff_max_s":600},"settings":{"above_s":{"default":2.0,"hi":8,"hi_open":true,"lo":0,'
    '"lo_open":true},"for_s":{"default":60,"hi":600,"hi_open":false,"lo":0,"lo_open":false}},"severit'
    'y":"warning","where":["service","app"]},"WatcherBlind":{"fixed":{"clear_hold_s":60,"fire_hold_s"'
    ':20,"fire_ticks":3,"startup_holdoff_max_s":120},"settings":{},"severity":"critical","where":["ap'
    'p"]}},"service_keys":{"start_s":{"default":120,"hi":600,"hi_open":false,"lo":0,"lo_open":false}}'
    '}'
)
TABLE = json.loads(DEFAULTS_JSON)


def table_hash(rules, service_keys) -> str:
    text = json.dumps({"rules": rules, "service_keys": service_keys}, sort_keys=True,
                      separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# ---- helpers ---------------------------------------------------------------------------------

def refusal(path: Path):
    """The reasons `load` gives for a file, or a failure when it loads. Any other exception from
    the loader is a bug in the loader and fails loudly (never read as a refusal)."""
    try:
        load(path)
    except ProfileError as err:
        assert err.reasons, f"{path.name}: ProfileError with no reasons"
        return list(err.reasons)
    pytest.fail(f"{path.name} loaded, but the contract says it must be refused")


def loads(path: Path):
    try:
        return load(path)
    except ProfileError as err:
        shown = "; ".join(f"{r.path} line {r.line}: {r.message}" for r in err.reasons)
        pytest.fail(f"{path.name} must load but was refused: {shown}")


def message_text(reasons) -> str:
    return " | ".join(f"{r.path} {r.message}" for r in reasons).lower()


def wants(reasons, groups, label):
    """Every group is a list of alternatives; at least one alternative of each group must appear
    in the reasons' paths or messages (case-insensitive)."""
    text = message_text(reasons)
    for group in groups:
        if not any(alt.lower() in text for alt in group):
            pytest.fail(f"{label}: no reason names {' or '.join(map(repr, group))}. Reasons: "
                        + "; ".join(f"{r.path} line {r.line}: {r.message}" for r in reasons))


# ---- section 3.3: every known-bad file, refused with its named reason ------------------------

ALL_NINE = [[n] for n in RULE_NAMES]
ON_OFF_ONLY = [["on"], ["off"], ["only"]]
NUMBER_WORD = ["number", "numeric", "numbers", "integer", "float", "int "]

BAD = {
    # name -> groups of alternatives that the reasons must name
    "xc_bad_rule_name": ALL_NINE,
    "xc_bad_setting": [["above_s"], ["for_s"]],
    "xc_bad_above_s_high": [["above_s"], ["8"], ["0"]],
    "xc_bad_above_s_zero": [["above_s"], ["8"], ["0"]],
    "xc_bad_mem_ceiling": [["above"], ["0.97"]],
    "xc_bad_ratio": [["above"], ["1"], ["0"]],
    "xc_bad_for_s": [["for_s"], ["600"], ["0"]],
    "xc_bad_soon_hours": [["hours"], ["24"], ["1"]],
    "xc_bad_soon_for_s": [["for_s"], ["600"], ["7200"]],
    "xc_bad_bool_value": [["for_s"], NUMBER_WORD],
    "xc_bad_text_value": [["for_s"], NUMBER_WORD],
    "xc_bad_oom_settings": [["OutOfMemory"], *ON_OFF_ONLY],
    "xc_bad_blind_settings": [["WatcherBlind"], *ON_OFF_ONLY],
    "xc_bad_blind_on_service": [["WatcherBlind"], ["app-wide"], ["builtin"]],
    "xc_bad_app_rule_on_service": [["DiskFillingSoon"], ["app-wide"], ["builtin"]],
    "xc_bad_slow_no_health": [["SlowResponses"], ["health"]],
    "xc_bad_external_oom": [["OutOfMemory"], ["external"]],
    "xc_bad_external_mem": [["MemoryHigh"], ["external"]],
    "xc_bad_external_down_no_health": [["ServiceDown"], ["external"], ["health"]],
    "xc_bad_rules_off": [["off"], ["rules"]],
    "xc_bad_no_builtin": [["builtin"]],
    "xc_bad_two_builtin": [["builtin"], ["one", "at most", "only", "single", "two", "more than"]],
    "xc_bad_disk_relative": [["absolute"]],
    "xc_bad_disk_dotdot": [[".."]],
    "xc_bad_disk_dup": [["unique", "duplicate", "twice", "repeat", "more than once"]],
    "xc_bad_disk_17": [["16"]],
    "xc_bad_disk_kit_no_prom": [["prometheus"]],
    "xc_bad_disk_from": [["kit"], ["from"]],
    "xc_bad_disk_none": [["DiskFillingSoon"], ["disk"]],
    "xc_bad_impact_none": [["CustomerCheckFailing"], ["impact"]],
    "xc_bad_start_s": [["start_s"], ["600"], ["0"]],
    "xc_bad_free_hours_bool": [["free_hours"], ["accept"], ["quote", "quoted"]],
    "xc_bad_free_hours_word": [["free_hours"], ["accept"]],
    "xc_bad_free_hours_place": [["free_hours"]],
}


def test_every_bad_file_is_listed_here():
    on_disk = {p.stem for p in FILES.glob("xc_bad_*.yaml")}
    assert on_disk == set(BAD) | {"xc_bad_multi"}, (
        "a known-bad file exists with no named reason (or the reverse): "
        f"{sorted(on_disk ^ (set(BAD) | {'xc_bad_multi'}))}")


@pytest.mark.parametrize("name", sorted(BAD))
def test_known_bad_file_is_refused_with_its_named_reason(name):
    reasons = refusal(FILES / f"{name}.yaml")
    wants(reasons, BAD[name], name)
    # every reason points into the file: a 1-based line from the YAML node marks
    lines = [r.line for r in reasons]
    assert any(isinstance(n, int) and n >= 1 for n in lines), f"{name}: no reason has a line: {lines}"


def test_rule_name_reason_lists_all_nine_in_one_message():
    # "An unknown rule name fails and lists the eight rules and WatcherBlind": in one reason, so a
    # reader sees the whole list where the typo is.
    reasons = refusal(FILES / "xc_bad_rule_name.yaml")
    assert any(all(n in r.message for n in RULE_NAMES) for r in reasons), message_text(reasons)


def test_unknown_setting_reason_lists_that_rules_settings_only():
    reasons = refusal(FILES / "xc_bad_setting.yaml")
    hit = [r for r in reasons if "above_s" in r.message and "for_s" in r.message]
    assert hit, message_text(reasons)
    # it lists SlowResponses' two settings, not another rule's (`starts`, `hours`, `above `)
    assert not any("starts" in r.message or "hours" in r.message for r in hit), hit


def test_contradiction_names_both_lines():
    path = FILES / "xc_bad_rules_off.yaml"
    text = path.read_text(encoding="utf-8").splitlines()
    service_rules = next(i for i, l in enumerate(text, 1) if l.strip().startswith("rules:") and i < 9)
    app_rules = next(i for i, l in enumerate(text, 1) if "rules: off" in l)
    # the map says "names both lines" without saying which line of a source entry: the key's own line
    # or the line where the entry starts (its `- id:` line). Either names the builtin source.
    app_entry = max(i for i, l in enumerate(text[:app_rules], 1) if l.strip().startswith("- "))
    reasons = refusal(path)
    seen = " ".join(f"{r.line} {r.message}" for r in reasons)
    assert str(service_rules) in seen, f"line {service_rules} of {path.name} is not named; reasons: {seen}"
    assert str(app_rules) in seen or str(app_entry) in seen, (
        f"neither line {app_rules} nor line {app_entry} of {path.name} is named; reasons: {seen}")
    # F3 (sealed-rerun review): for a block-form builtin entry, the reason names the `rules:` key's
    # own line, so a reader lands on the `off` they must turn on.
    assert str(app_rules) in seen, f"the builtin source's `rules:` line {app_rules} is not named; reasons: {seen}"


def test_the_loader_collects_every_reason_and_does_not_stop_at_the_first():
    reasons = refusal(FILES / "xc_bad_multi.yaml")
    wants(reasons, [["above_s"], ["for_s"], ["start_s"]], "xc_bad_multi")
    assert len(reasons) >= 3, message_text(reasons)


# ---- section 3.3 good files: all must load --------------------------------------------------

GOOD = sorted(p.stem for p in FILES.glob("xc_good_*.yaml"))


def test_the_good_files_exist():
    assert len(GOOD) >= 14


@pytest.mark.parametrize("name", GOOD)
def test_good_file_loads(name):
    loads(FILES / f"{name}.yaml")


def test_sandbox_file_loads_unchanged():
    path = REPO / "sandbox" / "clockbot.yaml"
    assert path.exists(), "sandbox/clockbot.yaml is not on this base (it arrives with part 2)"
    loads(path)


def test_a_bad_twin_differs_from_its_good_twin_by_the_one_fault(tmp_path):
    # Known-bad check of the files themselves: the good file with the one fault planted is refused.
    good = (FILES / "xc_good_rules_on.yaml").read_text(encoding="utf-8")
    bad = good.replace("rules: on", "rules:\n        ServiceDown: {for_s: 700}")
    assert bad != good
    tmp = tmp_path / "twin.yaml"
    tmp.write_text(bad, encoding="utf-8")
    wants(refusal(tmp), [["for_s"], ["600"]], "planted twin")


# ---- the table: its hash, and every number through the loader --------------------------------

def test_embedded_defaults_match_the_committed_sha256():
    assert table_hash(TABLE["rules"], TABLE["service_keys"]) == COMMITTED_SHA256


def test_the_hash_check_goes_red_when_one_default_changes():
    # Known-bad: change one default and the hash differs (this is what the check catches).
    bent = json.loads(DEFAULTS_JSON)
    bent["rules"]["ServiceDown"]["settings"]["for_s"]["default"] = 21
    assert table_hash(bent["rules"], bent["service_keys"]) != COMMITTED_SHA256


def _rules_module():
    try:
        return importlib.import_module("clockbot.profile.rules")
    except ImportError as err:
        pytest.fail(f"clockbot.profile.rules is missing (map 3.1: the closed table lives there): {err}")


def _name(name):
    mod = _rules_module()
    if not hasattr(mod, name):
        pytest.fail(f"clockbot.profile.rules has no `{name}` (lead's answer Q1)")
    return getattr(mod, name)


def _plain_json(obj):
    """The tables are read-only (nested mappingproxy, which json cannot write); write them as dicts."""
    if isinstance(obj, Mapping):
        return dict(obj)
    raise TypeError(f"not JSON serializable: {type(obj).__name__}")


def test_RULES_deep_equals_the_committed_rules_table():
    rules = _name("RULES")
    assert json.loads(json.dumps(dict(rules), default=_plain_json)) == TABLE["rules"]      # rule name -> that rule's entry
    assert sorted(rules) == sorted(RULE_NAMES)


def test_RULES_is_read_only():
    rules = _name("RULES")
    with pytest.raises(TypeError):
        rules["ServiceDown"] = {}
    with pytest.raises(TypeError):
        del rules["ServiceDown"]


def test_SERVICE_KEYS_deep_equals_the_committed_service_keys():
    assert json.loads(json.dumps(dict(_name("SERVICE_KEYS")), default=_plain_json)) == TABLE["service_keys"]


def test_defaults_sha256_recomputes_the_committed_hash():
    assert _name("defaults_sha256")() == COMMITTED_SHA256


def test_a_changed_default_would_show_in_all_three_checks():
    """Known-bad: the deep-equal and the hash both go red when one default moves (shown on the
    embedded copy, so the checks above are known to discriminate)."""
    bent = json.loads(DEFAULTS_JSON)
    bent["rules"]["ServiceDown"]["settings"]["for_s"]["default"] = 21
    assert bent["rules"] != TABLE["rules"]
    assert table_hash(bent["rules"], bent["service_keys"]) != COMMITTED_SHA256


# -- boundaries, through the loader --------------------------------------------------------------

HEAD = "version: 1\napp: {name: notes}\n"
WEB_LINES = ('  web:\n    platform: {kind: docker, project: notes, service: web}\n'
             '    health: "http://web:8000/healthz"\n')


def build(level: str, rule: str | None, setting: str | None, value, service_key=None) -> str:
    """One file with one setting set. Rules that need something to watch get it (a disk, an
    impact line)."""
    v = json.dumps(value)  # YAML flow scalars: numbers, true, "text"
    extra_service = f"    start_s: {v}\n" if service_key == "start_s" else ""
    rules_in_service = ""
    rules_in_app = ""
    if rule is not None:
        entry = f"{{{setting}: {v}}}"
        if level == "service":
            rules_in_service = f"    rules:\n      {rule}: {entry}\n"
        else:
            rules_in_app = f"        {rule}: {entry}\n"
    disks = '      disks: ["/var/log/notes"]\n' if rule in ("DiskFilling", "DiskFillingSoon") else ""
    impact = ('impact:\n  - {reading: web.up, op: "==", value: 1}\n'
              if rule == "CustomerCheckFailing" else "")
    return (HEAD + "services:\n" + WEB_LINES + extra_service + rules_in_service + impact
            + "alerts:\n  sources:\n    - id: builtin\n      kind: builtin\n      rules:\n"
            + (rules_in_app if rules_in_app else "        ServiceDown: on\n") + disks)


def _fmt(x) -> str:
    return str(int(x)) if float(x) == int(x) else repr(float(x))


def _cases():
    out = []
    for rule, spec in TABLE["rules"].items():
        for setting, r in spec["settings"].items():
            levels = [lv for lv in ("service", "app") if lv in spec["where"]]
            for level in levels:
                lo, hi = r["lo"], r["hi"]
                valid = [r["default"]]
                valid.append(lo if not r["lo_open"] else None)
                valid.append(hi if not r["hi_open"] else None)
                if r["lo_open"]:
                    valid.append(0.001)
                if r["hi_open"]:
                    valid.append(round(hi - 0.001, 3))
                valid = [v for v in valid if v is not None]
                invalid = []
                invalid.append(lo - 1 if not r["lo_open"] else lo)
                invalid.append(hi + 1 if not r["hi_open"] else hi)
                if r["lo_open"]:
                    invalid.append(-1)
                for v in valid:
                    out.append(pytest.param(rule, setting, level, v, True, lo, hi,
                                            id=f"{level}-{rule}.{setting}={v}-ok"))
                for v in invalid:
                    out.append(pytest.param(rule, setting, level, v, False, lo, hi,
                                            id=f"{level}-{rule}.{setting}={v}-refused"))
                out.append(pytest.param(rule, setting, level, True, False, lo, hi,
                                        id=f"{level}-{rule}.{setting}=true-refused"))
    return out


@pytest.mark.parametrize("rule,setting,level,value,accepted,lo,hi", _cases())
def test_every_setting_range_is_enforced_on_both_sides(tmp_path, rule, setting, level, value,
                                                      accepted, lo, hi):
    path = tmp_path / "c.yaml"
    path.write_text(build(level, rule, setting, value), encoding="utf-8")
    if accepted:
        loads(path)
        return
    reasons = refusal(path)
    wants(reasons, [[setting]], f"{rule}.{setting}={value!r}")
    if value is True:
        wants(reasons, [NUMBER_WORD], f"{rule}.{setting}=true")  # a boolean where a number belongs
    else:
        # the whole limit is stated (amendment (b)): both ends appear
        wants(reasons, [[_fmt(lo)], [_fmt(hi)]], f"{rule}.{setting}={value!r}")


@pytest.mark.parametrize("value,accepted", [(0, True), (120, True), (600, True), (601, False),
                                            (-1, False), (4000, False), (12.5, False), (True, False),
                                            ("long", False)])
def test_start_s_is_a_whole_number_from_0_to_600(tmp_path, value, accepted):
    path = tmp_path / "c.yaml"
    path.write_text(build("service", None, None, value, service_key="start_s"), encoding="utf-8")
    if accepted:
        loads(path)
    elif isinstance(value, int) and not isinstance(value, bool):
        wants(refusal(path), [["start_s"], ["600"], ["0"]], f"start_s={value!r}")  # the whole limit
    else:
        wants(refusal(path), [["start_s"], NUMBER_WORD + ["whole"]], f"start_s={value!r}")


def test_service_key_default_table_has_only_start_s():
    assert list(TABLE["service_keys"]) == ["start_s"]
    spec = TABLE["service_keys"]["start_s"]
    assert (spec["default"], spec["lo"], spec["hi"]) == (120, 0, 600)


@pytest.mark.parametrize("rule", [r for r, s in TABLE["rules"].items() if "service" not in s["where"]])
def test_app_wide_rules_are_refused_under_a_service(tmp_path, rule):
    path = tmp_path / "c.yaml"
    entry = "off" if not TABLE["rules"][rule]["settings"] else \
        "{" + next(iter(TABLE["rules"][rule]["settings"])) + ": 30}"
    path.write_text(HEAD + "services:\n" + WEB_LINES + f"    rules:\n      {rule}: {entry}\n"
                    "alerts:\n  sources:\n    - {id: builtin, kind: builtin, rules: on}\n",
                    encoding="utf-8")
    wants(refusal(path), [[rule], ["app-wide"]], f"{rule} under a service")


def test_a_service_level_off_for_an_app_wide_rule_is_still_refused(tmp_path):
    # `off` is always allowed for a rule the service can have; WatcherBlind is not one of them
    path = FILES / "xc_bad_blind_on_service.yaml"
    wants(refusal(path), [["app-wide"]], path.name)


def test_the_eight_plus_one_names_are_the_tables_names():
    assert sorted(TABLE["rules"]) == sorted(RULE_NAMES)
