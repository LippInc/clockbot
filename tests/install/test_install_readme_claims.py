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


KEPT_BULLETS = (
    "- General root-cause analysis is hard",
    "- The Trap Pack: safety held on all 20 files",
)


def kept_bullets_missing(section: str) -> list[str]:
    """The kept bullets (their text, not how many bullets the section has) that are not there as a bullet line."""
    return [b for b in KEPT_BULLETS if not any(ln.startswith(b) for ln in section.splitlines())]


def test_f5_every_other_limits_bullet_is_kept():
    assert kept_bullets_missing(limits_section()) == []


def test_l7_another_bullet_in_the_section_does_not_fail_the_check():
    section = limits_section() + "- A fourth limit a later change adds." + chr(10)
    assert kept_bullets_missing(section) == []


def test_l7_a_dropped_or_reworded_kept_bullet_is_caught():
    section = limits_section()
    dropped = chr(10).join(ln for ln in section.splitlines() if not ln.startswith("- The Trap Pack"))
    assert kept_bullets_missing(dropped) == [KEPT_BULLETS[1]]
    reworded = section.replace("General root-cause analysis is hard", "Root-cause analysis can be hard")
    assert kept_bullets_missing(reworded) == [KEPT_BULLETS[0]]


def test_fc_regenerated_numbers_in_a_kept_bullet_do_not_fail_the_check():
    section = limits_section().replace("20.7 %", "21.3 %").replace("on 3 of them", "on 4 of them")
    assert section != limits_section()                                 # the numbers really were in the section
    assert kept_bullets_missing(section) == []
