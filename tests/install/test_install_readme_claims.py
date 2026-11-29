"""Install polish F5: a README claim that was false on this tree.

F5: the Limits bullet said pointing Clockbot at another app "is not built" and named the demo shop.
"""
from __future__ import annotations

from pathlib import Path

REPO = Path(__file__).resolve().parents[2]


def flat(name: str) -> str:
    return (REPO / name).read_text(encoding="utf-8").replace(chr(10), " ")


def limits_section() -> str:
    text = (REPO / "README.md").read_text(encoding="utf-8")
    return text.split("## Limits", 1)[1].split("\n## ", 1)[0]


def test_f5_limits_no_longer_says_another_app_is_not_built():
    s = limits_section()
    assert "is not built" not in s, "the Limits section still says another app is not built"
    assert "docs/real-stack.md" not in s, "docs/real-stack.md opens with 'Not built': the Limits section must not point at it"


def test_f5_limits_says_what_was_run():
    s = limits_section().replace(chr(10), " ")
    assert "setup file" in s and "three real open-source apps" in s
    assert "two under Docker Compose, one under systemd" in s
    assert "init" in s and "hand-written" in s


def test_f5_every_other_limits_bullet_is_kept():
    s = limits_section()
    assert "General root-cause analysis is hard" in s and "The Trap Pack: safety held on all 20 files" in s
    assert len([ln for ln in s.splitlines() if ln.startswith("- ")]) == 3
