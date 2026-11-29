"""The pages the ops API makes itself leave the machine signed as written by Clockbot, an AI agent (SAFETY.md).

Known-bad (the code before this change): the agent-unreachable page and the test page carried no signature, and no payload
had a `signed` field, so the copy the sink received did not say who wrote it. The unit side is in
tests/pages/test_page_signature.py."""
from __future__ import annotations

import json

from clockbot.pages import testpage
from clockbot.pages.record import SIGNATURE_LINE, SIGNED
from tests.pages._receiver import Receiver

from .test_page_delivery import Proxy, page_lines, profile_text, wire
from .test_profile_ops import AGENT, build
from .test_watch_wiring import doc, kill_web, rig  # noqa: F401  (rig is the fixture)


async def test_the_agent_unreachable_page_reaches_its_sink_signed(rig, tmp_path):  # noqa: F811
    sink = tmp_path / "sent.jsonl"
    r = rig(doc(top=f'page: {{kind: file, path: "{sink.as_posix()}"}}\n'), agent="absent")
    await kill_web(r)
    await r.settle()
    sent = [json.loads(x) for x in sink.read_text(encoding="utf-8").splitlines()]
    assert len(sent) == 1 and sent[0]["title"] == "Clockbot did not take alert ServiceDown"
    assert sent[0]["lines"][-1] == SIGNATURE_LINE and sent[0]["signed"] == SIGNED


async def test_the_test_page_reaches_a_webhook_signed_and_the_local_record_says_the_same(tmp_path, monkeypatch):
    with Receiver() as rx:
        async with Proxy([f"127.0.0.1:{rx.port}"], monkeypatch) as proxy:
            wire(monkeypatch, proxy.url, f"http://127.0.0.1:{rx.port}/page")
            r = build(tmp_path, monkeypatch, text=profile_text())
            body = {"incident_id": "inc-page-test-1", "kind": "fyi", "title": testpage.TITLE, "lines": testpage.LINES,
                    "idempotency_key": "page-test-1-abcd1234"}
            resp = await r.client.post("/v1/page", json=body, headers=AGENT)
    assert resp.json()["status"] == "sent"
    got = json.loads(rx.requests[0]["body"])
    assert got["lines"][-1] == SIGNATURE_LINE and got["signed"] == SIGNED
    assert page_lines(r)[-1]["signed"] == SIGNED  # the dashboard's record and the sent copy name the same author
