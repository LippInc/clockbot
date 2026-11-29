"""Fix round 2 (contract z30 and the round 1 re-review N1-N7).

Written first and run red against 15bf289 (see the return note). Invisible characters are
built with chr() here on purpose: a literal one in a source file breaks readers and some
tools (U+2028 splits a line).
"""
from __future__ import annotations

import asyncio
import logging
from pathlib import Path

import httpx
import pytest

from clockbot.alerts.adapters import generic
from clockbot.pages import clean_text, make_sender
from clockbot.pages import senders as page_senders
from tests.pages.test_pages_unit import capture, record, sink_cfg

import json

SECTION_CLEAN = Path(page_senders.__file__).with_name("clean.py")
CHUNK = 8192


class CountingStream(httpx.AsyncByteStream):
    """A reply body of 200 chunks of 8 KB (1.6 MB) that counts what the sender pulls."""

    def __init__(self) -> None:
        self.pulled = 0

    async def __aiter__(self):
        for _ in range(200):
            self.pulled += CHUNK
            yield b"x" * CHUNK

    async def aclose(self) -> None:
        pass


def counting_client(headers=None, status=200):
    stream = CountingStream()

    async def handler(request: httpx.Request) -> httpx.Response:
        await request.aread()
        return httpx.Response(status, headers=headers or {}, stream=stream)

    return httpx.AsyncClient(transport=httpx.MockTransport(handler)), stream


# ---- N2: the reply body is read raw and only up to the cap -------------------------------------

async def test_a_huge_reply_body_is_read_only_up_to_the_cap():
    client, stream = counting_client()
    sender = make_sender(sink_cfg("slack", url_env="SLACK_URL"),
                         {"SLACK_URL": "https://hooks.example.com/x"}, http=client)
    result = await sender.send(record())
    assert result.status == "sent" and result.attempts == 1
    # it read to the cap and stopped: not a byte-for-byte whole 1.6 MB reply
    assert page_senders.BODY_READ_MAX <= stream.pulled <= page_senders.BODY_READ_MAX + CHUNK


async def test_a_reply_with_a_broken_content_encoding_is_read_raw_and_still_sent_once():
    client, stream = counting_client(headers={"Content-Encoding": "gzip"})  # the bytes are not gzip
    sender = make_sender(sink_cfg("slack", url_env="SLACK_URL"),
                         {"SLACK_URL": "https://hooks.example.com/x"}, http=client)
    result = await sender.send(record())
    assert result.status == "sent" and result.attempts == 1
    # a decoded read would stop at the first chunk (DecodingError); a raw read carries on to the cap
    assert stream.pulled >= page_senders.BODY_READ_MAX


async def test_a_failed_reply_body_read_never_turns_a_2xx_into_a_retry():
    async def handler(request: httpx.Request) -> httpx.Response:
        class Dies(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield b"ok"
                raise httpx.ReadError("the wire broke after the status line")

        return httpx.Response(200, stream=Dies())

    sender = make_sender(sink_cfg("slack", url_env="SLACK_URL"),
                         {"SLACK_URL": "https://hooks.example.com/x"},
                         http=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    result = await sender.send(record())
    assert result.status == "sent" and result.attempts == 1 and result.http_status == 200


# ---- N3, N4: the ntfy byte cut on a split character, and the note survives it -------------------

@pytest.mark.parametrize("ch", [chr(0x6f22), chr(0x1f525), chr(0xe9)])
async def test_the_ntfy_cut_that_lands_inside_a_character_drops_it_whole(ch):
    splits = 0
    for prefix in range(5):  # shift the 4090-byte cut point across every offset of the character
        lines = tuple(("a" * prefix + ch * 100) if i == 0 else ch * 100 for i in range(30))
        before = "\n".join(lines)
        raw = before.encode("utf-8")
        client, calls = capture()
        sender = make_sender(sink_cfg("ntfy", url_env="NTFY_URL"),
                             {"NTFY_URL": "https://ntfy.sh/t"}, http=client)
        await sender.send(record(lines=lines))
        message = json.loads(calls[0].read())["message"]
        cut_at = 4096 - len(" (cut)")
        if 0x80 <= raw[cut_at] < 0xC0:  # a continuation byte: the cut would split a character
            splits += 1
        assert message == raw[:cut_at].decode("utf-8", errors="ignore") + " (cut)"
        assert chr(0xfffd) not in message and len(message.encode("utf-8")) <= 4096
    assert splits >= 1  # the test really did land inside a character


async def test_the_byte_cut_keeps_the_full_page_in_the_dashboard_note():
    lines = tuple(chr(0x6f22) * 100 for _ in range(40))  # 10 lines over the cap AND over 4096 bytes
    client, calls = capture()
    sender = make_sender(sink_cfg("ntfy", url_env="NTFY_URL"),
                         {"NTFY_URL": "https://ntfy.sh/t"}, http=client)
    await sender.send(record(lines=lines))
    message = json.loads(calls[0].read())["message"]
    note = "(cut: 10 more lines, full page in the dashboard)"
    assert message.endswith(note + "\nWritten by Clockbot, an AI agent.")  # the note still survives the byte cut; the signature rides after it
    assert " (cut) (cut: 10 more lines" in message  # the body cut, then the note
    assert len(message.encode("utf-8")) <= 4096


# ---- N5: a host that turns the loggers back on still never logs the URL or a secret ------------

@pytest.fixture
def loud_http_loggers():
    names = ("httpx", "httpcore", "httpcore.connection", "httpcore.http11")
    before = {n: logging.getLogger(n).level for n in names}
    yield names
    for n, level in before.items():
        logging.getLogger(n).setLevel(level)


def test_a_host_that_turns_httpx_back_on_still_never_logs_the_url(caplog, loud_http_loggers):
    client, calls = capture()
    sender = make_sender(sink_cfg("slack", url_env="SLACK_URL"),
                         {"SLACK_URL": "https://hooks.example.com/services/SECRETPATH?auth=TOK123"},
                         http=client)
    for name in loud_http_loggers:  # the host switches them on AFTER the sender was built
        logging.getLogger(name).setLevel(logging.DEBUG)
    with caplog.at_level(logging.DEBUG):
        result = asyncio.run(sender.send(record()))
    assert result.status == "sent"
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "HTTP Request" in text  # the logger really was on, so the check below means something
    assert "SECRETPATH" not in text and "TOK123" not in text


def test_a_secret_value_is_redacted_from_httpcore_style_records(caplog, loud_http_loggers):
    client, calls = capture()
    sender = make_sender(sink_cfg("webhook", url_env="HOOK_URL", secret_env="HOOK_SECRET"),
                         {"HOOK_URL": "https://h.example.com/x", "HOOK_SECRET": "s3cretvalue99"},
                         http=client)
    asyncio.run(sender.send(record()))  # the sender now knows its URL and secret
    for name in loud_http_loggers:
        logging.getLogger(name).setLevel(logging.DEBUG)
    with caplog.at_level(logging.DEBUG):
        logging.getLogger("httpcore.http11").debug("header value %s", "s3cretvalue99")
        logging.getLogger("httpcore.connection").debug("url %s", "https://other.example.com/PATHSECRET?auth=Q")
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "s3cretvalue99" not in text and "PATHSECRET" not in text and "auth=Q" not in text
    assert "other.example.com" in text  # the host stays: it names where the page went, not how


# ---- N6: invisible characters never sit raw in source; the extra ones are dropped ---------------

INVISIBLE = [0x200b, 0x2028, 0x2029, 0x202a, 0x202b, 0x202c, 0x202d, 0x202e,
             0x2066, 0x2067, 0x2068, 0x2069, 0xfeff, 0x2060, 0xe0041, 0xad, 0x3164]


@pytest.mark.parametrize("path", [SECTION_CLEAN, Path(__file__)])
def test_no_invisible_character_sits_raw_in_source(path):
    text = path.read_text(encoding="utf-8")
    assert not [hex(c) for c in INVISIBLE if chr(c) in text]


def test_word_joiners_tag_characters_soft_hyphens_and_fillers_are_dropped():
    junk = "".join(chr(c) for c in (0x2060, 0x2061, 0x2064, 0xe0041, 0xe007f, 0xad, 0x3164))
    assert clean_text("a" + junk + "b", 100) == "ab"
    assert clean_text(chr(0x200d).join("xy"), 100) == "x" + chr(0x200d) + "y"  # the ZWJ stays


# ---- N7: the webhook secret is trimmed like the URL ---------------------------------------------

async def test_a_webhook_secret_with_a_trailing_newline_signs_like_the_trimmed_secret():
    wall = 1764320000
    client, calls = capture()
    sender = make_sender(sink_cfg("webhook", url_env="HOOK_URL", secret_env="HOOK_SECRET"),
                         {"HOOK_URL": "https://h.example.com/x", "HOOK_SECRET": " s3cret\r\n"},
                         http=client, wall=lambda: wall)
    assert sender.check() is None
    result = await sender.send(record())
    assert result.status == "sent"
    raw = calls[0].read()
    headers = {k.lower(): v for k, v in calls[0].headers.items()}
    refusal, _ = generic.auth(raw, headers, {"auth": "hmac"}, "s3cret", float(wall))
    assert refusal is None  # the receiver, holding the clean secret, accepts it


async def test_a_blank_webhook_secret_counts_as_not_set():
    client, calls = capture()
    sender = make_sender(sink_cfg("webhook", url_env="HOOK_URL", secret_env="HOOK_SECRET"),
                         {"HOOK_URL": "https://h.example.com/x", "HOOK_SECRET": " \n"}, http=client)
    assert sender.check() == "env HOOK_SECRET not set"
    result = await sender.send(record())
    assert result.why == "env HOOK_SECRET not set" and calls == []


# ---- z30: the rule's edges -----------------------------------------------------------------------

@pytest.mark.parametrize("url,ok", [
    ("http://ntfy.internal/t", True), ("http://NTFY.INTERNAL./t", True),
    ("http://x.y.home.arpa/t", True), ("http://x.cluster.local/t", True),
    ("http://home.arpa/t", False),            # the suffix alone has no label before it
    ("http://internal/t", True),              # single label (a container name), not the suffix
    ("http://.internal/t", False),
    ("http://ntfy.internal.example.org/t", False),
    ("http://myinternal/t", True),            # single label
    ("http://a.myinternal/t", False),         # not a dot-boundary match
    ("http://ntfy.lan/t", False),
    ("http://100.64.0.0/t", True), ("http://100.127.255.255/t", True),
    ("http://100.63.255.255/t", False), ("http://100.128.0.0/t", False),
    ("http://169.254.0.1/t", True), ("http://169.253.255.255/t", False),
    ("http://[fe80::1%25eth0]/t", True), ("http://[febf::1]/t", True), ("http://[fec0::1]/t", False),
    ("http://[fdff::1]/t", True), ("http://[fe00::1]/t", False),
    ("http://[::ffff:100.64.0.1]/t", True), ("http://[::ffff:1.1.1.1]/t", False),
    ("https://anywhere.example.com/t", True),
])
def test_the_url_rule_edges(url, ok):
    assert (page_senders._url_problem(url) is None) is ok


@pytest.mark.parametrize("url", [
    "http://ntfy%25eth0/t",         # a zone on a single-label name
    "http://ntfy.internal%25eth0/t",  # a zone on a reserved-suffix name
    "http://example%25a.com/t",     # a zone inside a dotted name
])
def test_a_zone_on_a_host_name_is_a_bad_url_not_a_private_name(url):
    # a zone (`%25eth0`) belongs to an IPv6 address; on a name it is garbage, and without
    # this refusal `ntfy%25eth0` would pass as a single-label container name
    assert page_senders._url_problem(url) == "bad"


async def test_a_zone_on_a_host_name_is_refused_by_env_name_with_no_request():
    client, calls = capture()
    sender = make_sender(sink_cfg("slack", url_env="SLACK_URL"),
                         {"SLACK_URL": "http://ntfy%25eth0/hook"}, http=client)
    result = await sender.send(record())
    assert result.why == "bad url in env SLACK_URL" and calls == []
    assert "SLACK_URL" in sender.check()


def test_the_log_filter_covers_the_http2_loggers_too():
    # only matters if HTTP/2 is ever turned on: h2 and hpack log their own frames and headers
    for name in ("httpx", "httpcore", "httpcore.connection", "httpcore.http11",
                 "httpcore.http2", "httpcore.proxy", "httpcore.socks",
                 "h2", "h2.connection", "h2.stream", "hpack", "hpack.hpack", "hpack.table"):
        assert name in page_senders._HTTP_LOGGERS, name
        make_sender(sink_cfg("slack", url_env="SLACK_URL"), {})
        assert page_senders._REDACTOR in logging.getLogger(name).filters, name


def test_the_rule_uses_an_explicit_network_list_not_is_private():
    # 192.0.2.0/24 (documentation) and 198.18.0.0/15 (benchmarking) are `is_private` in the
    # standard library but are not private networks an owner runs a sink on
    assert page_senders._url_problem("http://192.0.2.10/t") == "rule"
    assert page_senders._url_problem("http://198.19.0.1/t") == "rule"
