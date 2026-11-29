"""Fix run 1 of round 7 (review of a04d0de): allow in a `sandbox/` folder, no-mode block actions, the fallback file
named, the `cp` step, and APP_NETWORK printed once."""
from __future__ import annotations

from pathlib import Path

from clockbot.profile import load
from clockbot.setup import allow as A

REPO = Path(__file__).resolve().parents[2]


class Said:
    def __init__(self):
        self.lines: list = []

    def __call__(self, line):
        self.lines.append(line)

    @property
    def text(self) -> str:
        return "\n".join(self.lines)


# ---- MED-1: the loader's sandbox rule looks at the folder name of the file ---------------------------------
def test_med1_allow_works_on_a_copy_of_the_sandbox_file_in_a_folder_named_sandbox(tmp_path):
    folder = tmp_path / "somewhere" / "sandbox"
    folder.mkdir(parents=True)
    p = folder / "clockbot.yaml"
    p.write_bytes((REPO / "sandbox" / "clockbot.yaml").read_bytes())
    old = load(p)                                              # check says OK on it: the loader accepts it here
    aid = next(k for k, a in old.actions.items() if a.mode == "watch")
    said = Said()
    code = A.main([aid, "ask", "--yes", "--file", str(p)], say=said, ask=lambda q: "y")
    assert code == 0, said.text
    assert load(p).actions[aid].mode == "ask"
    assert "does not load" not in said.text


def test_med1_a_relative_file_name_in_the_sandbox_folder_works_too(tmp_path, monkeypatch):
    folder = tmp_path / "sandbox"
    folder.mkdir()
    (folder / "clockbot.yaml").write_bytes((REPO / "sandbox" / "clockbot.yaml").read_bytes())
    monkeypatch.chdir(folder)
    aid = next(k for k, a in load("clockbot.yaml").actions.items() if a.mode == "watch")
    said = Said()
    assert A.main([aid, "ask", "--yes", "--file", "clockbot.yaml"], say=said) == 0, said.text


def test_med1_a_demo_file_outside_a_sandbox_folder_is_still_refused(tmp_path):
    p = tmp_path / "clockbot.yaml"
    p.write_bytes((REPO / "sandbox" / "clockbot.yaml").read_bytes())
    said = Said()
    assert A.main(["flag_log_level_debug", "ask", "--yes", "--file", str(p)], say=said) == 1
    assert "only allowed in a file under sandbox/" in said.text


# ---- LOW-1: an action with no `mode:` line whose last value is a block list, a mapping or a flow list ---------
import pytest

FIXTURE = REPO / "tests" / "setup" / "fixtures" / "allow_app.yaml"


def with_actions(actions: str, tail: str = 'page: {kind: "file", path: "/data/pages-sent.jsonl"}\n') -> str:
    text = FIXTURE.read_text(encoding="utf-8")
    return text[:text.index("actions:")] + "actions:\n" + actions + tail


def run_allow(tmp_path, text, aid="restart_web", mode="ask", ask=lambda q: "y"):
    p = tmp_path / "clockbot.yaml"
    p.write_text(text, encoding="utf-8")
    said = Said()
    code = A.main([aid, mode, "--file", str(p)], say=said, ask=ask)
    return code, said.text, p


def block_of(text: str, aid: str) -> list:
    lines = text.splitlines()
    start = next(i for i, ln in enumerate(lines) if ln.startswith(f"  {aid}:"))
    end = next((i for i in range(start + 1, len(lines)) if lines[i] and not lines[i].startswith("   ")), len(lines))
    return lines[start:end]


CASE_A = ("  restart_web:\n    verb: restart\n    targets:\n      - web\n"
          "  restart_db:\n    verb: restart\n    targets:\n      - db\n")
CASE_B = ("  restart_web:\n    verb: restart\n    targets: [web]\n    when:\n"
          "      - {reading: web.up, op: \"==\", value: 0}\n"
          "  restart_api: {verb: restart, targets: [api]}\n")
CASE_C = "  restart_web:\n    verb: restart\n    targets:\n      - web\n# a comment at the top level\n"
CASE_D = "  restart_web: {verb: restart,\n    targets: [web]  # note\n  }\n"
CASE_E = "  restart_web:\n    verb: restart\n    targets: [web,\n      ]\n  restart_api: {verb: restart, targets: [api]}\n"


def test_low1_a_block_list_as_the_last_value_gets_the_mode_inside_its_own_action(tmp_path):
    code, out, p = run_allow(tmp_path, with_actions(CASE_A))
    assert code == 0, out
    text = p.read_text(encoding="utf-8")
    assert block_of(text, "restart_web")[-1] == "    mode: ask"
    assert not [ln for ln in block_of(text, "restart_db") if "mode" in ln]
    prof = load(p)
    assert prof.actions["restart_web"].mode == "ask" and prof.actions["restart_db"].mode == "watch"


def test_low1_a_when_list_followed_by_a_flow_action(tmp_path):
    code, out, p = run_allow(tmp_path, with_actions(CASE_B))
    assert code == 0, out
    text = p.read_text(encoding="utf-8")
    assert block_of(text, "restart_web")[-1] == "    mode: ask"
    assert "  restart_api: {verb: restart, targets: [api]}" in text
    assert load(p).actions["restart_web"].mode == "ask" and load(p).actions["restart_api"].mode == "watch"


def test_low1_a_list_before_a_top_level_comment_keeps_the_comment_after_the_action(tmp_path):
    code, out, p = run_allow(tmp_path, with_actions(CASE_C))
    assert code == 0, out
    lines = p.read_text(encoding="utf-8").splitlines()
    i = lines.index("# a comment at the top level")
    assert lines[i - 2:i] == ["      - web", "    mode: ask"], lines[i - 3:i + 1]
    assert load(p).actions["restart_web"].mode == "ask"


def test_low1_a_flow_mapping_with_a_comment_before_the_closing_brace(tmp_path):
    code, out, p = run_allow(tmp_path, with_actions(CASE_D))
    assert code == 0, out
    text = p.read_text(encoding="utf-8")
    assert "targets: [web], mode: ask  # note" in text
    assert load(p).actions["restart_web"].mode == "ask"


def test_low1_a_flow_list_that_closes_on_its_own_line(tmp_path):
    code, out, p = run_allow(tmp_path, with_actions(CASE_E))
    assert code == 0, out
    assert load(p).actions["restart_web"].mode == "ask" and load(p).actions["restart_api"].mode == "watch"


@pytest.mark.parametrize("case", [CASE_A, CASE_B, CASE_C, CASE_D, CASE_E], ids="ABCDE")
def test_low1_the_edit_is_one_insertion_and_nothing_else_changes(tmp_path, case):
    text = with_actions(case)
    code, out, p = run_allow(tmp_path, text)
    assert code == 0, out
    after = p.read_text(encoding="utf-8")
    n = 0
    while text[n] == after[n]:
        n += 1
    m = 0
    while m < len(text) - n and text[-1 - m] == after[-1 - m]:
        m += 1
    assert text[n:len(text) - m] == "", "something was removed or changed, not only added"
    assert len(after) - len(text) <= len("    mode: ask\n")


def test_low1_text_that_breaks_as_yaml_is_never_blamed_on_the_loader(tmp_path, monkeypatch):
    broken = A.Edit("actions: [\n  :::\n", "", "    mode: ask\n")
    monkeypatch.setattr(A, "edit_mode", lambda text, aid, mode: broken)
    code, out, p = run_allow(tmp_path, with_actions(CASE_A))
    assert code == 2 and "allow cannot add a mode: line to restart_web safely; add `mode: ask` by hand" in out
    assert "loader refuses" not in out and "bug in allow" not in out
    assert p.read_text(encoding="utf-8") == with_actions(CASE_A)


def test_low1_a_misplaced_line_is_reported_as_cannot_add_not_as_a_bug(tmp_path, monkeypatch):
    # an edit that loads but sets another action's mode: the compare stops it, and the words are the same
    text = with_actions(CASE_A)
    wrong = text.replace("  restart_db:\n", "  restart_db:\n    mode: ask\n")
    monkeypatch.setattr(A, "edit_mode", lambda t, aid, mode: A.Edit(wrong, "", "    mode: ask\n"))
    code, out, p = run_allow(tmp_path, text)
    assert code == 2 and "allow cannot add a mode: line to restart_web safely; add `mode: ask` by hand" in out
    assert "bug in allow" not in out and p.read_text(encoding="utf-8") == text


# ---- LOW-2: a run that took the deploy/docker/clockbot.yaml fallback says so first -----------------------------------
from clockbot.setup import check as C

NOTE = "(no ./clockbot.yaml here: using deploy/docker/clockbot.yaml)"


def docker_only(tmp_path, monkeypatch, text=None):
    folder = tmp_path / "deploy" / "docker"
    folder.mkdir(parents=True)
    (folder / "clockbot.yaml").write_text(text or FIXTURE.read_text(encoding="utf-8"), encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    return folder / "clockbot.yaml"


def test_low2_check_names_the_fallback_file_first_on_success_and_on_failure(tmp_path, monkeypatch):
    p = docker_only(tmp_path, monkeypatch)
    out: list = []
    assert C.main([], say=out.append) == 0 and out[0] == NOTE
    p.write_text(p.read_text(encoding="utf-8").replace("targets: [db]", "targets: [nope]", 1), encoding="utf-8")
    out = []
    assert C.main([], say=out.append) == 1
    assert out[0] == NOTE and "is not a declared service" in "\n".join(out[1:])


def test_low2_allow_names_the_fallback_file_first_on_every_path(tmp_path, monkeypatch):
    p = docker_only(tmp_path, monkeypatch)
    for argv, code in ((["restart_db", "auto", "--yes"], 1),            # the loader refuses (db is not stateless)
                       (["restart_nothing", "ask", "--yes"], 2),         # unknown action
                       (["restart_web", "watch"], 0),                    # nothing to change
                       (["restart_web", "ask", "--yes"], 0)):            # written
        said = Said()
        assert A.main(argv, say=said) == code, (argv, said.text)
        assert said.lines[0] == NOTE, (argv, said.lines[:2])
    assert load(p).actions["restart_web"].mode == "ask"


def test_low2_a_usage_error_before_any_file_is_chosen_prints_no_note(tmp_path, monkeypatch):
    docker_only(tmp_path, monkeypatch)
    said = Said()
    assert A.main(["restart_web", "manual"], say=said) == 2 and NOTE not in said.text


def test_low2_no_note_when_a_file_is_named_or_the_root_file_exists(tmp_path, monkeypatch):
    p = docker_only(tmp_path, monkeypatch)
    said = Said()
    assert A.main(["restart_web", "ask", "--yes", "--file", str(p)], say=said) == 0 and NOTE not in said.text
    out: list = []
    assert C.main([str(p)], say=out.append) == 0 and NOTE not in "\n".join(out)
    (tmp_path / "clockbot.yaml").write_bytes(p.read_bytes())
    out = []
    assert C.main([], say=out.append) == 0 and NOTE not in "\n".join(out)
    said = Said()
    assert A.main(["restart_web", "watch", "--yes"], say=said) == 0 and NOTE not in said.text


# ---- fix run 2, LOW-R1: a no-mode action whose last value is (or holds) a YAML alias --------------------------------
def same_bytes(tmp_path, text):
    """What `text` is on disk when written the way run_allow writes it (so the compare holds on every platform)."""
    ref = tmp_path / "reference.yaml"
    ref.write_text(text, encoding="utf-8")
    return ref.read_bytes()


ALIAS_SENTENCE = "the place for a new `mode:` line is not in this action's own text; add `mode: ask` by hand"

ALIAS_FLOW = ("  restart_web: {verb: restart, targets: &t [web], mode: watch}\n"
              "  restart_web2: {verb: restart, targets: *t}\n")
ALIAS_FLOW_NO_MODE = ("  restart_web: {verb: restart, targets: &t [web]}\n"
                      "  restart_web2: {verb: restart, targets: *t}\n")
ALIAS_BLOCK = ("  restart_web:\n    verb: restart\n    targets: &t [web]\n    mode: watch\n"
               "  restart_web2:\n    verb: restart\n    targets: *t\n")
ALIAS_WHEN = ("  restart_web:\n    verb: restart\n    targets: [web]\n    mode: watch\n    when: &w\n"
              "      - {reading: web.up, op: \"==\", value: 0}\n"
              "  restart_web2:\n    verb: restart\n    targets: [web]\n    when: *w\n")


@pytest.mark.parametrize("case,aid", [(ALIAS_FLOW, "restart_web2"), (ALIAS_FLOW_NO_MODE, "restart_web2"),
                                      (ALIAS_BLOCK, "restart_web2"), (ALIAS_WHEN, "restart_web2")],
                         ids=["flow", "flow-no-mode-on-the-anchor", "block", "alias-inside-a-when-list"])
def test_lowr1_an_alias_as_the_last_value_is_refused_by_name_and_nothing_changes(tmp_path, case, aid):
    text = with_actions(case)
    code, out, p = run_allow(tmp_path, text, aid=aid)
    assert code == 2, out
    assert f"the last value of `{aid}` is a YAML alias (*name), so " + ALIAS_SENTENCE in out, out
    assert "loader refuses" not in out and "allow cannot add" not in out
    assert p.read_bytes() == same_bytes(tmp_path, text)                         # 0 bytes changed


def test_lowr1_the_action_that_owns_no_alias_in_the_same_file_still_works(tmp_path):
    text = with_actions("  restart_web: {verb: restart, targets: [web]}\n  restart_api: {verb: restart, targets: [api]}\n")
    code, out, p = run_allow(tmp_path, text, aid="restart_api")
    assert code == 0 and load(p).actions["restart_api"].mode == "ask"


ALIAS_DEEP = ("  restart_web:\n    verb: restart\n    targets: [web]\n    mode: watch\n    when:\n"
              "      - &c {reading: web.up, op: \"==\", value: 0}\n"
              "  restart_web2:\n    verb: restart\n    targets: [web]\n    when:\n      - *c\n")


def test_lowr1_an_alias_deeper_in_the_last_value_is_refused_the_same_way(tmp_path):
    text = with_actions(ALIAS_DEEP)
    code, out, p = run_allow(tmp_path, text, aid="restart_web2")
    assert code == 2, out
    assert "the last value of `restart_web2` holds a YAML alias (*name), so " + ALIAS_SENTENCE in out, out
    assert "loader refuses" not in out and "allow cannot add" not in out
    assert p.read_bytes() == same_bytes(tmp_path, text)
