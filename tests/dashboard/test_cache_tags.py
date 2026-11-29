"""N5: the `?v=` cache tag on style.css and app.js in index.html is the first 8 hex of each file's sha256.

RED on 372dd0c, where both tags read `relay1`. After any edit to app.js or style.css run `python tools/stamp_static.py`.
Known-bad first: the checker is fed a planted wrong tag, a missing reference and a doubled one and must report each.
"""
from __future__ import annotations

import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("stamp_static", ROOT / "tools" / "stamp_static.py")
stamp_static = importlib.util.module_from_spec(spec)
spec.loader.exec_module(stamp_static)
INDEX = stamp_static.STATIC / "index.html"


def test_the_checker_fails_a_planted_bad_index():
    good = stamp_static.stamp(INDEX.read_text(encoding="utf-8"))
    assert stamp_static.problems(good) == []
    wrong = good.replace(f"app.js?v={stamp_static.tag_of(stamp_static.STATIC / 'app.js')}", "app.js?v=relay1")
    assert len(stamp_static.problems(wrong)) == 1 and "app.js" in stamp_static.problems(wrong)[0]
    assert stamp_static.problems(good.replace("/static/style.css?v=", "/static/style.css?w=")) != []  # reference gone
    assert stamp_static.problems(good + good) != []  # referenced twice
    assert stamp_static.problems("") != [] and stamp_static.problems("<html></html>") != []  # empty input is not a pass


def test_the_cache_tags_in_index_html_are_the_hash_of_their_files():
    text = INDEX.read_text(encoding="utf-8")
    assert stamp_static.problems(text) == [], "run: python tools/stamp_static.py"
    for name in stamp_static.ASSETS:
        assert f"/static/{name}?v={stamp_static.tag_of(stamp_static.STATIC / name)}" in text
