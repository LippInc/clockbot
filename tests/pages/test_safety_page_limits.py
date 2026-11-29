"""SAFETY.md says what page masking does not cover, and its "same masked text" sentence is true to the code.

Known-bad (SAFETY.md before this change): the page masking was described, its limits were not: a held value under 6
characters, a secret split across two lines and a secret of no known shape are all sent as written."""
from __future__ import annotations

import re
from pathlib import Path

from clockbot.opsapi import pagemask
from clockbot.pages.clean import LINE_CHARS_MAX

ROOT = Path(__file__).resolve().parents[2]
SAFETY = re.sub(r"\s+", " ", (ROOT / "SAFETY.md").read_text(encoding="utf-8"))
README = re.sub(r"\s+", " ", (ROOT / "README.md").read_text(encoding="utf-8"))


def test_safety_lists_the_three_things_page_masking_does_not_cover():
    limits = [line for line in (ROOT / "SAFETY.md").read_text(encoding="utf-8").splitlines()
              if line.startswith("- Pages: page text is masked")]
    assert len(limits) == 1, "one limits line for page masking in SAFETY.md"
    line = re.sub(r"\s+", " ", limits[0])
    assert f"A held value under {pagemask.MIN_SECRET_CHARS} characters" in line
    assert "a secret split across two lines" in line
    assert "a secret of no known shape that the ops API does not hold" in line
    assert "are sent as written" in line
    assert f"{LINE_CHARS_MAX:,} characters" in line  # a long line is cut, and the line says to what


def test_the_same_masked_text_sentence_is_kept_only_with_what_makes_it_true():
    """The sink also cuts a long page to its own size (300 characters a line, 30 lines) and says so; the masked text is the
    same. `tests/opsapi/test_page_masking.py` checks the text itself, one sink at a time."""
    assert "the dashboard card and the sent copy are the same masked text" in SAFETY
    assert "a sink may cut a long page shorter and says so" in SAFETY
    assert "the dashboard card and the sent copy are the same masked text" in README
    assert "a sink may cut a long page shorter and says so" in README
