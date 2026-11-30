"""Round 7, item 5: `tools/setup.py <path>.env` for an install writes only what an install uses.

The sandbox's behaviour stays exactly as it is (tests/test_setup.py is its test). The install is chosen by the flag
`--install`, or by the env file's folder holding the install's compose.yml (the one with the `proxyconf` service).
"""
from __future__ import annotations

import importlib.util
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
TOOL = REPO / "tools" / "setup.py"
spec = importlib.util.spec_from_file_location("setup_tool_install", TOOL)
tool = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tool)

INSTALL_KEYS = {"AGENT_KEY", "CLOCKBOT_APPROVAL_TOKEN", "ALERT_WEBHOOK_TOKEN", "ANTHROPIC_API_KEY", "CLOCKBOT_MODE"}
SANDBOX_ONLY = {"CLOCKBOT_PLATFORM_KEY", "CHAOS_PLATFORM_KEY", "HARNESS_KEY"}
SANDBOX_DIRS = {"runs", "eval-results", "intake", "tests"}
MARKER = ("# CLOCKBOT_MODE follows ANTHROPIC_API_KEY: tools/setup.py keeps it in step every time it runs. "
          "Delete this line to set CLOCKBOT_MODE yourself.")


def run(path: Path, *flags: str, text: str | None = None) -> dict:
    if text is not None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    assert tool.main(["setup.py", str(path), *flags]) == 0
    return tool.read_env(path)


def folders(d: Path) -> set:
    return {p.name for p in d.iterdir() if p.is_dir()}


# ---- only the install's keys and folders ---------------------------------------------------------------
def test_install_flag_writes_only_the_installs_keys(tmp_path):
    env = run(tmp_path / ".env", "--install")
    assert set(env) == INSTALL_KEYS
    assert not (set(env) & SANDBOX_ONLY)
    assert all(env[k] for k in ("AGENT_KEY", "CLOCKBOT_APPROVAL_TOKEN", "ALERT_WEBHOOK_TOKEN"))
    assert env["ANTHROPIC_API_KEY"] == "" and env["CLOCKBOT_MODE"] == "RULES"


def test_install_flag_makes_only_the_folders_the_install_mounts(tmp_path):
    run(tmp_path / ".env", "--install")
    assert folders(tmp_path) == {"runs", "intake"}
    assert not (tmp_path / "tests").exists() and not (tmp_path / "eval-results").exists()
    if hasattr(os, "geteuid"):                                     # mode bits mean something on POSIX hosts only
        assert (tmp_path / "runs").stat().st_mode & 0o777 == 0o777          # the agent (uid 10001) writes here
        assert not (tmp_path / "intake").stat().st_mode & 0o022            # the agent only reads it: nobody else writes


def make_install_folder(d: Path) -> Path:
    d.mkdir(parents=True, exist_ok=True)
    (d / "compose.yml").write_text("services:\n  proxyconf: {}\n  opsapi: {}\n", encoding="utf-8")
    return d / ".env"


def test_an_env_file_in_the_installs_folder_is_an_install_without_the_flag(tmp_path):
    env_path = make_install_folder(tmp_path / "deploy" / "docker")
    env = run(env_path)
    assert set(env) == INSTALL_KEYS and folders(env_path.parent) == {"runs", "intake"}


def test_a_folder_with_some_other_compose_file_is_still_the_sandbox(tmp_path):
    (tmp_path / "compose.yml").write_text("services:\n  web: {}\n", encoding="utf-8")
    env = run(tmp_path / ".env")
    assert SANDBOX_ONLY <= set(env) and folders(tmp_path) == SANDBOX_DIRS


def test_the_sandbox_is_unchanged_without_the_flag_and_outside_the_install_folder(tmp_path):
    env = run(tmp_path / ".env")
    assert set(env) == set(tool.GENERATED) | {"ANTHROPIC_API_KEY", "CLOCKBOT_MODE"}
    assert SANDBOX_ONLY <= set(env)
    assert folders(tmp_path) == SANDBOX_DIRS and (tmp_path / "tests" / "trap-pack").is_dir()


def test_install_keys_already_in_an_old_file_are_left_alone(tmp_path):
    old = "CLOCKBOT_PLATFORM_KEY=keep-me\nHARNESS_KEY=and-me\nAGENT_KEY=mine\n"
    env = run(tmp_path / ".env", "--install", text=old)
    assert env["CLOCKBOT_PLATFORM_KEY"] == "keep-me" and env["HARNESS_KEY"] == "and-me" and env["AGENT_KEY"] == "mine"
    assert "CHAOS_PLATFORM_KEY" not in env
    assert (tmp_path / ".env").read_text(encoding="utf-8").startswith(old)       # appended to, never rewritten


def test_keys_are_generated_once_and_a_second_run_changes_nothing(tmp_path):
    p = tmp_path / ".env"
    first = run(p, "--install")
    before = p.read_bytes()
    assert run(p, "--install") == first and p.read_bytes() == before


def test_with_no_path_the_flag_names_the_installs_own_env_file():
    # not run for real: it would write into this checkout
    assert tool.default_path(True) == REPO / "deploy" / "docker" / ".env"
    assert tool.default_path(False) == REPO / ".env"


# ---- CLOCKBOT_MODE follows the key every time the file is written ---------------------------------------------------
def test_the_mode_follows_the_key_each_time_the_file_is_written(tmp_path):
    p = tmp_path / ".env"
    assert run(p, "--install")["CLOCKBOT_MODE"] == "RULES"
    text = p.read_text(encoding="utf-8").replace("ANTHROPIC_API_KEY=", "ANTHROPIC_API_KEY=sk-ant-test")
    p.write_text(text, encoding="utf-8")
    assert run(p, "--install")["CLOCKBOT_MODE"] == "LIVE"
    p.write_text(text.replace("sk-ant-test", ""), encoding="utf-8")
    assert run(p, "--install")["CLOCKBOT_MODE"] == "RULES"


def test_a_key_given_before_the_first_run_means_live_at_once(tmp_path):
    assert run(tmp_path / ".env", "--install", text="ANTHROPIC_API_KEY=sk-ant-test\n")["CLOCKBOT_MODE"] == "LIVE"


def test_a_quoted_empty_key_is_no_key(tmp_path):
    assert run(tmp_path / ".env", "--install", text='ANTHROPIC_API_KEY=""\n')["CLOCKBOT_MODE"] == "RULES"


def test_the_managed_mode_line_says_it_is_managed_and_only_that_line_changes(tmp_path):
    p = tmp_path / ".env"
    run(p, "--install")
    assert MARKER + "\nCLOCKBOT_MODE=RULES" in p.read_text(encoding="utf-8")
    text = p.read_text(encoding="utf-8")
    p.write_text(text.replace("ANTHROPIC_API_KEY=", "ANTHROPIC_API_KEY=k"), encoding="utf-8")
    before = p.read_text(encoding="utf-8")
    run(p, "--install")
    after = p.read_text(encoding="utf-8")
    assert after == before.replace("CLOCKBOT_MODE=RULES", "CLOCKBOT_MODE=LIVE")


@pytest.mark.parametrize("own,key", [("CLOCKBOT_MODE=RULES", "sk-ant-test"), ("CLOCKBOT_MODE=LIVE", ""),
                                     ("CLOCKBOT_MODE=live", ""), ("CLOCKBOT_MODE=RULES  ", "sk-ant-test")])
def test_an_owners_own_mode_line_is_never_overwritten(tmp_path, own, key):
    p = tmp_path / ".env"
    text = f"AGENT_KEY=a\nANTHROPIC_API_KEY={key}\n{own}\n"
    for _ in range(2):
        env = run(p, "--install", text=text if _ == 0 else None)
        assert env["CLOCKBOT_MODE"] == own.split("=", 1)[1].strip()
    assert own in p.read_text(encoding="utf-8").splitlines()


def test_the_owner_taking_over_a_managed_line_by_deleting_the_marker_is_respected(tmp_path):
    p = tmp_path / ".env"
    run(p, "--install")
    p.write_text(p.read_text(encoding="utf-8").replace(MARKER + "\n", "").replace("ANTHROPIC_API_KEY=",
                                                                                   "ANTHROPIC_API_KEY=sk-ant-test"),
                 encoding="utf-8")
    assert run(p, "--install")["CLOCKBOT_MODE"] == "RULES"          # their RULES, whatever the key says


def test_a_marker_that_is_not_directly_above_the_line_does_not_make_it_ours(tmp_path):
    p = tmp_path / ".env"
    text = f"{MARKER}\nAGENT_KEY=a\nCLOCKBOT_MODE=RULES\nANTHROPIC_API_KEY=sk-ant-test\n"
    assert run(p, "--install", text=text)["CLOCKBOT_MODE"] == "RULES"


def test_the_sandbox_mode_line_now_follows_the_key_too(tmp_path):
    # Was pinned "as today: the sandbox's mode is not managed" (written once, never again); a judge who ran setup.py
    # before pasting the key stayed in RULES for good. The sandbox writer now keeps its own line in step, like the install.
    p = tmp_path / ".env"
    assert run(p)["CLOCKBOT_MODE"] == "RULES"
    p.write_text(p.read_text(encoding="utf-8").replace("ANTHROPIC_API_KEY=", "ANTHROPIC_API_KEY=k"), encoding="utf-8")
    assert run(p)["CLOCKBOT_MODE"] == "LIVE"
    assert MARKER in p.read_text(encoding="utf-8")


# ---- the install's own compose file asks for exactly this -------------------------------------------------------------
def compose_text() -> str:
    real = REPO / "deploy" / "docker" / "compose.yml"
    return (real if real.is_file() else HERE / "fixtures" / "install-compose.yml").read_text(encoding="utf-8")


def test_every_key_compose_requires_is_written_and_every_folder_it_mounts_is_made(tmp_path):
    text = compose_text()
    required = set(re.findall(r"\$\{([A-Z_]+):\?", text))
    assert required, "the pattern found no required variable: it is broken"
    env = run(tmp_path / ".env", "--install")
    assert required - {"APP_NETWORK"} <= set(env), required - set(env)
    mounted = set(re.findall(r'"\./([A-Za-z0-9_.-]+):/', text))
    assert mounted and mounted <= folders(tmp_path), (mounted, folders(tmp_path))
    used = set(re.findall(r"\$\{([A-Z_]+)[:}]", text))
    assert {"AGENT_KEY", "CLOCKBOT_APPROVAL_TOKEN", "ALERT_WEBHOOK_TOKEN", "ANTHROPIC_API_KEY", "CLOCKBOT_MODE"} <= used
    assert not (used & SANDBOX_ONLY), "compose.yml reads a sandbox-only key: the install would need it"


# ---- the command line ----------------------------------------------------------------------------------------------------
def tool_run(cwd, *args):
    return subprocess.run([sys.executable, str(TOOL), *args], cwd=cwd, capture_output=True, text=True, timeout=60)


@pytest.mark.parametrize("order", ["flag-first", "flag-last"])
def test_the_flag_works_before_or_after_the_path(tmp_path, order):
    args = ["--install", "keys.env"] if order == "flag-first" else ["keys.env", "--install"]
    r = tool_run(tmp_path, *args)
    assert r.returncode == 0, r.stdout + r.stderr
    assert set(tool.read_env(tmp_path / "keys.env")) == INSTALL_KEYS and folders(tmp_path) == {"runs", "intake"}


def test_a_misspelt_flag_is_refused_and_writes_nothing(tmp_path):
    for bad in ("--instal", "--install=yes", "--sandbox"):
        r = tool_run(tmp_path, "keys.env", bad)
        assert r.returncode == 2 and bad in r.stderr and "usage" in r.stderr.lower()
    assert list(tmp_path.iterdir()) == []


def test_the_help_lists_the_flag_and_the_output_says_what_to_do_next(tmp_path):
    assert "--install" in tool_run(tmp_path, "--help").stdout
    r = tool_run(tmp_path, "--install", "keys.env")
    assert "APP_NETWORK" in r.stdout and "ANTHROPIC_API_KEY" in r.stdout and "CLOCKBOT_MODE" in r.stdout
    assert "eval-results" not in r.stdout and "trap-pack" not in r.stdout


# ---- fix run 1, LOW-4: the APP_NETWORK hint is printed until the line exists, then never ------------------------------
def test_low4_the_app_network_hint_is_printed_on_the_first_run_only_until_the_line_is_set(tmp_path, capsys):
    p = tmp_path / ".env"
    run(p, "--install")
    assert "echo APP_NETWORK=" in capsys.readouterr().out
    p.write_text(p.read_text(encoding="utf-8") + "APP_NETWORK=p_default\n", encoding="utf-8")
    before = p.read_bytes()
    env = run(p, "--install")
    out = capsys.readouterr().out
    assert "APP_NETWORK" not in out, out
    assert p.read_bytes() == before and env["APP_NETWORK"] == "p_default"
    assert (p.read_text(encoding="utf-8").count("APP_NETWORK=") == 1)


def test_low4_an_empty_app_network_line_still_counts_as_not_set(tmp_path, capsys):
    p = tmp_path / ".env"
    run(p, "--install", text="APP_NETWORK=\n")
    assert "echo APP_NETWORK=" in capsys.readouterr().out


# ---- what it says about the key -------------------------------------------------------------------------------------
PLANTED = "planted-key-value-that-must-never-be-printed-0123456789"


def said(tmp_path, capsys, text: str | None = None) -> str:
    capsys.readouterr()
    run(tmp_path / ".env", "--install", text=text)
    return capsys.readouterr().out


def test_with_no_key_it_still_says_where_to_put_one(tmp_path, capsys):
    out = said(tmp_path, capsys)
    assert "put your key on the ANTHROPIC_API_KEY= line" in out


def test_with_a_key_set_it_says_the_key_is_set_and_the_mode_is_live_and_never_shows_the_key(tmp_path, capsys):
    out = said(tmp_path, capsys, text=f"ANTHROPIC_API_KEY={PLANTED}\n")
    assert "put your key" not in out
    assert "ANTHROPIC_API_KEY is set" in out and "CLOCKBOT_MODE is LIVE" in out
    assert PLANTED not in out
    again = said(tmp_path, capsys)                    # the second run, the one a stranger does after putting the key in
    assert "put your key" not in again and "CLOCKBOT_MODE is LIVE" in again and PLANTED not in again


def test_a_key_with_a_mode_line_the_owner_wrote_says_that_mode(tmp_path, capsys):
    out = said(tmp_path, capsys, text=f"ANTHROPIC_API_KEY={PLANTED}\nCLOCKBOT_MODE=RULES\n")
    assert "ANTHROPIC_API_KEY is set" in out and "CLOCKBOT_MODE is RULES" in out and "put your key" not in out
    assert PLANTED not in out


def test_a_quoted_empty_key_still_says_where_to_put_one(tmp_path, capsys):
    assert "put your key on the ANTHROPIC_API_KEY= line" in said(tmp_path, capsys, text='ANTHROPIC_API_KEY=""\n')
