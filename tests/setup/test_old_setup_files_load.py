"""Older setup files you keep outside the repo must load unchanged (detect-common rule, every detection lane writes
this test).

Set CLOCKBOT_OLD_SETUP_FILES to an os.pathsep-separated list of file paths and the test loads each of them with the
loader exactly as before and computes the Not watched list over it. The test skips a file that is not there (never
fails on it). The repo's own sandbox file always loads.
"""
from __future__ import annotations

import os
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
OLD = [Path(part) for part in os.environ.get("CLOCKBOT_OLD_SETUP_FILES", "").split(os.pathsep) if part.strip()]
FILES = OLD + [REPO / "sandbox" / "clockbot.yaml"]
_IDS = [f"old-{i + 1}" for i in range(len(OLD))] + ["sandbox"]


@pytest.mark.parametrize("p", FILES, ids=_IDS)
def test_the_file_loads_and_the_not_watched_list_computes_over_it(p):
    if not p.is_file():
        pytest.skip(f"{p} is not on this machine")
    from clockbot.profile import load
    from clockbot.setup import unwatched
    profile = load(str(p))
    assert profile.services
    body = "\n".join(unwatched.check_lines(profile))
    assert isinstance(body, str) and body


def test_this_test_names_no_private_paths():
    # the file is public text: it must not look around the user's home folder or name where private material lives
    # (the needles are built by joining, so this test never matches its own source)
    text = Path(__file__).read_text(encoding="utf-8")
    assert "Path." + "home()" not in text
    for needle in ("gra" + "ded", "plan" + "ning", "the " + "lead"):
        assert needle not in text, needle
