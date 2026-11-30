"""train12: the real tools read the `start` grants. `visudo -cf` accepts a rendered sudoers file that carries `start` lines
(restart and start together, a start-only file too), and `haproxy -c -f` accepts a rendered socket-proxy config that carries
a container `start` rule. Each also rejects one planted broken line, so a pass means the tool really read the file. Linux only:
they skip where visudo or haproxy is not on PATH (Windows), and must run on the Linux test server."""
from __future__ import annotations

import shutil
import subprocess

import pytest

from clockbot.drivers.dockguard import render_proxy_config
from clockbot.drivers.sudoers import render_sudoers
from clockbot.profile import load

from .test_dockguard_start import PROFILE as GUARD_PROFILE
from .test_sudoers_unit import BASE as SUDO_BASE

RESTART = "  restart_web: {verb: restart, targets: [web], mode: watch}\n"
START = "  start_api: {verb: start, targets: [api], mode: auto, budget: 1/h}\n"
GUARD_START = "  start_db: {verb: start, targets: [db], mode: auto, budget: 1/h}\n"


def _file(tmp_path, name, text):
    f = tmp_path / name
    f.write_text(text, encoding="utf-8", newline="\n")
    return f


def _sudoers(tmp_path, actions: str) -> str:
    return render_sudoers(load(_file(tmp_path, "clockbot.yaml", SUDO_BASE % actions)), "cbops")


def _visudo(path):
    return subprocess.run(["visudo", "-cf", str(path)], capture_output=True, text=True)


@pytest.mark.skipif(shutil.which("visudo") is None, reason="visudo is not on PATH")
@pytest.mark.parametrize("actions", [RESTART + START, START], ids=["restart-and-start", "start-only"])
def test_visudo_accepts_a_rendered_file_with_start_lines(tmp_path, actions):
    text = _sudoers(tmp_path, actions)
    assert "/usr/bin/systemctl start api@one.service" in text
    done = _visudo(_file(tmp_path, "clockbot-live", text))
    assert done.returncode == 0, done.stdout + done.stderr


@pytest.mark.skipif(shutil.which("visudo") is None, reason="visudo is not on PATH")
def test_known_bad_visudo_rejects_a_broken_start_line(tmp_path):
    text = _sudoers(tmp_path, RESTART + START).replace("ALL=(root) NOPASSWD: /usr/bin/systemctl start",
                                                       "ALL=(root NOPASSWD: /usr/bin/systemctl start")
    assert "ALL=(root NOPASSWD" in text
    assert _visudo(_file(tmp_path, "clockbot-bad", text)).returncode != 0


def _haproxy(path):
    return subprocess.run(["haproxy", "-c", "-f", str(path)], capture_output=True, text=True)


@pytest.mark.skipif(shutil.which("haproxy") is None, reason="haproxy is not on PATH")
def test_haproxy_accepts_a_rendered_config_with_a_start_rule(tmp_path):
    cfg = render_proxy_config(load(_file(tmp_path, "clockbot.yaml", GUARD_PROFILE % GUARD_START)))
    assert "notes-db-[0-9]+/start$" in cfg
    res = _haproxy(_file(tmp_path, "dockguard.cfg", cfg))
    assert res.returncode == 0, res.stdout + res.stderr


@pytest.mark.skipif(shutil.which("haproxy") is None, reason="haproxy is not on PATH")
def test_known_bad_haproxy_rejects_a_broken_start_rule(tmp_path):
    cfg = render_proxy_config(load(_file(tmp_path, "clockbot.yaml", GUARD_PROFILE % GUARD_START)))
    line = next(ln for ln in cfg.splitlines() if "notes-db-[0-9]+/start$" in ln)
    bad = cfg.replace(line, line.replace("http-request allow if", "http-request allow iff", 1))
    assert bad != cfg
    assert _haproxy(_file(tmp_path, "dockguard.cfg", bad)).returncode != 0
