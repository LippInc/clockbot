"""The dashboard's page card says what became of the page's outside send: sent, sending, failed with its reason, or
local only. Three public sentences rest on it (SAFETY.md, README.md, deploy/docker/README.md: "a failed send stays in the
dashboard with the reason").

The card's text comes from `pageDelivery` in `static/app.js`. There is no browser here, so the tests cut that function and
the `str` helper out of the file and run them in node (skipped where node is not installed), and check by reading the file
that the card and its redraw key use it.

Known-bad (the page card before this change): it never read `delivery`, so a record whose send failed drew the same card as
a sent one, and a final record with the same `ts` did not redraw it.
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

JS = (Path(__file__).resolve().parents[2] / "clockbot" / "dashboard" / "static" / "app.js").read_text(encoding="utf-8")
NODE = shutil.which("node")


def _cut(pattern: str) -> str:
    m = re.search(pattern, JS, re.S)
    assert m, f"app.js has no {pattern!r}"
    return m.group(0)


def run(page: object) -> dict:
    src = _cut(r"const str = [^\n]*;") + "\n" + _cut(r"function pageDelivery\(p\) \{.*?\n  \}\n")
    out = subprocess.run([NODE, "-e", f"{src}\nconsole.log(JSON.stringify(pageDelivery({json.dumps(page)})));"],
                         capture_output=True, text=True, timeout=30, check=True)
    return json.loads(out.stdout)


needs_node = pytest.mark.skipif(NODE is None, reason="node is not installed")


@needs_node
def test_a_failed_send_shows_the_sinks_reason_as_a_warning():
    d = run({"delivery": {"status": "failed", "sink": "slack", "why": "http 404"}})
    assert d == {"text": "Not delivered via slack: http 404", "bad": True}


@needs_node
def test_a_failed_send_with_the_proxy_refusal_reason():
    why = "refused by the egress proxy (the host is not on its allow list)"
    d = run({"delivery": {"status": "failed", "sink": "webhook", "why": why}})
    assert d["bad"] is True and d["text"] == f"Not delivered via webhook: {why}"


@needs_node
def test_a_sent_page_says_which_sink_took_it():
    assert run({"delivery": {"status": "sent", "sink": "ntfy"}}) == {"text": "Sent via ntfy.", "bad": False}


@needs_node
def test_a_page_still_sending_says_so():
    assert run({"delivery": {"status": "sending", "sink": "slack"}}) == {"text": "Sending via slack...", "bad": False}


@needs_node
@pytest.mark.parametrize("page", [{"delivery": {"status": "local_only", "sink": None}}, {}, {"delivery": None}, {"delivery": "x"}])
def test_a_page_with_no_sink_or_no_record_of_one_reads_local_only(page):
    d = run(page)
    assert d["bad"] is False and d["text"].startswith("Local only")


@needs_node
def test_a_failed_send_without_a_reason_still_says_it_failed():
    d = run({"delivery": {"status": "failed", "sink": "ntfy"}})
    assert d == {"text": "Not delivered via ntfy: no reason given", "bad": True}


@needs_node
def test_a_sink_name_is_cut_to_letters_so_it_cannot_carry_markup():
    d = run({"delivery": {"status": "sent", "sink": "<b>slack</b>"}})
    assert d["text"] == "Sent via bslackb."  # letters only: the angle brackets and the slash are gone


def test_the_card_draws_the_line_and_the_redraw_key_follows_the_delivery():
    card = _cut(r"function renderPages\(\) \{.*?\n  \}\n")
    assert 'class: `pg-delivery${pageDelivery(p).bad ? " warn-text" : ""}`' in card
    assert "pageDelivery(p).text" in card
    key = re.search(r"const key = [^\n]*", card).group(0)
    assert "pageDelivery(p).text" in key  # a final record with the same ts redraws the card
