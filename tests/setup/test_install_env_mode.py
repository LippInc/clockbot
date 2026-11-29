"""Install polish F8: the install's .env holds the agent key, the approval token and the Anthropic key, so on POSIX it is
written 0600 (created with that mode, and tightened on a re-run). The mode-setting call is tested through a seam so it
runs on Windows too; the real-file test runs on POSIX only."""
from __future__ import annotations

import importlib.util
import os
import stat
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("setup_tool_mode", REPO / "tools" / "setup.py")
tool = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tool)


class Recorder:
    def __init__(self):
        self.calls = []

    def __call__(self, path, mode):
        self.calls.append((Path(path).name, mode))


def test_f8_the_mode_setting_call_runs_through_the_seam_and_asks_for_0600(tmp_path, monkeypatch):
    rec = Recorder()
    monkeypatch.setattr(tool, "_POSIX", True, raising=False)
    monkeypatch.setattr(tool, "_chmod", rec, raising=False)
    p = tmp_path / ".env"
    assert tool.main(["setup.py", str(p), "--install"]) == 0
    assert (".env", 0o600) in rec.calls, rec.calls


def test_f8_a_rerun_that_changes_nothing_still_tightens_an_existing_file(tmp_path, monkeypatch):
    p = tmp_path / ".env"
    assert tool.main(["setup.py", str(p), "--install"]) == 0          # a complete file, as the old tool wrote it
    rec = Recorder()
    monkeypatch.setattr(tool, "_POSIX", True, raising=False)
    monkeypatch.setattr(tool, "_chmod", rec, raising=False)
    before = p.read_bytes()
    assert tool.main(["setup.py", str(p), "--install"]) == 0
    assert p.read_bytes() == before
    assert (".env", 0o600) in rec.calls, rec.calls


def test_f8_on_windows_nothing_new_is_called(tmp_path, monkeypatch):
    rec = Recorder()
    monkeypatch.setattr(tool, "_POSIX", False, raising=False)
    monkeypatch.setattr(tool, "_chmod", rec, raising=False)
    assert tool.main(["setup.py", str(tmp_path / ".env"), "--install"]) == 0
    assert rec.calls == []


def test_f8_make_private_is_the_one_place_the_mode_is_set(tmp_path):
    rec = Recorder()
    f = tmp_path / "x"
    f.write_text("k=v\n")
    tool.make_private(f, posix=True, chmod=rec)
    assert rec.calls == [("x", 0o600)]
    rec2 = Recorder()
    tool.make_private(f, posix=False, chmod=rec2)
    assert rec2.calls == []


@pytest.mark.skipif(os.name != "posix", reason="file mode bits are meaningful on POSIX only; Windows ignores 0600")
def test_f8_posix_new_file_is_0600_and_an_old_0644_file_is_tightened(tmp_path):
    p = tmp_path / ".env"
    assert tool.main(["setup.py", str(p), "--install"]) == 0
    assert stat.S_IMODE(p.stat().st_mode) == 0o600
    p.chmod(0o644)
    assert tool.main(["setup.py", str(p), "--install"]) == 0
    assert stat.S_IMODE(p.stat().st_mode) == 0o600


def refuse(path, mode):
    raise PermissionError(1, "Operation not permitted", str(path))


def test_l3_a_refused_chmod_prints_one_line_and_the_run_goes_on(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(tool, "_POSIX", True, raising=False)
    monkeypatch.setattr(tool, "_chmod", refuse, raising=False)
    p = tmp_path / ".env"
    assert tool.main(["setup.py", str(p), "--install"]) == 0          # no traceback: the keys are written, the folders made
    captured = capsys.readouterr()
    said = [ln for ln in (captured.out + captured.err).splitlines() if "0600" in ln and ".env" in ln]
    assert len(said) == 1, captured
    assert "could not" in said[0] and str(p) in said[0], said
    assert "AGENT_KEY=" in p.read_text(encoding="utf-8")
    assert (tmp_path / "runs").is_dir() and (tmp_path / "intake").is_dir()
    assert "ready for the containers" in captured.out                 # the run reached its last step


def test_l3_make_private_names_the_file_and_the_mode(tmp_path, capsys):
    f = tmp_path / "x.env"
    f.write_text("k=v" + chr(10))
    tool.make_private(f, posix=True, chmod=refuse)
    captured = capsys.readouterr()
    assert str(f) in captured.out + captured.err and "0600" in captured.out + captured.err


def test_l4_the_readmes_say_to_run_it_as_the_user_who_runs_docker_compose():
    for name in ("README.md", "deploy/docker/README.md"):
        text = (REPO / name).read_text(encoding="utf-8").replace(chr(10), " ")
        assert "as the user who runs `docker compose`" in text, name


def test_l8_the_sandbox_env_is_made_private_the_same_way(tmp_path, monkeypatch):
    rec = Recorder()
    monkeypatch.setattr(tool, "_POSIX", True, raising=False)
    monkeypatch.setattr(tool, "_chmod", rec, raising=False)
    p = tmp_path / ".env"
    assert tool.main(["setup.py", str(p)]) == 0                         # no --install, no install compose.yml beside it: the sandbox writer
    assert (".env", 0o600) in rec.calls, rec.calls


def test_l8_a_sandbox_rerun_that_changes_nothing_still_tightens_the_file(tmp_path, monkeypatch):
    p = tmp_path / ".env"
    assert tool.main(["setup.py", str(p)]) == 0
    rec = Recorder()
    monkeypatch.setattr(tool, "_POSIX", True, raising=False)
    monkeypatch.setattr(tool, "_chmod", rec, raising=False)
    assert tool.main(["setup.py", str(p)]) == 0
    assert (".env", 0o600) in rec.calls, rec.calls


def test_l8_on_windows_the_sandbox_writer_calls_nothing_new(tmp_path, monkeypatch):
    rec = Recorder()
    monkeypatch.setattr(tool, "_POSIX", False, raising=False)
    monkeypatch.setattr(tool, "_chmod", rec, raising=False)
    assert tool.main(["setup.py", str(tmp_path / ".env")]) == 0
    assert rec.calls == []


@pytest.mark.skipif(os.name != "posix", reason="file mode bits are meaningful on POSIX only; Windows ignores 0600")
def test_l8_posix_sandbox_env_is_0600_new_and_tightened(tmp_path):
    p = tmp_path / ".env"
    assert tool.main(["setup.py", str(p)]) == 0
    assert stat.S_IMODE(p.stat().st_mode) == 0o600
    p.chmod(0o644)
    assert tool.main(["setup.py", str(p)]) == 0
    assert stat.S_IMODE(p.stat().st_mode) == 0o600


def test_f8_the_readmes_say_the_env_file_is_0600_on_linux_and_macos():
    for name in ("README.md", "deploy/docker/README.md"):
        text = (REPO / name).read_text(encoding="utf-8").replace(chr(10), " ")
        assert "On Linux and macOS" in text and "mode 0600" in text and "readable by you only" in text, name
        assert "refuses that mode" in text and "ignores chmod" in text and "ls -l" in text, name     # L3: what happens where chmod fails
