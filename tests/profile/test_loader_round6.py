"""Loader round 6: the fixes from the round 4 re-review (N1 to N5, N7) and the z25 `confirm` checks."""
from __future__ import annotations

import copy
import json
import pickle

import pytest
import yaml

from clockbot.profile import Profile, ProfileError, check_request, load
from clockbot.profile.schema import Action
from tests.profile.test_loader_unit import GOOD, WHEN_DB_DOWN, http_line, named, plus, refused, run_line, sw, write

FREE = "{cmd: {regex: '^.*$', max_len: 60}}"  # a free regex value: the owner did not narrow it


def free_action(argv: list) -> str:
    return plus(run_line(argv, params=FREE, name="x"))


# ---- N1: the argv backstop and the runner lists -------------------------------------------------------------------------------------
@pytest.mark.parametrize("value", [
    "rm -rf /data", "a b", "a\tb", "!rm", "say 'x'", 'say "x"', "a\\b", "*", "a?", "a[1]", "~root", "#x", "a{b}", "shell reboot",
])
def test_a_free_regex_value_in_argv_may_not_hold_spaces_quotes_or_glob_characters(value):
    a = Action.model_validate({"verb": "run_action", "targets": ["web"], "argv": ["/opt/app/tool", "{cmd}"],
                               "params": {"cmd": {"regex": "^.*$", "max_len": 60}}})
    reasons = check_request(a, {"cmd": value})
    assert len(reasons) == 1 and "`cmd`" in reasons[0] and "argv" in reasons[0] and (len(value) < 4 or value not in reasons[0]), reasons


@pytest.mark.parametrize("value", ["app-1", "a_b.c", "/srv/out/a.log", "a=b", "web:8080", "a,b", "50%", "user@host", "a+b", "Z9"])
def test_an_ordinary_free_regex_value_in_argv_is_still_allowed(value):
    a = Action.model_validate({"verb": "run_action", "targets": ["web"], "argv": ["/opt/app/tool", "{cmd}"],
                               "params": {"cmd": {"regex": "^.*$", "max_len": 60}}})
    assert check_request(a, {"cmd": value}) == []


def test_the_backstop_does_not_apply_to_a_value_that_is_not_an_argv_element():
    a = Action.model_validate({"verb": "set_switch", "targets": ["web"], "http": {"method": "PUT", "url": "http://web/x",
                               "body": {"t": "{cmd}"}}, "params": {"cmd": {"regex": "^.*$", "max_len": 60}}})
    assert check_request(a, {"cmd": "two words and 'quotes'"}) == []  # an http body value is data


RUNNER_CASES = [
    ["/usr/sbin/capsh", "--", "-c", "{cmd}"], ["/usr/bin/gdb", "-batch", "-ex", "{cmd}"], ["/usr/bin/vim", "-es", "-c", "{cmd}"],
    ["/usr/bin/vi", "{cmd}"], ["/usr/bin/nvim", "{cmd}"], ["/usr/bin/ex", "{cmd}"],
    ["/usr/bin/dbus-run-session", "--", "{cmd}"], ["/usr/bin/setpriv", "--reuid", "app", "{cmd}"],
    ["/usr/bin/time", "{cmd}"], ["/usr/bin/strace", "{cmd}"], ["/usr/bin/ltrace", "{cmd}"], ["/usr/bin/unshare", "{cmd}"],
    ["/usr/bin/taskset", "0x1", "{cmd}"], ["/usr/bin/chrt", "10", "{cmd}"], ["/usr/bin/numactl", "{cmd}"],
    ["/usr/bin/firejail", "{cmd}"], ["/usr/bin/bwrap", "{cmd}"], ["/usr/bin/yash", "{cmd}"],
    ["/usr/bin/tclsh", "{cmd}"], ["/usr/bin/java", "{cmd}"], ["/usr/bin/git", "{cmd}"],
    ["/usr/bin/tar", "-xf", "/srv/a.tar", "--to-command", "{cmd}"], ["/usr/bin/tar", "-cf", "/srv/a.tar", "--use-compress-program", "{cmd}", "/srv/x"],
    ["/usr/bin/tar", "-cf", "/srv/a.tar", "-I", "{cmd}", "/srv/x"], ["/usr/bin/tar", "-xf", "/srv/a.tar", "--checkpoint-action", "{cmd}"],
    ["/usr/bin/rsync", "-a", "-e", "{cmd}", "/srv/a", "/srv/b"], ["/usr/bin/rsync", "-a", "--rsh", "{cmd}", "/srv/a", "/srv/b"],
]


@pytest.mark.parametrize("argv", RUNNER_CASES, ids=lambda a: a[0].rsplit("/", 1)[-1] + "-" + "-".join(x for x in a[1:3]))
def test_a_regex_param_after_a_program_that_runs_text_is_refused_at_load(tmp_path, argv):
    i = argv.index("{cmd}")
    named(refused(tmp_path, free_action(argv)), f"actions.x.argv.{i}", "x:", "`{cmd}`", "runs text as a command", "enum")


@pytest.mark.parametrize("argv", [
    ["/usr/bin/tar", "-xf", "{cmd}", "-C", "/srv/out"], ["/usr/bin/rsync", "-a", "{cmd}", "/srv/dst"],
    ["/usr/bin/tar", "--use-compress-program", "zstd", "-xf", "{cmd}"], ["/usr/bin/rsync", "-a", "-e", "/opt/bin/mytransport", "{cmd}", "/srv/dst"],
])
def test_tar_and_rsync_take_a_regex_value_where_it_is_not_a_command(tmp_path, argv):
    assert load(write(tmp_path, free_action(argv))).actions["x"].argv == tuple(argv)


def test_an_enum_param_after_a_runner_is_still_allowed(tmp_path):
    text = plus(run_line(["/usr/sbin/capsh", "--", "{cmd}"], params="{cmd: {enum: [reboot]}}", name="x"))
    assert load(write(tmp_path, text)).actions["x"]


# ---- N2: the read-only runbook lists survive copy, deepcopy, pickle and a yaml dump -------------------------------------------------
@pytest.fixture
def profile(tmp_path):
    return load(write(tmp_path, plus("runbooks:", "  HighErr: [restart_web]")))


def test_runbook_lists_survive_copy_deepcopy_pickle_and_model_copy(profile):
    rb = profile.runbooks["HighErr"]
    for twin in (copy.copy(rb), copy.deepcopy(rb), pickle.loads(pickle.dumps(rb))):
        assert twin == ["restart_web"]
        with pytest.raises(TypeError):
            twin.append("x")
    p2 = copy.deepcopy(profile)
    p3 = profile.model_copy(deep=True)
    p4 = pickle.loads(pickle.dumps(profile))
    for p in (p2, p3, p4):
        assert p.runbooks == profile.runbooks and p.sha256 == profile.sha256
        with pytest.raises(TypeError):
            p.runbooks["HighErr"].append("x")


def test_runbook_lists_dump_to_yaml_and_json(profile):
    assert yaml.safe_load(yaml.safe_dump(profile.runbooks)) == {"HighErr": ["restart_web"]}
    assert "restart_web" in yaml.dump(profile.runbooks)
    assert json.loads(json.dumps(profile.runbooks)) == {"HighErr": ["restart_web"]}


def test_a_runbook_list_cannot_be_started_over_with_init(profile):
    with pytest.raises(TypeError):
        profile.runbooks["HighErr"].__init__(["x"])
    assert profile.runbooks["HighErr"] == ["restart_web"]


# ---- N3: model_validate(model_dump()) works ----------------------------------------------------------------------------------------
def test_a_dumped_profile_validates_again_with_an_empty_params_one_of(tmp_path):
    p = load(write(tmp_path, plus(run_line(["/opt/app/tool", "{v}"], params="{v: {enum: [a, b]}}"))))
    assert p.actions["x"].params_one_of == ()
    again = Profile.model_validate(p.model_dump())
    assert again == p and again.actions["x"].params_one_of == ()


def test_a_dumped_profile_validates_again_with_params_one_of_and_the_example_files(tmp_path):
    text = plus(run_line(["/opt/app/tool", "{v}"], params="{v: {enum: [a, b]}}", extra=", params_one_of: [{v: a}]"))
    p = load(write(tmp_path, text))
    assert Profile.model_validate(p.model_dump()) == p
    from tests.profile.test_loader_unit import EXAMPLES
    for name in ("clockbot.yaml",):
        full = load(EXAMPLES / name)
        assert Profile.model_validate(full.model_dump()) == full


def test_an_empty_params_one_of_written_in_a_file_is_still_refused(tmp_path):
    named(refused(tmp_path, plus(run_line(["/opt/app/tool", "{v}"], params="{v: {enum: [a]}}", extra=", params_one_of: []"))),
          "actions.x.params_one_of", "allows none")


# ---- N4: ordinary CamelCase paths are not secrets; the z1 known-bads stay red -------------------------------------------------------
CAMEL = ["projects/MyProject2/locations/europe-west1/services/Api", "MyCompanyOrg/ServiceApi2/Deployment",
         "KubePodCrashLooping/Namespace2/Production", "x=1&MyLongParameterName2=SomeValueHere"]


@pytest.mark.parametrize("value", CAMEL)
def test_ordinary_camel_case_names_are_not_secrets(tmp_path, value):
    h = http_line('{method: PUT, url: "http://web/x", body: {where: "' + value + '"}}')
    assert load(write(tmp_path, plus(h))).actions["m"].http.body["where"] == value


AWS_DOC = "wJalrXUtnFEMI/K7MDENG/bP" + "xRfiCYEXAMPLEKEY"
KNOWN_BAD = [AWS_DOC, "Ab3dE/fGh1jKlMn0pQrS/tUvWxYz0123", "q9X+2mV/8kLp3Rt+Yw7Zs1Nf/Ub4Hc6J",
             "AWS_SECRET=" + AWS_DOC, "a" * 8 + "Ab3dE/fGh1jKlMn0pQrS/tUvWxYz0123"]


@pytest.mark.parametrize("value", KNOWN_BAD)
def test_a_base64_secret_is_still_refused_next_to_the_camel_case_exemption(tmp_path, value):
    h = http_line('{method: PUT, url: "http://web/x", body: {where: "' + value + '"}}')
    assert any("looks like a secret" in r.message for r in refused(tmp_path, plus(h)))


# ---- N5: cmd, pwsh and batch files only count where they are the program -------------------------------------------------------------
@pytest.mark.parametrize("argv", [
    ["/usr/bin/apt-get", "install", "-y", "pwsh"], ["/opt/app/tool", "--mode", "cmd"],
    ["/usr/bin/cp", "/srv/a.bat", "/srv/b.bat"], ["/usr/bin/gzip", "/srv/logs/deploy.cmd"],
    ["/usr/bin/sudo", "/usr/bin/apt-get", "install", "powershell"], ["/usr/bin/env", "FOO=1", "/opt/app/tool", "cmd"],
])
def test_an_argument_that_only_names_cmd_pwsh_or_a_batch_file_is_allowed(tmp_path, argv):
    assert load(write(tmp_path, plus(run_line(argv, name="x")))).actions["x"].argv == tuple(argv)


@pytest.mark.parametrize("argv", [
    ["/usr/bin/cmd", "/c", "x"], ["/opt/run/deploy.bat"], ["/opt/run/deploy.CMD", "x"], ["/usr/bin/pwsh", "-Command", "x"],
    ["/usr/bin/env", "cmd", "/c", "x"], ["/usr/bin/env", "pwsh", "-Command", "x"], ["/usr/bin/sudo", "-u", "root", "cmd", "/c", "x"],
    ["/usr/bin/sudo", "/opt/run/deploy.bat"], ["/usr/bin/timeout", "5", "cmd", "/c", "x"], ["/usr/bin/nice", "-n", "5", "powershell", "-enc", "x"],
    ["/usr/bin/env", "-u", "HOME", "cmd", "/c", "x"],
])
def test_cmd_pwsh_and_batch_files_are_still_refused_as_the_program(tmp_path, argv):
    reasons = refused(tmp_path, plus(run_line(argv, name="x")))
    assert any(r.path == "actions.x.argv" for r in reasons), [str(r) for r in reasons]


# ---- z25: `confirm` is checked like a `when` line -------------------------------------------------------------------------------------
@pytest.mark.parametrize("value", [".nan", ".inf", "-.inf", "'1'", "yes", "[1]"])
def test_confirm_and_already_values_are_finite_numbers(tmp_path, value):
    for block, w in (("already", ""), ("confirm", ", within_s: 5")):
        extra = f", {block}: {{reading: web.up, op: '==', value: {value}{w}}}"
        named(refused(tmp_path, plus(f"  m: {{verb: set_switch, targets: [web], argv: [/usr/bin/true], when: {WHEN_DB_DOWN}{extra}}}")),
              f"actions.m.{block}.value", "m:", "finite number")


def test_a_dumped_profile_with_probe_sampling_members_and_phases_validates_again(tmp_path):
    from tests.profile.test_loader_round5 import DRAFT, L1_LINE
    (tmp_path / "sandbox").mkdir()
    p = load(write(tmp_path / "sandbox", DRAFT.read_text(encoding="utf-8").replace(L1_LINE, "")))
    again = Profile.model_validate(p.model_dump())
    assert again == p
    r = again.readings["payments.probe_1s"]
    assert (r.samples, r.gap_s, r.fail_min, r.timeout_s) == (3, 0.3, 2, 1)
    assert again.runbook_entries("ShopLatencyHigh", "shop") == p.runbook_entries("ShopLatencyHigh", "shop")
    assert "samples" not in p.model_dump()["readings"]["shop.error_ratio_5xx"]
