"""Each `path:line` reference in README.md, AGENT.md and SAFETY.md, pinned to the text of the line it names, so a
reference that drifts when code moves fails a test instead of sending a reader to the wrong line.

    python tools/doc_refs.py          check: exit 1 and name every reference that no longer lands on its pinned line
    python tools/doc_refs.py --fix    move each drifted reference to the one line that still reads as pinned
    python tools/doc_refs.py --pin    pin every reference to the line it names now (only after reading each one)
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DOCS = ("README.md", "AGENT.md", "SAFETY.md")
PINS = Path("tests") / "doc_refs.json"
REF = re.compile(r"(?<![\w./-])((?:[\w.-]+/)*[\w.-]+\.(?:py|js|yml|yaml|toml|md|sh|json|css|html)):(\d+)(?:-(\d+))?")


def found(root: Path = ROOT, docs=DOCS) -> list[tuple[str, int, str, int]]:
    """(doc, doc line, path, cited line) for every reference, in reading order."""
    out = []
    for doc in docs:
        for n, text in enumerate((root / doc).read_text(encoding="utf-8").splitlines(), 1):
            out += [(doc, n, m.group(1), int(m.group(2))) for m in REF.finditer(text)]
    return out


def lines_of(root: Path, path: str) -> list[str] | None:
    p = root / path
    return [line.strip() for line in p.read_text(encoding="utf-8").splitlines()] if p.is_file() else None


def check(pins: dict[str, str], root: Path = ROOT, docs=DOCS) -> list[dict]:
    """One problem per reference that is broken, not pinned, or drifted. A drifted one carries `to` when its pinned
    text is now on exactly one line of the same file."""
    problems = []
    for doc, n, path, line in found(root, docs):
        key, lines = f"{path}:{line}", lines_of(root, path)
        where = f"{doc}:{n} cites {key}"
        if lines is None:
            problems.append({"where": where, "why": "no such file"})
        elif not 0 < line <= len(lines):
            problems.append({"where": where, "why": f"{path} has {len(lines)} lines"})
        elif key not in pins:
            problems.append({"where": where, "why": f"not pinned; it reads {lines[line - 1]!r}"})
        elif lines[line - 1] != pins[key]:
            now = [i + 1 for i, text in enumerate(lines) if text == pins[key]]
            problems.append({"where": where, "why": f"drifted: pinned {pins[key]!r}, now on line(s) {now or 'none'}",
                             "doc": doc, "n": n, "key": key, "path": path,
                             "to": now[0] if len(now) == 1 else None, "delta": now[0] - line if len(now) == 1 else 0})
    return problems


def fix(pins: dict[str, str], root: Path = ROOT, docs=DOCS) -> tuple[dict[str, str], list[dict]]:
    """Move every drifted reference whose pinned text is on one line now (a range moves by the same amount).
    Returns the new pins and the problems left."""
    movable = [p for p in check(pins, root, docs) if p.get("to")]
    by_doc: dict[str, list[dict]] = {}
    for p in movable:
        by_doc.setdefault(p["doc"], []).append(p)
    for doc, moves in by_doc.items():
        path = root / doc
        text = path.read_text(encoding="utf-8")
        lines = text.split("\n")
        for p in moves:
            old_path, old_line = p["key"].rsplit(":", 1)

            def move(m: re.Match, p=p, old_path=old_path, old_line=old_line) -> str:
                if m.group(1) != old_path or m.group(2) != old_line:
                    return m.group(0)
                end = f"-{int(m.group(3)) + p['delta']}" if m.group(3) else ""
                return f"{m.group(1)}:{p['to']}{end}"

            lines[p["n"] - 1] = REF.sub(move, lines[p["n"] - 1])
            pins[f"{p['path']}:{p['to']}"] = pins[p["key"]]
        path.write_bytes("\n".join(lines).encode("utf-8"))
    cited = {f"{path}:{line}" for _, _, path, line in found(root, docs)}
    pins = {k: v for k, v in sorted(pins.items()) if k in cited}
    return pins, check(pins, root, docs)


def pin(root: Path = ROOT, docs=DOCS) -> tuple[dict[str, str], list[str]]:
    """Pins for every reference as it reads now, and the references that cannot be pinned (no line, or a blank one)."""
    pins, bad = {}, []
    for doc, n, path, line in found(root, docs):
        lines = lines_of(root, path)
        if lines is None or not 0 < line <= len(lines) or not lines[line - 1]:
            bad.append(f"{doc}:{n} cites {path}:{line}: no such line, or a blank one")
        else:
            pins[f"{path}:{line}"] = lines[line - 1]
    return dict(sorted(pins.items())), bad


def load(root: Path = ROOT) -> dict[str, str]:
    p = root / PINS
    return json.loads(p.read_text(encoding="utf-8")) if p.is_file() else {}


def save(pins: dict[str, str], root: Path = ROOT) -> None:
    (root / PINS).write_bytes((json.dumps(pins, indent=1, ensure_ascii=False) + "\n").encode("utf-8"))


def main(argv: list[str]) -> int:
    if "--pin" in argv:
        pins, bad = pin()
        for b in bad:
            print(b)
        if bad:
            return 1
        save(pins)
        print(f"pinned {len(pins)} references in {', '.join(DOCS)}")
        return 0
    if "--fix" in argv:
        pins, left = fix(load())
        save(pins)
    else:
        left = check(load())
    for p in left:
        print(f"{p['where']}: {p['why']}")
    print(f"{len(found())} references, {len(left)} problems")
    return 1 if left else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
