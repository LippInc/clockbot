"""Install polish fix 2: the two gating LOWs of the re-review.

G1: a chmod the file system refuses prints one line naming the path and the run goes on, for the folders too.
G2: after the chmod, a file that is still readable by group or others (a file system that ignores chmod, such as WSL's
/mnt/c) is named in one line, with its mode and what to do.
"""
from __future__ import annotations

import importlib.util
import os
from pathlib import Path

import pytest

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


# ---- G2: a chmod that "worked" and changed nothing ---------------------------------------------------
def ok_chmod(path, mode):
    pass


def test_g2_a_file_still_world_readable_after_chmod_is_named_with_its_mode(tmp_path, capsys):
    f = tmp_path / "x.env"
    f.write_text("k=v\n")
    tool.make_private(f, posix=True, chmod=ok_chmod, mode_of=lambda p: 0o777)
    err = capsys.readouterr().err
    lines = [ln for ln in err.splitlines() if str(f) in ln]
    assert len(lines) == 1 and len(err.splitlines()) == 1, err
    assert "0777" in lines[0], lines
    assert "move the install off that drive" in lines[0] and "other users can read" in lines[0], lines


@pytest.mark.parametrize("mode", [0o640, 0o604, 0o660, 0o644, 0o777])
def test_g2_any_group_or_other_bit_is_named(tmp_path, capsys, mode):
    f = tmp_path / "x.env"
    f.write_text("k=v\n")
    tool.make_private(f, posix=True, chmod=ok_chmod, mode_of=lambda p: mode)
    assert f"{mode:04o}" in capsys.readouterr().err


@pytest.mark.parametrize("mode", [0o600, 0o400])
def test_g2_a_private_file_says_nothing(tmp_path, capsys, mode):
    f = tmp_path / "x.env"
    f.write_text("k=v\n")
    tool.make_private(f, posix=True, chmod=ok_chmod, mode_of=lambda p: mode)
    assert capsys.readouterr().err == ""


def test_g2_a_refused_chmod_gets_its_one_line_only(tmp_path, capsys):
    f = tmp_path / "x.env"
    f.write_text("k=v\n")
    tool.make_private(f, posix=True, chmod=refuse, mode_of=lambda p: 0o777)
    assert len(capsys.readouterr().err.splitlines()) == 1


def test_g2_on_windows_nothing_is_checked(tmp_path, capsys):
    f = tmp_path / "x.env"
    f.write_text("k=v\n")
    tool.make_private(f, posix=False, chmod=ok_chmod, mode_of=lambda p: 0o777)
    assert capsys.readouterr().err == ""


def test_g2_whole_run_install_and_sandbox_name_the_file(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(tool, "_POSIX", True, raising=False)
    monkeypatch.setattr(tool, "_chmod", ok_chmod, raising=False)
    monkeypatch.setattr(tool, "_mode_of", lambda p: 0o777, raising=False)
    for sub, args in (("a", ["--install"]), ("b", [])):
        folder = tmp_path / sub
        folder.mkdir()
        p = folder / ".env"
        assert tool.main(["setup.py", str(p), *args]) == 0
        lines = [ln for ln in capsys.readouterr().err.splitlines() if str(p) in ln]
        assert len(lines) == 1 and "0777" in lines[0], (sub, lines)


def test_g1_g2_the_readmes_say_what_the_script_does_in_each_case():
    for name in ("README.md", "deploy/docker/README.md"):
        text = (REPO / name).read_text(encoding="utf-8").replace(chr(10), " ")
        assert "it does the same for a folder it cannot set" in text, name
        assert "still readable by others" in text and "move the install off that drive" in text, name
