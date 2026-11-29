"""Install polish fix 2, F-d: on Windows a path with a `$` (or a backtick) in it is not wrapped in double quotes, because
PowerShell expands `$name` inside them (probe: "C:/x/$HOME/compose.yml" came back with the home folder spliced in). Such a path is
wrapped in single quotes, which PowerShell passes through as it is, and one more line says what to do in cmd.exe."""
from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("setup_tool_fix2_winquote", REPO / "tools" / "setup.py")
tool = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tool)


@pytest.fixture
def windows(monkeypatch):
    monkeypatch.setattr(tool, "_POSIX", False, raising=False)


def test_fd_a_dollar_in_the_path_gets_single_quotes(windows):
    assert tool._shell_word("C:/x/$HOME/compose.yml") == "'C:/x/$HOME/compose.yml'"
    assert tool._shell_word("C:/x/a`b/compose.yml") == "'C:/x/a`b/compose.yml'"


def test_fd_a_single_quote_in_such_a_path_is_doubled(windows):
    assert tool._shell_word("C:/x/it's $HOME/compose.yml") == "'C:/x/it''s $HOME/compose.yml'"


def test_fd_a_space_without_a_dollar_keeps_the_double_quotes_both_shells_read(windows):
    assert tool._shell_word("C:/x/w sp/compose.yml") == '"C:/x/w sp/compose.yml"'
    assert tool._shell_word("C:/x/plain/compose.yml") == "C:/x/plain/compose.yml"


def test_fd_posix_is_untouched(monkeypatch):
    monkeypatch.setattr(tool, "_POSIX", True, raising=False)
    assert tool._shell_word("/x/$HOME/compose.yml") == "'/x/$HOME/compose.yml'"        # shlex.quote already does this


def run_with_key(tmp_path, capsys):
    folder = tmp_path / "w $HOME dir"
    folder.mkdir()
    p = folder / ".env"
    p.write_text("ANTHROPIC_API_KEY=sk-ant-test\n", encoding="utf-8")
    assert tool.main(["setup.py", str(p), "--install"]) == 0
    return folder, capsys.readouterr().out


def test_fd_the_apply_line_for_such_a_folder_is_single_quoted_and_followed_by_the_cmd_note(tmp_path, capsys, windows):
    folder, out = run_with_key(tmp_path, capsys)
    lines = out.splitlines()
    at = next(i for i, ln in enumerate(lines) if ln.strip().startswith("docker compose"))
    assert lines[at].strip() == f"docker compose -f '{folder.as_posix()}/compose.yml' up -d --build", lines[at]
    assert "PowerShell" in lines[at + 1] and "cmd.exe" in lines[at + 1] and "double quotes" in lines[at + 1], lines[at + 1]


def test_fd_a_plain_windows_folder_gets_no_note(tmp_path, capsys, windows):
    folder = tmp_path / "plain"
    folder.mkdir()
    p = folder / ".env"
    p.write_text("ANTHROPIC_API_KEY=sk-ant-test\n", encoding="utf-8")
    assert tool.main(["setup.py", str(p), "--install"]) == 0
    assert "cmd.exe" not in capsys.readouterr().out


def test_fd_the_next_line_gets_the_same_treatment(tmp_path, capsys, windows):
    folder = tmp_path / "w $HOME dir"
    folder.mkdir()
    p = folder / ".env"
    assert tool.main(["setup.py", str(p), "--install"]) == 0
    lines = capsys.readouterr().out.splitlines()
    at = next(i for i, ln in enumerate(lines) if ln.startswith("Next: echo APP_NETWORK="))
    assert f">> '{p.as_posix()}'" in lines[at] and "cmd.exe" in lines[at + 1], lines[at:at + 2]
