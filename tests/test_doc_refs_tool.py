"""tools/doc_refs.py on a planted repo: it must name a drifted, missing, too-long or unpinned reference, move a
drifted one only when its pinned text is on exactly one line, and leave a correct one alone."""
import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("doc_refs", ROOT / "tools" / "doc_refs.py")
dr = importlib.util.module_from_spec(spec)
spec.loader.exec_module(dr)

CODE = "import os\n\n\ndef guard():\n    return 1\n\n\ndef other():\n    return 2\n"


def repo(tmp_path, doc):
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "mod.py").write_text(CODE, encoding="utf-8")
    (tmp_path / "tests").mkdir()
    (tmp_path / "DOC.md").write_text(doc, encoding="utf-8")
    return tmp_path


def test_a_correct_reference_has_no_problem(tmp_path):
    root = repo(tmp_path, "The guard (`pkg/mod.py:4`).\n")
    pins, bad = dr.pin(root, ("DOC.md",))
    assert bad == [] and pins == {"pkg/mod.py:4": "def guard():"}
    assert dr.check(pins, root, ("DOC.md",)) == []


def test_known_bad_a_drifted_reference_is_named_and_moved_to_its_one_new_line(tmp_path):
    root = repo(tmp_path, "The guard (`pkg/mod.py:4`), the other (pkg/mod.py:8-9).\n")
    pins, _ = dr.pin(root, ("DOC.md",))
    (root / "pkg" / "mod.py").write_text("import os\nimport re\n" + CODE[len("import os\n"):], encoding="utf-8")
    problems = dr.check(pins, root, ("DOC.md",))
    assert [p["where"] for p in problems] == ["DOC.md:1 cites pkg/mod.py:4", "DOC.md:1 cites pkg/mod.py:8"]
    assert all("drifted" in p["why"] for p in problems)
    pins, left = dr.fix(pins, root, ("DOC.md",))
    assert left == []
    assert (root / "DOC.md").read_text(encoding="utf-8") == "The guard (`pkg/mod.py:5`), the other (pkg/mod.py:9-10).\n"
    assert pins == {"pkg/mod.py:5": "def guard():", "pkg/mod.py:9": "def other():"}


def test_known_bad_a_drifted_reference_whose_text_is_on_two_lines_is_named_and_left(tmp_path):
    root = repo(tmp_path, "One (`pkg/mod.py:5`).\n")
    pins, _ = dr.pin(root, ("DOC.md",))
    assert pins == {"pkg/mod.py:5": "return 1"}
    (root / "pkg" / "mod.py").write_text(CODE.replace("return 2", "return 1").replace("import os\n", ""), encoding="utf-8")
    pins2, left = dr.fix(dict(pins), root, ("DOC.md",))
    assert len(left) == 1 and "[4, 8]" in left[0]["why"]
    assert (root / "DOC.md").read_text(encoding="utf-8") == "One (`pkg/mod.py:5`).\n"


def test_known_bad_a_missing_file_a_line_past_the_end_and_an_unpinned_reference_are_named(tmp_path):
    root = repo(tmp_path, "Gone (`pkg/nope.py:3`), long (`pkg/mod.py:99`), new (`pkg/mod.py:8`).\n")
    whys = [p["why"] for p in dr.check({}, root, ("DOC.md",))]
    assert whys[0] == "no such file" and whys[1] == "pkg/mod.py has 9 lines" and whys[2].startswith("not pinned")


def test_known_bad_a_reference_to_a_blank_line_cannot_be_pinned(tmp_path):
    root = repo(tmp_path, "Blank (`pkg/mod.py:2`).\n")
    pins, bad = dr.pin(root, ("DOC.md",))
    assert pins == {} and bad and "blank" in bad[0]
