"""P5-1: amendment (x), the closed rule table. Every default is the committed table `evals/p5-defaults.json`; every
known-bad file in `tests/profile/files/` is refused by name."""
from __future__ import annotations

import copy
import hashlib
import json
import re
from pathlib import Path

import pytest

from clockbot.profile import ProfileError, load
# A plain import: `load.py` imports `rules.py`, so a missing table fails this whole module at collection. (The red-before run
# of the known-bad files was made on 171039a, before `load.py` imported the table; that is why they ran then.)
from clockbot.profile.rules import RULE_NAMES, RULES, SERVICE_KEYS, defaults_sha256

HERE = Path(__file__).parent
FILES = HERE / "files"
TABLE_FILE = HERE.parents[1] / "evals" / "p5-defaults.json"
COMMITTED_SHA256 = "39b65e1131950385b255e199529f870dce1c7efd2a6faa852432de5b2ba8ca65"


def hash_of(rules, service_keys) -> str:
    """The table's own hash rule: sha256 of the sorted, compact JSON of {"rules", "service_keys"}."""
    text = json.dumps({"rules": rules, "service_keys": service_keys}, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def thaw(x):
    if isinstance(x, dict) or hasattr(x, "keys"):
        return {k: thaw(v) for k, v in x.items()}
    if isinstance(x, (list, tuple)):
        return [thaw(v) for v in x]
    return x


# ---- the table: RULES is the committed defaults ----------------------------------------------------------------------------------------
def test_the_committed_table_hashes_to_the_constant():
    table = json.loads(TABLE_FILE.read_text(encoding="utf-8"))
    assert hash_of(table["rules"], table["service_keys"]) == COMMITTED_SHA256
    assert table["sha256"] == COMMITTED_SHA256


def test_rules_deep_equal_the_committed_table_and_hash_to_the_constant():
    table = json.loads(TABLE_FILE.read_text(encoding="utf-8"))
    assert RULES == table["rules"]
    assert SERVICE_KEYS == table["service_keys"]
    assert thaw(RULES) == table["rules"]
    assert defaults_sha256() == COMMITTED_SHA256
    assert list(RULE_NAMES) == ["ServiceDown", "SlowResponses", "CustomerCheckFailing", "CrashLooping", "MemoryHigh",
                                "DiskFilling", "DiskFillingSoon", "OutOfMemory", "WatcherBlind"]


def test_the_table_cannot_be_changed_from_outside():
    assert RULES is not None
    with pytest.raises(TypeError):
        RULES["ServiceDown"] = {}
    with pytest.raises(TypeError):
        RULES["ServiceDown"]["settings"]["for_s"]["default"] = 1
    with pytest.raises(TypeError):
        RULES["ServiceDown"]["where"].append("x")


def test_one_changed_default_or_one_changed_byte_changes_the_hash():
    """The checks above bite: a plant in the table, or in the JSON text, is not the committed hash."""
    mine = thaw(RULES)
    mine["ServiceDown"]["settings"]["for_s"]["default"] = 21
    assert hash_of(mine, thaw(SERVICE_KEYS)) != COMMITTED_SHA256 and defaults_sha256(mine, thaw(SERVICE_KEYS)) != COMMITTED_SHA256
    text = TABLE_FILE.read_text(encoding="utf-8")
    assert '"default": 2.0' in text
    changed = json.loads(text.replace('"default": 2.0', '"default": 2.5', 1))
    assert hash_of(changed["rules"], changed["service_keys"]) != COMMITTED_SHA256
    other = copy.deepcopy(thaw(SERVICE_KEYS))
    other["start_s"]["hi"] = 601
    assert hash_of(thaw(RULES), other) != COMMITTED_SHA256


# ---- every known-bad file is refused by name -----------------------------------------------------------------------------------------
EIGHT = ("ServiceDown", "SlowResponses", "CustomerCheckFailing", "CrashLooping", "MemoryHigh", "DiskFilling",
         "DiskFillingSoon", "OutOfMemory", "WatcherBlind")
R = "alerts.sources.0.rules."
BAD = [
    ("x_bad_rule_name", R + "SlowResponse", ("unknown rule", "`SlowResponse`") + EIGHT),
    ("x_bad_setting", R + "SlowResponses.above", ("unknown setting", "SlowResponses takes", "`above_s`", "`for_s`")),
    ("x_bad_above_s_high", R + "SlowResponses.above_s", ("`above_s`", "above 0 and below 8", "slower answer")),
    ("x_bad_above_s_zero", R + "SlowResponses.above_s", ("`above_s`", "above 0 and below 8")),
    ("x_bad_mem_ceiling", R + "MemoryHigh.above", ("`above`", "above 0 and below 0.97", "ceiling")),
    ("x_bad_ratio", R + "DiskFilling.above", ("`above`", "above 0 and below 1")),
    ("x_bad_for_s", R + "ServiceDown.for_s", ("`for_s`", "whole number from 0 to 600")),
    ("x_bad_soon_hours", R + "DiskFillingSoon.hours", ("`hours`", "whole number from 1 to 24")),
    ("x_bad_soon_for_s", R + "DiskFillingSoon.for_s", ("`for_s`", "whole number from 600 to 7200")),
    ("x_bad_bool_value", R + "ServiceDown.for_s", ("`for_s`", "must be a number")),
    ("x_bad_oom_settings", R + "OutOfMemory", ("OutOfMemory", "takes `on` or `off` only")),
    ("x_bad_blind_on_service", "services.web.rules.WatcherBlind", ("WatcherBlind", "app-wide", "builtin source's `rules`")),
    ("x_bad_app_rule_on_service", "services.web.rules.DiskFillingSoon", ("DiskFillingSoon", "app-wide", "builtin source's `rules`")),
    ("x_bad_slow_no_health", "services.worker.rules.SlowResponses", ("worker has no health", "SlowResponses")),
    ("x_bad_external_oom", "services.pay.rules.OutOfMemory", ("pay", "external", "OutOfMemory", "no runtime readings")),
    ("x_bad_external_oom", "services.pay.rules.MemoryHigh", ("pay", "external", "MemoryHigh", "no runtime readings")),
    ("x_bad_external_down", "services.pay.rules.ServiceDown", ("pay", "external", "no health", "ServiceDown")),
    ("x_bad_rules_off", "services.web.rules", ("services.web.rules", "line 8", "rules: off", "line 15")),
    ("x_bad_no_builtin", "services.web.rules", ("services.web.rules", "line 8", "no builtin source", "alerts.sources")),
    ("x_bad_two_builtin", "alerts.sources.1", ("one builtin source", "line 14")),
    ("x_bad_disk_relative", "alerts.sources.0.disks.0.path", ("absolute",)),
    ("x_bad_disk_dotdot", "alerts.sources.0.disks.0.path", ("`..`",)),
    ("x_bad_disk_dup", "alerts.sources.0.disks.1", ("`/var/log`", "twice", "unique")),
    ("x_bad_disk_17", "alerts.sources.0.disks", ("at most 16",)),
    ("x_bad_disk_kit_no_prom", "alerts.sources.0.disks.0", ("entry 1", "`/`", "from: kit", "`prometheus` block")),
    ("x_bad_disk_from", "alerts.sources.0.disks.0.from", ("`from`", "kit")),
    ("x_bad_disk_none", R + "DiskFillingSoon", ("DiskFillingSoon", "no disk to watch", "`disks`", "compress_logs")),
    ("x_bad_impact_none", R + "CustomerCheckFailing", ("CustomerCheckFailing", "no `impact`")),
    ("x_bad_start_s", "services.web.start_s", ("`start_s`", "whole number from 0 to 600")),
    ("x_bad_free_hours_bool", "alerts.sources.0.free_hours", ("`free_hours`", "`accept`", "quote")),
    ("x_bad_free_hours_place", "alerts.sources.0.free_hours", ("unknown key",)),
    # mine
    ("x_bad_rule_value_text", R + "MemoryHigh", ("MemoryHigh", "`on`, `off` or a map")),
    ("x_bad_setting_text", R + "ServiceDown.for_s", ("`for_s`", "must be a number")),
    ("x_bad_setting_fraction", R + "ServiceDown.for_s", ("`for_s`", "whole number from 0 to 600")),
    ("x_bad_rules_value", "alerts.sources.0.rules", ("`rules`", "`on`", "`off`", "map of rule name")),
    ("x_bad_service_rules_list", "services.web.rules", ("`rules`", "map of rule name")),
    ("x_bad_free_hours_other", "alerts.sources.0.free_hours", ("`free_hours`", "`accept`")),
    ("x_bad_start_s_text", "services.web.start_s", ("`start_s`", "whole number from 0 to 600")),
]


def reasons_of(name: str):
    with pytest.raises(ProfileError) as e:
        load(FILES / f"{name}.yaml")
    return e.value.reasons


@pytest.mark.parametrize("name,path,fragments", BAD, ids=[f"{b[0]}-{b[1].rsplit('.', 1)[-1]}" for b in BAD])
def test_a_known_bad_file_is_refused_with_its_named_reason(name, path, fragments):
    reasons = reasons_of(name)
    hits = [r for r in reasons if r.path == path and all(f in r.message for f in fragments)]
    assert hits, f"{name}: no reason at {path!r} holding {fragments}; got:\n" + "\n".join(str(r) for r in reasons)
    assert hits[0].line is not None


def test_every_bad_file_in_the_folder_is_in_the_table():
    on_disk = {p.stem for p in FILES.glob("x_bad_*.yaml")}
    assert on_disk == {b[0] for b in BAD}


def test_a_bad_file_reports_only_its_own_mistake():
    """One mistake in the file, one named reason: the rule checks do not pile on a clean file."""
    for name in ("x_bad_rule_name", "x_bad_above_s_high", "x_bad_for_s", "x_bad_oom_settings", "x_bad_blind_on_service",
                 "x_bad_two_builtin", "x_bad_disk_dup", "x_bad_start_s", "x_bad_free_hours_bool"):
        assert len(reasons_of(name)) == 1, (name, [str(r) for r in reasons_of(name)])


# ---- good files load ---------------------------------------------------------------------------------------------------------------------
GOOD_FILES = ["x_good_no_alerts", "x_good_rules_on", "x_good_bare_off", "x_good_free_hours_with_rules_off", "x_good_kit_disk",
              "x_good_bounds", "x_good_bounds_low"]


@pytest.mark.parametrize("name", GOOD_FILES)
def test_a_good_file_loads(name):
    assert load(FILES / f"{name}.yaml").services


def test_a_file_with_no_alerts_key_has_the_builtin_source_all_on():
    p = load(FILES / "x_good_no_alerts.yaml")
    assert [(s.kind, s.rules) for s in p.alerts.sources] == [("builtin", "on")]
    assert p.services["web"].start_s == 90 and p.services["worker"].start_s == 120  # the table's default
    assert p.rule_settings("ServiceDown", "web") == {"for_s": 20}
    assert p.rule_settings("SlowResponses", "web") == {"above_s": 3.0, "for_s": 60}
    assert p.rule_settings("MemoryHigh", "web") == {"above": 0.93, "for_s": 120}
    assert p.rule_settings("OutOfMemory", "web") is None  # off


def test_rules_on_reads_as_the_word_on_and_a_bare_off_reads_back_as_the_word_off():
    assert load(FILES / "x_good_rules_on.yaml").alerts.sources[0].rules == "on"
    p = load(FILES / "x_good_bare_off.yaml")  # YAML reads a bare `off` as false: the loader turns it back
    assert p.services["web"].rules == {"MemoryHigh": "off"}
    assert p.alerts.sources[0].rules == {"MemoryHigh": "off", "WatcherBlind": "off"}
    assert p.rule_settings("MemoryHigh", "web") is None and p.rule_settings("WatcherBlind") is None
    assert p.rule_settings("MemoryHigh", "worker") is None  # the app-wide off covers every service
    assert p.rule_settings("ServiceDown", "worker") == {"for_s": 20}


def test_precedence_is_the_code_default_then_the_builtin_source_then_the_service():
    p = load(FILES / "x_good_bounds.yaml")
    assert p.rule_settings("ServiceDown") == {"for_s": 600}                 # app-wide
    assert p.rule_settings("ServiceDown", "web") == {"for_s": 0}            # the service wins
    assert p.rule_settings("ServiceDown", "worker") == {"for_s": 600}
    assert p.rule_settings("SlowResponses", "web") == {"above_s": 0.1, "for_s": 600}
    assert p.rule_settings("SlowResponses", "worker") == {"above_s": 7.9, "for_s": 60}  # app above_s, default for_s
    assert p.rule_settings("DiskFilling") == {"above": 0.99, "for_s": 600}
    assert p.rule_settings("DiskFillingSoon") == {"hours": 24, "above": 0.01, "for_s": 7200}
    assert p.rule_settings("WatcherBlind") is None and p.rule_settings("OutOfMemory", "worker") == {}


def test_free_hours_beside_rules_off_and_the_kit_disk_are_kept():
    p = load(FILES / "x_good_free_hours_with_rules_off.yaml")
    b = p.alerts.sources[0]
    assert b.rules == "off" and b.free_hours == "accept"
    assert p.rule_settings("ServiceDown", "web") is None
    d = load(FILES / "x_good_kit_disk.yaml").alerts.sources[0].disks
    assert [(x.path, x.from_) for x in d] == [("/var/log/notes", None), ("/", "kit")]


def test_the_sandbox_draft_loads_unchanged():
    """The round 5 draft of the shop's file (no `rules` keys) is still good (its only refusal is the L1 reading)."""
    from tests.profile.test_loader_round5 import DRAFT, L1_LINE
    import tempfile
    with tempfile.TemporaryDirectory() as d:
        (Path(d) / "sandbox").mkdir()
        f = Path(d) / "sandbox" / "clockbot.yaml"
        f.write_text(DRAFT.read_text(encoding="utf-8").replace(L1_LINE, ""), encoding="utf-8")
        p = load(f)
    assert p.alerts.sources[0].rules == "off" and p.services["shop"].start_s == 120 and p.services["shop"].rules == {}


def test_a_dumped_profile_with_rules_disks_and_start_s_validates_again():
    from clockbot.profile import Profile
    for name in ("x_good_bounds", "x_good_kit_disk", "x_good_bare_off", "x_good_free_hours_with_rules_off"):
        p = load(FILES / f"{name}.yaml")
        assert Profile.model_validate(p.model_dump()) == p, name


def test_the_closed_names_are_listed_in_the_unknown_rule_reason_in_table_order():
    msg = next(r.message for r in reasons_of("x_bad_rule_name") if r.path.endswith("SlowResponse"))
    assert [m for m in re.findall(r"[A-Z][A-Za-z]+", msg) if m in EIGHT] == list(EIGHT)


def test_a_whole_number_setting_refuses_a_fraction_and_a_float_setting_takes_an_integer(tmp_path):
    from tests.profile.test_loader_unit import GOOD, write
    base = GOOD + "alerts:\n  sources: [{id: builtin, kind: builtin, rules: {SlowResponses: {above_s: 3}, MemoryHigh: {above: 1}}}]\n"
    with pytest.raises(ProfileError) as e:
        load(write(tmp_path, base))
    reasons = e.value.reasons
    assert [r.path for r in reasons] == ["alerts.sources.0.rules.MemoryHigh.above"]  # above_s: 3 is fine, above: 1 is the ceiling's wrong side


def test_a_loaded_disk_entry_exposes_path_and_from_underscore(tmp_path):
    """The readings lane (host.py) reads `.path` and `.from_` off each `disks` entry; the YAML key is `from`."""
    from tests.profile.test_loader_unit import GOOD, write
    text = GOOD + 'alerts:\n  sources: [{id: builtin, kind: builtin, disks: ["/var/log/notes", {path: /, from: kit}, {path: /data}]}]\nprometheus: {url: "http://p:9090"}\n'
    entries = load(write(tmp_path, text)).alerts.sources[0].disks
    assert [(d.path, d.from_) for d in entries] == [("/var/log/notes", None), ("/", "kit"), ("/data", None)]
    assert all(hasattr(d, "path") and hasattr(d, "from_") for d in entries)
    assert not hasattr(entries[1], "from")  # the keyword is not an attribute name
