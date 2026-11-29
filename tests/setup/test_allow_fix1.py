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
