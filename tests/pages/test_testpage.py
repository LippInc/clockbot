"""`python -m clockbot.pages.testpage`: one test page through the ops API's own `/v1/page`, and one line saying what
the sink did. The ops API is a mock transport here (the route itself is tested in tests/opsapi/test_page_delivery.py)."""
from __future__ import annotations

import json

import httpx

from clockbot.pages import testpage

KEY = "agent-key-for-the-testpage-test"


def run(answer: tuple[int, dict], capsys, argv=(), env=None):
    seen = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return httpx.Response(answer[0], json=answer[1])
    client = httpx.Client(transport=httpx.MockTransport(handler))
    code = testpage.main(list(argv), env if env is not None else {"AGENT_KEY": KEY}, http=client)
    out = capsys.readouterr()
    return code, out.out + out.err, seen


def test_a_sent_page_exits_0_and_names_the_sink(capsys):
    code, text, seen = run((200, {"status": "sent", "delivery": {"status": "sent", "sink": "ntfy", "attempts": 1,
                                                                  "http_status": 200}}), capsys)
    assert code == 0 and text.startswith("sent: the ntfy sink took the page")
    req = seen[0]
    assert str(req.url) == "http://127.0.0.1:7000/v1/page" and req.headers["X-Agent-Key"] == KEY
    body = json.loads(req.content)
    assert body["kind"] == "fyi" and body["title"] == testpage.TITLE and body["incident_id"].startswith("inc-page-test-")
    assert KEY not in text


def test_a_failed_send_exits_1_with_the_senders_reason(capsys):
    code, text, _ = run((200, {"status": "send_failed", "delivery": {
        "status": "failed", "sink": "slack", "why": "http 404", "attempts": 1}}), capsys)
    assert code == 1 and "http 404" in text and "dashboard" in text


def test_local_only_budget_and_a_wrong_key_each_say_so(capsys):
    assert run((200, {"status": "sent", "delivery": {"status": "local_only", "sink": None}}), capsys)[0] == 0
    code, text, _ = run((409, {"reason": "budget", "detail": "30 pages in the last hour"}), capsys)
    assert code == 1 and "budget" in text
    code, text, _ = run((401, {"detail": "agent key required"}), capsys)
    assert code == 1 and "agent key" in text and KEY not in text


def test_env_files_give_the_key_and_the_ops_url(tmp_path, capsys):
    ports, ops = tmp_path / "ports.env", tmp_path / "ops.env"
    ports.write_text("CLOCKBOT_OPS_PORT=470\nOPS_URL=http://127.0.0.1:470\n", encoding="utf-8")
    ops.write_text(f"AGENT_KEY={KEY}\n", encoding="utf-8")
    code, text, seen = run((200, {"delivery": {"status": "local_only"}}), capsys,
                           argv=["--env-file", str(ports), "--env-file", str(ops)], env={})
    assert code == 0 and str(seen[0].url) == "http://127.0.0.1:470/v1/page" and KEY not in text


def test_no_key_is_refused_before_any_request(capsys):
    code, text, seen = run((200, {}), capsys, env={})
    assert code == 2 and seen == [] and "AGENT_KEY" in text
