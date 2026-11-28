"""Nothing under clockbot/ may import the sandbox (the demo driver, the platform, the shop, the chaos service).

Product code is the part a real team takes home; the sandbox is the part part 7 deletes. A product module that
imports `sandbox` would break the day the folder is gone. The scan reads every .py file under clockbot/ with the
parser (an import in a function, a try block or a string passed to importlib all count).
"""
from __future__ import annotations

import ast
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
PRODUCT = REPO / "clockbot"
_IMPORTERS = {"import_module", "__import__"}


def _is_sandbox(name: str) -> bool:
    return name == "sandbox" or name.startswith("sandbox.")


def sandbox_imports(root: Path) -> list[str]:
    """`<file>:<line>: <what>` for every way a module under `root` reaches `sandbox`."""
    found: list[str] = []
    for path in sorted(root.rglob("*.py")):
        rel = path.relative_to(root.parent).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                found += [f"{rel}:{node.lineno}: import {a.name}" for a in node.names if _is_sandbox(a.name)]
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                if node.level == 0 and (_is_sandbox(mod) or (mod == "" and any(a.name == "sandbox" for a in node.names))):
                    found.append(f"{rel}:{node.lineno}: from {mod or '.'} import ...")
            elif isinstance(node, ast.Call):
                fn = node.func
                name = fn.attr if isinstance(fn, ast.Attribute) else getattr(fn, "id", "")
                if name in _IMPORTERS and node.args and isinstance(node.args[0], ast.Constant) \
                        and isinstance(node.args[0].value, str) and _is_sandbox(node.args[0].value):
                    found.append(f"{rel}:{node.lineno}: {name}({node.args[0].value!r})")
    return found


def test_nothing_under_clockbot_imports_sandbox():
    assert PRODUCT.is_dir()
    assert sandbox_imports(PRODUCT) == []


def test_the_scan_sees_a_planted_import(tmp_path):
    """The scan is only worth something if it goes red on each way of reaching the sandbox."""
    pkg = tmp_path / "clockbot"
    pkg.mkdir()
    (pkg / "a.py").write_text("import sandbox.demo\n", encoding="utf-8")
    (pkg / "b.py").write_text("def f():\n    from sandbox.platform.app import create_apps\n", encoding="utf-8")
    (pkg / "c.py").write_text("import importlib\nimportlib.import_module('sandbox.demo')\n", encoding="utf-8")
    (pkg / "d.py").write_text("from sandbox import demo\n", encoding="utf-8")
    (pkg / "ok.py").write_text("import os\nfrom clockbot.drivers import base\nx = 'sandbox'\n", encoding="utf-8")
    hits = sandbox_imports(pkg)
    assert sorted(h.split(":")[0] for h in hits) == ["clockbot/a.py", "clockbot/b.py", "clockbot/c.py", "clockbot/d.py"]


def test_the_sandbox_driver_imports_product_code_not_the_other_way():
    src = (REPO / "sandbox" / "demo" / "driver.py").read_text(encoding="utf-8")
    assert "from clockbot.drivers.base import" in src
