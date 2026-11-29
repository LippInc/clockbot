"""Fix run 3 (install-host review M3): `init --install host` must not need Docker.

On a plain systemd host there is no Docker and no Compose app. init then writes a skeleton with placeholders for the
services, health addresses and logs, says plainly that they are filled in by hand, and exits 0. When a Compose app is
there, today's read stays. The host's check command works before Clockbot is installed (a venv, then the loader).
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from clockbot.profile import load
from clockbot.setup import init_docker as I
from tests.setup import test_init_docker as T

REPO = Path(__file__).resolve().parents[2]
TOOL = REPO / "tools" / "setup.py"
VENV_CHECK = "python3 -m venv .venv && .venv/bin/pip install -r requirements.txt && .venv/bin/python tools/setup.py check"
DOCKER_ONLY = ["docker compose", "docker network", "APP_NETWORK", "deploy/docker", "chmod", "cp ", "Docker install",
               "opsapi", "compose.yml", "CLOCKBOT_FILE", "proxyconf"]


def init_cli(tmp_path, *args, path_dir=None):
    """Run the real script with a PATH that holds no `docker` (an empty folder), in an empty working folder."""
    empty = tmp_path / "empty-path"
    empty.mkdir(exist_ok=True)
    env = {"PATH": str(path_dir or empty), "SYSTEMROOT": "C:\\Windows"} if sys.platform == "win32" else {"PATH": str(path_dir or empty)}
    work = tmp_path / "work"
    work.mkdir(exist_ok=True)
    return subprocess.run([sys.executable, str(TOOL), "init", *args], cwd=work, env=env, capture_output=True,
                          text=True, timeout=120), work


def test_host_install_without_docker_on_the_path_writes_a_skeleton_and_exits_0(tmp_path):
    r, work = init_cli(tmp_path, "--install", "host", "--out", "clockbot.yaml")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "init: " not in r.stdout + r.stderr and r.stderr == ""      # no error line; the reason is only a note
    out = r.stdout
    assert "filled in by hand" in out
    f = work / "clockbot.yaml"
    assert f.is_file() and load(f).services                      # a file the real loader reads


def test_the_docker_install_without_docker_still_stops_with_exit_2(tmp_path):
    r, work = init_cli(tmp_path, "--out", "clockbot.yaml")
    assert r.returncode == 2 and "could not run `docker ps`" in r.stdout
    assert not (work / "clockbot.yaml").exists()


def run_host(tmp_path, containers, *extra, fetch=None):
    return T.run_init(tmp_path, containers, fetch or T.Fetch(), None, args=["--install", "host", *extra])


def test_host_install_with_no_compose_app_gets_the_skeleton(tmp_path):
    code, text, said, *_ = run_host(tmp_path, [])
    assert code == 0 and text and "filled in by hand" in "\n".join(said)
    out = "\n".join(said)
    assert "there is no Docker Compose app on this machine" in out        # the short, plain reason
    for long_text in ("comes later", "not supported yet", "name the app with --app", "no Compose app found"):
        assert long_text not in out, long_text                            # the Docker install's refusal is not for a host


def test_the_host_reason_for_a_docker_that_cannot_run_is_short_and_plain(tmp_path):
    said: list = []
    out = tmp_path / "clockbot.yaml"
    assert I.main(["--install", "host", "--out", str(out)], run=lambda argv: (1, ""), fetch=T.Fetch(),
                  read_file=lambda p: None, say=said.append) == 0
    text = "\n".join(said)
    assert "`docker ps` could not run (exit 1)" in text
    assert "is Docker installed" not in text and "comes later" not in text


def test_the_docker_installs_refusals_keep_their_full_text(tmp_path):
    code, text, said, *_ = T.run_init(tmp_path, [])
    assert code == 2 and "no Compose app found; init for systemd comes later, or name the app with --app" in said[0]
    said2: list = []
    r = I.main(["--out", str(tmp_path / "x.yaml")], run=lambda argv: (1, ""), say=said2.append)
    assert r == 2 and "could not run `docker ps` (exit 1); is Docker installed" in said2[-1]


def test_host_install_when_docker_ps_fails_gets_the_skeleton_with_the_reason(tmp_path):
    said: list = []
    out = tmp_path / "clockbot.yaml"
    code = I.main(["--install", "host", "--out", str(out)], run=lambda argv: (1, ""), fetch=T.Fetch(),
                  read_file=lambda p: None, say=said.append)
    assert code == 0 and out.is_file()
    assert "docker ps" in "\n".join(said) and "filled in by hand" in "\n".join(said)


def test_the_skeleton_is_all_placeholders_every_action_in_watch_and_nothing_to_guess(tmp_path):
    code, text, said, *_ = run_host(tmp_path, [])
    prof = load(tmp_path / "clockbot.yaml")
    assert {a.mode for a in prof.actions.values()} == {"watch"}
    assert all(s.platform.kind == "systemd" for s in prof.services.values())
    assert "<- " in text and "myapp" in text                       # placeholders say what to replace
    for word in ("mode: \"ask\"", "stateless: true\n", "rollback_safe"):
        assert word not in text.replace("#    stateless: true", ""), word
    assert not T.auto_failures(text)                               # no restart line is auto; a compress line only commented
    assert not [ln for ln in text.splitlines() if "health:" in ln and not ln.lstrip().startswith("#")]


def test_the_skeleton_output_has_nothing_docker_only_and_the_venv_check_line(tmp_path):
    code, text, said, *_ = run_host(tmp_path, [])
    out = "\n".join(said)
    for word in DOCKER_ONLY:
        assert word not in out + text, word
    assert f"{VENV_CHECK} {tmp_path / 'clockbot.yaml'}" in out
    assert "  python tools/setup.py check" not in out and "\npython tools/setup.py check" not in out
    assert "follow deploy/host/README.md" in out


def test_a_compose_app_on_a_host_install_keeps_todays_read(tmp_path):
    code, text, said, *_ = run_host(tmp_path, T.load_fixture("notes"), fetch=T.Fetch({"http://127.0.0.1:8080/healthz": 200}))
    out = "\n".join(said)
    assert code == 0 and 'project: "notes"' in text and "filled in by hand" not in out
    assert f"{VENV_CHECK} {tmp_path / 'clockbot.yaml'}" in out            # the same pre-install check command
    assert "Clockbot on the host cannot resolve them" in out


def test_the_errors_that_are_not_about_a_missing_app_still_stop_a_host_install(tmp_path):
    cs = [T.mk("a-1", "web", project="alpha"), T.mk("b-1", "web", project="beta")]
    code, text, said, *_ = run_host(tmp_path, cs)                      # two apps, none named
    assert code == 2 and text is None and "--app" in said[0]
    code, text, said, *_ = run_host(tmp_path, [T.mk("a-1", "web", project="alpha")], "--app", "gamma")
    assert code == 2 and text is None and "gamma" in said[0]


def test_an_existing_file_is_still_left_alone_without_force(tmp_path):
    (tmp_path / "clockbot.yaml").write_text("mine: true\n", encoding="utf-8")
    code, text, said, *_ = run_host(tmp_path, [])
    assert code == 0 and (tmp_path / "clockbot.yaml").read_text(encoding="utf-8") == "mine: true\n"
    assert (tmp_path / "clockbot.yaml.new").is_file()


def test_the_docker_installs_check_note_is_unchanged(tmp_path):
    text, said, out = None, None, None
    code, text, said, *_ = T.run_init(tmp_path, T.load_fixture("notes"), T.Fetch({"http://127.0.0.1:8080/healthz": 200}))
    out = "\n".join(said)
    assert "python tools/setup.py check deploy/docker/clockbot.yaml   (run it in Clockbot's Python environment" in out
    assert ".venv/bin" not in out
