"""Every commented line `init` writes for the owner to switch on must give a file the real loader accepts when the
owner does what its words say: delete the first character of the line, the `#` (front-door fix run 2, MED-3 and LOW-6).

The test cannot go stale: it builds every init output the other tests build, finds the switch-on lines by what they
are (a key line behind a `#`, or a line that starts `#` with no single space after it), applies the instruction
literally to each block, one case per block, and loads the result. A new switch-on line is found without being added
to a list; one that does not load fails here."""
from __future__ import annotations

import re

import pytest

from clockbot.profile import load
from tests.setup import test_init_docker as D
from tests.setup import test_init_front_door as F

SITE = "https://www.example.com/"

# a key line behind a #, in any style (`    # health:` as old init wrote it, `#    health:` as it writes it now)
KEYLINE = re.compile(r"^\s*#\s*(health:|stateless:|logs:|- \{id:|impact:\s*$|readings:\s*$|front_door:|- \{reading: front_door)")
# the one style: a # at the start of the line and no single space after it (a note is `# ` and a word)
MARK = re.compile(r"^#(?! \S)(?!\s*$)")
# examples to copy a line from, not lines to switch on
EXAMPLES = ("{kind:", '- {reading: "<service>')
# lines that stand alone: switching on only that one must load too
ALONE = re.compile(r"^\s*#\s*(health:|stateless:|logs:|- \{id:)")


def candidates(lines: list) -> list:
    out = []
    for i, ln in enumerate(lines):
        if KEYLINE.match(ln) or (MARK.match(ln) and not ln[1:].strip().startswith(EXAMPLES)):
            out.append(i)
    return out


def blocks(idx: list) -> list:
    out: list = []
    for i in idx:
        if out and out[-1][-1] == i - 1:
            out[-1].append(i)
        else:
            out.append([i])
    return out


def switch_on(lines: list, at: list) -> str:
    """What the owner does: delete the first `#` of each named line, nothing else; write the public URL where asked."""
    new = list(lines)
    for i in at:
        ln = new[i]
        new[i] = ln[:ln.index("#")] + ln[ln.index("#") + 1:]
    return "\n".join(new).replace("https://<your site>/", SITE)


def shapes(tmp_path) -> dict:
    out = {}
    code, text, *_ = F.run(tmp_path, F.web_db(), F.WEB_OK, (), name="web_db.yaml")[:3]
    out["web+db, health on web"] = text
    out["web+db, no health url"] = F.run(tmp_path, F.web_db(), D.Fetch(), (), name="web_db_nh.yaml")[1]
    out["one service"] = F.run(tmp_path, F.one_web(), D.Fetch({"http://127.0.0.1:18080/": 200}), (), name="one.yaml")[1]
    out["one service, no health url"] = F.run(tmp_path, F.one_web(), D.Fetch(), (), name="one_nh.yaml")[1]
    out["monitored fixture"] = D.monitored(tmp_path, out_name="mon.yaml")[1]
    out["notes fixture"] = D.run_init(tmp_path, D.load_fixture("notes"), D.NOTES_HEALTH, out_name="notes.yaml")[1]
    out["web+db, host install"] = F.run(tmp_path, F.web_db(), F.WEB_OK, (), install="host", name="host_db.yaml")[1]
    out["host skeleton"] = F.run(tmp_path, [], None, (), F.AskFront(), "host", name="skel.yaml")[1]
    for name, text in out.items():
        assert text, name
    return out


def cases(tmp_path) -> list:
    """-> [(shape, the lines it switches on, the text of the file, the lines of it)] for every block, and for each
    stand-alone line of a block."""
    got = []
    for shape, text in shapes(tmp_path).items():
        lines = text.split("\n")
        for blk in blocks(candidates(lines)):
            got.append((shape, blk, lines))
            if len(blk) > 1:
                got += [(shape, [i], lines) for i in blk if ALONE.match(lines[i])]
    return got


def test_every_switch_on_line_init_writes_loads_when_its_first_character_is_deleted(tmp_path):
    todo = cases(tmp_path)
    failures: list = []
    for n, (shape, at, lines) in enumerate(todo):
        p0 = tmp_path / f"orig_{n}.yaml"
        p0.write_text("\n".join(lines), encoding="utf-8", newline="\n")
        text = switch_on(lines, at)
        p1 = tmp_path / f"edited_{n}.yaml"
        p1.write_text(text, encoding="utf-8", newline="\n")
        what = " | ".join(lines[i][:60] for i in at)
        try:
            before = load(p0)
            after = load(p1)
        except Exception as exc:                                       # the loader's own refusal, with its line
            failures.append(f"{shape}: {what!r} -> {exc}")
            continue
        if before == after:
            failures.append(f"{shape}: {what!r} loads but changes nothing")
    assert todo and not failures, "\n".join(failures)


def test_the_cases_reach_every_block_init_writes(tmp_path):
    """The finder is not blind: each kind of block shows up in the shapes, so the test above is not empty."""
    todo = cases(tmp_path)
    kinds: dict = {}
    for shape, at, lines in todo:
        first = lines[at[0]].lstrip("# ").strip()
        key = ("alert source " + re.search(r'id: "(\w+)"', first).group(1)) if first.startswith("- {id:") else \
            "front-door block" if first.startswith(("impact:", "- {reading: front_door")) else first.split(":")[0]
        kinds.setdefault(key, set()).add(shape)
    assert {"health", "stateless", "logs", "alert source am", "alert source grafana", "alert source kuma",
            "front-door block"} <= set(kinds), sorted(kinds)
    assert "web+db, health on web" in kinds["health"] and "host skeleton" in kinds["health"]
    assert "monitored fixture" in kinds["alert source am"] and "host skeleton" in kinds["stateless"]


def test_there_is_one_style_no_key_line_is_commented_behind_a_note_style_hash(tmp_path):
    """`    # health: ...` (a `# ` and a word) is what a stranger cannot switch on by deleting the `#`: refused."""
    for shape, text in shapes(tmp_path).items():
        for ln in text.split("\n"):
            if KEYLINE.match(ln):
                assert MARK.match(ln), f"{shape}: {ln[:80]!r} is a key line behind a note-style #"


def test_the_finder_flags_the_old_style_and_the_loader_refuses_it(tmp_path):
    """Known bad: the old line, the key one space too deep once the # goes. The finder sees it and the loader says no."""
    bad = ["version: 1", "app:", '  name: "x"', '  description: ""', "services:", '  "web":',
           '    platform: {kind: "docker", project: "x", service: "web"}',
           '    # stateless: true   # <- say it only if a restart loses nothing',
           'actions: {}', 'page: {kind: "file", path: "/data/pages-sent.jsonl"}', ""]
    at = candidates(bad)
    assert at == [7] and not MARK.match(bad[7])
    path = tmp_path / "bad.yaml"
    path.write_text(switch_on(bad, at), encoding="utf-8", newline="\n")
    with pytest.raises(Exception):
        load(path)


# ---- LOW-6: the summary names how many lines to switch on, the same number as the block -----------------
def front_note_count(text: str) -> int:
    return int(re.search(r"each of the (\d+) lines directly below this one", text).group(1))


@pytest.mark.parametrize("withhealth,n", [(True, 3), (False, 4)])
def test_the_docker_summary_names_the_number_of_lines_the_block_has(tmp_path, withhealth, n):
    fetch = F.WEB_OK if withhealth else D.Fetch()
    _c, text, said, _ = F.run(tmp_path, F.web_db(), fetch, ())
    assert front_note_count(text) == n
    line = next(s for s in said if s.lstrip()[:2].rstrip(".").isdigit() and "readings.front_door" in s)
    assert f"{n} lines" in line and "first character (the #)" in line, line


def test_the_host_skeleton_summary_names_the_number_of_lines_the_block_has(tmp_path):
    _c, text, said, _ = F.run(tmp_path, [], None, (), F.AskFront(), "host")
    n = front_note_count(text)
    assert n == 4
    line = next(s for s in said if "readings.front_door" in s)
    assert f"{n} lines" in line and "first character (the #)" in line, line
