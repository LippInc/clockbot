"""Capture today's sandbox constants: the app-specific values a setup file must one day reproduce.

Imports the modules that hold them, reads every module-level name the module's own source writes
in UPPER_CASE, and writes tests/golden/sandbox_today.json next to this file. The parsed runbooks
(clockbot.runbooks over the repo's runbooks/ folder) are captured too, as plain dicts.

What counts, and how:
- A name counts when the module's source assigns it at module level; a name only imported from
  another module is captured under its own module, not again under the importer.
- Values must be plain data: str, int, float, bool, None, and tuple / list / set / frozenset /
  dict of those. Tuples keep their order (written as lists); sets and frozensets become sorted
  lists; a compiled re.Pattern is captured as its .pattern string. Anything else (a function,
  class, module or Path) makes the name holding it drop out: verifier.OPS (operator functions)
  and runbooks.DEFAULT_DIR (a Path) leave the fixture this way on purpose.
- None is kept, as JSON null: rules.CONDITION_EVIDENCE holds ('ledger', None) tuples and
  config.INVENTORY's traffic entry has health=None; refusing None would drop whole tables.
- Nothing captured here reads env at import or holds a secret: the only env-reading code in the
  captured modules is opsapi.config.Settings.from_env, a classmethod capture never calls, whose
  key and token fields default to "" and live on a class, not a captured name.

Part 7 status: kept for the record, no longer a gate. sandbox_today.json is frozen at its last capture
(sha256 pinned in tests/golden/frozen.py and tests/golden/test_golden.py); no lane re-captures it, and
`--check` is not run by any test (part 7 changes these modules on purpose, so a stale answer is expected).
Do not run the write form: it would overwrite the frozen record and the sha pin would go red. Parity tests
read the record through tests.golden.frozen.

Usage:
  python tests/golden/capture.py            # write tests/golden/sandbox_today.json (frozen: do not)
  python tests/golden/capture.py --check    # exit 0 when current, exit 1 naming the changed keys when stale
"""
from __future__ import annotations

import ast
import importlib
import json
import re
import sys
from dataclasses import asdict
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
OUT = Path(__file__).resolve().parent / "sandbox_today.json"

MODULES = (
    "clockbot.agent.brain",
    "clockbot.agent.collector",
    "clockbot.agent.rules",
    "clockbot.agent.verifier",
    "clockbot.agent.report",
    "clockbot.opsapi.config",
    "clockbot.opsapi.telemetry",
    "clockbot.opsapi.preconditions",
    "clockbot.runbooks",
)

UPPER = re.compile(r"[A-Z][A-Z0-9_]*\Z")
LEAF = (bool, int, float, str, type(None))

# Runnable as a plain script (`python tests/golden/capture.py`), where sys.path[0] is tests/golden:
# put the repo root on the path so the worktree's own clockbot package is the one imported.
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))


def _target_names(node: ast.AST) -> set[str]:
    """Names written by an assignment target ('X = ...' or 'X, Y = ...')."""
    if isinstance(node, ast.Name):
        return {node.id}
    if isinstance(node, (ast.Tuple, ast.List)):
        out: set[str] = set()
        for elt in node.elts:
            out |= _target_names(elt)
        return out
    return set()


def _assigned_names(module_name: str) -> set[str]:
    """The module-level names the module's own source writes (its imports are not its writes)."""
    src = Path(importlib.import_module(module_name).__file__).read_text(encoding="utf-8")
    names: set[str] = set()
    for node in ast.parse(src).body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                names |= _target_names(target)
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            names |= _target_names(node.target)
    return names


def _normalize(value):
    """(kept, json_value). Sets sort, tuples keep order, a regex becomes its pattern string."""
    if isinstance(value, LEAF):
        return True, value
    if isinstance(value, re.Pattern):
        return True, value.pattern
    if isinstance(value, (set, frozenset)):
        items = []
        for item in value:
            ok, v = _normalize(item)
            if not ok:
                return False, None
            items.append(v)
        try:
            return True, sorted(items)
        except TypeError:  # mixed element types: a stable order by their JSON text
            return True, sorted(items, key=lambda v: json.dumps(v, sort_keys=True))
    if isinstance(value, (tuple, list)):
        out = []
        for item in value:
            ok, v = _normalize(item)
            if not ok:
                return False, None
            out.append(v)
        return True, out
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            ok, kv = _normalize(k)
            if not ok:
                return False, None
            ok, vv = _normalize(v)
            if not ok:
                return False, None
            out[kv if isinstance(kv, str) else json.dumps(kv, sort_keys=True)] = vv
        return True, out
    return False, None  # a function, class, module, Path, ... : the name holding it is not data


def capture() -> dict:
    """Today's constants of the MODULES, plus the parsed runbooks, as plain JSON data."""
    modules: dict[str, dict] = {}
    for module_name in MODULES:
        mod = importlib.import_module(module_name)
        written = _assigned_names(module_name)
        got: dict = {}
        for attr, value in sorted(vars(mod).items()):
            if attr in written and UPPER.match(attr):
                ok, v = _normalize(value)
                if ok:
                    got[attr] = v
        modules[module_name] = got
    from clockbot.runbooks import load_runbooks

    runbooks = {}
    for alert, rb in sorted(load_runbooks(REPO / "runbooks").items()):
        ok, v = _normalize(asdict(rb))
        if not ok:  # a runbook must always be plain data; stop rather than save a partial fixture
            raise ValueError(f"runbook {alert} holds a value that is not plain data")
        runbooks[alert] = v
    return {"modules": modules, "runbooks": runbooks}


def write(path: Path = OUT) -> Path:
    text = json.dumps(capture(), indent=1, sort_keys=True, ensure_ascii=False) + "\n"
    path.write_text(text, encoding="utf-8")
    return path


def _short(value, limit: int = 120) -> str:
    s = json.dumps(value, sort_keys=True, ensure_ascii=False)
    return s if len(s) <= limit else s[:limit] + "…"


def diff(expected, actual, path: str = "") -> list[str]:
    """Human-readable list of every key path where expected (the committed JSON) and actual differ."""
    join = (path + ".") if path else ""
    out: list[str] = []
    if isinstance(expected, dict) and isinstance(actual, dict):
        for k in sorted(set(expected) - set(actual)):
            out.append(f"{join}{k}: missing from today's capture (committed: {_short(expected[k])})")
        for k in sorted(set(actual) - set(expected)):
            out.append(f"{join}{k}: new in today's capture (now: {_short(actual[k])})")
        for k in sorted(set(expected) & set(actual)):
            out += diff(expected[k], actual[k], f"{join}{k}")
        return out
    if isinstance(expected, list) and isinstance(actual, list):
        if len(expected) != len(actual):
            out.append(f"{path}: {len(expected)} entries committed, {len(actual)} today")
        for i, (e, a) in enumerate(zip(expected, actual)):
            out += diff(e, a, f"{path}[{i}]")
        return out
    if expected != actual:
        out.append(f"{path}: committed {_short(expected)}, today {_short(actual)}")
    return out


def main(argv: list[str]) -> int:
    if "--check" in argv:
        stale = diff(json.loads(OUT.read_text(encoding="utf-8")), capture())
        if stale:
            print(f"STALE: {OUT} does not match today's modules ({len(stale)} differences):")
            for line in stale:
                print("  " + line)
            return 1
        print(f"up to date: {OUT}")
        return 0
    print(f"wrote {write()}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
