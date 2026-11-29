"""Install polish fix 2, F-b: `allow` carries `-p <project>` into the recreate line, so an install that runs under its own
Compose project name does not recreate its services under the default one."""
from __future__ import annotations

import importlib.util
import re
from pathlib import Path

import pytest

from clockbot.setup import allow as A

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
ORIGINAL = (HERE / "fixtures" / "allow_app.yaml").read_bytes()
spec = importlib.util.spec_from_file_location("setup_tool_allow_fix2", REPO / "tools" / "setup.py")
tool = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tool)


class Said:
    def __init__(self):
        self.lines: list = []

    def __call__(self, line):
        self.lines.append(line)

    @property
    def text(self) -> str:
        return "\n".join(self.lines)


def install(tmp_path, with_compose=True) -> Path:
    folder = tmp_path / "deploy" / "docker"
    folder.mkdir(parents=True)
    if with_compose:
        (folder / "compose.yml").write_text("services:\n  proxyconf: {}\n  opsapi: {}\n", encoding="utf-8")
    p = folder / "clockbot.yaml"
    p.write_bytes(ORIGINAL)
    return p


def allow(p: Path, *extra):
    said = Said()
    code = A.main(["restart_web", "ask", "--yes", "--file", str(p), *extra], say=said)
    return code, said.text


@pytest.mark.parametrize("flag", [["-p", "cbp"], ["--project", "cbp"]])
def test_fb_the_recreate_line_carries_the_project(tmp_path, flag):
    p = install(tmp_path)
    code, out = allow(p, *flag)
    compose = (p.parent / "compose.yml").as_posix()
    assert code == 0, out
    assert f"docker compose -f {compose} -p cbp up -d --force-recreate proxyconf sockproxy opsapi" in out, out


def test_fb_the_equals_form_is_refused_as_setup_py_refuses_it(tmp_path):
    p = install(tmp_path)
    code, out = allow(p, "--project=cbp")
    assert code == 2 and "unknown option" in out and p.read_bytes() == ORIGINAL


def test_fb_no_project_means_the_line_is_the_old_one(tmp_path):
    p = install(tmp_path)
    code, out = allow(p)
    compose = (p.parent / "compose.yml").as_posix()
    assert code == 0 and f"docker compose -f {compose} up -d --force-recreate proxyconf sockproxy opsapi" in out
    assert " -p " not in out


@pytest.mark.parametrize("extra", [["-p"], ["-p", ""], ["-p", "Cbp"], ["-p", "a b"], ["-p", "-f"], ["-p", "_x"], ["-p", "cbp;rm"],
                                   ["-p", "a", "-p", "b"], ["--project", "a", "-p", "a"]])
def test_fb_a_missing_or_bad_name_is_refused_and_nothing_is_written(tmp_path, extra):
    p = install(tmp_path)
    code, out = allow(p, *extra)
    assert code == 2 and "lowercase" in out, out                      # names the rule it broke
    assert p.read_bytes() == ORIGINAL, extra


def test_fb_a_project_with_no_docker_install_beside_the_file_is_refused(tmp_path):
    p = install(tmp_path, with_compose=False)
    code, out = allow(p, "-p", "cbp")
    assert code == 2 and "-p/--project" in out and "Nothing was changed" in out, out
    assert p.read_bytes() == ORIGINAL


def test_fb_the_usage_names_the_flag():
    assert "-p <project>" in A.USAGE and "--project" in A.USAGE
    assert "allow <action id> <ask|auto|watch> [--file <path>] [--yes] [-p <name>]" in tool.USAGE


def test_fb_allow_and_setup_py_accept_the_same_project_names():
    assert A.PROJECT_NAME.pattern == tool.PROJECT_NAME.pattern
    for name in ("cbp", "a", "0x", "a_b-c", "Cbp", "_x", "-x", "a b", ""):
        assert bool(A.PROJECT_NAME.fullmatch(name)) == bool(tool.PROJECT_NAME.fullmatch(name)), name


def test_fb_the_readmes_tell_a_p_install_that_allow_takes_p_too():
    for name in ("README.md", "deploy/docker/README.md"):
        text = (REPO / name).read_text(encoding="utf-8").replace(chr(10), " ")
        assert "for the recreate line it prints" in text, name
