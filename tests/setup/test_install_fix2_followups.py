"""Install polish fix 2, the follow-ups (F-a, F-d here; F-b in test_allow, F-c in tests/install)."""
from __future__ import annotations

import importlib.util
import shlex
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("setup_tool_fix2_followups", REPO / "tools" / "setup.py")
tool = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tool)


def next_line(out: str) -> str:
    (line,) = [ln for ln in out.splitlines() if ln.startswith("Next: echo APP_NETWORK=")]
    return line


def test_fa_the_next_line_keeps_a_path_with_a_space_as_one_word(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(tool, "_POSIX", True, raising=False)
    folder = tmp_path / "sp ace"
    folder.mkdir()
    p = folder / ".env"
    assert tool.main(["setup.py", str(p), "--install"]) == 0
    line = next_line(capsys.readouterr().out)
    target = line.split(" >> ", 1)[1].split("      (", 1)[0]        # what follows `>>`, up to the note in brackets
    assert shlex.split(target) == [p.as_posix()], line


def test_fa_the_next_line_for_a_plain_path_is_unchanged(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(tool, "_POSIX", False, raising=False)               # the Windows form: a forward-slash path is not quoted
    p = tmp_path / ".env"
    assert tool.main(["setup.py", str(p), "--install"]) == 0
    assert f" >> {p.as_posix()}      (docker network ls lists the networks)" in next_line(capsys.readouterr().out)


def test_fa_the_next_line_for_a_windows_path_with_a_space_is_double_quoted(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(tool, "_POSIX", False, raising=False)
    folder = tmp_path / "sp ace"
    folder.mkdir()
    p = folder / ".env"
    assert tool.main(["setup.py", str(p), "--install"]) == 0
    assert f' >> "{p.as_posix()}"      (' in next_line(capsys.readouterr().out)
