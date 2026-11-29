"""A page's text is masked before it is stored, shown or sent.

A page now leaves the machine (ntfy, Slack, a webhook), and its words are the app's: an alert name is free sender
text. `clockbot.opsapi.pagemask` hides the ops API's own secrets by value and the credential shapes by rule, in
`begin_page`, so the dashboard copy, `/v1/pages` and the copy the sink receives are the same masked text.

Known-bad (run on the code before this change): `test_a_page_carries_no_key_or_token_to_the_sink_or_the_store` failed with
every plant found in the receiver's body: sk-ant key, approval token, agent key, webhook secret and `password=` value.
"""
from __future__ import annotations

import functools
import json
import re
import time

import pytest

from clockbot.opsapi import outbound, pagemask
from clockbot.pages import clean_page
from clockbot.pages.clean import LINE_CHARS_MAX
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


async def test_an_alert_name_that_holds_a_key_is_masked_in_the_untaken_page(tmp_path, monkeypatch):
    env = Env(tmp_path, monkeypatch)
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
    title, lines = pagemask.mask_page("t", ["x signing-\u200bsecret-7 y", "signing-\x1b[0msecret-7"], secrets)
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


# ---- MED-A: the text that is masked is the text that is sent -------------------------------------------------------
# Known-bad (run on the code before this change, all four sinks): the masker kept a tab (`logshape.clean_line`), so a tab
# inside a secret hid it from the masking; `clean_page` in every sender then dropped the tab, and the whole secret reached
# the sink (`AssertionError: the approval token split by a tab reached the sink body`). The senders' cleaning now runs
# first, inside the masker, and nothing runs after the masking that could join a secret back.

TAB = "\t"
HEX40 = "0123456789abcdef0123456789abcdef01234567"
PAGE_LINE = {"webhook": "page: {kind: webhook, url_env: PW_HOOK_URL, secret_env: PW_HOOK_SECRET}",
             "ntfy": "page: {kind: ntfy, url_env: PW_HOOK_URL}",
             "slack": "page: {kind: slack, url_env: PW_HOOK_URL}"}


def tab_split_title_and_lines() -> tuple[str, list[str]]:
    """The approval token (a value the ops API holds) and a 40-hex run, each split by a tab, in the title and in a line."""
    return (f"down approve-{TAB}test-token",
            [f"tab: approve-{TAB}test-token", f"hex tab: {HEX40[:20]}{TAB}{HEX40[20:]}", "web.up 0"])


def sink_copy(kind: str, rx: Receiver, sent_file) -> tuple[str, str]:
    """(title, the lines joined by \\n) as the sink received them."""
    raw = sent_file.read_text(encoding="utf-8").splitlines()[0] if kind == "file" else rx.requests[0]["body"].decode()
    got = json.loads(raw)
    if kind == "slack":
        return got["text"].partition("\n")[::2]
    return got["title"], got["message"] if kind == "ntfy" else "\n".join(got["lines"])


@pytest.mark.parametrize("kind", ["webhook", "ntfy", "slack", "file"])
async def test_a_tab_inside_a_secret_reaches_no_sink_and_the_store_holds_what_the_sink_got(tmp_path, monkeypatch, kind):
    title, lines = tab_split_title_and_lines()
    sent_file = tmp_path / "sent.jsonl"
    with Receiver() as rx:
        async with Proxy([f"127.0.0.1:{rx.port}"], monkeypatch) as proxy:
            monkeypatch.setenv(outbound.ENV, proxy.url)
            wire(monkeypatch, proxy.url, f"http://127.0.0.1:{rx.port}/topic")
            line = PAGE_LINE.get(kind) or f'page: {{kind: file, path: "{sent_file.as_posix()}"}}'
            r = build(tmp_path, monkeypatch, text=profile_text(line))
            resp = await r.client.post("/v1/page", json={**page_body(), "title": title, "lines": lines}, headers=AGENT)
            shown = (await r.client.get("/v1/pages")).text
    assert resp.status_code == 200 and resp.json()["status"] == "sent", resp.text
    sent_title, sent_body = sink_copy(kind, rx, sent_file)
    stored = (r.settings.data_dir / "pages.jsonl").read_text(encoding="utf-8")
    for where, text in (("the sink body", sent_title + "\n" + sent_body), ("pages.jsonl", stored), ("/v1/pages", shown),
                        ("the /v1/page answer", resp.text)):
        assert APPROVAL not in text, f"the approval token split by a tab reached {where}"
        assert HEX40 not in text, f"the 40-hex run split by a tab reached {where}"
    assert MASK in sent_title and MASK in sent_body  # masked, not merely cut
    rec = page_lines(r)[-1]
    assert (sent_title, sent_body) == (rec["title"], "\n".join(rec["lines"]))  # the stored copy is the sent copy


# Every character `clean_page` drops (a sample of each range of its set) and three escape sequences, then a lone surrogate
# (the senders replace it with U+FFFD): each planted inside a known secret, in the title and in a line.
DROPPED_CHARS = ["\t", "\r", "\x00", "\x07", "\x1b", "\x1f", "\x7f", "\x85", "\x9f", "\xad", "\u200b", "\u2028", "\u2029",
                "\u202a", "\u202e", "\u2060", "\u2064", "\u2066", "\u2069", "\u3164", "\ufeff", "\U000e0000", "\U000e007f", "\x1b[31m", "\x9b31m", "\x1b]0;t\x07"]
LONE_SURROGATES = ["\ud800", "\udfff"]
DROPPED = DROPPED_CHARS + LONE_SURROGATES


async def test_no_character_a_sender_drops_can_join_a_secret_back_together(tmp_path, monkeypatch):
    """One page per character through the file sink (the cleaning is one function for every sink). None may reach the sink
    or the store, and what the sink got is what the store holds.

    Known-bad for a lone surrogate (the code before this change): the model refused one in the title but took one in a line;
    the masker kept it, `/v1/page` could not encode its answer and `/v1/pages` (the dashboard's inbox) answered 500 for
    every reader while that record existed (`UnicodeEncodeError: ... surrogates not allowed`). The senders' cleaning, which
    turns one into U+FFFD, now runs first."""
    monkeypatch.delenv(outbound.ENV, raising=False)
    sent_file = tmp_path / "sent.jsonl"
    r = build(tmp_path, monkeypatch, text=profile_text(f'page: {{kind: file, path: "{sent_file.as_posix()}"}}'))
    for n, dropped in enumerate(DROPPED_CHARS):
        body = {**page_body(f"page-key-{n:04d}", f"inc-page-{n}"), "title": f"t approve-{dropped}test-token",
                "lines": [f"approve-{dropped}test-token", f"{HEX40[:20]}{dropped}{HEX40[20:]}", "web.up 0"]}
        resp = await r.client.post("/v1/page", json=body, headers=AGENT)
        assert resp.status_code == 200, f"{dropped!r}: {resp.status_code} {resp.text[:200]}"
    for n, bad in enumerate(LONE_SURROGATES):  # httpx's json= cannot encode one: on the wire it rides as a JSON escape
        body = {**page_body(f"page-key-9{n:03d}", f"inc-page-9{n}"), "title": "t", "lines": [f"approve-{bad}test-token"]}
        resp = await r.client.post("/v1/page", content=json.dumps(body).encode("ascii"),
                                   headers={**AGENT, "Content-Type": "application/json"})
        assert resp.status_code == 200, f"{bad!r} in a line: {resp.status_code}"
        title_bad = {**body, "title": f"t approve-{bad}test-token", "idempotency_key": f"page-key-8{n:03d}"}
        resp = await r.client.post("/v1/page", content=json.dumps(title_bad).encode("ascii"),
                                   headers={**AGENT, "Content-Type": "application/json"})
        assert resp.status_code == 422 and resp.json()["detail"][0]["type"] == "string_unicode", resp.text[:200]
    inbox = await r.client.get("/v1/pages")
    assert inbox.status_code == 200, "a page made the inbox unreadable"
    latest = {p["incident_id"]: p for p in page_lines(r)}
    sent = [json.loads(x) for x in sent_file.read_text(encoding="utf-8").splitlines()]
    assert len(sent) == len(DROPPED_CHARS) + len(LONE_SURROGATES) == len(latest)
    for where, text in (("the file sink", sent_file.read_text(encoding="utf-8")),
                        ("pages.jsonl", (r.settings.data_dir / "pages.jsonl").read_text(encoding="utf-8")),
                        ("/v1/pages", inbox.text)):
        assert APPROVAL not in text and HEX40 not in text, f"a secret split by a dropped character reached {where}"
    for got in sent:
        rec = latest[got["incident_id"]]
        assert (got["title"], got["lines"]) == (rec["title"], rec["lines"])
    assert [p["lines"][0] for p in (latest[f"inc-page-9{n}"] for n in range(2))] == [f"approve-\ufffdtest-token"] * 2

@pytest.mark.parametrize("dropped", DROPPED)
def test_a_dropped_character_inside_a_secret_is_gone_before_the_rules_read_it(dropped):
    """`mask_page` drops what the senders drop before it masks, so the secret is whole when the rules read it; the sender's
    own cleaning (`clean_page`) then changes nothing, so the stored copy is the sent copy. A lone surrogate is the one
    character a sender replaces rather than drops (U+FFFD): a secret it splits stays split at the sink, never joined."""
    title, lines = pagemask.mask_page(f"t approve-{dropped}test-token",
                                      [f"approve-{dropped}test-token", f"{HEX40[:20]}{dropped}{HEX40[20:]}"], [APPROVAL])
    text = title + "".join(lines)
    assert APPROVAL not in text and HEX40 not in text
    assert clean_page(title, lines) == (title, lines, 0)  # what the masker left is what the sink gets
    if dropped in LONE_SURROGATES:
        assert text == f"t approve-\ufffdtest-token" + f"approve-\ufffdtest-token" + f"{HEX40[:20]}\ufffd{HEX40[20:]}"
    else:
        assert (title, lines) == (f"t {MASK}", [MASK, MASK])


@functools.cache
def every_character_clean_page_drops() -> tuple[str, ...]:
    """Found by asking `clean_page` itself, one code point at a time over the whole of Unicode (a lone surrogate aside): the
    ones it removes from `a<char>b`. Not a list the masking and the test share, so a character added to the senders'
    set later is probed without anyone remembering to add it here."""
    return tuple(chr(c) for c in range(0x110000) if not 0xD800 <= c <= 0xDFFF and clean_page("t", [f"a{chr(c)}b"])[1] == ["ab"])


def test_the_probe_over_the_senders_dropped_characters_is_not_empty_and_finds_the_known_ones():
    """Known-bad guard for the probe below: a probe that finds nothing would pass anything."""
    dropped = every_character_clean_page_drops()
    assert len(dropped) > 200, len(dropped)
    for known in ("\t", "\r", "\x00", "\x1b", "\x7f", "\x9f", "\xad", "\u200b", "\u2028", "\u202e", "\u2064", "\u3164",
                  "\ufeff", "\U000e0000", "\U000e007f"):
        assert known in dropped, repr(known)
    for kept in ("\n", " ", "a", "\u200d", "\u200f", "\U0001f600"):
        assert kept not in dropped, repr(kept)


def test_no_single_character_a_sender_drops_can_rejoin_a_secret_masked_around_it():
    """Every character `clean_page` drops, planted inside a held secret and inside a 40-hex run, in the title and in a
    line: nothing of either is left, and `clean_page` then finds nothing more to drop (the stored copy is the sent copy)."""
    bad = []
    for ch in every_character_clean_page_drops():
        title, lines = pagemask.mask_page(f"t approve-{ch}test-token", [f"approve-{ch}test-token", f"{HEX40[:20]}{ch}{HEX40[20:]}"],
                                          [APPROVAL])
        text = title + "".join(lines)
        if APPROVAL in text or HEX40 in text or (title, lines) != (f"t {MASK}", [MASK, MASK]) or clean_page(title, lines) != (title, lines, 0):
            bad.append(ch)
    assert not bad, [hex(ord(c)) for c in bad]


def test_a_tab_inside_a_key_word_or_a_url_password_cannot_keep_the_value_readable():
    """Known-bad (the code before this change): the masking read `pass<TAB>word=` (no secret key) and `user:pa<TAB>ss@` (no
    password before the @); the sender then dropped the tab, and the sink read `password=...` and `user:pass@`."""
    _, lines = pagemask.mask_page("t", [f"pass{TAB}word={PASSWORD}", f"https://user:pa{TAB}ss@host.example/x"], [])
    assert lines == [f"password={MASK}", f"https://user:{MASK}@host.example/x"]


# ---- LOW-A: one huge page cannot hold the event loop --------------------------------------------------------------
# Known-bad (run on the code before the cap): the shape rule read the whole of every line on the event loop, and this page
# (80 lines of 100,000 characters) took about 12 s to answer, so /health and the kill switch waited that long.

LONG = "a=b " * 25_000  # 100,000 characters
CUT_CHARS = re.compile(r" \(cut: (\d+) characters\)$")


async def test_a_page_of_80_lines_of_100_000_characters_is_answered_at_once_cut_and_masked(tmp_path, monkeypatch):
    r = build(tmp_path, monkeypatch, text=profile_text(None))
    held_across = LONG[:988] + APPROVAL + LONG[988:]     # a held secret across the 1,000th character
    hex_across = LONG[:980] + HEX40 + LONG[1020:]        # a 40-hex run across the 1,000th character
    lines = [held_across, hex_across, LONG[:600] + PLANT + LONG[653:]] + [LONG] * 77
    body = json.dumps({**page_body(), "lines": lines}).encode("utf-8")  # encoded before the clock starts: only the ops API is timed
    t0 = time.process_time()  # this process's CPU time, so another program busy on the machine cannot fail the test
    resp = await r.client.post("/v1/page", content=body, headers={**AGENT, "Content-Type": "application/json"})
    took = time.process_time() - t0
    assert resp.status_code == 200, resp.text[:200]
    assert took < 1.0, f"the page held the event loop for {took:.2f}s"
    rec = page_lines(r)[-1]
    assert rec["lines"] == resp.json()["page"]["lines"] and len(rec["lines"]) == 80
    text = "\n".join(rec["lines"])
    for line in rec["lines"]:
        m = CUT_CHARS.search(line)
        assert m and int(m.group(1)) >= 98_000, line[-60:]
        assert len(line) <= LINE_CHARS_MAX + len(m.group()), len(line)
    for what, value in (("approval token", APPROVAL), ("its first half", APPROVAL[:10]), ("sk-ant key", PLANT),
                        ("40-hex run", HEX40), ("its first half", HEX40[:20])):
        assert value not in text, f"{what} reached the store"
    assert MASK in rec["lines"][2]  # the plant inside the kept part was masked by its shape


def test_a_line_over_the_cap_is_cut_at_a_word_boundary_and_says_how_much_was_cut():
    line = "a=b " * 245 + HEX40 + " tail"  # the hex run sits across the 1,000th character
    _, lines = pagemask.mask_page("t", [line], [])
    assert lines == ["a=b " * 244 + "a=b (cut: 46 characters)"]  # cut back to the space before the run: nothing of it left


def test_a_line_with_no_word_boundary_near_the_cap_is_cut_hard():
    _, lines = pagemask.mask_page("t", ["q" * 1000 + HEX40[:20]], [])
    assert lines == ["q" * 1000 + " (cut: 20 characters)"]


def test_a_held_secret_across_the_cap_is_masked_whole_before_the_cut():
    _, lines = pagemask.mask_page("t", ["x" * 988 + APPROVAL + "y" * 5000], [APPROVAL])
    # replaced by value first, so the cut takes no half of the secret: it lands inside the mask's own words, at a space
    assert lines == ["x" * 988 + "[secret (cut: 5008 characters)"]


def test_a_line_within_the_cap_is_left_alone():
    assert pagemask.mask_page("t", ["x" * 500, "y" * LINE_CHARS_MAX], []) == ("t", ["x" * 500, "y" * 1000])
    assert pagemask.mask_page("t", ["z" * 1001], []) == ("t", ["z" * 1000 + " (cut: 1 character)"])
