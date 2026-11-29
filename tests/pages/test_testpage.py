"""`python -m clockbot.pages.testpage`: one test page through the ops API's own `/v1/page`, and one line saying what
the sink did. The ops API is a mock transport here (the route itself is tested in tests/opsapi/test_page_delivery.py).
The setup file it checks for a `page:` line is a real one, written to a temp folder and named by CLOCKBOT_PROFILE."""
from __future__ import annotations

import json

import httpx
import pytest

from clockbot.pages import testpage
from tests.opsapi.test_page_delivery import ORIGINAL_PAGE, profile_text

KEY = "agent-key-for-the-testpage-test"
WITH_SINK = {"profile": ""}


@pytest.fixture(autouse=True)
def setup_file_with_a_page_line(tmp_path):
    path = tmp_path / "clockbot.yaml"
    path.write_text(profile_text(ORIGINAL_PAGE), encoding="utf-8")
    WITH_SINK["profile"] = str(path)


def run(answer: tuple[int, dict], capsys, argv=(), env=None):
    seen = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return httpx.Response(answer[0], json=answer[1])
    client = httpx.Client(transport=httpx.MockTransport(handler))
    env = env if env is not None else {"AGENT_KEY": KEY, "CLOCKBOT_PROFILE": WITH_SINK["profile"]}
    code = testpage.main(list(argv), env, http=client)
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


def test_budget_and_a_wrong_key_each_say_so(capsys):
    code, text, _ = run((409, {"reason": "budget", "detail": "30 pages in the last hour"}), capsys)
    assert code == 1 and "budget" in text
    code, text, _ = run((401, {"detail": "agent key required"}), capsys)
    assert code == 1 and "agent key" in text and KEY not in text


# Known-bad (the code before this change): the setup file on disk had a `page:` line (the check passed), the running ops API
# had loaded an older file without one and answered `local_only`; the command printed "the setup file has no page: line"
# (false: the file has one) and exited 0, though no page had been sent.
def test_an_answer_of_local_only_says_the_ops_api_runs_the_old_file_and_exits_1(capsys):
    code, text, seen = run((200, {"status": "sent", "delivery": {"status": "local_only", "sink": None}}), capsys)
    assert len(seen) == 1  # the request went: the check on the file passed, the ops API is what answered
    assert code == 1, "no page was sent, so the command must not exit 0"
    assert len(text.strip().splitlines()) == 1, text
    assert "still running" in text and "old" in text and "restart" in text and "no page was sent" in text
    assert "has no page: line" not in text and KEY not in text


def test_env_files_give_the_key_and_the_ops_url(tmp_path, capsys):
    ports, ops = tmp_path / "ports.env", tmp_path / "ops.env"
    ports.write_text("CLOCKBOT_OPS_PORT=470\nOPS_URL=http://127.0.0.1:470\n", encoding="utf-8")
    ops.write_text(f"AGENT_KEY={KEY}\nCLOCKBOT_PROFILE={WITH_SINK['profile']}\n", encoding="utf-8")
    code, text, seen = run((200, {"delivery": {"status": "sent", "sink": "ntfy"}}), capsys,
                           argv=["--env-file", str(ports), "--env-file", str(ops)], env={})
    assert code == 0 and str(seen[0].url) == "http://127.0.0.1:470/v1/page" and KEY not in text


def test_no_key_is_refused_before_any_request(capsys):
    code, text, seen = run((200, {}), capsys, env={})
    assert code == 2 and seen == [] and "AGENT_KEY" in text


# ---- no `page:` line: nothing is sent and no budget is spent ----------------------------------------------------------
# Known-bad (the code before this change): the command posted the page anyway, which used one of the hour's pages, left a
# "Clockbot test page" card in the dashboard and exited 0 with "local only".

def test_a_setup_file_without_a_page_line_is_refused_before_any_request(tmp_path, capsys):
    path = tmp_path / "no-page.yaml"
    path.write_text(profile_text(None), encoding="utf-8")
    code, text, seen = run((200, {"delivery": {"status": "local_only"}}), capsys,
                           env={"AGENT_KEY": KEY, "CLOCKBOT_PROFILE": str(path)})
    assert seen == [], "a request reached the ops API: it would have spent a page of the budget"
    assert code == 1
    assert len(text.strip().splitlines()) == 1, text
    assert "no page: line" in text and "page: {kind: ntfy, url_env: NTFY_URL}" in text and "no-page.yaml" in text
    assert KEY not in text


def test_the_host_installs_default_file_is_read_when_the_variable_is_not_set(monkeypatch, capsys):
    seen_paths = []
    from clockbot.profile import ProfileError
    monkeypatch.setattr("clockbot.profile.load", lambda p: seen_paths.append(str(p)) or (_ for _ in ()).throw(
        ProfileError([])))
    code, text, seen = run((200, {}), capsys, env={"AGENT_KEY": KEY})
    assert seen_paths == ["/etc/clockbot/clockbot.yaml"] and seen == [] and code == 1


def test_an_unreadable_or_broken_setup_file_is_refused_naming_the_file(tmp_path, capsys):
    missing = tmp_path / "gone.yaml"
    code, text, seen = run((200, {}), capsys, env={"AGENT_KEY": KEY, "CLOCKBOT_PROFILE": str(missing)})
    assert code == 1 and seen == [] and "gone.yaml" in text and "cannot read" in text
    broken = tmp_path / "broken.yaml"
    broken.write_text("version: 1\nthis is: [not a setup file\n", encoding="utf-8")
    code, text, seen = run((200, {}), capsys, env={"AGENT_KEY": KEY, "CLOCKBOT_PROFILE": str(broken)})
    assert code == 1 and seen == [] and "broken.yaml" in text and "does not load" in text


def test_legacy_mode_has_no_page_line_to_test(capsys):
    code, text, seen = run((200, {}), capsys, env={"AGENT_KEY": KEY, "CLOCKBOT_PROFILE": "legacy"})
    assert code == 1 and seen == [] and "without a setup file" in text
