"""Follow-ups for install quoting across setup.py and allow.py."""
from __future__ import annotations

import ast
import shlex
import subprocess
import sys
from pathlib import Path

from clockbot.setup import allow as A
from clockbot.setup import shellword as sw

REPO = Path(__file__).resolve().parents[2]


def test_item1_setup_help_runs_from_repo_root():
    r = subprocess.run([sys.executable, "tools/setup.py", "--help"], cwd=REPO, capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr
    assert "usage: python tools/setup.py" in r.stdout


def test_item1_shellword_imports_only_stdlib_in_isolated_python():
    script = (
        "import sys\n"
        "sys.path.insert(0, sys.argv[1])\n"
        "import clockbot.setup.shellword as sw\n"
        "assert callable(sw.shell_word) and callable(sw.powershell_expands) and isinstance(sw.QUOTE_NOTE, str)\n"
        "allowed = set(sys.stdlib_module_names) | set(sys.builtin_module_names) | {'clockbot', '__main__'}\n"
        "extra = sorted(m for m in sys.modules if m.split('.')[0] not in allowed)\n"
        "assert not extra, f'non-stdlib modules loaded: {extra}'\n"
    )
    r = subprocess.run([sys.executable, "-I", "-c", script, str(REPO)], capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr + r.stdout

    tree = ast.parse((REPO / "clockbot" / "setup" / "shellword.py").read_text(encoding="utf-8"))
    roots = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            roots |= {a.name.split(".")[0] for a in node.names}
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0 and node.module
            roots.add(node.module.split(".")[0])
    assert roots <= set(sys.stdlib_module_names), roots - set(sys.stdlib_module_names)


def _docker_install(folder: Path) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "compose.yml").write_text("services:\n  proxyconf: {}\n  opsapi: {}\n", encoding="utf-8")
    p = folder / "clockbot.yaml"
    p.write_text("version: 1\n", encoding="utf-8")
    return p


def test_low2_reload_step_quotes_compose_path_with_space_on_posix_and_windows(tmp_path, monkeypatch):
    p = _docker_install(tmp_path / "my dir" / "deploy" / "docker")
    compose = (p.parent / "compose.yml").as_posix()

    monkeypatch.setattr(sw, "_POSIX", True)
    lines = A.reload_step(p, "cbp")
    cmd = lines[0].split("run:   ", 1)[1]
    assert shlex.split(cmd) == ["docker", "compose", "-f", compose, "-p", "cbp",
                                "up", "-d", "--force-recreate", "proxyconf", "sockproxy", "opsapi"], lines
    assert sw.QUOTE_NOTE not in lines

    monkeypatch.setattr(sw, "_POSIX", False)
    lines = A.reload_step(p, "cbp")
    cmd = lines[0].split("run:   ", 1)[1]
    assert cmd == f'docker compose -f "{compose}" -p cbp up -d --force-recreate proxyconf sockproxy opsapi', lines
    assert sw.QUOTE_NOTE not in lines


def test_low2_reload_step_single_quotes_dollar_path_on_windows_and_adds_quote_note(tmp_path, monkeypatch):
    monkeypatch.setattr(sw, "_POSIX", False)
    p = _docker_install(tmp_path / "w $HOME `b" / "deploy" / "docker")
    compose = (p.parent / "compose.yml").as_posix()
    lines = A.reload_step(p, "cbp")
    cmd = lines[0].split("run:   ", 1)[1]
    assert cmd == f"docker compose -f '{compose}' -p cbp up -d --force-recreate proxyconf sockproxy opsapi", lines
    assert lines[1] == sw.QUOTE_NOTE


def test_low2_reload_step_leaves_plain_path_unquoted(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    p = _docker_install(tmp_path / "deploy" / "docker")
    lines = A.reload_step(Path("deploy/docker/clockbot.yaml"), "cbp")
    cmd = lines[0].split("run:   ", 1)[1]
    assert cmd == "docker compose -f deploy/docker/compose.yml -p cbp up -d --force-recreate proxyconf sockproxy opsapi"
    assert sw.QUOTE_NOTE not in lines


def test_low3_next_line_on_windows_has_no_backslash(tmp_path, monkeypatch, capsys):
    import importlib.util
    spec = importlib.util.spec_from_file_location("setup_tool_low3", REPO / "tools" / "setup.py")
    tool = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(tool)
    monkeypatch.setattr(tool, "_POSIX", False, raising=False)

    folder = tmp_path / "deploy" / "docker"
    folder.mkdir(parents=True)
    monkeypatch.chdir(tmp_path)
    rel = Path("deploy") / "docker" / ".env"
    assert tool.main(["setup.py", str(rel), "--install"]) == 0
    out = capsys.readouterr().out
    (line,) = [ln for ln in out.splitlines() if ln.startswith("Next: echo APP_NETWORK=")]
    target = line.split(" >> ", 1)[1].split("      (", 1)[0]
    assert "\\" not in target, line
    assert target == "deploy/docker/.env", line


def test_low1_quote_note_tells_cmd_users_to_undouble_single_quotes(tmp_path, monkeypatch, capsys):
    import importlib.util
    spec = importlib.util.spec_from_file_location("setup_tool_low1", REPO / "tools" / "setup.py")
    tool = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(tool)
    monkeypatch.setattr(tool, "_POSIX", False, raising=False)

    assert "''" in sw.QUOTE_NOTE and "one '" in sw.QUOTE_NOTE, sw.QUOTE_NOTE
    assert len(sw.QUOTE_NOTE) <= 220, sw.QUOTE_NOTE
    folder = tmp_path / "it's $HOME"
    folder.mkdir()
    p = folder / ".env"
    assert tool.main(["setup.py", str(p), "--install"]) == 0
    out = capsys.readouterr().out
    assert "''" in out and "one '" in out, out
