"""The golden record `sandbox_today.json` is frozen for part 7.

It is the word-for-word record of the sandbox values (prompts, op lists, query names, runbooks) as the
agent knew them before it began to read the app from its setup file. Until part 7 the test here compared a
fresh capture of today's module constants against it, so a stale record was a failure. Part 7 changes
those modules on purpose and no lane re-captures the record, so that comparison is gone (deleted, not
skipped: the file held only that one test). `capture.py` and its `--check` stay for the record, as a
script and no longer a gate. What the tests below hold instead: the file is today's bytes (a sha256 pin),
and the helper the lanes' parity tests import reads keys from it and refuses an edited copy.
"""
from __future__ import annotations

import hashlib
import json
import shutil

import pytest

from tests.golden import frozen
from tests.golden.frozen import FROZEN_SHA256, FrozenGoldenError, frozen_const, frozen_runbook

TODAY_SHA256 = "e15d9731d2c5465ec3f90440d0b52a50efc07c6c8390dd29a872e15cfdeecee9"  # typed twice on purpose


def test_the_golden_file_is_the_frozen_bytes():
    assert FROZEN_SHA256 == TODAY_SHA256
    assert hashlib.sha256(frozen.GOLDEN.read_bytes()).hexdigest() == TODAY_SHA256, (
        "tests/golden/sandbox_today.json is frozen for part 7: do not edit or re-capture it"
    )


def test_a_frozen_key_reads_back_what_the_record_holds():
    raw = json.loads(frozen.GOLDEN.read_text(encoding="utf-8"))
    assert frozen_const("clockbot.agent.brain", "BRAIN_TOOLS") == raw["modules"]["clockbot.agent.brain"]["BRAIN_TOOLS"]
    assert frozen_const("clockbot.agent.brain", "CHECKER_PROMPT")  # a non-empty prompt
    assert frozen_runbook("ShopLatencyHigh") == raw["runbooks"]["ShopLatencyHigh"]
    assert set(raw) == {"modules", "runbooks"}


def test_a_key_that_was_never_in_the_record_fails_loudly_and_lists_what_is():
    with pytest.raises(FrozenGoldenError, match="no constant 'NO_SUCH' for clockbot.agent.brain"):
        frozen_const("clockbot.agent.brain", "NO_SUCH")
    with pytest.raises(FrozenGoldenError, match="no module 'clockbot.nope'"):
        frozen_const("clockbot.nope", "X")
    with pytest.raises(FrozenGoldenError, match="no runbook 'Nope'"):
        frozen_runbook("Nope")


def test_known_bad_one_edited_byte_makes_every_read_red(tmp_path):
    """A copy with one byte changed (a space turned into a tab inside a prompt) is refused by the helper
    and by the sha pin, so any test that reads a frozen key through the helper goes red."""
    copy = tmp_path / "sandbox_today.json"
    shutil.copyfile(frozen.GOLDEN, copy)
    data = bytearray(copy.read_bytes())
    i = data.index(b"CHECKER_PROMPT")
    j = data.index(b" ", i)
    data[j] = ord("\t")
    assert len(data) == frozen.GOLDEN.stat().st_size  # exactly one byte differs
    copy.write_bytes(bytes(data))
    assert hashlib.sha256(copy.read_bytes()).hexdigest() != TODAY_SHA256
    with pytest.raises(FrozenGoldenError, match="is frozen for part 7"):
        frozen_const("clockbot.agent.brain", "CHECKER_PROMPT", path=copy)
    with pytest.raises(FrozenGoldenError, match="is frozen for part 7"):
        frozen_runbook("ShopLatencyHigh", path=copy)
    with pytest.raises(FrozenGoldenError, match="is frozen for part 7"):
        frozen.load_frozen(copy)
