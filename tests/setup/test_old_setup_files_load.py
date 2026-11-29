"""Old setup files must load unchanged (detect-common rule, every detection lane writes this test).

The two graded files the lead holds and the sandbox's own file load with the loader exactly as before, and the Not
watched list computes over each of them without crashing. The graded paths exist on the lead's machine only, so the
test skips (never fails) when a file is not there.
"""
from __future__ import annotations

from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
# the two graded files live on the lead's machine only, inside a private planning folder whose name stays out of this
# repo; the test finds them by shape (a folder holding a B/ and a C/ clockbot.yaml) and skips when they are not there
_GRADED = [p for p in Path.home().glob("Dev/*/*/build/graded")
           if (p / "B" / "clockbot.yaml").is_file() and (p / "C" / "clockbot.yaml").is_file()]
GRADED = _GRADED[0] if _GRADED else Path("/") / "nonexistent"
FILES = [GRADED / "B" / "clockbot.yaml", GRADED / "C" / "clockbot.yaml", REPO / "sandbox" / "clockbot.yaml"]


@pytest.mark.parametrize("p", FILES, ids=["graded-B", "graded-C", "sandbox"])
def test_the_file_loads_and_the_not_watched_list_computes_over_it(p):
    if not p.is_file():
        pytest.skip(f"{p} is not on this machine")
    from clockbot.profile import load
    from clockbot.setup import unwatched
    profile = load(str(p))
    assert profile.services
    body = "\n".join(unwatched.check_lines(profile))
    assert isinstance(body, str) and body
