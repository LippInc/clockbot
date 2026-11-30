"""G12: adding the `start` verb changes nothing for a setup file that has no start action.

The baseline `tests/fixtures/start_g12/baseline_26221cc.json` is what commit 26221cc (main before the start verb) rendered for
copies of the two graded files (B: Docker, NetBox with three databases; C: systemd, Ghost): the agent's prompt and tools, the
generated runbook of every built-in alert on every service, the sudoers lines and the socket-proxy config. The code now must
render the same bytes. A file WITH a start action must differ (the known-bad: a comparison that cannot fail proves nothing).
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from .g12_render import render_all

FIX = Path(__file__).resolve().parents[1] / "fixtures" / "start_g12"
BASELINE = json.loads((FIX / "baseline_26221cc.json").read_text(encoding="utf-8"))
PARTS = ("prompt.system", "prompt.tools", "verb_order", "offered_keys", "runbooks", "sudoers", "dockguard")


@pytest.mark.parametrize("name", ["B", "C"])
def test_a_file_with_no_start_action_renders_the_same_bytes_as_26221cc(name):
    now = render_all(FIX / f"{name}.yaml")
    assert set(now) == set(BASELINE[name])
    for part in PARTS:
        assert now[part] == BASELINE[name][part], f"{name}: {part} differs from 26221cc"


def test_the_baseline_is_not_empty_and_the_comparison_can_fail():
    assert all(len(BASELINE[n][p]) > 20 for n in ("B", "C") for p in PARTS if p != "offered_keys")
    # known-bad: one flipped byte in a baseline part must be reported
    tampered = dict(BASELINE["B"], dockguard=BASELINE["B"]["dockguard"] + " ")
    assert render_all(FIX / "B.yaml")["dockguard"] != tampered["dockguard"]


def test_known_bad_a_file_with_a_start_action_does_render_differently(tmp_path):
    text = (FIX / "B.yaml").read_text(encoding="utf-8")
    text = text.replace('page: {kind: "file"', '  "start_postgres": {verb: "start", targets: ["postgres"], mode: "auto", budget: "1/h"}\n'
                        'page: {kind: "file"')
    f = tmp_path / "clockbot.yaml"
    f.write_text(text, encoding="utf-8", newline="\n")
    now = render_all(f)
    assert now["dockguard"] != BASELINE["B"]["dockguard"]
    assert "/start$" in now["dockguard"]
    assert now["prompt.system"] != BASELINE["B"]["prompt.system"]
    assert now["verb_order"] != BASELINE["B"]["verb_order"] and "start" in json.loads(now["verb_order"])


# ---- L4: the restart template, the loader's restart entry and both drivers' restart steps are byte-identical to 26221cc ----
import ast  # noqa: E402
import hashlib  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
SEGMENTS = json.loads((FIX / "restart_segments_26221cc.json").read_text(encoding="utf-8"))


def segment_hashes(root: Path = ROOT) -> dict[str, str]:
    """sha256 of `ast.get_source_segment` for each restart piece, read from the files under `root` (the same recipe that
    made restart_segments_26221cc.json from `git show 26221cc:<path>`). A piece that is missing or defined twice is a miss."""
    out: dict[str, str] = {}
    for key in SEGMENTS:
        path, name = key.split("::", 1)
        text = (root / path).read_text(encoding="utf-8")
        tree = ast.parse(text)
        if name.startswith("restart (the loader"):
            hits = [v for n in ast.walk(tree) if isinstance(n, ast.Dict)
                    for k, v in zip(n.keys, n.values)
                    if isinstance(k, ast.Constant) and k.value == "restart" and isinstance(v, ast.Call)]
        else:
            hits = [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == name]
        if len(hits) == 1:
            out[key] = hashlib.sha256(ast.get_source_segment(text, hits[0]).encode("utf-8")).hexdigest()
    return out


def test_the_restart_template_the_loader_entry_and_both_restart_steps_are_byte_identical_to_26221cc():
    assert len(SEGMENTS) == 4 and all(len(h) == 64 for h in SEGMENTS.values())
    now = segment_hashes()
    assert set(now) == set(SEGMENTS), f"a restart piece is missing or defined twice: {set(SEGMENTS) - set(now)}"
    changed = [k for k in SEGMENTS if now[k] != SEGMENTS[k]]
    assert not changed, f"changed since 26221cc (G12): {changed}"


def test_known_bad_one_character_in_the_restart_template_is_caught(tmp_path):
    """Plant `oom` -> `oon` in a copy of the restart template and demand the comparison reports it."""
    for rel in {k.split("::", 1)[0] for k in SEGMENTS}:
        dest = tmp_path / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text((ROOT / rel).read_text(encoding="utf-8"), encoding="utf-8", newline="\n")
    target = tmp_path / "clockbot/opsapi/verbs.py"
    text = target.read_text(encoding="utf-8")
    body = text[text.index("async def restart("):]
    assert "oom" in body
    target.write_text(text.replace(body, body.replace("oom", "oon", 1), 1), encoding="utf-8", newline="\n")
    now = segment_hashes(tmp_path)
    assert now["clockbot/opsapi/verbs.py::restart"] != SEGMENTS["clockbot/opsapi/verbs.py::restart"]
    assert now["clockbot/drivers/docker.py::_restart_steps"] == SEGMENTS["clockbot/drivers/docker.py::_restart_steps"]
