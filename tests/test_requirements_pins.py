"""`clockbot/opsapi/outbound.py` subclasses httpcore's network backend and sets httpx's private `_pool`, so it depends on
httpcore's own API, not only httpx's. A fresh clone or image build must resolve the httpcore this code was run against.

Known-bad (requirements.txt before this change): httpx was pinned and httpcore was not, so a fresh install took whatever
httpcore 1.x was newest that day."""
from __future__ import annotations

import re
from importlib import metadata
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def pins(path: Path) -> dict[str, str]:
    out = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        m = re.fullmatch(r"([A-Za-z0-9_.-]+)==([^\s#]+)\s*(?:#.*)?", line.strip())
        if m:
            out[m.group(1).lower()] = m.group(2)
    return out


def requirement_files() -> list[Path]:
    return sorted(p for p in ROOT.glob("requirements*.txt"))


def test_every_requirements_file_that_lists_httpx_pins_httpcore_beside_it():
    listing = [p for p in requirement_files() if "httpx" in p.read_text(encoding="utf-8")]
    assert ROOT / "requirements.txt" in listing
    for p in listing:
        assert "httpcore" in pins(p), f"{p.name} lists httpx and does not pin httpcore"


def test_the_pinned_httpcore_is_the_one_the_tests_run_against():
    assert pins(ROOT / "requirements.txt")["httpcore"] == metadata.version("httpcore")
    assert pins(ROOT / "requirements.txt")["httpx"] == metadata.version("httpx")


def test_the_outbound_docstring_names_both_pins():
    src = (ROOT / "clockbot" / "opsapi" / "outbound.py").read_text(encoding="utf-8")
    assert "pinned in requirements.txt" in src and "httpcore" in src.split("pinned in requirements.txt")[0][-200:]
