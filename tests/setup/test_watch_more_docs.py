"""Every yaml snippet in docs/watch-more.md must load (detect-notice).

The doc is written for owners who copy a block into their setup file, so the harness pastes each fenced yaml block
into a minimal valid file and loads it with the real loader. The writable block is skipped until detect-write's
reading is on this branch, and the last test plants a broken snippet to show the harness itself goes RED when a
snippet is wrong (shown RED during the build by temporarily breaking a snippet in the doc, then fixed).
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
MD = REPO / "docs" / "watch-more.md"

# a minimal file the doc's blocks are pasted into (each block carries the keys it needs on top of these)
WRAPPER = """version: 1
app: {name: notes-web}
services:
  web:
    platform: {kind: docker, project: notes-web, service: web}
    health: "http://web:8000/healthz"
    logs: docker
  front:
    platform: {kind: systemd, unit: notes-front.service}
    logs: "file:/var/log/notes-front/access.log"
"""


def _blocks(text):
    return re.findall(r"```yaml\r?\n(.*?)\r?\n?```", text, re.DOTALL)


BLOCKS = _blocks(MD.read_text(encoding="utf-8")) if MD.is_file() else []


def test_the_doc_exists_and_carries_the_five_snippets_plus_the_page_switch():
    assert MD.is_file(), f"{MD} is missing"
    assert len(BLOCKS) >= 5, f"expected at least 5 yaml snippets, found {len(BLOCKS)}"


@pytest.mark.parametrize("block", BLOCKS, ids=[f"snippet-{i + 1}" for i in range(len(BLOCKS))])
def test_every_yaml_snippet_loads_pasted_into_a_minimal_file(block, tmp_path):
    from clockbot.profile import load
    from clockbot.profile.schema import Reading
    if re.search(r"^\s+writable:", block, re.MULTILINE) and not {"writable", "user"} <= set(Reading.model_fields):
        pytest.skip("the writable reading is not on this branch yet (detect-write adds it)")
    p = tmp_path / "clockbot.yaml"
    p.write_text(WRAPPER + block, encoding="utf-8")
    profile = load(str(p))                     # a broken snippet fails right here
    assert profile.services or profile.readings


def test_the_doc_names_every_item_the_not_watched_list_can_name():
    text = MD.read_text(encoding="utf-8") if MD.is_file() else ""
    for needle in ["front_door", "log_count", "writable", "no login", "for_s", "ntfy"]:
        assert needle in text, needle


def test_known_bad_a_broken_snippet_goes_red(tmp_path):
    from clockbot.profile import ProfileError, load
    p = tmp_path / "clockbot.yaml"
    p.write_text(WRAPPER + 'readings:\n  front_door:\n    probe: "not a url at all"\n', encoding="utf-8")
    with pytest.raises(ProfileError):
        load(str(p))
