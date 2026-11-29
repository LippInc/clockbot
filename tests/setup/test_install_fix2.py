"""Install polish fix 2: the two gating LOWs of the re-review.

G1: a chmod the file system refuses prints one line naming the path and the run goes on, for the folders too.
"""
from __future__ import annotations

import importlib.util
import os
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("setup_tool_fix2", REPO / "tools" / "setup.py")
tool = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tool)


def refuse(path, mode, *a, **k):
    raise PermissionError(1, "Operation not permitted", str(path))


def refuse_everything(monkeypatch):
    """Every chmod the run can reach is refused: the setup's own seam, os.chmod and so Path.chmod."""
    monkeypatch.setattr(tool, "_POSIX", True, raising=False)
    monkeypatch.setattr(tool, "_chmod", refuse, raising=False)
    monkeypatch.setattr(os, "chmod", refuse)


# ---- G1: the folders ---------------------------------------------------------------------------------
def test_g1_install_every_chmod_refused_the_run_finishes_with_one_line_per_path(tmp_path, monkeypatch, capsys):
    refuse_everything(monkeypatch)
    p = tmp_path / ".env"
    assert tool.main(["setup.py", str(p), "--install"]) == 0
    captured = capsys.readouterr()
    lines = [ln for ln in captured.err.splitlines() if "could not set mode" in ln]
    for named in (p, tmp_path / "runs", tmp_path / "intake"):
        assert len([ln for ln in lines if str(named) in ln]) == 1, (named, captured.err)
    assert len(lines) == 3, lines
    assert (tmp_path / "runs").is_dir() and (tmp_path / "intake").is_dir()
    assert "ready for the containers" in captured.out                 # the run reached its last step
    assert "AGENT_KEY=" in p.read_text(encoding="utf-8")


def test_g1_sandbox_every_chmod_refused_the_run_finishes_with_one_line_per_path(tmp_path, monkeypatch, capsys):
    refuse_everything(monkeypatch)
    p = tmp_path / ".env"
    assert tool.main(["setup.py", str(p)]) == 0
    captured = capsys.readouterr()
    lines = [ln for ln in captured.err.splitlines() if "could not set mode" in ln]
    for named in (p, *(tmp_path / d for d in tool.BIND_DIRS)):
        assert len([ln for ln in lines if str(named) in ln]) == 1, (named, captured.err)
    assert len(lines) == 1 + len(tool.BIND_DIRS), lines
    assert all((tmp_path / d).is_dir() for d in tool.BIND_DIRS)
    assert "ready for the containers to write" in captured.out


def test_g1_the_folder_line_names_the_mode_and_says_the_folder_keeps_its_own(tmp_path, monkeypatch, capsys):
    refuse_everything(monkeypatch)
    assert tool.main(["setup.py", str(tmp_path / ".env"), "--install"]) == 0
    (line,) = [ln for ln in capsys.readouterr().err.splitlines() if str(tmp_path / "runs") in ln]
    assert "0777" in line and "Operation not permitted" in line and "keeps the mode it has" in line, line


def test_g1_set_dir_mode_asks_the_seam_on_posix_and_never_raises(tmp_path, capsys):
    calls = []
    tool.set_dir_mode(tmp_path, 0o755, posix=True, chmod=lambda p, m: calls.append((Path(p).name, m)))
    assert calls == [(tmp_path.name, 0o755)]
    tool.set_dir_mode(tmp_path, 0o777, posix=True, chmod=refuse)
    assert str(tmp_path) in capsys.readouterr().err
