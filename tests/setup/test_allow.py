"""`python tools/setup.py allow <action id> <ask|auto|watch>`: one action's `mode:` changes, nothing else.

The ops API prints exactly this command when it refuses an action in watch mode (tests/opsapi/test_profile_ops.py).
These tests run the real loader (the command's own check) on real files; nothing here touches Docker.
"""
from __future__ import annotations

import glob
import subprocess
import sys
from pathlib import Path

import pytest

from clockbot.profile import load
from clockbot.setup import allow as A

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
FIXTURE = HERE / "fixtures" / "allow_app.yaml"
ORIGINAL = FIXTURE.read_bytes()

# action id -> (the old text of its mode, how it is written)
MODE_TOKEN = {
    "restart_web": 'mode: "watch"',
    "restart_api": "mode:   watch",
    "restart_worker": "mode: 'watch'",
}


class Said:
    def __init__(self):
        self.lines: list = []

    def __call__(self, line):
        self.lines.append(line)

    @property
    def text(self) -> str:
        return "\n".join(self.lines)


def put(tmp_path, data: bytes = ORIGINAL, name="clockbot.yaml") -> Path:
    p = tmp_path / name
    p.write_bytes(data)
    return p


def run(tmp_path, *args, answer="y", data: bytes = ORIGINAL, name="clockbot.yaml"):
    """-> (exit code, printed text, the questions asked, the file's path)."""
    p = put(tmp_path, data, name)
    said, asked = Said(), []

    def ask(q):
        asked.append((q, list(said.lines)))      # what had been shown when the question came
        if isinstance(answer, BaseException):
            raise answer
        return answer

    code = A.main([*args, "--file", str(p)], say=said, ask=ask)
    return code, said.text, asked, p


def diff_span(a: str, b: str):
    """The middle part of each text that differs, after the longest shared start and the longest shared end."""
    n = 0
    while n < min(len(a), len(b)) and a[n] == b[n]:
        n += 1
    m = 0
    while m < min(len(a), len(b)) - n and a[len(a) - 1 - m] == b[len(b) - 1 - m]:
        m += 1
    return a[n:len(a) - m], b[n:len(b) - m]


# ---- only the mode changes -----------------------------------------------------------------------------
@pytest.mark.parametrize("aid", ["restart_web", "restart_api", "restart_worker", "restart_cache", "restart_jobs"])
@pytest.mark.parametrize("mode", ["ask", "auto"])
def test_only_that_actions_mode_changes_and_every_other_byte_stays(tmp_path, aid, mode):
    code, out, asked, p = run(tmp_path, aid, mode)
    assert code == 0, out
    before, after = ORIGINAL.decode(), p.read_bytes().decode()
    assert after != before
    old_part, new_part = diff_span(before, after)
    assert mode in new_part and len(old_part) <= len(MODE_TOKEN.get(aid, "")) and len(new_part) <= len(MODE_TOKEN.get(aid, "")) + 20 + len(mode)
    # the file as loaded: the one action has the new mode, everything else is what it was
    old, new = load(FIXTURE), load(p)
    assert new.actions[aid].mode == mode
    assert {k: v.mode for k, v in new.actions.items() if k != aid} == {k: v.mode for k, v in old.actions.items() if k != aid}
    assert new.services == old.services and new.impact == old.impact and new.alerts == old.alerts


def test_each_quoting_style_is_kept(tmp_path):
    for aid, token in MODE_TOKEN.items():
        _, _, _, p = run(tmp_path, aid, "ask")
        after = p.read_text(encoding="utf-8")
        expected = token.replace("watch", "ask")
        assert expected in after, (aid, expected)


def test_every_comment_and_the_key_order_survive(tmp_path):
    _, _, _, p = run(tmp_path, "restart_api", "ask")
    after = p.read_text(encoding="utf-8")
    for needle in ("# clockbot.yaml for the allow tests", "# the app's name", "# the web tier: a flow mapping",
                   "# keep me", "# a block mapping, a plain word, a trailing comment", "# the owner's note",
                   "# no mode line: the default is watch", "# last line of the action, no mode",
                   "# the database is not stateless", "# trailing comment of the whole file"):
        assert needle in after, needle
    before_lines, after_lines = ORIGINAL.decode().splitlines(), after.splitlines()
    assert len(before_lines) == len(after_lines)
    assert [i for i, (x, y) in enumerate(zip(before_lines, after_lines)) if x != y] == [
        next(i for i, line in enumerate(before_lines) if "mode:   watch" in line)]


def test_a_missing_mode_line_is_added_in_the_style_of_the_action(tmp_path):
    _, _, _, p = run(tmp_path, "restart_cache", "ask")
    after = p.read_text(encoding="utf-8")
    assert 'restart_cache: {verb: restart, targets: [cache], budget: "2/h", mode: ask}      # no mode line' in after
    _, _, _, p = run(tmp_path, "restart_jobs", "ask")
    after = p.read_text(encoding="utf-8")
    assert "    budget: 2/h   # last line of the action, no mode\n    mode: ask\n  # the database" in after


def test_a_missing_mode_line_at_the_end_of_a_file_without_a_final_newline(tmp_path):
    text = ("version: 1\napp: {name: x}\nservices:\n  web: {platform: {kind: docker, project: p, service: web}, stateless: true}\n"
            "actions:\n  restart_web:\n    verb: restart\n    targets: [web]")
    _, out, _, p = run(tmp_path, "restart_web", "ask", data=text.encode())
    assert p.read_text(encoding="utf-8") == text + "\n    mode: ask\n"
    assert load(p).actions["restart_web"].mode == "ask"


def test_going_back_to_watch_works_and_a_same_mode_is_left_alone(tmp_path):
    code, out, asked, p = run(tmp_path, "restart_both", "watch")
    assert code == 0 and load(p).actions["restart_both"].mode == "watch"
    code, out, asked, p = run(tmp_path, "restart_web", "watch")
    assert code == 0 and "already watch" in out and asked == [] and p.read_bytes() == ORIGINAL


def test_crlf_line_endings_and_a_bom_are_kept(tmp_path):
    crlf = ORIGINAL.replace(b"\n", b"\r\n")
    for data in (crlf, b"\xef\xbb\xbf" + ORIGINAL, b"\xef\xbb\xbf" + crlf):
        for aid in ("restart_api", "restart_jobs", "restart_web"):
            code, out, _, p = run(tmp_path, aid, "ask", data=data)
            assert code == 0, out
            after = p.read_bytes()
            assert after.startswith(b"\xef\xbb\xbf") == data.startswith(b"\xef\xbb\xbf")
            if b"\r\n" in data:
                assert after.count(b"\n") == after.count(b"\r\n"), "a bare \\n went into a CRLF file"
            assert load(p).actions[aid].mode == "ask"


def test_non_ascii_text_before_the_action_does_not_shift_the_edit(tmp_path):
    data = ORIGINAL.replace(b"A small shop.", "Un petit magasin, a 9 € et des cafés \U0001F600.".encode())
    code, out, _, p = run(tmp_path, "restart_api", "ask", data=data)
    assert code == 0 and "cafés" in p.read_text(encoding="utf-8")
    assert load(p).actions["restart_api"].mode == "ask"


@pytest.mark.parametrize("path", sorted(glob.glob(str(REPO / "tests" / "profile" / "good" / "*.yaml"))))
def test_on_every_good_fixture_each_edit_changes_only_the_mode_token(path):
    text = Path(path).read_text(encoding="utf-8")
    for aid in load(path).actions:
        for mode in A.MODES:
            try:
                e = A.edit_mode(text, aid, mode)
            except A.CannotEdit:
                continue
            old_part, new_part = diff_span(text, e.text)
            assert len(old_part) <= len(e.old) and len(new_part) <= len(e.new), (path, aid, mode, old_part, new_part)


# ---- what the owner sees, and the yes -----------------------------------------------------------------
def test_it_shows_what_changes_before_it_asks_and_writes_only_after_a_yes(tmp_path):
    code, out, asked, p = run(tmp_path, "restart_web", "ask", answer="y")
    assert code == 0 and len(asked) == 1
    question, shown_then = asked[0]
    shown = "\n".join(shown_then)
    for must in ("restart_web", "restart the service (stop it, start it again)", "web (docker, project shop)",
                 "watch -> ask", "only after you approve it"):
        assert must in shown, must
    assert str(p) in question
    assert load(p).actions["restart_web"].mode == "ask"


@pytest.mark.parametrize("answer", ["n", "", "no", "yes please no", EOFError()])
def test_without_a_yes_nothing_is_written(tmp_path, answer):
    code, out, asked, p = run(tmp_path, "restart_web", "ask", answer=answer)
    assert code == 1 and "Nothing was written" in out
    assert p.read_bytes() == ORIGINAL


def test_yes_flag_skips_the_question(tmp_path):
    code, out, asked, p = run(tmp_path, "restart_web", "ask", "--yes", answer=AssertionError("asked"))
    assert code == 0 and asked == [] and load(p).actions["restart_web"].mode == "ask"
    code, out, asked, p = run(tmp_path, "restart_web", "auto", "-y", answer=AssertionError("asked"))
    assert code == 0 and asked == [] and load(p).actions["restart_web"].mode == "auto"


def test_a_file_that_changed_while_the_question_waited_is_not_overwritten(tmp_path):
    p = put(tmp_path)
    said = Said()

    def ask(_q):
        p.write_bytes(ORIGINAL + b"# someone else edited it\n")
        return "y"

    assert A.main(["restart_web", "ask", "--file", str(p)], say=said, ask=ask) == 1
    assert "changed while it waited" in said.text
    assert p.read_bytes() == ORIGINAL + b"# someone else edited it\n"


# ---- the loader's check comes first ---------------------------------------------------------------------
def test_the_loader_refusing_the_new_mode_means_nothing_is_written_and_its_reason_is_printed(tmp_path):
    # restart_db's service is not stateless, so the loader refuses `auto` for it
    code, out, asked, p = run(tmp_path, "restart_db", "auto", answer=AssertionError("asked a yes for a refused change"))
    assert code == 1 and asked == []
    assert p.read_bytes() == ORIGINAL
    text = ORIGINAL.decode().replace("restart_db: {verb: restart, targets: [db], mode: watch}",
                                     "restart_db: {verb: restart, targets: [db], mode: auto}")
    from clockbot.profile import ProfileError
    q = tmp_path / "what_the_loader_says.yaml"
    q.write_text(text, encoding="utf-8")
    with pytest.raises(ProfileError) as exc:
        load(q)
    reasons = [str(r) for r in exc.value.reasons]
    assert reasons and all(r in out for r in reasons), (reasons, out)
    assert "nothing was written" in out


def test_a_file_that_does_not_load_as_it_is_is_not_touched(tmp_path):
    broken = ORIGINAL.replace(b"version: 1", b"version: 7")
    code, out, asked, p = run(tmp_path, "restart_web", "ask", data=broken)
    assert code == 1 and asked == [] and p.read_bytes() == broken and "version must be 1" in out


def test_the_check_runs_before_any_byte_is_written(tmp_path, monkeypatch):
    seen = []
    real = A.load_text

    def spy(data, name):
        seen.append(Path(tmp_path / "clockbot.yaml").read_bytes())      # what is on disk when the loader runs
        return real(data, name)

    monkeypatch.setattr(A, "load_text", spy)
    run(tmp_path, "restart_web", "ask")
    assert seen and all(s == ORIGINAL for s in seen)


# ---- refusals -----------------------------------------------------------------------------------------------
def test_an_unknown_action_is_refused_and_the_declared_ones_are_listed(tmp_path):
    code, out, asked, p = run(tmp_path, "restart_everything", "ask")
    assert code == 2 and asked == [] and p.read_bytes() == ORIGINAL
    for aid in ("restart_web", "restart_api", "restart_db", "restart_both"):
        assert aid in out
    assert "restart_everything" in out


@pytest.mark.parametrize("bad", ["manual", "ASK", "", "yes", "1"])
def test_an_unknown_mode_is_refused_naming_the_modes(tmp_path, bad):
    code, out, asked, p = run(tmp_path, "restart_web", bad)
    assert code == 2 and asked == [] and p.read_bytes() == ORIGINAL
    assert "watch, ask and auto" in out


def test_a_missing_file_a_missing_argument_and_an_unknown_option_write_nothing(tmp_path):
    said = Said()
    assert A.main(["restart_web", "ask", "--file", str(tmp_path / "nope.yaml")], say=said) == 2
    assert "cannot read" in said.text
    for argv in ([], ["restart_web"], ["restart_web", "ask", "extra"], ["restart_web", "ask", "--force"], ["--file"]):
        said = Said()
        assert A.main(argv, say=said) == 2 and "usage:" in said.text, argv
    assert list(tmp_path.iterdir()) == []


def test_an_anchor_or_an_alias_on_the_mode_is_refused_not_guessed(tmp_path):
    text = ORIGINAL.decode().replace('mode: "watch", budget: "2/h"}   # keep me', 'mode: &m "watch", budget: "2/h"}   # keep me')
    text = text.replace("restart_worker: {verb: restart, targets: [worker], mode: 'watch'}",
                        "restart_worker: {verb: restart, targets: [worker], mode: *m}")
    for aid in ("restart_web", "restart_worker"):
        code, out, asked, p = run(tmp_path, aid, "ask", data=text.encode())
        assert code == 2 and "by hand" in out and asked == [] and p.read_bytes() == text.encode(), (aid, out)


# ---- the one step that makes the ops API take it ---------------------------------------------------------
def test_a_plain_install_gets_the_reload_call(tmp_path):
    code, out, *_ = run(tmp_path, "restart_web", "ask", "--yes")
    assert code == 0 and "/v1/reload" in out and "X-Approval-Token" in out and "docker compose" not in out


def test_the_docker_install_gets_the_compose_line_of_its_readme(tmp_path):
    folder = tmp_path / "deploy" / "docker"
    folder.mkdir(parents=True)
    (folder / "compose.yml").write_text("services:\n  proxyconf: {}\n  opsapi: {}\n", encoding="utf-8")
    p = put(folder)
    said = Said()
    assert A.main(["restart_web", "ask", "--yes", "--file", str(p)], say=said) == 0
    compose = (folder / "compose.yml").as_posix()
    assert f"docker compose -f {compose} up -d --force-recreate proxyconf sockproxy opsapi" in said.text
    assert "/v1/reload" not in said.text


def test_nothing_about_the_next_step_is_printed_when_nothing_was_written(tmp_path):
    code, out, *_ = run(tmp_path, "restart_web", "ask", answer="n")
    assert "/v1/reload" not in out and "docker compose" not in out


# ---- the command as the ops API tells it -------------------------------------------------------------------
def test_the_exact_line_the_ops_api_prints_works_in_the_folder_of_the_file(tmp_path):
    put(tmp_path)
    r = subprocess.run([sys.executable, str(REPO / "tools" / "setup.py"), "allow", "restart_web", "ask"], cwd=tmp_path,
                       input="y\n", capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "watch -> ask" in r.stdout and "Wrote clockbot.yaml: restart_web is now ask" in r.stdout
    assert load(tmp_path / "clockbot.yaml").actions["restart_web"].mode == "ask"


def test_the_docker_installs_file_is_found_when_there_is_no_clockbot_yaml_here(tmp_path):
    folder = tmp_path / "deploy" / "docker"
    folder.mkdir(parents=True)
    put(folder)
    r = subprocess.run([sys.executable, str(REPO / "tools" / "setup.py"), "allow", "restart_web", "ask", "--yes"],
                       cwd=tmp_path, capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stdout + r.stderr
    assert load(folder / "clockbot.yaml").actions["restart_web"].mode == "ask"
    c = subprocess.run([sys.executable, str(REPO / "tools" / "setup.py"), "check"], cwd=tmp_path, capture_output=True,
                       text=True, timeout=60)
    assert c.returncode == 0 and "restart_web: ask" in c.stdout, c.stdout + c.stderr


def test_setup_py_lists_allow_in_its_usage_and_answers_help(tmp_path):
    r = subprocess.run([sys.executable, str(REPO / "tools" / "setup.py"), "--help"], capture_output=True, text=True,
                       cwd=tmp_path, timeout=60)
    assert r.returncode == 0 and "allow <action id> <ask|auto|watch>" in r.stdout
    r = subprocess.run([sys.executable, str(REPO / "tools" / "setup.py"), "allow", "--help"], capture_output=True,
                       text=True, cwd=tmp_path, timeout=60)
    assert r.returncode == 0 and "usage: python tools/setup.py allow" in r.stdout
    assert list(tmp_path.iterdir()) == []


def test_the_note_for_ask_says_what_auto_would_need_not_that_it_stops(tmp_path):
    code, out, asked, p = run(tmp_path, "restart_both", "watch")        # restart_both targets web and the stateful db
    code, out, asked, p = run(tmp_path, "restart_both", "ask", data=p.read_bytes())
    shown = "\n".join(asked[0][1])
    assert "note          it cannot go to auto until db says stateless: true" in shown, shown
    assert "stops at ask" not in shown
