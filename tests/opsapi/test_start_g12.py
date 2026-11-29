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
