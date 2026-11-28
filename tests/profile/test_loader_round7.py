"""Loader round 7: amendment (z32), a declared probe reading must fit the tick's 8 s probe budget."""
from __future__ import annotations

import pytest

from clockbot.profile import load
from tests.profile.test_loader_round5 import probe, svcs, dk
from tests.profile.test_loader_unit import named, plus, refused, run_line, write


def total_message(tmp_path, extra: str):
    return named(refused(tmp_path, probe(extra)), "readings.web.p", "web.p:")


def test_the_defaults_fit_the_budget_and_total_three_seconds(tmp_path):
    r = load(write(tmp_path, probe(""))).readings["web.p"]
    assert (r.samples, r.timeout_s, r.gap_s) == (1, 3.0, 1.0)
    assert r.samples * r.timeout_s + (r.samples - 1) * r.gap_s == 3.0  # one 3 s sample, no gaps: well inside 8 s


def test_samples_three_with_the_default_timeout_and_gap_is_refused_naming_the_numbers(tmp_path):
    r = total_message(tmp_path, ", samples: 3")
    assert ("samples 3 x timeout_s 3 + 2 gaps x 1 s = 11 s; a probe reading must finish within 8 s, "
            "the tick's probe budget") in r.message


@pytest.mark.parametrize("extra,total", [
    (", samples: 5, timeout_s: 1, gap_s: 0.7525", "8.01"),
    (", samples: 2, timeout_s: 4, gap_s: 0.1", "8.1"),
    (", samples: 1, timeout_s: 10", "10"),
    (", samples: 5, fail_min: 5, gap_s: 5, timeout_s: 10", "70"),
    (", samples: 2, timeout_s: 3.95, gap_s: 0.2", "8.1"),
])
def test_a_probe_reading_over_eight_seconds_is_refused_with_its_total(tmp_path, extra, total):
    r = total_message(tmp_path, extra)
    assert f"= {total} s" in r.message and "within 8 s" in r.message and "probe budget" in r.message
    assert "timeout_s" in r.message and "gap" in r.message and "samples" in r.message


@pytest.mark.parametrize("extra", [
    ", samples: 5, timeout_s: 1, gap_s: 0.75",          # 5 + 4 x 0.75 = 8.0: the boundary loads
    ", samples: 2, timeout_s: 3.95, gap_s: 0.1",        # 7.9 + 0.1 = 8.0
    ", samples: 1, timeout_s: 8",                        # one 8 s sample
    ", samples: 3, timeout_s: 2, gap_s: 1",              # 6 + 2 = 8
    ", samples: 3, fail_min: 2, gap_s: 0.3, timeout_s: 1",  # the sandbox's 3.6 s
])
def test_a_probe_reading_up_to_eight_seconds_loads(tmp_path, extra):
    assert load(write(tmp_path, probe(extra))).readings["web.p"]


def test_only_a_probe_reading_has_a_budget(tmp_path):
    text = svcs(dk("web")) + "readings:\n  web.e: {log_count: x}\n"
    assert load(write(tmp_path, text)).readings["web.e"].kind == "log_count"


# ---- z13 on this loader: samples 1-5 and fail_min 1..samples (review L1) -----------------------------------------------------------
@pytest.mark.parametrize("extra,field,words", [
    (", samples: 0", "samples", "from 1 to 5"), (", samples: 6", "samples", "from 1 to 5"),
    (", fail_min: 0", "fail_min", "from 1"), (", samples: 3, fail_min: 4", "fail_min", "`samples` 3"),
])
def test_z13_ranges_are_refused_by_name(tmp_path, extra, field, words):
    named(refused(tmp_path, probe(extra)), f"readings.web.p.{field}", f"`{field}`", words)


# ==== P5-1 review LOW-1: a huge integer is refused with the limit, never a traceback =========================================================
BIG = "9" * 400


@pytest.mark.parametrize("setting,words", [("ServiceDown: {for_s: %s}", "from 0 to 600"), ("ServiceDown: {for_s: -%s}", "from 0 to 600"),
                                           ("MemoryHigh: {above: %s}", "above 0 and below 0.97"), ("CrashLooping: {starts: -%s}", "from 2 to 20")])
def test_a_huge_integer_setting_is_refused_with_the_whole_limit(tmp_path, setting, words):
    text = ("version: 1\napp: {name: a}\nservices:\n  web: {platform: {kind: docker, project: n, service: web}, health: 'http://w/h'}\n"
            "alerts:\n  sources: [{id: builtin, kind: builtin, rules: {" + (setting % BIG) + "}}]\n")
    reasons = refused(tmp_path, text)
    assert len(reasons) == 1 and words in reasons[0].message, [str(r) for r in reasons]


def test_a_huge_integer_in_impact_or_when_is_refused_not_a_crash(tmp_path):
    text = ("version: 1\napp: {name: a}\nservices:\n  web: {platform: {kind: docker, project: n, service: web}, health: 'http://w/h'}\n"
            "impact:\n  - {reading: web.up, op: '>=', value: " + BIG + "}\n")
    named(refused(tmp_path, text), "impact.0.value", "finite number")


# ==== P5-1 review LOW-2: a service map of `off` entries only is no contradiction =================================================
def with_services_rules(rules: str, sources: str) -> str:
    return ("version: 1\napp: {name: a}\nservices:\n  web: {platform: {kind: docker, project: n, service: web}, health: 'http://w/h', "
            "rules: " + rules + "}\nalerts:\n  sources: [" + sources + "]\n")


@pytest.mark.parametrize("sources", ["{id: builtin, kind: builtin, rules: off}", "{id: am, kind: alertmanager, secret_env: AM_SECRET}"])
def test_a_service_rules_map_of_off_entries_loads_without_rules_or_without_a_builtin_source(tmp_path, sources):
    p = load(write(tmp_path, with_services_rules("{OutOfMemory: off, MemoryHigh: off}", sources)))
    assert p.services["web"].rules == {"OutOfMemory": "off", "MemoryHigh": "off"}


@pytest.mark.parametrize("rules", ["{OutOfMemory: on}", "{MemoryHigh: {above: 0.8}}", "{OutOfMemory: off, ServiceDown: on}"])
@pytest.mark.parametrize("sources,words", [("{id: builtin, kind: builtin, rules: off}", "rules: off"),
                                           ("{id: am, kind: alertmanager, secret_env: AM_SECRET}", "no builtin source")])
def test_an_on_or_settings_entry_is_still_a_contradiction(tmp_path, rules, sources, words):
    named(refused(tmp_path, with_services_rules(rules, sources)), "services.web.rules", "services.web.rules", words)


# ==== P5-1 review LOW-3: four refusals that told the owner nothing about what to write ====================================================
def builtin_file(extra: str, source: str = "{id: builtin, kind: builtin%s}") -> str:
    return ("version: 1\napp: {name: a}\nservices:\n  web: {platform: {kind: docker, project: n, service: web}}\n"
            "alerts:\n  sources: [" + source % extra + "]\nprometheus: {url: 'http://p:9090'}\n")


@pytest.mark.parametrize("disks,path,fragments", [
    ("/var/log", "alerts.sources.0.disks", ("`disks` is a list", "disks: [/var/log]")),
    ("[null]", "alerts.sources.0.disks.0", ("`disks` entry 1", "a path", "{path: /var/log, from: kit}")),
    ("[5]", "alerts.sources.0.disks.0", ("`disks` entry 1", "a path")),
    ("[{path: /, from: host}]", "alerts.sources.0.disks.0.from", ("`from`", "only `kit`", "leave `from` out")),
    ("[{path: /, from: 5}]", "alerts.sources.0.disks.0.from", ("`from`", "only `kit`")),
])
def test_a_bad_disks_value_says_what_to_write(tmp_path, disks, path, fragments):
    r = named(refused(tmp_path, builtin_file(f", disks: {disks}")), path, *fragments)
    for leak in ("Input should be", "Disk", "instance of", "dictionary"):
        assert leak not in r.message, r.message


def test_free_hours_on_another_source_says_where_it_goes(tmp_path):
    text = builtin_file("", "{id: am, kind: alertmanager, secret_env: AM_SECRET%s, free_hours: accept}")
    named(refused(tmp_path, text), "alerts.sources.0.free_hours", "unknown key `free_hours`", "builtin source")


@pytest.mark.parametrize("value,fits", [("yes", True), ("true", True), ("always", False), ("'no'", False)])
def test_the_free_hours_boolean_hint_comes_only_with_a_boolean(tmp_path, value, fits):
    m = named(refused(tmp_path, builtin_file(f", free_hours: {value}")), "alerts.sources.0.free_hours", "`accept`").message
    assert ("YAML boolean" in m) is (value in ("yes", "true")), m


# ==== P5-1 review LOW-4: a disk path is stored without its trailing slash ============================================================
def test_a_disk_path_is_stored_normalized_so_one_disk_is_one_reading(tmp_path):
    p = load(write(tmp_path, builtin_file(', disks: ["/var/log/", "/data//", "/", "//x///", {path: /opt/, from: kit}]')))
    assert [d.path for d in p.alerts.sources[0].disks] == ["/var/log", "/data", "/", "/x", "/opt"]  # (round 9) a repeated slash collapses too


def test_a_slash_variant_of_a_disk_path_is_a_duplicate(tmp_path):
    named(refused(tmp_path, builtin_file(', disks: ["/var/log", "/var/log/"]')), "alerts.sources.0.disks.1", "`/var/log`", "twice")
    named(refused(tmp_path, builtin_file(', disks: ["/", "//"]')), "alerts.sources.0.disks.1", "`/`", "twice")


def test_a_windows_disk_root_keeps_its_slash(tmp_path):
    d = load(write(tmp_path, builtin_file(', disks: ["C:/", "D:/logs/"]'))).alerts.sources[0].disks
    assert [x.path for x in d] == ["C:/", "D:/logs"]


# ==== P5-1 review LOW-5: rule_settings names an unknown service ======================================================================
def test_rule_settings_raises_a_key_error_naming_an_unknown_service(tmp_path):
    from tests.profile.test_loader_unit import GOOD
    p = load(write(tmp_path, GOOD))
    assert p.rule_settings("ServiceDown", "web") == {"for_s": 20}
    with pytest.raises(KeyError) as e:
        p.rule_settings("ServiceDown", "nosuch")
    assert "nosuch" in str(e.value)
    with pytest.raises(KeyError):
        p.rule_settings("NoSuchRule")
    assert p.rule_settings("ServiceDown") == {"for_s": 20}  # app-wide: no service named


def test_the_rule_settings_docstring_leaves_the_target_filter_to_the_watch_side():
    from clockbot.profile import Profile
    assert "does not say whether" in Profile.rule_settings.__doc__ and "settings.targets" in Profile.rule_settings.__doc__


# ==== rounds 5-6 review P1 and P4, and `when: []`: a restart or rollback `when` must read EACH target ==========================================
from tests.profile.test_loader_round5 import R5, p5, rb  # noqa: E402

TWO = R5.replace("actions:\n", "actions:\n", 1)  # web (k8s, health) and db (docker, health): both can restart


def two_target(when: str, verb: str = "restart") -> str:
    return TWO + f"  r: {{verb: {verb}, targets: [web, db], mode: watch, when: {when}}}\n"


def test_a_when_that_reads_only_one_of_several_targets_is_refused_naming_the_other(tmp_path):
    r = named(refused(tmp_path, two_target('[{reading: web.up, op: "==", value: 0}]')), "actions.r.when", "r:", "`db`",
              "must read the service it acts on")
    assert "`web`" not in r.message.split("no line reads")[1].split(":")[0]  # only the missing target is named there
    named(refused(tmp_path, two_target('[{reading: db.up, op: "==", value: 0}]', "rollback")), "actions.r.when", "`web`")


@pytest.mark.parametrize("when", [
    '[{reading: web.up, op: "==", value: 0}, {reading: db.up, op: "==", value: 0}]',
    '[{reading: "{service}.up", op: "==", value: 0}]',
    '[{reading: web.latency_s, op: ">", value: 3}, {reading: "{service}.up", op: "==", value: 0}]',
])
def test_a_when_that_reads_every_target_loads(tmp_path, when):
    assert load(write(tmp_path, two_target(when))).actions["r"].targets == ("web", "db")


def test_a_declared_reading_prefixed_by_the_target_counts_for_that_target(tmp_path):
    text = TWO.replace("actions:\n", "readings:\n  db.warm: {probe: 'http://db/h'}\nactions:\n") + (
        '  r: {verb: restart, targets: [web, db], mode: watch, when: [{reading: web.up, op: "==", value: 0}, {reading: db.warm, op: "==", value: 0}]}\n')
    assert load(write(tmp_path, text))
    only = text.replace(', {reading: db.warm, op: "==", value: 0}', "")
    named(refused(tmp_path, only), "actions.r.when", "`db`")


def test_the_single_target_reason_names_the_service(tmp_path):
    named(refused(tmp_path, p5(rb("r", '[{reading: db.up, op: "==", value: 0}]'))), "actions.r.when", "r:", "`web`", "{service}")


@pytest.mark.parametrize("verb", ["restart", "rollback"])
def test_an_empty_when_is_refused_with_the_way_out(tmp_path, verb):
    r = named(refused(tmp_path, p5(rb("r", "[]", verb))), "actions.r.when", "r:", "empty", "replaces the built-in trigger",
              "at least one line", "leave `when` out", "`web`")
    assert r.line == 8
    assert load(write(tmp_path, p5(f"  r: {{verb: {verb}, targets: [web], mode: watch}}")))  # left out: the built-in trigger stays


def test_the_not_allowed_reason_lists_the_verbs_that_take_the_field(tmp_path):
    from tests.profile.test_loader_round5 import R5 as _R
    named(refused(tmp_path, p5(rb("r", '[{reading: web.up, op: "==", value: 0}]', "restart",
                                  extra=', already: {reading: web.up, op: "==", value: 1}'))),
          "actions.r.already", "not allowed on verb restart", "set_switch", "run_action")
    r = named(refused(tmp_path, p5(rb("r", '[{reading: web.up, op: "==", value: 0}]', "restart", extra=", min_previous_live_s: 120"))),
              "actions.r.min_previous_live_s", "rollback")
    assert "set_switch" not in r.message


# ==== P3: the code's own check names, all of them ======================================================================================
NEW_RESERVED = ["dependencies_healthy", "docker_target", "failing_now", "name_unique", "page_action", "platform_idle",
                "previous_live_long_enough", "previous_release_id", "room_to_scale", "target_resolves", "trigger"]


@pytest.mark.parametrize("name", NEW_RESERVED)
def test_a_code_check_name_is_refused_as_a_when_label(tmp_path, name):
    named(refused(tmp_path, p5(rb("r", '[{reading: "{service}.up", op: "==", value: 0, name: ' + name + "}]"))),
          "actions.r.when.0.name", "r:", f"`{name}`", "label")


def test_every_reserved_name_is_unique_and_id_shaped():
    from clockbot.profile.schema import RESERVED_CHECK_NAMES
    import re
    assert len(set(RESERVED_CHECK_NAMES)) == len(RESERVED_CHECK_NAMES) and set(NEW_RESERVED) <= set(RESERVED_CHECK_NAMES)
    assert all(re.fullmatch(r"[a-z][a-z0-9_]*", n) for n in RESERVED_CHECK_NAMES)


# ==== P6: an unknown option value must not hide cmd from the program rule ===========================================================
@pytest.mark.parametrize("argv", [
    ["/usr/bin/stdbuf", "-o", "L", "cmd", "/c", "dir"], ["/usr/bin/stdbuf", "-i", "0", "-e", "L", "cmd", "/c", "x"],
    ["/usr/bin/sudo", "--user", "root", "cmd", "/c", "dir"], ["/usr/bin/doas", "--user", "root", "pwsh", "-Command", "x"],
    ["/usr/bin/sudo", "--group", "wheel", "cmd", "/c", "x"], ["/usr/bin/runuser", "--chdir", "/srv", "cmd", "/c", "x"],
    ["/usr/bin/sudo", "--made-up-option", "value", "cmd", "/c", "x"], ["/usr/bin/sudo", "-X", "value", "powershell", "-enc", "x"],
    ["/usr/bin/sudo", "--user=root", "cmd", "/c", "x"], ["/usr/bin/stdbuf", "-oL", "cmd", "/c", "x"],
])
def test_an_option_value_does_not_hide_cmd_or_pwsh(tmp_path, argv):
    reasons = refused(tmp_path, plus(run_line(argv, name="x")))
    assert any(r.path == "actions.x.argv" for r in reasons), [str(r) for r in reasons]


@pytest.mark.parametrize("argv", [
    ["/usr/bin/sudo", "-E", "/usr/bin/apt-get", "install", "pwsh"], ["/usr/bin/stdbuf", "-o", "L", "/opt/app/tool", "cmd"],
    ["/usr/bin/sudo", "--user", "root", "/usr/bin/apt-get", "install", "-y", "pwsh"],
])
def test_an_ordinary_runner_line_that_only_names_cmd_still_loads(tmp_path, argv):
    assert load(write(tmp_path, plus(run_line(argv, name="x")))).actions["x"].argv == tuple(argv)


# ==== P7: the yaml representer is on the C dumpers too ===========================================================================================
@pytest.mark.parametrize("dumper", ["Dumper", "SafeDumper", "CDumper", "CSafeDumper"])
def test_a_runbook_list_dumps_with_every_yaml_dumper(tmp_path, dumper):
    import yaml
    cls = getattr(yaml, dumper, None)
    assert cls is not None or dumper.startswith("C"), dumper  # the C dumpers exist only where PyYAML has libyaml
    if cls is None:
        pytest.skip("this PyYAML has no libyaml")
    p = load(write(tmp_path, plus("runbooks:", "  H: [restart_web]")))
    assert yaml.load(yaml.dump(p.runbooks, Dumper=cls), Loader=yaml.SafeLoader) == {"H": ["restart_web"]}


# ==== P8: a runbook with one bad entry still has its other ids cross-checked =======================================================================
def test_one_bad_runbook_entry_does_not_hide_an_undeclared_id_beside_it(tmp_path):
    text = plus("runbooks:", "  A: [nope, {action: restart_web, on: both}, ghost]")
    reasons = refused(tmp_path, text)
    named(reasons, "runbooks.A.1", "`on`", "firing", "resolved")
    named(reasons, "runbooks.A.0", "runbook A:", "`nope`", "not a declared action")
    named(reasons, "runbooks.A.2", "`ghost`", "not a declared action")
    assert len(reasons) == 3


# ==== P9: a leading @ in a free value (curl -d @/etc/passwd) ==================================================================================
@pytest.mark.parametrize("value", ["@/etc/passwd", "@x", "@"])
def test_a_free_regex_value_in_argv_may_not_start_with_an_at_sign(value):
    from clockbot.profile import check_request
    from clockbot.profile.schema import Action
    a = Action.model_validate({"verb": "run_action", "targets": ["web"], "argv": ["/usr/bin/curl", "-d", "{cmd}", "http://x/"],
                               "params": {"cmd": {"regex": "^.*$", "max_len": 60}}})
    reasons = check_request(a, {"cmd": value})
    assert len(reasons) == 1 and "`cmd`" in reasons[0] and "`@`" in reasons[0] and "argv" in reasons[0], reasons
    assert check_request(a, {"cmd": "user@host"}) == []


# ==== the sealed p2 schema tests (lane/p2-tests 1b04a59): the reserved list is exported, and the reason says "reserved" ===================================
def test_the_reserved_check_names_are_exported_from_the_package():
    import clockbot.profile as pkg
    assert {"already_in_place", "flag_differs", "runbook_allows", "rotated_files_present", "previous_release_id"} <= set(pkg.RESERVED_CHECK_NAMES)
    assert pkg.RESERVED_CHECK_NAMES is __import__("clockbot.profile.schema", fromlist=["x"]).RESERVED_CHECK_NAMES


def test_a_reserved_name_reason_says_reserved_and_code(tmp_path):
    r = named(refused(tmp_path, p5(rb("r", '[{reading: "{service}.up", op: "==", value: 0, name: already_in_place}]'))),
              "actions.r.when.0.name", "`already_in_place`", "reserved", "code", "label")
