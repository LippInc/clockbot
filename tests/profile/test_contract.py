"""Contract tests for the setup-file loader (`clockbot/profile/`), written from
`anyapp-contract.md` sections 1, 3, 5, 7 and 8 alone, blind to the builder's code.

Layout
    tests/profile/good/*.yaml   valid files; what each must give back is stated in GOOD below.
    tests/profile/bad/*.yaml    one refusal per file. Line 1 (and any directly following lines)
                                is `# expect: <dotted path> | <words>`. Words are separated by `;`
                                (every one must appear in the reason's message); inside one word
                                ` or ` lists alternatives. Case, spaces, `_` and `-` are ignored.
                                `(file)` as the path means a whole-file refusal (no path or line check).
                                The offending line carries the marker `# <-- bad`; with several expect
                                lines the marker for the n-th is `# <-- bad<n>` (`bad` for the first);
                                one line may carry several marker names; a marker used on two lines
                                accepts either line.
                                A secret fixture holds the placeholder `@SECRET@` where the literal goes (the
                                repo's commit guard refuses token-shaped literals); the test writes a copy with
                                the value from SECRET_VALUES below, and no output may echo that value.

How a reason matches an expect line: its path is the expected path or a deeper one (`.child` or
`[i]`), every word is in its message, and its `line` is one of the marked lines.
"""
from __future__ import annotations

import hashlib
import json
import re
import socket
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest
import yaml

from clockbot.profile import (  # noqa: F401  (the names section 8 says __init__ exports)
    BUILTIN_READINGS,
    VERB_ORDER,
    VERBS,
    Profile,
    ProfileError,
    Reason,
    load,
)

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
GOOD_DIR = HERE / "good"
BAD_DIR = HERE / "bad"

GOOD_FILES = sorted(GOOD_DIR.glob("*.yaml"))
BAD_FILES = sorted(BAD_DIR.glob("*.yaml"))

# Whole-file refusals: the 64 KB cap, the alias bomb, the 5,000 node cap. They are loaded in a
# child process with a timer (a loader that expands the bomb must not hang the suite).
FILE_LEVEL = {"file_over_64kb", "yaml_alias_bomb", "yaml_node_count_over_5000"}

# Section 7 says "each refusal names the action": for these cross-check rules the reason's own
# message (not just its path) must contain the action id, as in the contract's example
# "restart_web: mode auto needs `stateless: true` on service web".
NAMES_THE_ACTION = {
    "shell_semicolon", "shell_substitution", "shell_bash_c", "shell_argv_as_string",
    "relative_path", "relative_bare_command", "relative_dot_path",
    "when_untrusted_log_text", "when_untrusted_http_body", "when_log_count_only",
    "when_log_count_twice_only", "irreversible_auto", "scale_auto", "undeclared_target",
    "undo_undeclared_action", "set_switch_auto_no_undo", "set_switch_auto_no_reversible",
    "run_action_auto_no_undo", "run_action_auto_no_reversible", "restart_auto_no_stateless",
    "restart_auto_stateless_false", "restart_auto_stateful_target", "rollback_auto_no_rollback_safe",
}

# The literals, assembled from pieces so no token-shaped string sits in the repo. Each is a made-up
# value of the shape the contract names; none is a real credential.
SECRET_VALUES = {
    "secret_key_token": "letmein" + "-0042",
    "secret_key_password": "correct-horse" + "-battery",
    "secret_key_api_key": "zzqq" + "-7788",
    "secret_key_authorization": "Bearer " + "qwerty-1234",
    "secret_prefix_sk": "sk" + "-live-4242424242424242",
    "secret_prefix_ghp": "gh" + "p_FAKEFAKEFAKEFAKE0123",
    "secret_prefix_gho": "gh" + "o_FAKEFAKEFAKEFAKE0123",
    "secret_prefix_xoxb": "xo" + "xb-1111-2222-FAKEFAKE",
    "secret_prefix_akia": "AK" + "IAFAKEFAKEFAKE0123",
    "secret_pem_header": "-----BEGIN " + "PRIVATE KEY-----",
    "secret_hex_32plus": "9f86d081884c7d659a2f" + "eaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08",
    "secret_base64_32plus": "Zm9vYmFyYmF6cXV4" + "Zm9vYmFyYmF6cXV4Zm9vYmFy",
    "secret_in_env_key": "sk" + "-live-9999888877776666",
}
PLACEHOLDER = "@SECRET@"


def materialise(f: Path, tmp: Path) -> Path:
    """The file itself, or (for a secret fixture) a copy with the literal filled in."""
    text = f.read_text(encoding="utf-8")
    if PLACEHOLDER not in text:
        return f
    out = tmp / f.name
    out.write_text(text.replace(PLACEHOLDER, SECRET_VALUES[f.stem]), encoding="utf-8", newline="\n")
    return out


# ---------------------------------------------------------------------------------------------
# What every good file must give back. `modes` is the full mode_table(). `runbooks` lists
# (alert name, service, expected runbook_for answer). An expected answer is either a list of ids
# (exact order) or a list of sets (order between sets is fixed by the code verb order; inside a
# set the contract fixes nothing, e.g. two set_switch actions on one service).
# ---------------------------------------------------------------------------------------------
GOOD = {
    "01_docker_single": dict(
        services={"web"},
        modes={"restart_web": "watch"},
        runbooks=[("AnyAlert", "web", ["restart_web"])],
    ),
    "02_depends_on": dict(
        services={"web", "api", "db"},
        modes={"restart_web": "watch", "restart_api": "watch", "restart_db": "watch"},
        runbooks=[
            ("Slow", "web", ["restart_web"]),
            ("Slow", "api", ["restart_api"]),
            ("Slow", "db", ["restart_db"]),
            ("Slow", None, []),  # three services: no default service, no own runbook
        ],
    ),
    "03_systemd": dict(
        services={"api", "queue"},
        modes={"restart_api": "watch", "restart_queue": "watch"},
        runbooks=[("Down", "api", ["restart_api"]), ("Down", "queue", ["restart_queue"])],
    ),
    "04_process_declared_only": dict(
        services={"daemon"},
        modes={"soft_restart": "watch"},
        runbooks=[("Down", "daemon", ["soft_restart"])],
    ),
    "05_when_undo": dict(
        services={"web", "db"},
        modes={"maint_on": "watch", "maint_off": "watch", "drop_cache": "watch"},
        runbooks=[
            ("Slow", "web", [{"maint_on", "maint_off"}, {"drop_cache"}]),  # set_switch before run_action
            ("Slow", "db", []),  # no action targets db
        ],
    ),
    "06_enum_params": dict(
        services={"web", "api"},
        modes={"restart_service": "watch"},
        runbooks=[("Down", "web", ["restart_service"]), ("Down", "api", ["restart_service"])],
    ),
    "07_runbooks": dict(
        services={"web", "api", "db"},
        modes={a: "watch" for a in (
            "restart_web", "maint_on", "maint_off", "flush_web",
            "restart_api", "scale_api", "rollback_api", "flush_api")},
        runbooks=[
            # the alert's own runbook, in its listed order (restart before set_switch is against code order)
            ("HighErrorRate", "web", ["restart_web", "maint_on"]),
            # no own runbook: generated, in code verb order
            ("OtherAlert", "web", [{"maint_on", "maint_off"}, {"flush_web"}, {"restart_web"}]),
            # declared in the file as restart, scale, rollback, run_action: code order must undo that
            ("OtherAlert", "api", ["rollback_api", "flush_api", "restart_api", "scale_api"]),
            ("OtherAlert", "db", []),
        ],
        own_runbooks={"HighErrorRate": ["restart_web", "maint_on"]},
    ),
    "08_every_reading_kind": dict(
        services={"web"},
        modes={"restart_web": "watch", "quiet_errors": "watch", "probe_reset": "watch", "builtin_reset": "watch"},
        readings={"web.errors", "web.ready", "web.error_lines", "web.last_error", "web.status_page"},
        runbooks=[("Any", "web", [{"quiet_errors", "probe_reset", "builtin_reset"}, {"restart_web"}])],
    ),
    "09_ceilings_highest": dict(
        services={"web", "api", "db"},
        modes={
            "restart_web": "auto", "rollback_web": "auto", "scale_web": "ask",
            "restart_api": "auto", "maint_on": "auto", "maint_off": "ask",
            "flush_api": "auto", "flush_undo": "ask",
        },
        runbooks=[
            ("Any", "web", ["rollback_web", "restart_web", "scale_web"]),
            ("Any", "api", [{"maint_on", "maint_off"}, {"flush_api", "flush_undo"}, {"restart_api"}]),
            ("Any", "db", []),
        ],
    ),
    "10_boundaries_high": dict(
        services={"web"},
        modes={"restart_web": "ask", "slow_fix": "ask"},
        hold_s=600,
        runbooks=[("Any", "web", [{"slow_fix"}, {"restart_web"}])],
    ),
    "11_boundaries_low": dict(
        services={"web"},
        modes={"restart_web": "watch", "quick_fix": "watch"},
        hold_s=0,
        runbooks=[("Any", "web", [{"quick_fix"}, {"restart_web"}])],
    ),
    # Round 2 (action params, readings, amendment 12:50); param/request behaviour of 12..14
    # is asserted in test_contract_params.py.
    "12_two_targets_service_param": dict(
        services={"web", "api"},
        modes={"recycle": "watch"},
        runbooks=[("Any", "web", ["recycle"]), ("Any", "api", ["recycle"]), ("Any", None, [])],
    ),
    "13_regex_param": dict(
        services={"web"},
        modes={"tag_run": "watch"},
        runbooks=[("Any", "web", ["tag_run"])],
    ),
    "14_params_one_of": dict(
        services={"web", "db"},
        modes={"set_flag": "watch"},
        runbooks=[("Any", "web", ["set_flag"]), ("Any", "db", [])],
    ),
    "15_log_readings_prefix": dict(
        services={"web", "api"},
        modes={"restart_web": "watch", "drain": "watch"},
        readings={"web.error_lines", "api.slow_lines"},
        runbooks=[("Any", "web", [{"drain"}, {"restart_web"}]), ("Any", "api", [])],
    ),
    "16_when_disk_reading": dict(
        services={"web"},
        modes={"restart_web": "watch", "free_disk": "watch"},
        runbooks=[("Any", "web", [{"free_disk"}, {"restart_web"}])],
    ),
    "17_alert_kinds_defaults": dict(
        services={"web"},
        modes={"restart_web": "watch"},
        runbooks=[("Any", "web", ["restart_web"])],
    ),
}


# ---------------------------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------------------------
def norm(s: str) -> str:
    return re.sub(r"[\s_\-]+", "", str(s).lower())


def plain(x):
    """An enum or a plain string, as a plain string."""
    return getattr(x, "value", x)


def parse_expects(text: str):
    expects = []
    for raw in text.splitlines():
        m = re.match(r"^# expect:\s*(.+?)\s*\|\s*(.+?)\s*$", raw)
        if not m:
            break
        words = [[alt for alt in w.split(" or ")] for w in m.group(2).split(";")]
        expects.append((m.group(1).strip(), words))
    return expects


def parse_markers(text: str):
    marks: dict[str, list[int]] = {}
    for n, raw in enumerate(text.splitlines(), start=1):
        if "# <-- " in raw:
            for name in raw.split("# <-- ", 1)[1].split():
                marks.setdefault(name, []).append(n)
    return marks


def path_matches(actual: str, expected: str) -> bool:
    return actual == expected or actual.startswith(expected + ".") or actual.startswith(expected + "[")


def words_match(message: str, words) -> bool:
    m = norm(message)
    return all(any(norm(alt) in m for alt in group) for group in words)


def describe(reasons) -> str:
    return "\n".join(f"  {r.path!r} line {r.line}: {r.message}" for r in reasons) or "  (no reasons)"


def check_runbook(got, want):
    got = list(got)
    if all(isinstance(w, str) for w in want):
        assert got == want
        return
    sizes = [len(w) for w in want]
    assert len(got) == sum(sizes), f"{got} vs {want}"
    i = 0
    for group in want:
        chunk = got[i:i + len(group)]
        assert set(chunk) == group and len(chunk) == len(group), f"{got} vs {want}"
        i += len(group)


def run_child(path: Path, timeout=60):
    """Load `path` in a child process; the child times only the load() call (after a warm-up load)."""
    warm = GOOD_DIR / "01_docker_single.yaml"
    script = textwrap.dedent(
        """
        import json, sys, time
        sys.path.insert(0, sys.argv[1])
        from clockbot.profile import load, ProfileError
        try:
            load(sys.argv[3])
        except ProfileError:
            pass
        t = time.perf_counter()
        try:
            load(sys.argv[2])
            out = {"ok": True, "reasons": []}
        except ProfileError as e:
            out = {"ok": False, "reasons": [[r.path, r.line, r.message] for r in e.reasons]}
        out["elapsed"] = time.perf_counter() - t
        print("RESULT " + json.dumps(out))
        """
    )
    try:
        proc = subprocess.run(
            [sys.executable, "-c", script, str(ROOT), str(path), str(warm)],
            capture_output=True, text=True, timeout=timeout, cwd=str(ROOT),
        )
    except subprocess.TimeoutExpired:
        pytest.fail(f"{path.name}: load() did not return within {timeout} s (it must refuse in under 1 s)")
    lines = [l for l in proc.stdout.splitlines() if l.startswith("RESULT ")]
    assert lines, f"child gave no result (rc {proc.returncode}):\n{proc.stdout}\n{proc.stderr}"
    return json.loads(lines[-1][len("RESULT "):])


def run_cli(path: Path, timeout=60):
    proc = subprocess.run(
        [sys.executable, "-m", "clockbot.profile", str(path)],
        capture_output=True, text=True, timeout=timeout, cwd=str(ROOT),
    )
    return proc


def ids(files):
    return [f.stem for f in files]


# ---------------------------------------------------------------------------------------------
# the fixtures themselves
# ---------------------------------------------------------------------------------------------
def test_fixture_counts():
    assert len(GOOD_FILES) >= 6
    assert {f.stem for f in GOOD_FILES} == set(GOOD), "every good file needs an entry in GOOD (and the reverse)"
    assert len(BAD_FILES) >= 30


@pytest.mark.parametrize("f", GOOD_FILES + BAD_FILES, ids=lambda f: f"{f.parent.name}/{f.stem}")
def test_fixture_files_are_plain_utf8_yaml_text(f):
    data = f.read_bytes()
    text = data.decode("utf-8")
    if f.stem in ("yaml_alias_bomb",):
        return  # parsing it with anchors is the point; do not expand it here
    yaml.safe_load(text)  # every fixture is syntactically valid YAML; the refusals are the loader's


@pytest.mark.parametrize("f", BAD_FILES, ids=ids(BAD_FILES))
def test_bad_fixture_starts_with_expect_line(f):
    first = f.read_text(encoding="utf-8").splitlines()[0]
    assert first.startswith("# expect: "), first
    expects = parse_expects(f.read_text(encoding="utf-8"))
    assert expects
    marks = parse_markers(f.read_text(encoding="utf-8"))
    if f.stem not in FILE_LEVEL:
        for i, (_, _) in enumerate(expects):
            assert ("bad" if i == 0 else f"bad{i + 1}") in marks, f"{f.name}: no marker for expect #{i + 1}"


# ---------------------------------------------------------------------------------------------
# section 8: names the package exports
# ---------------------------------------------------------------------------------------------
def test_verb_table_is_the_closed_list():
    names = set(VERBS)
    assert {"restart", "rollback", "scale", "set_switch", "compress_logs", "run_action"} <= names
    for never in ("delete", "pay", "refund", "deploy", "send_email", "exec", "teleport"):
        assert never not in names


def test_verb_order_is_the_code_order():
    order = [plain(v) for v in VERB_ORDER if plain(v) != "page"]
    assert order == ["rollback", "set_switch", "run_action", "start", "restart", "scale", "compress_logs"]


def test_builtin_readings_name_the_section_5_list():
    text = repr(BUILTIN_READINGS)
    for name in ("up", "latency_s", "running", "starts_10m", "oom", "memory_ratio", "last_change_at"):
        assert name in text, name
    assert "disk" in text and "used_ratio" in text


def test_reason_and_error_shapes():
    r = Reason("actions.x.mode", 3, "boom")
    assert (r.path, r.line, r.message) == ("actions.x.mode", 3, "boom")
    assert Reason("a", None, "m").line is None
    assert issubclass(ProfileError, Exception)


# ---------------------------------------------------------------------------------------------
# good files
# ---------------------------------------------------------------------------------------------
@pytest.mark.parametrize("f", GOOD_FILES, ids=ids(GOOD_FILES))
def test_good_file_loads_with_the_stated_answers(f):
    want = GOOD[f.stem]
    p = load(f)
    assert isinstance(p, Profile)
    assert set(p.services) == want["services"]
    assert p.mode_table() == want["modes"]
    assert set(p.actions) == set(want["modes"])
    for alert, service, expected in want["runbooks"]:
        check_runbook(p.runbook_for(alert, service), expected)
    if "readings" in want:
        assert set(p.readings) == want["readings"]
    if "hold_s" in want:
        assert p.app.hold_s == want["hold_s"]
    assert dict(p.runbooks) == {k: list(v) for k, v in want.get("own_runbooks", {}).items()}


@pytest.mark.parametrize("f", GOOD_FILES, ids=ids(GOOD_FILES))
def test_good_file_sha256_is_of_the_file_bytes(f):
    assert load(f).sha256 == hashlib.sha256(f.read_bytes()).hexdigest()


def test_sha256_follows_the_bytes(tmp_path):
    src = GOOD_DIR / "01_docker_single.yaml"
    a = tmp_path / "a.yaml"
    b = tmp_path / "b.yaml"
    a.write_bytes(src.read_bytes())
    b.write_bytes(src.read_bytes() + b"# one more comment line\n")
    pa, pb = load(a), load(b)
    assert pa.sha256 != pb.sha256
    assert pb.sha256 == hashlib.sha256(b.read_bytes()).hexdigest()
    assert pa.mode_table() == pb.mode_table()  # a comment changes the hash, not the meaning


def test_load_takes_str_and_path():
    f = GOOD_DIR / "07_runbooks.yaml"
    assert load(str(f)).mode_table() == load(f).mode_table()
    assert load(str(f)).sha256 == load(f).sha256


def test_good_file_field_access():
    p = load(GOOD_DIR / "09_ceilings_highest.yaml")
    a = p.actions["restart_web"]
    assert plain(a.verb) == "restart" and plain(a.mode) == "auto" and list(a.targets) == ["web"]
    assert p.app.name == "ceilings"
    assert p.services["web"].stateless is True and p.services["web"].rollback_safe is True
    assert p.services["db"].stateful is True


def test_good_files_cover_the_verbs_whose_fields_the_contract_names():
    seen = set()
    for f in GOOD_FILES:
        seen |= {plain(a.verb) for a in load(f).actions.values()}
    assert {"restart", "rollback", "scale", "set_switch", "run_action"} <= seen


def test_loader_touches_no_network_and_starts_no_process(monkeypatch):
    def refuse(*a, **k):
        raise AssertionError("the loader touched the network or started a process")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket, "getaddrinfo", refuse)
    monkeypatch.setattr(subprocess, "Popen", refuse)
    for f in GOOD_FILES:
        load(f)


def test_loader_does_not_need_the_env_names_to_exist(monkeypatch):
    for name in ("NTFY_URL", "MAINT_URL", "AM_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    assert load(GOOD_DIR / "07_runbooks.yaml").mode_table()


def test_a_value_in_the_environment_is_never_read_into_the_profile(monkeypatch):
    monkeypatch.setenv("NTFY_URL", "https://sentinel.invalid/never-in-the-profile")
    p = load(GOOD_DIR / "01_docker_single.yaml")
    assert "sentinel.invalid" not in repr(p.page)
    assert "sentinel.invalid" not in repr(p.model_dump() if hasattr(p, "model_dump") else p)


def test_demo_platform_loads_only_under_a_sandbox_folder(tmp_path):
    src = (BAD_DIR / "demo_platform_outside_sandbox.yaml").read_text(encoding="utf-8")
    inside = tmp_path / "sandbox" / "clockbot.yaml"
    inside.parent.mkdir()
    inside.write_text(src, encoding="utf-8")
    assert load(inside).mode_table() == {"restart_web": "watch"}
    outside = tmp_path / "elsewhere" / "clockbot.yaml"
    outside.parent.mkdir()
    outside.write_text(src, encoding="utf-8")
    with pytest.raises(ProfileError) as e:
        load(outside)
    assert any(path_matches(r.path, "services.web.platform") and "sandbox" in r.message.lower() for r in e.value.reasons), describe(e.value.reasons)


def test_a_file_just_under_the_size_cap_loads(tmp_path):
    base = (GOOD_DIR / "01_docker_single.yaml").read_text(encoding="utf-8")
    pad = "# padding to sit just under the 64 KB cap " + "x" * 40 + "\n"
    body = base
    while len(body.encode()) < 60_000:
        body += pad
    f = tmp_path / "big_but_fine.yaml"
    f.write_text(body, encoding="utf-8")
    assert 60_000 <= f.stat().st_size < 65_536
    assert load(f).mode_table() == {"restart_web": "watch"}


# ---------------------------------------------------------------------------------------------
# bad files: one refusal each
# ---------------------------------------------------------------------------------------------
IN_PROCESS_BAD = [f for f in BAD_FILES if f.stem not in FILE_LEVEL]


@pytest.mark.parametrize("f", IN_PROCESS_BAD, ids=ids(IN_PROCESS_BAD))
def test_bad_file_is_refused_with_the_named_reason(f, tmp_path):
    text = f.read_text(encoding="utf-8")
    expects = parse_expects(text)
    marks = parse_markers(text)
    n_lines = len(text.splitlines())
    with pytest.raises(ProfileError) as exc:
        load(materialise(f, tmp_path))
    reasons = exc.value.reasons
    assert reasons, "ProfileError carried no reasons"
    for r in reasons:
        assert isinstance(r, Reason)
        assert isinstance(r.path, str) and isinstance(r.message, str) and r.message.strip()
        assert "\n" not in r.message, "a reason must fit on one output line"
        assert r.line is None or (isinstance(r.line, int) and 1 <= r.line <= n_lines), (r.path, r.line)
    for i, (path, words) in enumerate(expects):
        by_path = [r for r in reasons if path_matches(r.path, path)]
        by_words = [r for r in by_path if words_match(r.message, words)]
        want_lines = marks["bad" if i == 0 else f"bad{i + 1}"]
        ok = [r for r in by_words if r.line in want_lines]
        detail = f"\nexpect #{i + 1}: path {path!r}, words {words}, line one of {want_lines}\ngot:\n{describe(reasons)}"
        assert by_path, "no reason with that path" + detail
        assert by_words, "a reason has the path but its message lacks the words" + detail
        assert ok, "a reason has the path and the words but not the right line" + detail
        if f.stem in NAMES_THE_ACTION:
            action_id = path.split(".")[1]
            assert any(action_id in r.message for r in ok), f"no matching reason names the action {action_id!r}" + detail


@pytest.mark.parametrize("name", sorted(FILE_LEVEL))
def test_whole_file_refusals_are_loud_and_fast(name):
    f = BAD_DIR / f"{name}.yaml"
    (_, words), = parse_expects(f.read_text(encoding="utf-8"))
    out = run_child(f)
    assert out["ok"] is False, "the loader accepted a file it must refuse"
    reasons = [Reason(p, l, m) for p, l, m in out["reasons"]]
    assert reasons
    assert any(words_match(r.message, words) for r in reasons), describe(reasons)
    assert out["elapsed"] < 1.0, f"refused in {out['elapsed']:.2f} s, the contract wants under 1 s"


def test_python_tags_are_not_executed(tmp_path):
    marker = tmp_path / "pwned"
    text = f'version: 1\nbomb: !!python/object/apply:os.mkdir ["{marker.as_posix()}"]\n'
    # the harness itself: an unsafe loader really would run it, so an absent marker means something
    probe = tmp_path / "probe"
    yaml.load(text.replace(marker.as_posix(), probe.as_posix()), Loader=yaml.UnsafeLoader)
    assert probe.exists()
    f = tmp_path / "tagged.yaml"
    f.write_text(text, encoding="utf-8")
    with pytest.raises(ProfileError) as e:
        load(f)
    assert e.value.reasons
    assert not marker.exists(), "the loader ran a YAML tag"


# ---------------------------------------------------------------------------------------------
# many mistakes in one file: every one is reported
# ---------------------------------------------------------------------------------------------
def test_three_mistakes_report_all_three():
    f = BAD_DIR / "multi_three_cross_checks.yaml"
    with pytest.raises(ProfileError) as e:
        load(f)
    paths = {r.path for r in e.value.reasons}
    assert "actions.restart_web.mode" in paths
    assert any(path_matches(p, "actions.restart_ghost.targets") for p in paths)
    assert any(path_matches(p, "runbooks.HighErrorRate") for p in paths)
    assert len(e.value.reasons) >= 3
    assert len({(r.path, r.message) for r in e.value.reasons}) >= 3  # three different reasons, not one repeated
    # each at its own line
    def line_of(path):
        return {r.line for r in e.value.reasons if path_matches(r.path, path)}

    all_lines = line_of("actions.restart_web.mode") | line_of("actions.restart_ghost.targets") | line_of("runbooks.HighErrorRate")
    assert len(all_lines) == 3, all_lines


def test_schema_and_cross_check_mistakes_are_reported_together():
    f = BAD_DIR / "multi_schema_and_cross_checks.yaml"
    with pytest.raises(ProfileError) as e:
        load(f)
    assert len(e.value.reasons) >= 4, describe(e.value.reasons)


def test_fixing_one_mistake_removes_only_its_reason(tmp_path):
    src = (BAD_DIR / "multi_three_cross_checks.yaml").read_text(encoding="utf-8")
    fixed = src.replace("mode: auto", "mode: watch")
    assert fixed != src
    g = tmp_path / "fixed_one.yaml"
    g.write_text(fixed, encoding="utf-8")
    with pytest.raises(ProfileError) as e:
        load(g)
    paths = {r.path for r in e.value.reasons}
    assert "actions.restart_web.mode" not in paths
    assert any(path_matches(p, "actions.restart_ghost.targets") for p in paths)
    assert any(path_matches(p, "runbooks.HighErrorRate") for p in paths)


# ---------------------------------------------------------------------------------------------
# a refused secret's value is never in any reason
# ---------------------------------------------------------------------------------------------
SECRET_FILES = [f for f in BAD_FILES if PLACEHOLDER in f.read_text(encoding="utf-8")]


def test_there_are_secret_fixtures_in_every_shape():
    stems = {f.stem for f in SECRET_FILES}
    assert len(SECRET_FILES) >= 8
    assert {f.stem for f in SECRET_FILES} == set(SECRET_VALUES)
    assert {"secret_key_token", "secret_prefix_sk", "secret_hex_32plus", "secret_in_env_key"} <= stems


def pieces(value: str):
    return {value, value[len(value) // 2:], value[: max(8, len(value) // 2)] if len(value) > 16 else value}


@pytest.mark.parametrize("f", SECRET_FILES, ids=ids(SECRET_FILES))
def test_refused_secret_is_never_echoed(f, tmp_path):
    value = SECRET_VALUES[f.stem]
    with pytest.raises(ProfileError) as e:
        load(materialise(f, tmp_path))
    assert e.value.reasons
    blob = [str(e.value), repr(e.value)] + [r.path for r in e.value.reasons] + [r.message for r in e.value.reasons] + [repr(r) for r in e.value.reasons]
    for chunk in pieces(value):
        for b in blob:
            assert chunk not in b, f"the secret (or a piece of it, {chunk!r}) is in: {b}"


def test_env_var_names_are_not_mistaken_for_secrets():
    # the secret rules are about literals: `secret_env: AM_TOKEN` in file 07 is a name, not a secret
    assert load(GOOD_DIR / "07_runbooks.yaml").mode_table()


# ---------------------------------------------------------------------------------------------
# python -m clockbot.profile <file>
# ---------------------------------------------------------------------------------------------
@pytest.mark.parametrize("f", GOOD_FILES, ids=ids(GOOD_FILES))
def test_cli_good_file_exits_0_with_a_one_screen_summary(f):
    p = run_cli(f)
    assert p.returncode == 0, p.stdout + p.stderr
    out = p.stdout
    assert out.strip()
    assert len(out.splitlines()) <= 50, "one screen"
    want = GOOD[f.stem]
    for s in want["services"]:
        assert s in out, f"service {s} missing from the summary"
    prof = load(f)
    for aid, a in prof.actions.items():
        assert aid in out
        assert plain(a.verb) in out
        assert plain(a.mode) in out
        for t in a.targets:
            assert t in out
    for alert in want.get("own_runbooks", {}):
        assert alert in out


CLI_BAD = [
    "multi_three_cross_checks", "multi_schema_and_cross_checks", "secret_key_token", "secret_prefix_sk",
    "secret_hex_32plus", "secret_in_env_key", "hold_s_over_600", "duplicate_action_id",
    "unknown_top_level_key", "demo_platform_outside_sandbox", "shell_semicolon", "restart_auto_no_stateless",
]


@pytest.mark.parametrize("name", CLI_BAD)
def test_cli_bad_file_exits_1_with_one_reason_per_line(name, tmp_path):
    f = materialise(BAD_DIR / f"{name}.yaml", tmp_path)
    with pytest.raises(ProfileError) as e:
        load(f)
    reasons = e.value.reasons
    p = run_cli(f)
    assert p.returncode == 1, f"exit {p.returncode}\n{p.stdout}\n{p.stderr}"
    out_lines = [l.rstrip() for l in (p.stdout + "\n" + p.stderr).splitlines() if l.strip()]
    for r in reasons:
        if r.line is not None:
            want = f"{r.path} line {r.line}: {r.message}"
            assert want in out_lines, f"missing line:\n  {want}\nin output:\n" + "\n".join(out_lines)
        else:
            assert any(r.message in l for l in out_lines), r.message
    # one reason per line: no output line carries two reasons
    for l in out_lines:
        assert len(re.findall(r" line \d+: ", l)) <= 1, l
    value = SECRET_VALUES.get(name)
    if value:
        for chunk in pieces(value):
            assert chunk not in p.stdout and chunk not in p.stderr, "the CLI echoed the secret"


def test_cli_exit_code_follows_the_file_not_the_name(tmp_path):
    good = tmp_path / "x.yaml"
    good.write_bytes((GOOD_DIR / "01_docker_single.yaml").read_bytes())
    bad = tmp_path / "y.yaml"
    bad.write_bytes((GOOD_DIR / "01_docker_single.yaml").read_bytes().replace(b"hold_s: 30", b"hold_s: 9000"))
    assert run_cli(good).returncode == 0
    p = run_cli(bad)
    assert p.returncode == 1
    assert "app.hold_s line 3:" in p.stdout + p.stderr  # line 1 is a comment, line 2 `version`, line 3 `app`
