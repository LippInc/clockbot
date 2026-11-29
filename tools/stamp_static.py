"""Stamp the dashboard's cache tags: `?v=` on style.css and app.js in index.html is the first 8 hex of the file's sha256.

A browser that cached an old build fetches the new one the moment the file's bytes change, with nobody remembering to
bump a tag by hand. `python tools/stamp_static.py` rewrites index.html; `--check` only reports (exit 1 on a mismatch,
the same check tests/dashboard/test_cache_tags.py runs).
"""
from __future__ import annotations

import hashlib
import re
import sys
from pathlib import Path

STATIC = Path(__file__).resolve().parent.parent / "clockbot" / "dashboard" / "static"
ASSETS = ("style.css", "app.js")


def tag_of(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()[:8]


def _ref(name: str) -> re.Pattern:
    return re.compile(r"(/static/" + re.escape(name) + r")\?v=([0-9A-Za-z._-]*)")


def problems(index_text: str, static: Path = STATIC) -> list[str]:
    """What is wrong with the tags in `index_text`: a missing reference, or a tag that is not its file's hash."""
    out = []
    for name in ASSETS:
        refs = _ref(name).findall(index_text)
        want = tag_of(static / name)
        if len(refs) != 1:
            out.append(f"{name}: index.html must reference /static/{name}?v=<tag> exactly once (found {len(refs)})")
        elif refs[0][1] != want:
            out.append(f"{name}: tag is {refs[0][1]!r}, the file's sha256 starts {want!r}")
    return out


def stamp(index_text: str, static: Path = STATIC) -> str:
    for name in ASSETS:
        index_text = _ref(name).sub(lambda m: f"{m.group(1)}?v={tag_of(static / name)}", index_text)
    return index_text


def main(argv: list[str]) -> int:
    index = STATIC / "index.html"
    text = index.read_text(encoding="utf-8")
    if "--check" in argv:
        bad = problems(text)
        print("\n".join(bad) or "cache tags match")
        return 1 if bad else 0
    new = stamp(text)
    if new != text:
        index.write_text(new, encoding="utf-8", newline="")
        print("index.html: cache tags updated")
    bad = problems(new)
    print("\n".join(bad) or "cache tags match")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
