"""Every yaml snippet in docs/watch-more.md must load (detect-notice).

The doc is written for owners who copy a block into their setup file, so the harness pastes each fenced yaml block
into a minimal valid file and loads it with the real loader. The writable block is skipped until detect-write's
reading is on this branch, and the last test plants a broken snippet to show the harness itself goes RED when a
snippet is wrong (shown RED during the build by temporarily breaking a snippet in the doc, then fixed). Fix run 1
adds the meaning checks: an error-count impact line must hold at 0 errors (an inverted line pages a healthy app),
the number recipe must count a minute not an hour, and the writable block must carry the impact line that reads it.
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


# ---- fix run 1: the snippets must mean what they say -----------------------------------------------------------------
OPS = {"==": lambda a, b: a == b, "!=": lambda a, b: a != b, "<": lambda a, b: a < b,
       "<=": lambda a, b: a <= b, ">": lambda a, b: a > b, ">=": lambda a, b: a >= b}


def _load_block(block, tmp_path):
    from clockbot.profile import load
    p = tmp_path / "clockbot.yaml"
    p.write_text(WRAPPER + block, encoding="utf-8")
    return load(str(p))


@pytest.mark.parametrize("block", BLOCKS, ids=[f"zero-{i + 1}" for i in range(len(BLOCKS))])
def test_every_error_count_line_holds_at_zero_errors(block, tmp_path):
    # HIGH-1 known-bad: an impact line means "customers are fine while this holds", so a log_count line must hold at
    # 0 error lines (a healthy log). An inverted `>` does not hold at 0 and pages a healthy app after for_s.
    from clockbot.profile.schema import Reading
    if re.search(r"^\s+writable:", block, re.MULTILINE) and not {"writable", "user"} <= set(Reading.model_fields):
        pytest.skip("the writable reading is not on this branch yet (detect-write adds it)")
    profile = _load_block(block, tmp_path)
    from clockbot.watch.triggers import _OPPOSITE
    for ln in profile.impact or ():
        r = profile.readings.get(ln.reading)
        if r is not None and getattr(r, "kind", None) == "log_count":
            assert OPS[ln.op](0, ln.value), f"{ln.reading} {ln.op} {ln.value} fails at 0 error lines"
            # LOW-C (fix run 2): CustomerCheckFailing fires when the opposite comparison holds (watch/triggers.py),
            # so the line must also fire once the count passes `value:` - a line that can never fire
            # (`op: ">=", value: 0`) holds at 0 forever and must go RED here too.
            fire = OPS[_OPPOSITE[ln.op]]
            assert fire(ln.value + 1, ln.value), \
                f"{ln.reading} {ln.op} {ln.value}: never pages, not even above the owner's number"


def test_the_recipe_counts_a_normal_minute_and_says_paging_needs_the_line_to_keep_failing():
    # MED-1: log_count counts the last 60 s only (LOG_WINDOW_S), so the recipe must count a minute, not an hour
    text = MD.read_text(encoding="utf-8") if MD.is_file() else ""
    assert "last minute" in text, "the recipe must say the reading counts the last minute"
    assert "keep failing" in text, "the doc must say the line must keep failing for for_s before it pages"


def test_the_writable_block_carries_the_impact_line_that_reads_it():
    # MED-3: a writable reading nothing reads never fires CustomerCheckFailing, so the copied block must include it
    text = MD.read_text(encoding="utf-8") if MD.is_file() else ""
    writable_blocks = [b for b in _blocks(text) if "writable:" in b]
    assert writable_blocks, "no writable block in the doc"
    for b in writable_blocks:
        assert "impact:" in b, "the writable block has no impact line"
        assert "reading: web.data_writes" in b, "the impact line does not read the writable reading"


def test_the_doc_shows_how_to_add_a_health_url():
    # LOW-4: the list's per-service item says "write a health: URL for it"; the doc must show how
    text = MD.read_text(encoding="utf-8") if MD.is_file() else ""
    assert re.search(r"^## .*(health page|health URL)", text, re.MULTILINE), "no health section"
    assert 'health: "http://web:8000/healthz"' in text, "no health: line example"
    assert any("reading: web.up" in b for b in _blocks(text)), "no impact line for the service's health page"


def test_the_zero_errors_check_is_not_vacuous(tmp_path):
    # guard for the HIGH-1 test above: it must meet at least one error-count impact line in the doc, else it checks nothing
    seen = 0
    for block in BLOCKS:
        if re.search(r"^\s+writable:", block, re.MULTILINE):
            continue
        profile = _load_block(block, tmp_path)
        seen += sum(1 for ln in profile.impact or ()
                    if getattr(profile.readings.get(ln.reading), "kind", None) == "log_count")
    assert seen >= 2, f"the doc has {seen} error-count impact lines, expected the log and the 5xx ones"


def test_the_docker_logs_recipe_counts_stderr_too():
    # MED-A (fix run 2): Clockbot reads a container's stdout AND stderr (drivers/docker.py asks for both streams),
    # so a `docker logs ... | grep -c` recipe must redirect stderr into the pipe (`2>&1`): without it the owner
    # measures stdout only, sets `value:` from a too-low count, and stderr pushes a healthy app past it.
    text = MD.read_text(encoding="utf-8") if MD.is_file() else ""
    recipes = [ln.strip() for ln in text.splitlines() if "docker logs" in ln and "grep -c" in ln]
    assert recipes, "no docker logs counting recipe in the doc (the guard against a vacuous pass)"
    for r in recipes:
        assert "2>&1" in r, f"the recipe counts stdout only: {r}"


def test_the_writable_block_says_nothing_is_written():
    # fix run 2: the writable reading computes its answer from the folder's owner, mode, mount and free space and
    # never writes anything; the old text claimed it "writes a canary file into the folder", which is false and
    # against the safety rule (a recipe that writes into a customer's data folder).
    text = MD.read_text(encoding="utf-8") if MD.is_file() else ""
    assert "canary" not in text, "the writable section still says the reading writes a canary file"
    writable_blocks = [b for b in _blocks(text) if "writable:" in b]
    assert writable_blocks, "no writable block in the doc"
    for b in writable_blocks:
        assert not re.search(r"writes? (a|an) [^.`]*\bfile\b", b), b
    section = text.split("## Whether the app can still write", 1)[-1].split("## ", 1)[0]
    assert "nothing is written" in section, "the writable section must say nothing is written"
    for word in ("owner", "mode", "mount", "free space"):
        assert word in section, word


def test_the_front_door_impact_line_carries_for_s(tmp_path):
    # the front-door line gets room to be wrong while services start (check warns when an impact line waits too little)
    blocks = [b for b in BLOCKS if "front_door" in b and "impact:" in b]
    assert blocks, "no front-door block with an impact line"
    for b in blocks:
        profile = _load_block(b, tmp_path)
        lines = [ln for ln in profile.impact if ln.reading == "front_door"]
        assert lines and all(ln.for_s for ln in lines), "the front-door impact line has no for_s"
