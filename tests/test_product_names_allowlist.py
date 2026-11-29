"""The allowlist folder and its one exclusion hold their rules (part 7, lane T0).

Real-folder checks: four lane files, every product file in exactly one, each in the lane that owns it,
the intake/parse.py colour-table exclusion exactly as written. Known-bads run on copies in tmp_path.
"""
import json
import shutil
import textwrap

import pytest

import tests.test_product_names as names

CSS_EXCLUSION = {
    "file": "clockbot/intake/parse.py",
    "table": "_NAMED_COLORS",
    "reason": "CSS colour names for parsing HTML mail, not app names",
}


def _copy_folder(tmp_path):
    folder = tmp_path / "allow"
    shutil.copytree(names.ALLOWLIST, folder)
    return folder


def _load(folder, lane):
    return json.loads((folder / lane).read_text(encoding="utf-8"))


def _save(folder, lane, data):
    (folder / lane).write_text(json.dumps(data, indent=1, sort_keys=True) + "\n", encoding="utf-8")


# --- the folder -------------------------------------------------------------------------------


def test_the_allowlist_is_a_folder_of_exactly_the_four_lane_files():
    assert names.ALLOWLIST.is_dir()
    assert sorted(p.name for p in names.ALLOWLIST.iterdir()) == [
        "agent-a.json", "agent-b.json", "agent-c.json", "opsapi.json"
    ]
    assert not (names.ALLOWLIST.parent / "product_names_allowlist.json").exists()


def test_no_product_file_appears_in_two_lane_files():
    seen: dict[str, str] = {}
    for lane in names.LANE_FILES:
        for key in _load(names.ALLOWLIST, lane):
            if key == names.EXCLUSIONS_KEY:
                continue
            assert key not in seen, f"{key} is in both {seen[key]} and {lane}"
            seen[key] = lane
    assert seen  # the loader agrees with this independent reading
    assert names.load_allowlist()[1] == seen


def test_every_entry_sits_in_the_lane_file_of_the_lane_that_owns_its_product_file():
    _, owner, _ = names.load_allowlist()
    wrong = {f: (lane, names.lane_for(f)) for f, lane in owner.items() if names.lane_for(f) != lane}
    assert not wrong, f"file: (lane file it is in, lane file that owns it): {wrong}"


def test_ownership_covers_the_agent_files_the_lanes_were_given():
    assert names.lane_for("clockbot/agent/audit.py") == "agent-a.json"  # H's file, A's entries
    assert names.lane_for("clockbot/agent/brain.py") == "agent-b.json"
    assert names.lane_for("clockbot/agent/report.py") == "agent-c.json"
    assert names.lane_for("clockbot/intake/parse.py") == "agent-c.json"
    assert names.lane_for("clockbot/dashboard/static/app.js") == "agent-c.json"
    assert names.lane_for("clockbot/opsapi/config.py") == "opsapi.json"
    assert names.lane_for("clockbot/agent/unowned_new_file.py") is None


# --- known-bads: the folder ---------------------------------------------------------------------


def test_known_bad_an_entry_duplicated_into_two_lane_files_is_refused(tmp_path):
    folder = _copy_folder(tmp_path)
    lane, rel = _first_pinned(folder)  # agent-a.json and agent-b.json are both emptied by part 7: take any pinned entry
    into = next(x for x in names.LANE_FILES if x != lane)
    other = _load(folder, into)
    other[rel] = {"shop": 1}
    _save(folder, into, other)
    with pytest.raises(names.AllowlistError, match="pinned in both"):
        names.load_allowlist(folder)


def _first_pinned(folder):
    """(lane file, product file) of the first pinned entry in the folder: a lane file that its lane emptied (part 7's
    agent files) has none, so the known-bad takes whichever lane file still pins a name."""
    for lane in names.LANE_FILES:
        for rel, pins in sorted(_load(folder, lane).items()):
            if rel != names.EXCLUSIONS_KEY and isinstance(pins, dict) and pins:
                return lane, rel
    raise AssertionError("no lane file pins any name: nothing left to raise")


def test_known_bad_a_count_raised_in_one_file_goes_red(tmp_path):
    folder = _copy_folder(tmp_path)
    lane, rel = _first_pinned(folder)
    data = _load(folder, lane)
    name = sorted(data[rel])[0]
    data[rel][name] += 1
    _save(folder, lane, data)
    pinned, _, exclusions = names.load_allowlist(folder)
    counts, lines, _ = names.scan(names.NAMES, exclusions)
    text = "\n".join(names.compare(counts, lines, pinned))
    assert f'{rel}: "{name}" today {counts[(rel, name)]}, allowlist {counts[(rel, name)] + 1}' in text
    assert "a count dropped below its allowlist entry" in text


def test_known_bad_an_entry_dropped_from_the_union_without_the_product_file_changing_goes_red(tmp_path):
    folder = _copy_folder(tmp_path)
    data = _load(folder, "opsapi.json")
    rel = sorted(data)[0]
    del data[rel]
    _save(folder, "opsapi.json", data)
    pinned, _, exclusions = names.load_allowlist(folder)
    counts, lines, _ = names.scan(names.NAMES, exclusions)
    text = "\n".join(names.compare(counts, lines, pinned))
    assert "a sandbox name entered or grew in product code" in text
    assert f"{rel}:" in text


def test_known_bad_a_missing_or_extra_file_in_the_folder_is_refused(tmp_path):
    folder = _copy_folder(tmp_path)
    (folder / "agent-b.json").unlink()
    with pytest.raises(names.AllowlistError, match="must hold exactly"):
        names.load_allowlist(folder)
    folder2 = _copy_folder(tmp_path / "again")
    (folder2 / "agent-d.json").write_text("{}", encoding="utf-8")
    with pytest.raises(names.AllowlistError, match="must hold exactly"):
        names.load_allowlist(folder2)


def test_known_bad_exclusions_outside_agent_c_are_refused(tmp_path):
    folder = _copy_folder(tmp_path)
    data = _load(folder, "agent-a.json")
    data[names.EXCLUSIONS_KEY] = [CSS_EXCLUSION]
    _save(folder, "agent-a.json", data)
    with pytest.raises(names.AllowlistError, match="only allowed in agent-c.json"):
        names.load_allowlist(folder)


@pytest.mark.parametrize("bad", [
    {"file": "clockbot/intake/parse.py", "table": "_NAMED_COLORS"},  # no reason
    {**CSS_EXCLUSION, "reason": "  "},
    {**CSS_EXCLUSION, "extra": "x"},
])
def test_known_bad_a_malformed_exclusion_is_refused(tmp_path, bad):
    folder = _copy_folder(tmp_path)
    data = _load(folder, "agent-c.json")
    data[names.EXCLUSIONS_KEY] = [bad]
    _save(folder, "agent-c.json", data)
    with pytest.raises(names.AllowlistError, match="an exclusion needs exactly"):
        names.load_allowlist(folder)


# --- the exclusion (Q8) -------------------------------------------------------------------------


def test_the_real_folder_holds_the_css_colour_exclusion_as_written_and_nothing_else():
    _, _, exclusions = names.load_allowlist()
    assert exclusions == [CSS_EXCLUSION]
    assert _load(names.ALLOWLIST, "agent-c.json")[names.EXCLUSIONS_KEY] == [CSS_EXCLUSION]


def test_the_exclusion_covers_the_colour_table_in_parse_py_and_nothing_else():
    """Excluded words = exactly the ones inside the _NAMED_COLORS literal: one blue and one green."""
    plain, plain_lines, _ = names.scan(names.NAMES)
    kept, kept_lines, _ = names.scan(names.NAMES, [CSS_EXCLUSION])
    rel = CSS_EXCLUSION["file"]
    dropped = {k: plain[k] - kept.get(k, 0) for k in plain if plain[k] != kept.get(k, 0)}
    assert dropped == {(rel, "blue"): 1, (rel, "green"): 1}
    # every other file and name counts exactly as before
    assert {k: v for k, v in plain.items() if k not in dropped} == {
        k: v for k, v in kept.items() if k not in dropped
    }
    # and the dropped words sit on the table's own lines, while the two docstring lines still count
    src = (names.REPO / rel).read_text(encoding="utf-8").splitlines()
    dropped_lines = set()
    for name in ("blue", "green"):
        dropped_lines |= set(plain_lines[(rel, name)]) - set(kept_lines.get((rel, name), []))
    assert dropped_lines and all("0x" in src[n - 1] for n in dropped_lines)


def _tree(tmp_path, monkeypatch, source):
    product = tmp_path / "repo" / "clockbot"
    (product / "intake").mkdir(parents=True)
    (product / "intake" / "parse.py").write_text(textwrap.dedent(source), encoding="utf-8")
    monkeypatch.setattr(names, "REPO", tmp_path / "repo")
    monkeypatch.setattr(names, "PRODUCT", product)


TABLE_SRC = '''\
    import re
    NOTE = "blue is a word here"
    _NAMED_COLORS = {
        "blue": 1, "green": 2,
        "darkblue": 3,
    }
    AFTER = "green"
    OTHER = {"blue": 9}  # a second table, same word
'''


def test_known_bad_the_same_word_one_line_outside_the_table_is_still_caught(tmp_path, monkeypatch):
    _tree(tmp_path, monkeypatch, TABLE_SRC)
    ex = [{**CSS_EXCLUSION, "table": "_NAMED_COLORS"}]
    plain, _, _ = names.scan(("blue", "green"))
    kept, lines, _ = names.scan(("blue", "green"), ex)
    rel = "clockbot/intake/parse.py"
    assert plain == {(rel, "blue"): 3, (rel, "green"): 2}
    # the table's blue and green are gone; NOTE (line 2), AFTER (line 7) and OTHER (line 8) are caught
    assert kept == {(rel, "blue"): 2, (rel, "green"): 1}
    assert lines[(rel, "blue")] == [2, 8] and lines[(rel, "green")] == [7]


def test_the_exclusion_is_found_by_parsing_not_by_line_numbers(tmp_path, monkeypatch):
    _tree(tmp_path, monkeypatch, "\n\n\n" + TABLE_SRC)  # the table moves three lines down
    kept, _, _ = names.scan(("blue", "green"), [{**CSS_EXCLUSION, "table": "_NAMED_COLORS"}])
    assert kept == {("clockbot/intake/parse.py", "blue"): 2, ("clockbot/intake/parse.py", "green"): 1}


def test_a_table_on_one_line_excludes_only_its_own_literal(tmp_path, monkeypatch):
    _tree(tmp_path, monkeypatch, 'T = {"blue": 1}; X = "blue"\n')
    kept, _, _ = names.scan(("blue",), [{**CSS_EXCLUSION, "table": "T"}])
    assert kept == {("clockbot/intake/parse.py", "blue"): 1}


def test_known_bad_an_exclusion_naming_a_table_that_does_not_exist_fails_loudly(tmp_path, monkeypatch):
    _tree(tmp_path, monkeypatch, TABLE_SRC)
    with pytest.raises(names.AllowlistError, match="no module-level assignment"):
        names.scan(("blue",), [{**CSS_EXCLUSION, "table": "_NO_SUCH_TABLE"}])


def test_known_bad_an_exclusion_naming_a_file_that_is_not_scanned_fails_loudly(tmp_path, monkeypatch):
    _tree(tmp_path, monkeypatch, TABLE_SRC)
    with pytest.raises(names.AllowlistError, match="not a scanned product file"):
        names.scan(("blue",), [{**CSS_EXCLUSION, "file": "clockbot/intake/gone.py"}])


def test_known_bad_a_name_that_is_assigned_something_that_is_not_a_literal_table_fails_loudly(tmp_path, monkeypatch):
    _tree(tmp_path, monkeypatch, 'T = make_table("blue")\n')
    with pytest.raises(names.AllowlistError, match="not a dict/set/list/tuple literal"):
        names.scan(("blue",), [{**CSS_EXCLUSION, "table": "T"}])


def test_known_bad_the_real_exclusion_with_a_wrong_table_name_fails_the_main_check(tmp_path, monkeypatch):
    folder = _copy_folder(tmp_path)
    data = _load(folder, "agent-c.json")
    data[names.EXCLUSIONS_KEY] = [{**CSS_EXCLUSION, "table": "_NAMED_COLOURS"}]
    _save(folder, "agent-c.json", data)
    monkeypatch.setattr(names, "ALLOWLIST", folder)
    with pytest.raises(names.AllowlistError, match="_NAMED_COLOURS"):
        names.test_product_name_counts_match_the_allowlist()
