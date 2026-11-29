"""C-T names (map lane A "A-T6" for lane C): after part 7 agent-c.json holds only the one CSS-colour exclusion, and the
name test, run with lane C's files at zero, finds nothing.

Lane T0 (fc774eb) split the allowlist into tests/product_names_allowlist/{agent-a,agent-b,agent-c,opsapi}.json and added
the exclusion for intake/parse.py's `_NAMED_COLORS` table. The two docstring lines in parse.py (506 and 528: "Red,
green and blue") still count, so lane C rewords them. The scan below is the name test's own (tests/test_product_names.py)
with the exclusion applied; no count is allowed for any of lane C's product files.
"""
import json

import tests.test_product_names as names

CSS_EXCLUSION = {"file": "clockbot/intake/parse.py", "table": "_NAMED_COLORS",
                 "reason": "CSS colour names for parsing HTML mail, not app names"}


def agent_c() -> dict:
    return json.loads((names.ALLOWLIST / "agent-c.json").read_text(encoding="utf-8"))


def test_agent_c_json_ends_holding_only_the_colour_table_exclusion():
    data = agent_c()
    assert data == {names.EXCLUSIONS_KEY: [CSS_EXCLUSION]}, sorted(k for k in data if k != names.EXCLUSIONS_KEY)


def test_lane_c_product_files_hold_none_of_the_names_with_the_exclusion_applied():
    _, _, exclusions = names.load_allowlist()
    counts, lines, _ = names.scan(names.NAMES, exclusions)
    mine = {k: lines[k] for k in counts if names.lane_for(k[0]) == "agent-c.json"}
    assert mine == {}, mine


def test_the_exclusion_covers_the_colour_table_and_nothing_else_in_lane_c():
    """With the exclusion, parse.py's colour words stop counting; without it they count (so the table is what is excluded)."""
    with_ex, _, _ = names.scan(names.NAMES, [CSS_EXCLUSION])
    without, _, _ = names.scan(names.NAMES, [])
    gone = {k for k in without if without[k] != with_ex.get(k, 0)}
    assert gone and {f for f, _ in gone} == {"clockbot/intake/parse.py"}
