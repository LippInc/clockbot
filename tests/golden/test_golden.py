"""The committed golden fixture must equal today's constants, key by key.

`sandbox_today.json` is the word-for-word record of the sandbox values (prompts, op lists, query
names, runbooks) a setup file must one day reproduce. When a captured constant changes on purpose,
re-run `python tests/golden/capture.py` and commit the JSON in the same change. The failure below
names every key path that differs, so a stale fixture is a list, not a guess.
"""
from __future__ import annotations

import json
from pathlib import Path

from tests.golden.capture import capture, diff

GOLDEN = Path(__file__).resolve().parent / "sandbox_today.json"


def test_sandbox_today_matches_the_committed_fixture():
    committed = json.loads(GOLDEN.read_text(encoding="utf-8"))
    problems = diff(committed, capture())
    assert not problems, (
        f"{GOLDEN.name} is stale: today's module constants differ from the committed golden fixture "
        f"({len(problems)} differences). If the change is intended, re-run "
        f"`python tests/golden/capture.py` and commit the JSON with it. Differences:\n  "
        + "\n  ".join(problems)
    )
