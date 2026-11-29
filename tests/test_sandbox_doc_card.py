"""docs/sandbox.md is "the contract for every service, network and volume": it must say what compose does for the
verdict card (L4): its published port, its networks, and who mounts eval-results/."""
import re
from pathlib import Path

from tests.test_compose_card import CARD, EVAL_WRITERS, _nets, _sources, load, resolve

DOC = Path(__file__).resolve().parents[1] / "docs" / "sandbox.md"


def _rows(text, header_first_cell):
    """The table whose first header cell is `header_first_cell`: {first cell: the whole row}."""
    lines = text.splitlines()
    start = next(i for i, l in enumerate(lines) if l.startswith(f"| {header_first_cell} |"))
    out = {}
    for l in lines[start + 2:]:
        if not l.startswith("|"):
            break
        cells = [c.strip() for c in l.strip().strip("|").split("|")]
        out[cells[0].split(" (")[0].strip("`")] = l
    return out


def test_every_published_port_is_named_in_the_front_row():
    doc = DOC.read_text(encoding="utf-8")
    front = _rows(doc, "Network")["front"]
    for name, svc in load()["services"].items():
        for p in svc.get("ports") or []:
            host = resolve(p).split(":")[1]
            assert f"{name} (host 127.0.0.1:{host})" in front, f"{name}'s published port {host} is not in the front row"
    assert "the only published ports" in front


def test_the_card_is_in_the_network_rows_compose_puts_it_in():
    nets = _rows(DOC.read_text(encoding="utf-8"), "Network")
    for net in _nets(load()["services"][CARD]):
        assert CARD in nets[net], f"{CARD} is on {net} in compose, not in the {net} row of docs/sandbox.md"


def test_the_volumes_table_names_every_service_that_mounts_eval_results_and_no_other():
    vols = _rows(DOC.read_text(encoding="utf-8"), "Volume")
    row = vols["./eval-results"]
    mounters = {n for n, svc in load()["services"].items() if any(s.endswith("eval-results") for s in _sources(svc))}
    assert mounters == EVAL_WRITERS
    for n in mounters:
        assert re.search(rf"\b{n}\b", row), f"{n} mounts eval-results in compose and is not in its docs row"
    for n in load()["services"]:
        if n not in mounters:
            assert not re.search(rf"\b{n}\b", row), f"{n} is in the docs row but does not mount eval-results"
    runs = vols["./runs"]
    assert CARD in runs and "ro" in runs
