"""The allowlist writer can only shrink the list: a rewrite that would raise a count or add a pair is refused.

The allowlist is the folder tests/product_names_allowlist/ (one file per lane); the writer keeps each
product file in the lane file that already holds it, and writes a fresh folder by LANE_OWNERS.
"""
import json

import tests.test_product_names as names


def _pairs(folder):
    pinned, _, _ = names.load_allowlist(folder)
    return pinned


def _write_lanes(folder, counts, delta=0):
    """Write `counts` ((file, name) -> count) into lane files by ownership, each count moved by delta."""
    folder.mkdir()
    lanes = {lane: {} for lane in names.LANE_FILES}
    for (f, n), c in counts.items():
        if c + delta > 0:
            lanes[names.lane_for(f)].setdefault(f, {})[n] = c + delta
    for lane, data in lanes.items():
        (folder / lane).write_text(json.dumps(data), encoding="utf-8")


def _snapshot(folder):
    return {p.name: p.read_text(encoding="utf-8") for p in sorted(folder.iterdir())}


def test_a_rewrite_that_would_grow_a_count_is_refused_and_the_files_are_untouched(tmp_path, monkeypatch, capsys):
    counts, _, _ = names.scan(names.NAMES)
    (rel, name), count = next(iter(sorted(counts.items())))
    folder = tmp_path / "allow"
    _write_lanes(folder, counts)
    lane_file = folder / names.lane_for(rel)
    data = json.loads(lane_file.read_text(encoding="utf-8"))
    data[rel][name] = count - 1
    if data[rel][name] == 0:
        del data[rel][name]
    lane_file.write_text(json.dumps(data), encoding="utf-8")
    before = _snapshot(folder)
    monkeypatch.setattr(names, "ALLOWLIST", folder)
    assert names.main(["--write-allowlist"]) == 1
    assert _snapshot(folder) == before
    assert f'{rel}: "{name}"' in capsys.readouterr().out


def test_a_rewrite_that_only_shrinks_or_keeps_is_written_and_each_file_stays_in_its_lane(tmp_path, monkeypatch):
    counts, _, _ = names.scan(names.NAMES)
    folder = tmp_path / "allow"
    _write_lanes(folder, counts, delta=1)
    _, owner_before, _ = names.load_allowlist(folder)
    monkeypatch.setattr(names, "ALLOWLIST", folder)
    assert names.main(["--write-allowlist"]) == 0
    assert _pairs(folder) == counts
    assert names.load_allowlist(folder)[1] == owner_before


def test_the_first_write_with_no_folder_yet_is_allowed_and_sorts_every_file_into_its_lane(tmp_path, monkeypatch):
    folder = tmp_path / "allow"
    monkeypatch.setattr(names, "ALLOWLIST", folder)
    assert names.main(["--write-allowlist"]) == 0
    assert _pairs(folder) == names.scan(names.NAMES)[0]
    _, owner, _ = names.load_allowlist(folder)
    assert all(lane == names.lane_for(f) for f, lane in owner.items())


def test_a_rewrite_keeps_the_exclusions_it_found(tmp_path, monkeypatch):
    """The writer scans with the folder's exclusions and writes them back, so a rewrite never drops one."""
    pinned, _, exclusions = names.load_allowlist()
    assert exclusions, "the real folder holds the intake/parse.py exclusion"
    folder = tmp_path / "allow"
    folder.mkdir()
    for lane in names.LANE_FILES:
        src = json.loads((names.ALLOWLIST / lane).read_text(encoding="utf-8"))
        (folder / lane).write_text(json.dumps(src), encoding="utf-8")
    monkeypatch.setattr(names, "ALLOWLIST", folder)
    assert names.main(["--write-allowlist"]) == 0
    again, _, ex2 = names.load_allowlist(folder)
    assert ex2 == exclusions
    assert again == pinned
