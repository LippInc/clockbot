"""Install polish fix 1, L5 and L6: the line setup.py prints for applying the install's .env.

L5: the path is one shell word even with a space in it; the README's relative form is printed when it applies; `-p <project>`
is carried when one was given. L6: a CLOCKBOT_MODE change (LIVE to RULES or back) prints the line too.
"""
from __future__ import annotations

import importlib.util
import shlex
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("setup_tool_apply_line", REPO / "tools" / "setup.py")
tool = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tool)

README_FORM = "docker compose -f deploy/docker/compose.yml up -d --build"


def env_in(folder: Path, key: str = "") -> Path:
    folder.mkdir(parents=True)
    p = folder / ".env"
    p.write_text(f"ANTHROPIC_API_KEY={key}\n", encoding="utf-8")
    return p


def apply_lines(out: str) -> list[str]:
    return [ln.strip() for ln in out.splitlines() if ln.strip().startswith("docker compose")]


def test_l5_a_path_with_a_space_stays_one_word(tmp_path, capsys):
    folder = tmp_path / "sp ace" / "deploy" / "docker"
    p = env_in(folder, "sk-ant-test")
    assert tool.main(["setup.py", str(p), "--install"]) == 0
    (line,) = apply_lines(capsys.readouterr().out)
    words = shlex.split(line)
    assert words[:3] == ["docker", "compose", "-f"], words
    assert words[3] == f"{folder.as_posix()}/compose.yml", words
    assert words[4:] == ["up", "-d", "--build"], words


def test_l5_the_readme_form_is_printed_when_the_folder_is_deploy_docker_under_the_cwd(tmp_path, capsys, monkeypatch):
    p = env_in(tmp_path / "deploy" / "docker", "sk-ant-test")
    monkeypatch.chdir(tmp_path)
    assert tool.main(["setup.py", str(p), "--install"]) == 0                 # an absolute path, from the repo's root
    assert apply_lines(capsys.readouterr().out) == [README_FORM]


def test_l5_another_folder_keeps_its_own_path(tmp_path, capsys, monkeypatch):
    p = env_in(tmp_path / "elsewhere", "sk-ant-test")
    monkeypatch.chdir(tmp_path)
    assert tool.main(["setup.py", str(p), "--install"]) == 0
    (line,) = apply_lines(capsys.readouterr().out)
    assert shlex.split(line)[3] == f"{(tmp_path / 'elsewhere').as_posix()}/compose.yml", line


@pytest.mark.parametrize("flag", ["-p", "--project"])
def test_l5_a_project_name_is_carried_into_the_line(tmp_path, capsys, monkeypatch, flag):
    p = env_in(tmp_path / "deploy" / "docker", "sk-ant-test")
    monkeypatch.chdir(tmp_path)
    assert tool.main(["setup.py", str(p), "--install", flag, "cbp"]) == 0
    assert apply_lines(capsys.readouterr().out) == ["docker compose -f deploy/docker/compose.yml -p cbp up -d --build"]


def test_l5_no_project_name_means_no_p_in_the_line(tmp_path, capsys, monkeypatch):
    p = env_in(tmp_path / "deploy" / "docker", "sk-ant-test")
    monkeypatch.chdir(tmp_path)
    assert tool.main(["setup.py", str(p), "--install"]) == 0
    (line,) = apply_lines(capsys.readouterr().out)
    assert "-p" not in shlex.split(line)


@pytest.mark.parametrize("argv_tail", [["-p"], ["-p", ""], ["-p", "Bad Name"], ["-p", "-f"], ["-p", "a", "-p", "b"]])
def test_l5_a_missing_or_bad_project_name_is_refused_and_writes_nothing(tmp_path, capsys, argv_tail):
    folder = tmp_path / "deploy" / "docker"
    folder.mkdir(parents=True)
    p = folder / ".env"
    assert tool.main(["setup.py", str(p), "--install", *argv_tail]) == 2
    err = capsys.readouterr().err
    assert "project" in err and "lowercase" in err, err                      # names the rule it broke
    assert not p.exists() and not (folder / "runs").exists()


def test_l5_the_project_flag_is_refused_for_the_sandbox_writer(tmp_path, capsys):
    p = tmp_path / ".env"
    assert tool.main(["setup.py", str(p), "-p", "cbp"]) == 2
    assert "Docker install" in capsys.readouterr().err
    assert not p.exists()


def test_l5_the_usage_and_the_readmes_name_the_project_flag():
    assert "--project" in tool.USAGE
    for name in ("README.md", "deploy/docker/README.md"):
        text = (REPO / name).read_text(encoding="utf-8").replace(chr(10), " ")
        assert "tools/setup.py deploy/docker/.env -p <name>" in text, name


def mode_change(tmp_path, monkeypatch, capsys, was_key: str, now_key: str) -> str:
    """First run with `was_key` on the key line, then the owner sets `now_key`, then the second run: its output."""
    p = env_in(tmp_path / "deploy" / "docker", was_key)
    monkeypatch.chdir(tmp_path)
    assert tool.main(["setup.py", str(p), "--install"]) == 0
    p.write_text(p.read_text(encoding="utf-8").replace(f"ANTHROPIC_API_KEY={was_key}", f"ANTHROPIC_API_KEY={now_key}", 1), encoding="utf-8")
    capsys.readouterr()
    assert tool.main(["setup.py", str(p), "--install"]) == 0
    return capsys.readouterr().out


def test_l6_live_to_rules_prints_the_message_and_then_the_apply_line(tmp_path, capsys, monkeypatch):
    out = mode_change(tmp_path, monkeypatch, capsys, "sk-ant-test", "")
    assert "CLOCKBOT_MODE LIVE -> RULES" in out, out
    assert "put your key on the ANTHROPIC_API_KEY= line" in out, out          # today's message stays
    assert apply_lines(out) == [README_FORM], out
    assert out.index("put your key") < out.index(README_FORM)                 # after the existing message


def test_l6_rules_to_live_still_prints_the_apply_line_once(tmp_path, capsys, monkeypatch):
    out = mode_change(tmp_path, monkeypatch, capsys, "", "sk-ant-test")
    assert apply_lines(out) == [README_FORM], out


def test_l6_a_run_with_no_key_and_no_mode_change_prints_no_apply_line(tmp_path, capsys, monkeypatch):
    p = env_in(tmp_path / "deploy" / "docker", "")
    monkeypatch.chdir(tmp_path)
    assert tool.main(["setup.py", str(p), "--install"]) == 0
    capsys.readouterr()
    assert tool.main(["setup.py", str(p), "--install"]) == 0
    assert apply_lines(capsys.readouterr().out) == []
