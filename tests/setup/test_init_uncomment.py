"""Every commented line `init` writes for the owner to switch on must give a file the real loader accepts when the
owner does what its words say: delete the first character of the line, the `#` (front-door fix run 2, MED-3 and LOW-6).
One test for both writers: the Docker draft (`init_docker.py`) and the systemd host draft (`init_host.py`, which builds its
switch-on lines with the same `init_docker.off()` and the same words; init-host fix run 2).

The test cannot go stale (init-host fix run 3, MED-A):
- it finds the switch-on lines by what they are: a key line behind a `#`, where "a key" is any key the setup file's own
  schema knows (taken from the models, not from a list here), or a line that starts `#` with no single space after it;
- the one style applies to every such line: a key line behind `# ` (hash and space) fails;
- the old instruction cannot come back under another name: any line of any built file or printed summary that says
  "remove the #", "remove the first #" or "uncomment" fails;
- it applies the words literally to each block, one case per block, and loads the result.
A new switch-on line is found without being added to a list; one that does not load fails here. The last tests plant the
reviewer's known-bad lines into both writers and require this file's checks to go red."""
from __future__ import annotations

import re
import typing

import pytest

from clockbot.profile import load
from clockbot.profile import schema as S
from clockbot.setup import init_docker as ID
from clockbot.setup import init_host as IH
from tests.setup import test_init_disks as DK
from tests.setup import test_init_docker as D
from tests.setup import test_init_front_door as F
from tests.setup import test_init_host_fix1 as HF
from tests.setup import test_init_host_front as HFR

SITE = "https://www.example.com/"


# ---- the finder, built from the schema --------------------------------------------------------------------
def schema_keys() -> set:
    """Every key the loader accepts: the fields of the top level, a service, a reading, an action, the page, prometheus and
    every alert source. `front_door` is the one reading id init itself writes."""
    sources = typing.get_args(typing.get_args(S.AlertSource)[0])
    models = [S.Profile, S.Service, S.Reading, S.Action, S.Page, S.Prometheus, *sources]
    return {f.alias or name for m in models for name, f in m.model_fields.items()} | {"front_door"}


KEYS = schema_keys()
# a key line behind a #, in any style: `    # start_s:` (a `# ` and a word), `#    health:` (the one style), a list entry
# `- {`, a flow mapping `{`, or a quoted id `"restart_web": {`
KEYLINE = re.compile(r"^\s*#\s*(?:(?:" + "|".join(sorted(KEYS, key=len, reverse=True)) + r"):|(?:- )?\{|\"[\w.-]+\":\s*\{)")
# the one style: a # at the start of the line and no single space after it (a note is `# ` and a word)
MARK = re.compile(r"^#(?! \S)(?!\s*$)")
# the old instruction, under any name
BANNED = re.compile(r"remove the (first )?#|uncomment|remove the `#", re.I)
# lines that stand alone: switching on only that one (and, for an impact entry, the file's `#impact:` line) must load too
ALONE = re.compile(r"^#\s*(health:|stateless:|logs:|- \{id:|- \{reading: \"(<service>|disk\.)|page:)")
PAGE = re.compile(r"^#page:")


def candidates(lines: list) -> list:
    return [i for i, ln in enumerate(lines) if KEYLINE.match(ln) or MARK.match(ln)]


def blocks(idx: list) -> list:
    out: list = []
    for i in idx:
        if out and out[-1][-1] == i - 1:
            out[-1].append(i)
        else:
            out.append([i])
    return out


def first_service(lines: list) -> str:
    return next(m.group(1) for ln in lines if (m := re.match(r'^  "([^"]+)":$', ln)))


def with_a_health_url(lines: list, sid: str) -> list:
    """The note says `once a service has a health URL`: give the service one (what the owner writes) if it has none."""
    at = lines.index(f'  "{sid}":')
    end = next((j for j in range(at + 1, len(lines)) if lines[j] and not lines[j].startswith("    ")
                and not lines[j].lstrip().startswith("#")), len(lines))
    if any(ln.startswith("    health:") for ln in lines[at:end]):
        return lines
    plat = next(j for j in range(at + 1, end) if lines[j].startswith("    platform:"))
    return lines[:plat + 1] + ['    health: "http://127.0.0.1:8080/"'] + lines[plat + 1:]


def switch_on(lines: list, at: list) -> str:
    """What the owner does, word for word: delete the first `#` of each named line, nothing else; where a note says so,
    delete the file's own page line first and the file's one `#impact:` line too; write the service's name where it says
    <service> (once it has a health URL) and the public URL where it says https://<your site>/."""
    new = list(lines)
    for i in at:
        ln = new[i]
        new[i] = ln[:ln.index("#")] + ln[ln.index("#") + 1:]
    if any(PAGE.match(lines[i]) for i in at):                            # "delete the page line below"
        new = [ln for j, ln in enumerate(new) if j in at or not ln.startswith("page:")]
    entry = any(re.match(r"^#  - \{reading", lines[i]) for i in at)
    if entry and "#impact:" in lines and lines.index("#impact:") not in at:
        new[lines.index("#impact:")] = "impact:"                          # "and of the `impact:` line above"
    if any("<service>" in new[i] for i in at):
        sid = first_service(new)
        new = with_a_health_url(new, sid)
        new = [ln.replace("<service>", sid) for ln in new]
    return "\n".join(new).replace("https://<your site>/", SITE)


# ---- every init output and printed summary the other tests build ----------------------------------------------
LOGS_OK = D.Fetch({"http://127.0.0.1:8080/": 200})
WITH_LOGS = [DK.bind("/srv/demo/logs", "/app/logs")]


def host_draft(name: str):
    kw, answers, euid = HF.SCENARIOS[name]
    h = HF.FakeHost(**kw)
    d = HF.H.discover_host(h, HF.TD.Fetch(h.answers if answers is None else answers), h.read_file, euid=euid)
    return HF.H.render(d), HF.H.summary(d, "clockbot.yaml", "Wrote clockbot.yaml.")


def builders() -> dict:
    """name -> function(tmp_path) -> (text, printed lines)."""
    def two(r):
        return r[1], r[2]
    b = {
        "web+db, health on web": lambda t: two(F.run(t, F.web_db(), F.WEB_OK, (), name="web_db.yaml")),
        "web+db, no health url": lambda t: two(F.run(t, F.web_db(), D.Fetch(), (), name="web_db_nh.yaml")),
        "one service": lambda t: two(F.run(t, F.one_web(), D.Fetch({"http://127.0.0.1:18080/": 200}), (), name="one.yaml")),
        "one service, no health url": lambda t: two(F.run(t, F.one_web(), D.Fetch(), (), name="one_nh.yaml")),
        "monitored fixture": lambda t: two(D.monitored(t, out_name="mon.yaml")),
        "notes fixture": lambda t: two(D.run_init(t, D.load_fixture("notes"), D.NOTES_HEALTH, out_name="notes.yaml")),
        "web+db, host install": lambda t: two(F.run(t, F.web_db(), F.WEB_OK, (), install="host", name="host_db.yaml")),
        "host skeleton": lambda t: two(F.run(t, [], None, (), F.AskFront(), "host", name="skel.yaml")),
        "log folder": lambda t: two(D.run_init(t, DK.app(WITH_LOGS), LOGS_OK, out_name="logs.yaml")),
        "log folder, no health url": lambda t: two(D.run_init(t, DK.app(WITH_LOGS), D.Fetch(), out_name="logs_nh.yaml")),
        "log folder, host install": lambda t: two(D.run_init(t, DK.app(WITH_LOGS), LOGS_OK, args=["--install", "host"],
                                                             out_name="logs_host.yaml")),
        "host draft: --front-door given": lambda t: two(HFR.run_host(t, ["--unit", "notes-web.service", "--front-door", SITE],
                                                                     name="host_front.yaml")),
        "host draft: no flag, whole host": lambda t: two(HFR.run_host(t, [], name="host_whole.yaml")),
    }
    for name in sorted(HF.SCENARIOS):          # the host writer: the fixture host, the live-shaped one, a unit with LogsDirectory,
        b["host draft: " + name] = (lambda n: lambda t: host_draft(n))(name)      # a packaged datastore, the not-root and no-health shapes
    return b


def built(tmp_path, only=None) -> dict:
    out = {}
    for name, make in builders().items():
        if only is None or name in only:
            text, said = make(tmp_path)
            assert text, name
            out[name] = (text, list(said))
    return out


def shapes(tmp_path) -> dict:
    return {name: text for name, (text, _said) in built(tmp_path).items()}


# ---- the checks, as functions, so the plants at the end can require each to go red --------------------------------
def style_failures(got: dict) -> list:
    """The old wording anywhere in a built file or a printed summary; a key line behind a note-style #."""
    bad = []
    for shape, (text, said) in got.items():
        for ln in text.split("\n") + [s for line in said for s in str(line).split("\n")]:
            if BANNED.search(ln):
                bad.append(f"{shape}: {ln[:90]!r} has the old instruction")
        for ln in text.split("\n"):
            if KEYLINE.match(ln) and not MARK.match(ln):
                bad.append(f"{shape}: {ln[:90]!r} is a key line behind a note-style #")
    return bad


def cases(got: dict) -> list:
    """-> [(shape, the lines it switches on, the lines of the file)] for every block, each stand-alone line of a block, and
    each page option alone (both on is the loader's duplicate-key refusal, tested below)."""
    out = []
    for shape, (text, _said) in got.items():
        lines = text.split("\n")
        for blk in blocks(candidates(lines)):
            if not (len(blk) > 1 and sum(bool(PAGE.match(lines[i])) for i in blk) > 1):
                out.append((shape, blk, lines))
            if len(blk) > 1:
                out += [(shape, [i], lines) for i in blk if ALONE.match(lines[i])]
    return out


def load_failures(tmp_path, got: dict) -> list:
    failures: list = []
    for n, (shape, at, lines) in enumerate(cases(got)):
        p0 = tmp_path / f"orig_{n}.yaml"
        p0.write_text("\n".join(lines), encoding="utf-8", newline="\n")
        p1 = tmp_path / f"edited_{n}.yaml"
        p1.write_text(switch_on(lines, at), encoding="utf-8", newline="\n")
        what = " | ".join(lines[i][:60] for i in at)
        try:
            before = load(p0)
            after = load(p1)
        except Exception as exc:                                       # the loader's own refusal, with its line
            failures.append(f"{shape}: {what!r} -> {exc}")
            continue
        if before == after:
            failures.append(f"{shape}: {what!r} loads but changes nothing")
    return failures


def instruction_failures(got: dict) -> list:
    """Each block says `first character` (and so `the #`) on one of its own lines or the comment lines just above it, and a
    block of impact entries under a commented `#impact:` says that line must be switched on too."""
    bad = []
    for shape, at, lines in cases(got):
        near = [lines[i] for i in at]
        j = next(b for b in blocks(candidates(lines)) if at[0] in b)[0] - 1        # the comment lines above its block
        while j >= 0 and lines[j].lstrip().startswith("# "):
            near.append(lines[j])
            j -= 1
        text = "\n".join(near)
        if not ("first character" in text and "(the #" in text):
            bad.append(f"{shape}: {lines[at[0]][:90]!r} has no instruction")
        if re.match(r"^#  - \{reading: (front_door|\"disk\.)", lines[at[0]]) and "#impact:" in lines \
                and lines.index("#impact:") not in at and "`impact:` line above" not in text:
            bad.append(f"{shape}: {lines[at[0]][:90]!r} sits under a commented #impact: and does not say so")
    return bad


def everything(tmp_path, only=None) -> list:
    got = built(tmp_path, only)
    return style_failures(got) + load_failures(tmp_path, got) + instruction_failures(got)


# ---- the tests ---------------------------------------------------------------------------------------------------
def test_the_finders_keys_come_from_the_schema_and_cover_what_the_old_list_missed():
    assert {"health", "stateless", "logs", "start_s", "depends_on", "prometheus", "page", "impact", "readings",
            "resolve_after_s", "url", "front_door"} <= KEYS and len(KEYS) > 60
    for planted in ('    # start_s: 300   # <- x', '    # depends_on: []', '# prometheus: {url: "http://web:9090"}',
                    '#page: {kind: "ntfy", url_env: "NTFY_URL"}', '#  - {reading: "web.up", op: "==", value: 1}',
                    '#  "compress_web": {verb: "compress_logs"}', '    # stateless: true', '#impact:', '#readings:'):
        assert KEYLINE.match(planted), planted
    for note in ("# found: image web:1", "# Front door: nothing here watches the address", "  # You write the description."):
        assert not KEYLINE.match(note), note


def test_every_switch_on_line_init_writes_loads_when_its_first_character_is_deleted(tmp_path):
    got = built(tmp_path)
    failures = load_failures(tmp_path, got)
    assert cases(got) and not failures, "\n".join(failures)


def kind_of(block_text: str) -> str:
    first = block_text.split("\n")[0].lstrip("# ").strip()
    if "front_door" in block_text:
        return "front-door block"
    if first.startswith("impact:") and "<service>" in block_text:
        return "impact list"
    if '"disk.' in block_text or "compress_logs" in block_text:
        return "log folder"
    if first.startswith("page:"):
        return "page option"
    if first.startswith("- {id:"):
        return "alert source " + re.search(r'id: "(\w+)"', first).group(1)
    return first.split(":")[0]


def test_the_cases_reach_every_block_init_writes(tmp_path):
    """The finder is not blind: each kind of block shows up in the shapes of both writers, so the test above is not empty."""
    kinds: dict = {}
    for shape, at, lines in cases(built(tmp_path)):
        kinds.setdefault(kind_of("\n".join(lines[i] for i in at)), set()).add(shape)
    assert {"health", "stateless", "logs", "alert source am", "alert source grafana", "alert source kuma",
            "front-door block", "log folder", "impact list", "page option"} <= set(kinds), sorted(kinds)
    assert "web+db, health on web" in kinds["health"] and "host skeleton" in kinds["health"]
    assert "monitored fixture" in kinds["alert source am"] and "host skeleton" in kinds["stateless"]
    for kind in ("health", "stateless", "alert source am", "alert source grafana", "alert source kuma", "log folder",
                 "impact list", "page option", "front-door block"):
        assert any(sh.startswith("host draft") for sh in kinds[kind]), f"the host writer never writes a {kind} line"
        assert any(not sh.startswith("host draft") for sh in kinds[kind]), f"the Docker writer never writes a {kind} line"
    assert any(sh.startswith("host draft: live-shaped") for sh in kinds["log folder"])       # a unit with LogsDirectory
    assert "host draft: db-only-no-impact-no-actions" in kinds["health"]                    # a packaged datastore
    assert "log folder" in kinds and "log folder, no health url" in kinds["log folder"]      # Docker: a bind-mounted log folder


def test_there_is_one_style_no_key_line_is_commented_behind_a_note_style_hash_and_the_old_words_are_gone(tmp_path):
    """`    # health: ...` (a `# ` and a word) is what a stranger cannot switch on by deleting the `#`; "remove the #" and
    "uncomment" are the old instruction. Both fail, in every built file and every printed summary."""
    failures = style_failures(built(tmp_path))
    assert not failures, "\n".join(failures)


def test_every_switch_on_block_carries_the_one_instruction_in_the_one_wording(tmp_path):
    failures = instruction_failures(built(tmp_path))
    assert not failures, "\n".join(failures)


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


# ---- LOW-B: the page options load as worded ----------------------------------------------------------------------
PAGE_SHAPES = ["notes fixture", "web+db, health on web", "host skeleton", "log folder, host install",
               *["host draft: " + n for n in sorted(HF.SCENARIOS)]]


@pytest.mark.parametrize("kind", ["ntfy", "slack", "webhook"])      # train9b: main's webhook option is a third line
def test_each_page_option_switched_on_alone_by_the_words_of_its_note_loads_with_its_kind(tmp_path, kind):
    got = built(tmp_path, set(PAGE_SHAPES) - {"host skeleton"})
    for shape, (text, _said) in got.items():
        lines = text.split("\n")
        at = [i for i, ln in enumerate(lines) if PAGE.match(ln) and f'kind: "{kind}"' in ln]
        assert len(at) == 1, shape
        assert any("delete the page line below, then the first character (the #) of one of these three lines" in ln
                   for ln in lines[:at[0]]), shape
        assert sum(ln.startswith("page:") for ln in lines) == 1, shape
        path = tmp_path / f"page_{kind}.yaml"
        path.write_text(switch_on(lines, at), encoding="utf-8", newline="\n")
        assert load(path).page.kind == kind, shape


def test_both_page_options_on_is_the_loaders_duplicate_key_refusal(tmp_path):
    got = built(tmp_path, {"notes fixture", "host draft: fixture-full"})
    for shape, (text, _said) in got.items():
        lines = text.split("\n")
        at = [i for i, ln in enumerate(lines) if PAGE.match(ln)]
        assert len(at) == 3, shape                 # ntfy, Slack, webhook (train9b)
        path = tmp_path / "both.yaml"
        path.write_text(switch_on(lines, at), encoding="utf-8", newline="\n")
        with pytest.raises(Exception, match="duplicate key `page`"):
            load(path)


# ---- LOW-C: one `impact:` key whatever the owner switches on ----------------------------------------------------
IMPACT_SHAPES = ["web+db, no health url", "one service, no health url", "host skeleton", "log folder, no health url",
                 "host draft: fixture-no-health", "host draft: fixture-not-root",
                 "host draft: db-only-no-impact-no-actions", "host draft: live-shaped-no-health"]


def impact_lines(lines: list) -> list:
    return [i for i, ln in enumerate(lines) if ln.rstrip().startswith(("impact:", "#impact:"))]


def test_a_file_with_no_health_url_has_one_commented_impact_line_and_every_entry_goes_under_it(tmp_path):
    got = built(tmp_path, set(IMPACT_SHAPES))
    for shape, (text, _said) in got.items():
        lines = text.split("\n")
        assert [lines[i] for i in impact_lines(lines)] == ["#impact:"], shape
        h = lines.index("#impact:")
        assert lines[h + 1] == '#  - {reading: "<service>.up", op: "==", value: 1}', shape
        note = " ".join(ln[1:].strip() for ln in lines[h - 2:h])
        assert ("nce a service has a health URL: write its name where it says <service>, then delete the first character "
                "(the #) of these two lines") in note, (shape, note)


def test_every_commented_impact_block_loads_alone_and_all_together_with_and_without_a_health_url(tmp_path):
    """Each block of a file with no impact list, switched on alone with the `#impact:` line its words name; then all of
    them at once; once with the service's health URL written (the example needs one) and once as the file stands."""
    got = built(tmp_path, set(IMPACT_SHAPES))
    seen = 0
    for shape, (text, _said) in got.items():
        lines = text.split("\n")
        h = lines.index("#impact:")
        entries = [i for i, ln in enumerate(lines) if re.match(r"^#  - \{reading", ln)]
        assert entries, shape
        every = [i for i in candidates(lines) if not PAGE.match(lines[i])]
        # (1) each entry alone, with its header; the front door's and the disk lines need their other lines (the block)
        for e in entries:
            if "front_door" in lines[e]:
                block = next(b for b in blocks(candidates(lines)) if e in b)
                at = [h, *block]
            else:
                at = [h, e]
            path = tmp_path / f"alone_{seen}.yaml"
            seen += 1
            path.write_text(switch_on(lines, at), encoding="utf-8", newline="\n")
            load(path)                                                  # raises with the loader's own line
        # (2) everything at once, the example too, with a health URL for the service
        path = tmp_path / f"all_{seen}.yaml"
        seen += 1
        path.write_text(switch_on(lines, every), encoding="utf-8", newline="\n")
        prof = load(path)
        assert [c.reading for c in prof.impact].count("front_door") == 1, shape
        assert any(c.reading.endswith(".up") for c in prof.impact), shape
        # (3) without the health URL: everything but the example loads as the file stands
        no_example = [i for i in every if "<service>" not in lines[i]]
        path = tmp_path / f"all_noex_{seen}.yaml"
        seen += 1
        path.write_text(switch_on(lines, no_example), encoding="utf-8", newline="\n")
        prof = load(path)
        assert not any(c.reading.endswith(".up") for c in prof.impact), shape
        # (4) the example on while the service still has no health URL is the loader's own words, not a broken file
        path = tmp_path / f"example_nohealth_{seen}.yaml"
        seen += 1
        new = list(lines)
        sid = first_service(lines)
        new[h], new[h + 1] = lines[h][1:], lines[h + 1][1:].replace("<service>", sid)
        path.write_text("\n".join(new), encoding="utf-8", newline="\n")
        if not any(ln.startswith("    health:") for ln in lines):
            with pytest.raises(Exception, match="has no health"):
                load(path)
    assert seen >= 4 * len(IMPACT_SHAPES)


def test_every_switch_on_line_of_every_draft_on_at_once_loads(tmp_path):
    """The owner may do all of it (one page option, the example with a name and a health URL): a header written once, so
    no key is there twice."""
    for shape, (text, _said) in built(tmp_path).items():
        lines = text.split("\n")
        pages = [i for i in candidates(lines) if PAGE.match(lines[i])]
        at = [i for i in candidates(lines) if not PAGE.match(lines[i])] + pages[:1]
        assert at, shape
        path = tmp_path / "all_on.yaml"
        path.write_text(switch_on(lines, at), encoding="utf-8", newline="\n")
        try:
            load(path)
        except Exception as exc:
            raise AssertionError(f"{shape}: {exc}") from exc


def test_every_all_on_draft_with_log_folders_has_no_impact_warnings(tmp_path):
    """Switching on every line (including log-folder disk lines) of a 2+-service Docker or systemd draft gives no
    app-wide `for_s` warning from `check`."""
    from clockbot.setup.check import impact_warnings
    for shape, (text, _said) in built(tmp_path).items():
        lines = text.split("\n")
        pages = [i for i in candidates(lines) if PAGE.match(lines[i])]
        at = [i for i in candidates(lines) if not PAGE.match(lines[i])] + pages[:1]
        path = tmp_path / "all_on_warn.yaml"
        path.write_text(switch_on(lines, at), encoding="utf-8", newline="\n")
        prof = load(path)
        assert impact_warnings(prof) == [], shape


# ---- LOW-6: the summary names how many lines to switch on, the same number as the block -----------------
def front_note_count(text: str) -> int:
    return int(re.search(r"each of the (\d+) lines directly below this one", text).group(1))


@pytest.mark.parametrize("withhealth,n", [(True, 3), (False, 3)])      # the `impact:` line is above the block, not in it
def test_the_docker_summary_names_the_number_of_lines_the_block_has(tmp_path, withhealth, n):
    fetch = F.WEB_OK if withhealth else D.Fetch()
    _c, text, said, _ = F.run(tmp_path, F.web_db(), fetch, ())
    assert front_note_count(text) == n
    line = next(s for s in said if s.lstrip()[:2].rstrip(".").isdigit() and "readings.front_door" in s)
    assert f"{n} lines" in line and "first character (the #)" in line, line
    assert ("`impact:` line above" in line) == (not withhealth), line


def test_the_host_skeleton_summary_names_the_number_of_lines_the_block_has(tmp_path):
    _c, text, said, _ = F.run(tmp_path, [], None, (), F.AskFront(), "host")
    n = front_note_count(text)
    assert n == 3
    line = next(s for s in said if "readings.front_door" in s)
    assert f"{n} lines" in line and "first character (the #)" in line, line


# ---- MED-A (d): the reviewer's plants, in both writers: the checks above must go red ---------------------------------
P1 = '    # start_s: 300   # <- if it boots slowly, remove the first #'
P2 = '    # logs: "docker"   # <- remove the first #'
P3 = '#   depends_on: []'
P4 = '    # uncomment the next line to make it wait for the database\n    # depends_on: []'
P5 = '# prometheus: {url: "http://web:9090"}   # <- remove the first #'
PLANTS = {"P1": P1, "P2": P2, "P3": P3, "P4": P4, "P5": P5}
DOCKER_ONLY = {"web+db, health on web", "monitored fixture", "log folder"}
HOST_ONLY = {"host draft: fixture-full", "host draft: live-shaped", "host draft: --front-door given"}


def planted(render, after: str, plant: str):
    """`render` with the plant written into its output: a service line (after `logs:`), or above `alerts:` for P5."""
    def wrapped(*a, **kw):
        text = render(*a, **kw)
        if plant is P5:
            return text.replace("\nalerts:\n", "\n" + plant + "\nalerts:\n", 1)
        return text.replace(after + "\n", after + "\n" + plant + "\n", 1)
    return wrapped


def red_with_the_plant(tmp_path, monkeypatch, module, after, name, only):
    monkeypatch.setattr(module, "render", planted(module.render, after, PLANTS[name]))
    got = everything(tmp_path, only)
    first = PLANTS[name].split("\n")[-1].strip()[:30]
    assert [f for f in got if first in f], (name, got[:3])


@pytest.mark.parametrize("name", sorted(PLANTS))
def test_a_planted_old_style_line_turns_the_checks_red_in_the_docker_draft(tmp_path, monkeypatch, name):
    red_with_the_plant(tmp_path, monkeypatch, ID, '    logs: "docker"', name, DOCKER_ONLY)


@pytest.mark.parametrize("name", sorted(PLANTS))
def test_a_planted_old_style_line_turns_the_checks_red_in_the_systemd_draft(tmp_path, monkeypatch, name):
    red_with_the_plant(tmp_path, monkeypatch, IH, '    logs: "systemd"', name, HOST_ONLY)
