"""A page that leaves the machine says it was written by Clockbot, an AI agent (SAFETY.md: "Reports and pages are signed
as written by Clockbot, an AI agent").

The agent's pages end with its own signature line. Three things were left unsigned and are covered here: the webhook (and file)
payload, a page the ops API makes itself (the agent-unreachable page and the test page), and an ntfy or Slack page whose last
lines a cut took (the agent's signature is its last line).

Known-bad (the code before this change): the webhook body held `version, incident_id, kind, title, lines, key, source, at` and
no signature; the agent-unreachable page and the test page ended with their own last line; a cut ntfy or Slack page ended with
the count note.
"""
from __future__ import annotations

import json

from clockbot.alerts.adapters import generic
from clockbot.opsapi.app import untaken_page
from clockbot.pages import testpage
from clockbot.pages.clean import MAX_LINES
from clockbot.pages.record import SIGNATURE_LINE, SIGNED

from .test_pages_unit import capture, make_sender, record, sink_cfg


async def test_the_webhook_body_says_who_wrote_it_and_is_still_signed_over_those_exact_bytes():
    client, calls = capture()
    sender = make_sender(sink_cfg("webhook", url_env="U", secret_env="S"),
                         {"U": "https://hooks.example.com/x", "S": "s3cret-value"}, http=client, wall=lambda: 1764320000)
    assert (await sender.send(record())).status == "sent"
    raw = calls[0].read()
    assert json.loads(raw)["signed"] == SIGNED == "Clockbot (an AI agent)"
    headers = {k.lower(): v for k, v in calls[0].headers.items()}
    assert generic.auth(raw, headers, {"auth": "hmac"}, "s3cret-value", 1764320000.0)[0] is None


async def test_the_file_payload_carries_it_too(tmp_path):
    path = tmp_path / "pages.jsonl"
    await make_sender(sink_cfg("file", path=str(path)), {}).send(record())
    assert json.loads(path.read_text(encoding="utf-8"))["signed"] == SIGNED


async def test_a_cut_ntfy_or_slack_page_still_ends_with_the_signature():
    long = record(lines=tuple(f"line {i}" for i in range(MAX_LINES + 10)) + ("Written by Clockbot, an AI agent. (the agent's own)",))
    for kind, env in (("ntfy", {"U": "https://ntfy.example.com/topic"}), ("slack", {"U": "https://hooks.example.com/x"})):
        client, calls = capture()
        assert (await make_sender(sink_cfg(kind, url_env="U"), env, http=client).send(long)).status == "sent"
        body = json.loads(calls[0].read())
        text = body["message"] if kind == "ntfy" else body["text"]
        assert "more lines, full page in the dashboard" in text
        assert text.endswith(SIGNATURE_LINE), (kind, text[-120:])
        assert "(the agent's own)" not in text  # that line was the one the cut took


async def test_an_uncut_page_is_not_given_a_second_signature():
    page = record(lines=("web errors at 12%", "Written by Clockbot, an AI agent. Every time above comes from its audit log."))
    for kind, env in (("ntfy", {"U": "https://ntfy.example.com/topic"}), ("slack", {"U": "https://hooks.example.com/x"})):
        client, calls = capture()
        await make_sender(sink_cfg(kind, url_env="U"), env, http=client).send(page)
        body = json.loads(calls[0].read())
        text = body["message"] if kind == "ntfy" else body["text"]
        assert text.count("Written by Clockbot, an AI agent") == 1


def test_the_agent_unreachable_page_ends_with_the_signature_line():
    incident_id, title, lines = untaken_page("ShopErrorRateHigh", "a1b2c3d4e5f6a7b8")
    assert lines[-1] == SIGNATURE_LINE and len(lines) == 3


def test_the_test_page_ends_with_the_signature_line():
    assert testpage.LINES[-1] == SIGNATURE_LINE
