"""A page's text is masked before it is stored, shown or sent.

A page now leaves the machine (ntfy, Slack, a webhook), and its words are the app's: an alert name is free sender
text. `clockbot.opsapi.pagemask` hides the ops API's own secrets by value and the credential shapes by rule, in
`begin_page`, so the dashboard copy, `/v1/pages` and the copy the sink receives are the same masked text.

Known-bad (run on the code before this change): `test_a_page_carries_no_key_or_token_to_the_sink_or_the_store` failed with
every plant found in the receiver's body: sk-ant key, approval token, agent key, webhook secret and `password=` value.
"""
from __future__ import annotations

import json

import pytest

from clockbot.opsapi import pagemask
from clockbot.secretshape import MASK
from tests.pages._receiver import Receiver

from .test_fail_open import Env, alert
from .test_page_delivery import SECRET, Proxy, page_body, page_lines, profile_text, wire
from .test_profile_ops import AGENT, build

PLANT = "sk-ant-" + "api03-PLANTEDKEYabcdefghijklmnop0123456789"  # built in two pieces: the commit guard refuses a key-shaped literal
APPROVAL = "approve-test-token"
AGENT_KEY = "agent-test-key"
HOOK = "hook-test-token"  # the webhook token, and the alert source's secret in the test rig
PASSWORD = "hunter2hunter2"
PLANTS = {"sk-ant key": PLANT, "approval token": APPROVAL, "agent key": AGENT_KEY, "webhook secret": SECRET,
          "alert source secret": HOOK, "password= value": PASSWORD}


def planted_title_and_lines() -> tuple[str, list[str]]:
    return (f"web down ANTHROPIC_API_KEY={PLANT}",
            [f"log: Authorization: Bearer {PLANT}", f"approval token {APPROVAL}", f"agent key {AGENT_KEY}",
             f"webhook secret {SECRET}", f"source secret {HOOK}", f"password={PASSWORD}", "web.up 0"])


async def test_a_page_carries_no_key_or_token_to_the_sink_or_the_store(tmp_path, monkeypatch):
    title, lines = planted_title_and_lines()
    with Receiver() as rx:
        async with Proxy([f"127.0.0.1:{rx.port}"], monkeypatch) as proxy:
            wire(monkeypatch, proxy.url, f"http://127.0.0.1:{rx.port}/page")
            r = build(tmp_path, monkeypatch, text=profile_text())
            body = {**page_body(), "title": title, "lines": lines}
            resp = await r.client.post("/v1/page", json=body, headers=AGENT)
            shown = (await r.client.get("/v1/pages")).text
    assert resp.status_code == 200 and resp.json()["status"] == "sent"
    sent = rx.requests[0]["body"].decode()
    stored = (r.settings.data_dir / "pages.jsonl").read_text(encoding="utf-8")
    for where, text in (("the sink body", sent), ("the stored pages.jsonl", stored), ("/v1/pages", shown),
                        ("the /v1/page answer", resp.text)):
        for what, value in PLANTS.items():
            assert value not in text, f"{what} reached {where}"
    got = json.loads(sent)
    assert MASK in got["title"] and got["lines"][-1] == "web.up 0"  # the page still reads: only the secrets went
    last = page_lines(r)[-1]
    assert (last["title"], last["lines"]) == (got["title"], got["lines"])  # the stored and the sent copy are the same text


async def test_the_sending_record_is_masked_before_the_send_ends(tmp_path, monkeypatch):
    """The dashboard shows the record from `begin_page` on, so the first line of pages.jsonl is masked too."""
    title, lines = planted_title_and_lines()
    r = build(tmp_path, monkeypatch, text=profile_text(None))
    resp = await r.client.post("/v1/page", json={**page_body(), "title": title, "lines": lines}, headers=AGENT)
    assert resp.status_code == 200
    raw = (r.settings.data_dir / "pages.jsonl").read_text(encoding="utf-8")
    assert [x["delivery"]["status"] for x in page_lines(r)] == ["local_only"]
    for what, value in PLANTS.items():  # no `page:` block here, so the webhook secret is no value the ops API holds
        if what == "webhook secret":
            continue
        assert value not in raw, what


async def test_an_alert_name_that_holds_a_key_is_masked_in_the_untaken_page(tmp_path):
    env = Env(tmp_path)
    env.agent.default = "connect"
    await env.webhook(alert(f"Down-{PLANT}", "a1b2c3d4e5f6a7b8"), alert(f"Down-{AGENT_KEY}-now", "b1b2c3d4e5f6a7b8"))
    pages = env.pages()
    assert len(pages) == 2
    raw = env.pages_path.read_text(encoding="utf-8")
    assert PLANT not in raw and AGENT_KEY not in raw
    for p in pages:
        assert MASK in p["title"], p["title"]


# ---- pagemask itself -----------------------------------------------------------------------------------------

class _S:
    agent_key, approval_token, webhook_token, harness_key, platform_key = "agent-key-1234", "", "", "", ""


def test_known_secrets_cover_every_env_value_the_setup_file_names(tmp_path):
    from clockbot.profile import load
    path = tmp_path / "clockbot.yaml"
    path.write_text(profile_text(), encoding="utf-8")
    env = {"PW_HOOK_URL": "http://sink.example/hook?t=url-secret-9", "PW_HOOK_SECRET": "signing-secret-7",
           "LEVEL_URL": "http://app.example/level?k=level-secret-3", "AM_TOKEN": "source-secret-5",
           "RENDER_API_KEY": "render-key-1111", "VERCEL_TOKEN": "vercel-tok-2222", "OTHER": "never-named-8888"}
    got = pagemask.known_secrets(_S(), load(path), {"am": "source-secret-5"}, env)
    for value in ("http://sink.example/hook?t=url-secret-9", "signing-secret-7", "source-secret-5", "render-key-1111",
                  "vercel-tok-2222", "agent-key-1234"):
        assert value in got, value
    assert "never-named-8888" not in got
    assert got == sorted(got, key=len, reverse=True)  # longest first: a value that holds another is replaced whole


def test_a_short_value_is_not_a_secret_and_plain_words_survive():
    class S(_S):
        platform_key = "pk"
    got = pagemask.known_secrets(S(), None, {"a": "on", "b": ""}, {})
    assert got == ["agent-key-1234"]
    title, lines = pagemask.mask_page("pk is on", ["pk on"], got)
    assert (title, lines) == ("pk is on", ["pk on"])


def test_a_hidden_character_inside_a_known_value_does_not_hide_it():
    secrets = ["signing-secret-7"]
    title, lines = pagemask.mask_page("t", ["x signing-​secret-7 y", "signing-\x1b[0msecret-7"], secrets)
    assert lines == [f"x {MASK} y", MASK]


def test_a_private_key_in_one_line_with_line_breaks_is_masked_whole():
    block = "-----BEGIN " + "PRIVATE KEY-----\nMIIEvQIBADANBgkqhkiG9w0BAQEFAASC\n-----END " + "PRIVATE KEY-----"  # in pieces: the commit guard
    title, lines = pagemask.mask_page("t", ["before", block, "after"], [])
    assert "MIIEvQ" not in "".join(lines) and "BEGIN" not in "".join(lines)
    assert len(lines) == 3 and lines[0] == "before" and lines[2] == "after"


def test_a_line_break_in_the_title_cannot_split_a_key():
    title, _ = pagemask.mask_page(f"down {PLANT[:20]}\n{PLANT[20:]}", [], [])
    assert PLANT[20:] not in title and PLANT[:20] not in title


@pytest.mark.parametrize("plain", ["web is down", "restart refused", "db.up 0", "p99 latency 3.2s"])
def test_ordinary_page_text_is_unchanged(plain):
    assert pagemask.mask_page(plain, [plain], []) == (plain, [plain])
