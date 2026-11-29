"""Train 11: detect-write merged on top of detect-front and detect-notice (the front + write collision).

The three merge-note checks on the merged tree (specs/integ-train10.launch.md "Merge notes", bound to train 11):
- a host draft has exactly ONE real `readings:` key, with and without a front door, and the file loads;
- a host draft with no health URL and no front door gets no real `impact:` list (H1: the writable and disk lines never
  make a list of their own);
- a host draft with a writable line ON does not list "whether the app can still write its data folders" under
  Not watched (notice's `writable_on` gets write's `writable_on_ids(d)`).
Plus the train 10 leftover: the `writable` snippet in docs/watch-more.md loads with the tip's loader.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

from clockbot.profile import load
from tests.setup import test_init_host_discover as T
from tests.setup.test_init_host_writable import SITE, draft, fs, host_with  # noqa: F401  (fs is a fixture)

DATA_ITEM = "whether the app can still write its data folders"
REPO = Path(__file__).resolve().parents[2]


def real_keys(text: str, key: str) -> list:
    return [ln for ln in text.split("\n") if ln.startswith(f"{key}:")]


def not_watched(said: str) -> str:
    i = said.rfind("Not watched (")
    assert i >= 0, said
    return said[i:]


@pytest.mark.parametrize("front", [False, True], ids=["no-front-door", "front-door"])
def test_a_host_draft_has_exactly_one_readings_key_and_loads(tmp_path, fs, front):
    args = ["--unit", "notes-web.service"] + (["--front-door", SITE] if front else [])
    text, _ = draft(tmp_path, args, host_with(user="appsvc", workdir="/srv/app"))
    assert len(real_keys(text, "readings")) == 1, real_keys(text, "readings")
    assert len(real_keys(text, "impact")) == 1
    prof = T.viability(tmp_path / "clockbot.yaml")
    assert sum(r.kind == "writable" for r in prof.readings.values()) == 2        # the two ON data folders
    assert ("front_door" in prof.readings) is front
    on_writable = [c.reading for c in prof.impact if ".writable_" in c.reading]
    assert len(on_writable) == 2 and all(rid in prof.readings for rid in on_writable)


def test_a_host_draft_with_no_health_url_and_no_front_door_gets_no_real_impact_list(tmp_path, fs):
    text, said = draft(tmp_path, ["--unit", "notes-web.service"], host_with(user="appsvc", workdir="/srv/app"),
                       answers={})
    assert real_keys(text, "impact") == [] and real_keys(text, "readings") == []
    assert "#impact:" in text.split("\n")
    for ln in text.split("\n"):                       # every writable or disk impact line is commented
        if ".writable_" in ln or "disk" in ln and "reading:" in ln:
            assert ln.startswith("#"), ln
    prof = T.viability(tmp_path / "clockbot.yaml")
    assert not prof.impact, prof.impact
    assert not any(getattr(r, "kind", None) == "writable" for r in prof.readings.values())
    assert DATA_ITEM in not_watched(said)              # nothing is ON, so the list still names it


@pytest.mark.parametrize("front", [False, True], ids=["health-url", "health-url-and-front-door"])
def test_a_host_draft_with_a_writable_line_on_does_not_list_the_data_folders_as_unwatched(tmp_path, fs, front):
    args = ["--unit", "notes-web.service"] + (["--front-door", SITE] if front else [])
    text, said = draft(tmp_path, args, host_with(user="appsvc", workdir="/srv/app"))
    on = [ln for ln in text.split("\n") if ln.startswith('  - {reading: "') and ".writable_" in ln]
    assert on, text
    assert DATA_ITEM not in not_watched(said), not_watched(said)


def test_a_host_draft_with_no_data_folders_still_lists_them_as_unwatched(tmp_path, fs):
    """The train trap: a real impact list but no folder drafted ON must still name the item."""
    text, said = draft(tmp_path, ["--unit", "notes-web.service"], host_with())       # no user, no working folder
    assert real_keys(text, "impact") and ".writable_" not in text
    assert DATA_ITEM in not_watched(said)


def _writable_snippet() -> str:
    md = (REPO / "docs" / "watch-more.md").read_text(encoding="utf-8")
    blocks = re.findall(r"```yaml\n(.*?)```", md, re.S)
    got = [b for b in blocks if re.search(r"^\s+writable:", b, re.M)]
    assert len(got) == 1, f"expected one writable snippet in docs/watch-more.md, found {len(got)}"
    return got[0]


def test_the_writable_snippet_in_watch_more_loads(tmp_path):
    """Train 10 saw `unknown key 'writable'` on this snippet without detect-write: it must load now, never skip."""
    from tests.setup.test_watch_more_docs import WRAPPER
    p = tmp_path / "clockbot.yaml"
    p.write_text(WRAPPER + _writable_snippet(), encoding="utf-8")
    prof = load(str(p))
    kinds = {rid: r.kind for rid, r in prof.readings.items()}
    assert "writable" in kinds.values(), kinds
    wid = next(rid for rid, k in kinds.items() if k == "writable")
    assert any(c.reading == wid for c in prof.impact), "the snippet's impact line names its writable reading"
