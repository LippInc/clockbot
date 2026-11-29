"""Follow-ups for install quoting across setup.py and allow.py."""
from __future__ import annotations

import ast
import subprocess
import sys
from pathlib import Path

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
