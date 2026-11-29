"""Install polish F3: what the second run of `python tools/setup.py deploy/docker/.env` says, and the file mode.

F3: with the key already in .env, the second run used to say "put your key on the ANTHROPIC_API_KEY= line and run this
command again" and never said that the running agent keeps its old mode until `up -d` runs again.
"""
from __future__ import annotations

import importlib.util
import os
import re
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
spec = importlib.util.spec_from_file_location("setup_tool_second_run", REPO / "tools" / "setup.py")
tool = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tool)

UP_LINE = "docker compose -f deploy/docker/compose.yml up -d --build"
OLD_PROMPT = "put your key on the ANTHROPIC_API_KEY= line and run this command again"


def second_run(tmp_path, capsys, key: str) -> str:
    """First run in deploy/docker, then the owner puts `key` on the key line, then the second run: its output."""
    folder = tmp_path / "deploy" / "docker"
    p = folder / ".env"
    folder.mkdir(parents=True)
    assert tool.main(["setup.py", str(p), "--install"]) == 0
    capsys.readouterr()
    p.write_text(p.read_text(encoding="utf-8").replace("ANTHROPIC_API_KEY=", f"ANTHROPIC_API_KEY={key}", 1), encoding="utf-8")
    assert tool.main(["setup.py", str(p), "--install"]) == 0
    return capsys.readouterr().out


def test_f3_second_run_with_the_key_says_live_and_prints_the_up_line(tmp_path, capsys):
    out = second_run(tmp_path, capsys, "sk-ant-test-0000")
    assert OLD_PROMPT not in out, out                       # today's output: the key is there, the text still asks for it
    assert "CLOCKBOT_MODE is LIVE" in out, out
    assert "-f " in out and "compose.yml up -d" in out, out
    assert "sk-ant-test-0000" not in out                    # the key itself is never echoed


def test_f3_the_printed_up_line_is_the_one_the_readme_step_uses(tmp_path, capsys, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "deploy" / "docker").mkdir(parents=True)
    assert tool.main(["setup.py", "deploy/docker/.env", "--install"]) == 0
    p = tmp_path / "deploy" / "docker" / ".env"
    p.write_text(p.read_text(encoding="utf-8").replace("ANTHROPIC_API_KEY=", "ANTHROPIC_API_KEY=sk-x", 1), encoding="utf-8")
    capsys.readouterr()
    assert tool.main(["setup.py", "deploy/docker/.env", "--install"]) == 0
    out = capsys.readouterr().out
    assert UP_LINE in out, out
    for readme in (REPO / "deploy" / "docker" / "README.md",):
        assert UP_LINE in readme.read_text(encoding="utf-8"), f"{readme} does not carry the line setup.py prints"


def test_f3_second_run_without_the_key_keeps_todays_message(tmp_path, capsys):
    out = second_run(tmp_path, capsys, "")
    assert OLD_PROMPT in out, out
    assert "up -d" not in out and "CLOCKBOT_MODE is LIVE" not in out, out


def test_f3_an_owners_own_mode_line_is_reported_as_it_is(tmp_path, capsys):
    folder = tmp_path / "deploy" / "docker"
    folder.mkdir(parents=True)
    p = folder / ".env"
    p.write_text("ANTHROPIC_API_KEY=sk-ant-test\nCLOCKBOT_MODE=RULES\n", encoding="utf-8")
    assert tool.main(["setup.py", str(p), "--install"]) == 0
    out = capsys.readouterr().out
    assert "CLOCKBOT_MODE is RULES" in out and "LIVE" not in out, out
    assert OLD_PROMPT not in out


def test_f3_a_quoted_empty_key_is_no_key(tmp_path, capsys):
    out = second_run(tmp_path, capsys, '""')
    assert OLD_PROMPT in out and "up -d" not in out, out


def test_f3_the_readmes_say_an_env_change_takes_effect_at_the_next_up():
    sentence = re.compile(r"change to `deploy/docker/\.env` takes effect at the next `docker compose -f deploy/docker/compose\.yml up -d")
    for name in ("README.md", "deploy/docker/README.md"):
        text = (REPO / name).read_text(encoding="utf-8").replace("\n", " ")
        assert sentence.search(text), f"{name} does not say a .env change needs the next `up -d`"
