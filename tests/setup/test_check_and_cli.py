"""Round 6 (first live run of init on an app we did not build): `tools/setup.py` argument handling, the `check`
command, and the words init prints about the network and `stateless`.

No real Docker, no network. The CLI tests run the real script in a subprocess with an empty working folder, so a
stray file shows up as a file.
"""
from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

from clockbot.setup import init_docker as I

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
TOOL = REPO / "tools" / "setup.py"

spec = importlib.util.spec_from_file_location("setup_tool_cli", TOOL)
tool = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tool)

from tests.setup import test_init_docker as T  # noqa: E402  (the fixtures and fakes live there)


def run_tool(cwd, *args):
    return subprocess.run([sys.executable, str(TOOL), *args], cwd=cwd, capture_output=True, text=True, timeout=60)


def draft(tmp_path, name="notes", answers=None):
    d = tmp_path / f"d-{name}"
    d.mkdir()
    cs = T.load_fixture(name)
    f = T.Fetch(answers if answers is not None else {"http://127.0.0.1:8080/healthz": 200})
    code, text, said, *_ = T.run_init(d, cs, f, {T.AM_PATH: T.AM_TEXT})
    assert code == 0
    return d / "clockbot.yaml", text, said


# ---- finding 2: nothing but a known subcommand or an .env path may reach the key writer -----------------------
@pytest.mark.parametrize("arg", ["--help", "-h"])
def test_help_prints_usage_and_writes_nothing(tmp_path, arg):
    r = run_tool(tmp_path, arg)
    assert r.returncode == 0 and "usage" in r.stdout.lower()
    assert "init" in r.stdout and "check" in r.stdout
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("arg", ["bogus", "--nonsense", "checkk", "Init", "clockbot.yaml", "keys.txt"])
def test_an_unknown_argument_exits_non_zero_names_it_and_writes_nothing(tmp_path, arg):
    r = run_tool(tmp_path, arg)
    assert r.returncode != 0
    assert arg in (r.stdout + r.stderr) and "usage" in (r.stdout + r.stderr).lower()
    assert list(tmp_path.iterdir()) == []


def test_an_extra_argument_after_an_env_path_is_the_one_named_and_nothing_is_written(tmp_path):
    r = run_tool(tmp_path, "prod.env", "extra")
    assert r.returncode == 2
    assert "unknown argument 'extra'" in r.stderr
    assert "unknown argument 'prod.env'" not in r.stderr
    assert list(tmp_path.iterdir()) == []


def test_check_without_a_file_is_an_error_and_writes_nothing(tmp_path):
    r = run_tool(tmp_path, "check")
    assert r.returncode != 0 and "clockbot.yaml" in (r.stdout + r.stderr)
    assert list(tmp_path.iterdir()) == []


def test_two_extra_arguments_are_refused_and_write_nothing(tmp_path):
    r = run_tool(tmp_path, "check", "a.yaml", "b.yaml")
    assert r.returncode != 0 and list(tmp_path.iterdir()) == []


def test_an_env_path_still_works(tmp_path):
    env = tmp_path / ".env"
    assert tool.main(["setup.py", str(env)]) == 0
    assert "CLOCKBOT_PLATFORM_KEY=" in env.read_text(encoding="utf-8")
    other = tmp_path / "prod.env"
    assert tool.main(["setup.py", str(other)]) == 0 and other.exists()


def test_in_process_main_refuses_an_unknown_argument_too(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    assert tool.main(["setup.py", "bogus"]) != 0
    seen = capsys.readouterr()
    assert "bogus" in seen.out + seen.err
    assert list(tmp_path.iterdir()) == []


# ---- findings 3 and 4: check ------------------------------------------------------------------------------
def test_check_runs_the_same_check_as_the_loader_and_lists_the_rules_and_modes(tmp_path):
    from clockbot.profile.__main__ import summary
    from clockbot.profile import load
    path, text, said = draft(tmp_path)
    r = run_tool(tmp_path, "check", str(path))
    assert r.returncode == 0, r.stdout + r.stderr
    assert summary(load(path), str(path)) in r.stdout                   # the loader's own summary, unchanged
    assert "built-in alert rules" in r.stdout
    assert "web: ServiceDown (for_s 20)" in r.stdout
    assert "restart_web: watch; would stop at ask until web says stateless: true" in r.stdout
    assert list(tmp_path.glob("*")) == [tmp_path / "d-notes"]            # check writes nothing


def test_check_defaults_to_clockbot_yaml_in_the_working_folder(tmp_path):
    path, text, said = draft(tmp_path)
    (tmp_path / "clockbot.yaml").write_text(text, encoding="utf-8")
    r = run_tool(tmp_path, "check")
    assert r.returncode == 0 and "OK" in r.stdout


def test_check_names_a_service_with_no_health_url_as_not_covered_by_the_probe_rules(tmp_path):
    path, text, said = draft(tmp_path, answers={})
    r = run_tool(tmp_path, "check", str(path))
    assert r.returncode == 0
    line = next(ln for ln in r.stdout.splitlines() if ln.strip().startswith("web:") and "Down" in ln)
    assert "ServiceDown and SlowResponses need a health URL" in line and "CrashLooping" in line


def test_check_after_stateless_says_the_action_can_go_up_to_auto(tmp_path):
    path, text, said = draft(tmp_path)
    path.write_text(text.replace("#    stateless: true   # <-", "    stateless: true   # <-", 1), encoding="utf-8")
    r = run_tool(tmp_path, "check", str(path))
    assert "restart_web: watch; web says stateless: true, so it can go up to auto" in r.stdout


def test_check_lists_every_service_and_action_of_the_monitoring_app(tmp_path):
    path, text, said = draft(tmp_path, "monitored", answers={"http://127.0.0.1:9000/health": 200})
    r = run_tool(tmp_path, "check", str(path))
    assert r.returncode == 0
    for s in ("alertmanager", "api", "db", "grafana", "prometheus", "status-page"):
        assert any(ln.strip().startswith(f"{s}:") and ("ServiceDown" in ln or "CrashLooping" in ln)
                   for ln in r.stdout.splitlines()), s
    assert r.stdout.count("; would stop at ask until") == 5


def test_known_bad_check_fails_on_a_bad_file_with_the_loaders_reasons(tmp_path):
    path, text, said = draft(tmp_path)
    bad = tmp_path / "bad.yaml"
    bad.write_text(text.replace('verb: "restart"', 'verb: "reboot_host"'), encoding="utf-8")
    r = run_tool(tmp_path, "check", str(bad))
    assert r.returncode == 1 and "reboot_host" in r.stdout and "built-in alert rules" not in r.stdout


def test_check_with_the_builtin_rules_off_says_so(tmp_path):
    path, text, said = draft(tmp_path)
    path.write_text(text.replace('rules: "on"', 'rules: "off"'), encoding="utf-8")
    r = run_tool(tmp_path, "check", str(path))
    assert r.returncode == 0 and "built-in alert rules: off" in r.stdout


# ---- finding 5: the health URLs need the app's network ------------------------------------------------------
def test_init_names_the_compose_network_in_the_file_and_in_a_printed_step(tmp_path):
    path, text, said = draft(tmp_path)
    out = "\n".join(said)
    assert "# The health URLs below are Compose service names: they resolve only on the app's Compose network " \
           "`notes_default`; the ops API must join it." in text
    assert "The app's services sit on the network `notes_default`; the ops API joins it" in out
    assert "echo APP_NETWORK=notes_default >> deploy/docker/.env" in out      # round 7: the Docker install's own step
    assert 'health: "http://web:8000/healthz"' in text                 # how the URL is written is unchanged


def test_init_prints_no_network_step_when_no_health_url_was_written(tmp_path):
    path, text, said = draft(tmp_path, answers={})
    assert "must join" not in text and "must join" not in "\n".join(said)


def test_init_says_so_when_it_cannot_read_the_network_name(tmp_path):
    cs = [T.mk("a-1", "web", exposed=[8000], published={8000: 8080})]
    cs[0]["NetworkSettings"].pop("Networks", None)
    code, text, said, *_ = T.run_init(tmp_path, cs, T.Fetch({"http://127.0.0.1:8080/health": 200}))
    assert "the app's Compose network (init could not read its name)" in text
    assert "must join the app's Compose network" in "\n".join(said)


def test_init_lists_each_network_the_services_share(tmp_path):
    cs = [T.mk("a-1", "web", exposed=[8000], published={8000: 8080}), T.mk("a-2", "api")]
    cs[0]["NetworkSettings"]["Networks"] = {"demo_front": {"Aliases": ["web"]}, "demo_back": {"Aliases": ["web"]}}
    cs[1]["NetworkSettings"]["Networks"] = {"demo_back": {"Aliases": ["api"]}}
    code, text, said, *_ = T.run_init(tmp_path, cs, T.Fetch({"http://127.0.0.1:8080/health": 200}))
    assert "networks `demo_back`, `demo_front`" in text


def test_init_never_prints_a_network_name_the_setup_file_would_read_as_a_secret(tmp_path):
    bad = "x9" * 20 + "_default"
    cs = [T.mk("a-1", "web", exposed=[8000], published={8000: 8080})]
    cs[0]["NetworkSettings"]["Networks"] = {bad: {"Aliases": ["web"]}}
    code, text, said, *_ = T.run_init(tmp_path, cs, T.Fetch({"http://127.0.0.1:8080/health": 200}))
    assert bad not in text + "\n".join(said)
    assert "init could not read its name" in text


# ---- finding 6: the stateless comment says what it changes -------------------------------------------------
STATELESS = ("#    stateless: true   # <- lets a restart of this service run on its own (mode auto) instead of "
             "stopping at ask; say it only if a restart loses nothing, then delete the first character of this line (the #)")


def test_the_stateless_comment_says_what_it_changes_in_one_line(tmp_path):
    from clockbot.profile import load
    path, text, said = draft(tmp_path)
    assert text.count(STATELESS) == 1
    assert not [ln for ln in text.splitlines() if "stateless" in ln and not ln.lstrip().startswith("#")]
    path.write_text(text.replace(STATELESS, STATELESS[1:]), encoding="utf-8")
    assert load(path).services["web"].stateless is True


# ---- init's last line names the check command ----------------------------------------------------------------
def test_the_last_line_names_check_and_no_longer_says_it_arrives_later(tmp_path):
    path, text, said = draft(tmp_path)
    # round 7: the Docker install's steps end the output; the check command is one of them (step 2)
    check = [ln for ln in said if ln.lstrip().startswith("2. python tools/setup.py check ")]
    assert len(check) == 1 and "deploy/docker/clockbot.yaml" in check[0]
    assert "later build" not in "\n".join(said) and "python -m clockbot.profile" not in "\n".join(said)
    assert str(path) in "\n".join(said)
