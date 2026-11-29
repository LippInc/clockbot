"""The full example file (docs/examples/clockbot.yaml) agrees with the guidance the READMEs give about it:

* `start_s` is set only above the 120 s default (the READMEs: "set it above the longest normal boot when that is over
  2 minutes"), and an app-wide impact line waits at least that long (so `check` has no offline warning for it);
* one impact line per service that has a health URL (the README: "set at least one line per service that has a health URL");
* it carries the `front_door` reading with `follow: true`, and an impact line for it.
"""
from __future__ import annotations

from pathlib import Path

from clockbot.profile import load
from clockbot.setup.check import impact_warnings, main as check_main

REPO = Path(__file__).resolve().parents[2]
EXAMPLE = REPO / "docs" / "examples" / "clockbot.yaml"
START_S_DEFAULT = 120


def problems(path: Path) -> list:
    p = load(path)
    out = [w for w in impact_warnings(p)]
    for sid, svc in p.services.items():
        if svc.health and not any(c.reading.partition(".")[0] == sid for c in p.impact):
            out.append(f"service {sid} has a health URL and no impact line")
        if "start_s" in svc.model_fields_set and svc.start_s <= START_S_DEFAULT:
            out.append(f"service {sid} sets start_s {svc.start_s}, at or under the {START_S_DEFAULT} s default")
    return out


def test_the_example_loads_and_agrees_with_the_readme_guidance(tmp_path):
    assert problems(EXAMPLE) == []


def test_check_prints_no_warning_for_the_example():
    said: list = []
    assert check_main([str(EXAMPLE)], said.append) == 0
    assert not [line for line in said if "warning" in line.lower()], said


def test_the_example_has_the_front_door_reading_and_its_impact_line():
    p = load(EXAMPLE)
    r = p.readings["front_door"]
    assert r.kind == "probe" and r.follow is True and (r.samples, r.fail_min) == (2, 2)
    assert "front_door" in [c.reading for c in p.impact]


def test_known_bad_the_old_example_lines_are_found(tmp_path):
    text = EXAMPLE.read_text(encoding="utf-8")
    old_start = tmp_path / "start.yaml"
    old_start.write_text(text.replace("start_s: 180", "start_s: 90"), encoding="utf-8")
    assert any("sets start_s 90" in x for x in problems(old_start))
    no_db_line = tmp_path / "db.yaml"
    no_db_line.write_text(text.replace('  - {reading: db.up, op: "==", value: 1}\n', ""), encoding="utf-8")
    assert "service db has a health URL and no impact line" in problems(no_db_line)
    short_wait = tmp_path / "wait.yaml"
    short_wait.write_text(text.replace(", for_s: 180}", "}"), encoding="utf-8")
    assert any("front_door == 1" in x for x in problems(short_wait))
