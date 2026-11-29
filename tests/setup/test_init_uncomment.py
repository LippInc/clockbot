"""Every commented line `init` writes for the owner to switch on must give a file the real loader accepts when the
owner does what its words say: delete the first character of the line, the `#` (front-door fix run 2, MED-3 and LOW-6).
One test for both writers: the Docker draft (`init_docker.py`) and the systemd host draft (`init_host.py`, which builds its
switch-on lines with the same `init_docker.off()` and the same words; init-host fix run 2).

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
from tests.setup import test_init_host_fix1 as HF
from tests.setup import test_init_host_front as HFR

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
    for name in sorted(HF.SCENARIOS):          # the host writer: the fixture host, the live-shaped one, a unit with LogsDirectory,
        out["host draft: " + name] = HF.build(name)    # a packaged datastore (db-only), the not-root and no-health shapes
    out["host draft: --front-door given"] = HFR.run_host(tmp_path, ["--unit", "notes-web.service", "--front-door", SITE],
                                                         name="host_front.yaml")[1]
    out["host draft: no flag, whole host"] = HFR.run_host(tmp_path, [], name="host_whole.yaml")[1]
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


def kind_of(block_text: str) -> str:
    if "front_door" in block_text:
        return "front-door block"
    if '"disk.' in block_text or "compress_logs" in block_text:
        return "log folder"
    first = block_text.split("\n")[0].lstrip("# ").strip()
    if first.startswith("- {id:"):
        return "alert source " + re.search(r'id: "(\w+)"', first).group(1)
    return first.split(":")[0]


def test_the_cases_reach_every_block_init_writes(tmp_path):
    """The finder is not blind: each kind of block shows up in the shapes of both writers, so the test above is not empty."""
    todo = cases(tmp_path)
    kinds: dict = {}
    for shape, at, lines in todo:
        kinds.setdefault(kind_of("\n".join(lines[i] for i in at)), set()).add(shape)
    assert {"health", "stateless", "logs", "alert source am", "alert source grafana", "alert source kuma",
            "front-door block", "log folder"} <= set(kinds), sorted(kinds)
    assert "web+db, health on web" in kinds["health"] and "host skeleton" in kinds["health"]
    assert "monitored fixture" in kinds["alert source am"] and "host skeleton" in kinds["stateless"]
    for kind in ("health", "stateless", "alert source am", "alert source grafana", "alert source kuma", "log folder"):
        assert any(sh.startswith("host draft") for sh in kinds[kind]), f"the host writer never writes a {kind} line"
    assert any(sh.startswith("host draft: live-shaped") for sh in kinds["log folder"])       # a unit with LogsDirectory
    assert "host draft: db-only-no-impact-no-actions" in kinds["health"]                    # a packaged datastore
    assert "host draft: db-only-no-impact-no-actions" in kinds["log folder"]               # under a commented header


def test_there_is_one_style_no_key_line_is_commented_behind_a_note_style_hash(tmp_path):
    """`    # health: ...` (a `# ` and a word) is what a stranger cannot switch on by deleting the `#`: refused."""
    for shape, text in shapes(tmp_path).items():
        for ln in text.split("\n"):
            if KEYLINE.match(ln):
                assert MARK.match(ln), f"{shape}: {ln[:80]!r} is a key line behind a note-style #"


def test_every_switch_on_block_carries_the_one_instruction_in_the_one_wording(tmp_path):
    """Each block says `first character` (and so `the #`) on one of its own lines or the comment lines just above it."""
    todo = cases(tmp_path)
    for shape, at, lines in todo:
        near = [lines[i] for i in at]
        j = at[0] - 1
        while j >= 0 and lines[j].startswith("# ") or j >= 0 and lines[j].lstrip().startswith("# "):
            near.append(lines[j])
            j -= 1
        text = "\n".join(near)
        assert "first character" in text and "(the #" in text, f"{shape}: {lines[at[0]][:90]!r} has no instruction"
        assert "delete the # " not in text and "remove the #" not in text and "remove their #" not in text, (shape, text)


@pytest.mark.parametrize("name", sorted(HF.SCENARIOS))
def test_the_host_page_hint_says_to_replace_the_value_after_page_and_both_options_load(tmp_path, name):
    lines = HF.build(name).split("\n")
    p = next(n for n, ln in enumerate(lines) if ln.startswith("page:"))
    hint = "\n".join(ln for ln in lines[:p] if ln.startswith("# To be paged"))
    assert "replace the value after `page:`" in hint
    options = re.findall(r"\{kind: \"(?:ntfy|slack)\"[^}]*\}", hint)
    assert len(options) == 2
    for k, opt in enumerate(options):
        edited = lines[:]
        edited[p] = "page: " + opt
        path = tmp_path / f"page{k}.yaml"
        path.write_text("\n".join(edited), encoding="utf-8", newline="\n")
        assert load(path).page.kind in ("ntfy", "slack")


@pytest.mark.parametrize("name", sorted(HF.SCENARIOS))
def test_every_switch_on_line_of_a_host_draft_on_at_once_loads(tmp_path, name):
    """The owner may do all of it: a header written once, so no key is there twice."""
    lines = HF.build(name).split("\n")
    at = [i for i, ln in enumerate(lines) if MARK.match(ln) and not ln[1:].strip().startswith(EXAMPLES)]
    assert at
    path = tmp_path / "all_on.yaml"
    path.write_text(switch_on(lines, at), encoding="utf-8", newline="\n")
    load(path)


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
