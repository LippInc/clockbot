"""Fix round 1 (contract z29, z27): a send never raises, bad URLs are refused by name, an ntfy
message fits ntfy's byte limit, logs carry no URL at INFO, an injected client never follows a
redirect, and the cheap review LOWs (digit-only hosts, line endings, hidden characters,
newline-stuffed lines, the 25 s total, a title-only ntfy page).

Every test here was first run red against the code as it stood at c35f673 (see the return
note); none of them leaves loopback.
"""
from __future__ import annotations

import asyncio
import json
import logging

import httpx
import pytest

from clockbot.pages import clean_page, clean_text, make_sender
from clockbot.pages import senders as page_senders
from tests.pages._receiver import Receiver
from tests.pages.test_pages_unit import capture, record, sink_cfg, sleep_recorder  # noqa: F401

KINDS = (("ntfy", "NTFY_URL"), ("slack", "SLACK_URL"), ("webhook", "HOOK_URL"))

BAD_URLS = [
    "https://127.0.0.1:bad/t",          # not a port
    "https://127.0.0.1:0/t",            # port 0
    "https://127.0.0.1:99999/t",        # above 65535
    "https://xn--zz.invalid/t",         # a bad international domain name
    "https://",                         # no host
    "https://exa mple.com/t",           # a space inside the host
    "https://a.example.com/t\nX: 1",    # a newline inside, not around
]


# ---- M1: send() never raises; a bad URL is refused by env var name, no request ----------------

@pytest.mark.parametrize("url", BAD_URLS)
@pytest.mark.parametrize("kind,url_env", KINDS)
async def test_a_bad_url_is_refused_by_env_name_and_never_raises(kind, url_env, url):
    client, calls = capture()
    sender = make_sender(sink_cfg(kind, url_env=url_env), {url_env: url}, http=client)
    why = sender.check()
    assert why is not None and url_env in why  # check() names the env var
    result = await sender.send(record())  # must return, never raise
    assert result.status == "failed" and result.why == f"bad url in env {url_env}"
    assert result.attempts == 0 and calls == []
    shown = repr(result) + str(why)
    assert "example.com" not in shown and "127.0.0.1" not in shown and "xn--" not in shown


@pytest.mark.parametrize("kind,url_env", KINDS)
async def test_whitespace_around_a_url_value_is_stripped(kind, url_env):
    for padded in ("http://127.0.0.1:1/hook\n", "\thttp://127.0.0.1:1/hook\r\n", " http://127.0.0.1:1/hook "):
        client, calls = capture()
        sender = make_sender(sink_cfg(kind, url_env=url_env), {url_env: padded}, http=client)
        assert sender.check() is None
        result = await sender.send(record())
        assert result.status == "sent" and len(calls) == 1
        assert "\n" not in str(calls[0].url) and " " not in str(calls[0].url)


async def test_a_blank_url_value_counts_as_not_set():
    client, calls = capture()
    sender = make_sender(sink_cfg("slack", url_env="SLACK_URL"), {"SLACK_URL": " \n"}, http=client)
    assert sender.check() == "env SLACK_URL not set"
    result = await sender.send(record())
    assert result.why == "env SLACK_URL not set" and calls == []


def test_check_is_quiet_for_good_config_and_names_a_refused_rule(tmp_path):
    ok = make_sender(sink_cfg("slack", url_env="SLACK_URL"), {"SLACK_URL": "https://hooks.example.com/x"})
    assert ok.check() is None
    rule = make_sender(sink_cfg("slack", url_env="SLACK_URL"), {"SLACK_URL": "http://hooks.example.com/x"})
    assert "SLACK_URL" in rule.check() and "http only" in rule.check()
    hook = make_sender(sink_cfg("webhook", url_env="HOOK_URL", secret_env="HOOK_SECRET"),
                       {"HOOK_URL": "https://h.example.com/x"})
    assert hook.check() == "env HOOK_SECRET not set"
    gone = make_sender(sink_cfg("file", path=str(tmp_path / "nope" / "p.jsonl")), {})
    assert gone.check() == "folder missing"
    assert make_sender(sink_cfg("file", path=str(tmp_path / "p.jsonl")), {}).check() is None
    notopic = make_sender(sink_cfg("ntfy", url_env="NTFY_URL"), {"NTFY_URL": "https://ntfy.sh/"})
    assert "NTFY_URL" in notopic.check()


@pytest.mark.parametrize("kind,url_env", KINDS)
async def test_an_exception_from_the_transport_is_a_failed_result_naming_the_class(kind, url_env):
    async def handler(request):
        raise ValueError("https://hooks.example.com/services/SECRETPATH")  # carries the URL

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    sender = make_sender(sink_cfg(kind, url_env=url_env),
                         {url_env: "https://hooks.example.com/services/SECRETPATH"}, http=client)
    result = await sender.send(record())
    assert result.status == "failed" and result.why == "error ValueError"
    assert result.attempts == 1  # a local error is not retried
    assert "SECRETPATH" not in repr(result)


async def test_an_exception_while_building_the_request_is_a_failed_result():
    class Broken(httpx.AsyncClient):
        def build_request(self, *a, **k):
            raise RuntimeError("boom https://x.example.com/SECRETPATH")

    sender = make_sender(sink_cfg("slack", url_env="SLACK_URL"),
                         {"SLACK_URL": "https://hooks.example.com/SECRETPATH"}, http=Broken())
    result = await sender.send(record())
    assert result.status == "failed" and result.why == "error RuntimeError"
    assert "SECRETPATH" not in repr(result)


async def test_a_bad_record_is_a_failed_result_not_a_crash():
    client, calls = capture()
    sender = make_sender(sink_cfg("slack", url_env="SLACK_URL"),
                         {"SLACK_URL": "https://hooks.example.com/x"}, http=client)
    result = await sender.send(record(lines=(1, None)))  # not strings: clean_text raises
    assert result.status == "failed" and result.why.startswith("error ") and calls == []


def test_a_sender_used_on_a_second_event_loop_returns_instead_of_raising():
    with Receiver() as rx:
        sender = make_sender(sink_cfg("slack", url_env="SLACK_URL"), {"SLACK_URL": f"{rx.url}/h"})
        first = asyncio.run(sender.send(record()))
        second = asyncio.run(sender.send(record()))  # the built client's pool belongs to a dead loop
    assert first.status == "sent"
    assert second.status in ("sent", "failed")  # an answer either way, never an exception


# ---- M2: an ntfy message fits 4096 bytes ------------------------------------------------------

@pytest.mark.parametrize("ch", ["漢", "\U0001f525", "é"])
async def test_an_ntfy_message_is_cut_to_4096_utf8_bytes_on_a_character_boundary(ch):
    client, calls = capture()
    sender = make_sender(sink_cfg("ntfy", url_env="NTFY_URL"), {"NTFY_URL": "https://ntfy.sh/t"}, http=client)
    await sender.send(record(lines=tuple(ch * 100 for _ in range(30))))
    message = json.loads(calls[0].read())["message"]
    raw = message.encode("utf-8")
    assert len(raw) <= 4096 and raw.decode("utf-8") == message  # valid UTF-8, no split character
    assert message.endswith("(cut)")
    assert len(raw) > 4000  # it used the room it had


async def test_a_short_ntfy_message_is_not_touched_and_a_title_only_page_has_a_body():
    client, calls = capture()
    sender = make_sender(sink_cfg("ntfy", url_env="NTFY_URL"), {"NTFY_URL": "https://ntfy.sh/t"}, http=client)
    await sender.send(record(lines=("a", "b")))
    assert json.loads(calls[0].read())["message"] == "a\nb"
    await sender.send(record(title="Disk is full", lines=()))
    payload = json.loads(calls[1].read())
    assert payload["message"] == "Disk is full"  # not ntfy's default body "triggered"


# ---- M3 (z27): root logging at INFO, httpx/httpcore at WARNING, no record filtered -------------

def test_no_url_reaches_a_log_at_root_info_with_the_z27_logger_setting(caplog):
    for name in ("httpx", "httpcore"):
        logging.getLogger(name).setLevel(logging.NOTSET)  # as a host that never set them
    client, calls = capture(status=200)
    sender = make_sender(sink_cfg("slack", url_env="SLACK_URL"),
                         {"SLACK_URL": "https://hooks.example.com/services/SECRETWEBHOOKPART"}, http=client)
    with caplog.at_level(logging.INFO):  # root at INFO, every record kept
        result = asyncio.run(sender.send(record()))
    assert result.status == "sent" and len(calls) == 1
    for name in ("httpx", "httpcore"):
        assert logging.getLogger(name).level == logging.WARNING  # what make_sender set (z27)
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "SECRETWEBHOOKPART" not in text and "hooks.example.com" not in text


# ---- M4 (z29): an injected client is used as given, but never follows a redirect ---------------

async def test_an_injected_client_that_follows_redirects_still_gets_one_request_per_page():
    seen: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.host)
        return httpx.Response(302, headers={"Location": "https://elsewhere.example.org/x"})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=True)
    sender = make_sender(sink_cfg("slack", url_env="SLACK_URL"),
                         {"SLACK_URL": "https://hooks.example.com/x"}, http=client)
    result = await sender.send(record())
    assert result.status == "failed" and result.why == "redirect not followed"
    assert seen == ["hooks.example.com"]  # the other host never saw a request


async def test_a_302_to_another_host_leaves_that_host_with_zero_requests():
    with Receiver() as target, Receiver(script=[(302, {}, b"")]) as hook:
        hook._script[:] = [(302, {"Location": f"{target.url}/stolen"}, b"")]
        sender = make_sender(sink_cfg("slack", url_env="SLACK_URL"), {"SLACK_URL": f"{hook.url}/h"})
        result = await sender.send(record())
        await sender.aclose()
        assert result.why == "redirect not followed" and hook.count() == 1
        assert target.count() == 0


# ---- L1, L3, L6, L8, L12b ---------------------------------------------------------------------

@pytest.mark.parametrize("url", ["http://134744072/t", "http://0x08080808/t", "http://0x7f000001/t"])
async def test_a_digit_only_host_is_not_a_single_label_name(url):
    client, calls = capture()
    sender = make_sender(sink_cfg("slack", url_env="SLACK_URL"), {"SLACK_URL": url}, http=client)
    result = await sender.send(record())
    assert result.why == page_senders.URL_WHY and calls == []


async def test_the_file_sink_writes_plain_newlines_on_every_os(tmp_path):
    path = tmp_path / "p.jsonl"
    await make_sender(sink_cfg("file", path=str(path)), {}).send(record())
    data = path.read_bytes()
    assert data.endswith(b"}\n") and b"\r" not in data


def test_hidden_and_line_breaking_characters_are_dropped():
    assert clean_text("a\u202eb\u200bc\ufeffd\u2028e\u2029f", 100) == "abcdef"
    assert clean_text("ab\u2028cd", 100, single_line=True) == "abcd"
    joined = "\U0001f468‍\U0001f469 ok"
    assert clean_text(joined, 100) == joined  # a joiner inside an emoji stays


def test_newlines_inside_one_line_count_toward_the_30_line_cap():
    title, lines, dropped = clean_page("t", ["\n".join("x" for _ in range(141))])
    assert len(lines) == 30 and dropped == 111  # 141 visual lines, 30 kept
    assert all("\n" not in line for line in lines)


async def test_the_25_second_total_stops_a_second_attempt(sleep_recorder):  # noqa: F811
    now = [0.0]
    calls = []

    async def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        now[0] += 26.0  # the first attempt "took" 26 s of the clock
        return httpx.Response(503)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    sender = make_sender(sink_cfg("slack", url_env="SLACK_URL"),
                         {"SLACK_URL": "https://hooks.example.com/x"}, http=client,
                         clock=lambda: now[0])
    result = await sender.send(record())
    assert result.status == "failed" and result.why == "http 503"
    assert len(calls) == 1 and result.attempts == 1  # no second request past 25 s
    assert result.took_s >= 25


async def test_a_pasted_url_in_an_env_name_is_never_echoed():
    client, calls = capture()
    sender = make_sender(sink_cfg("slack", url_env="https://hooks.example.com/SECRETPATH"), {}, http=client)
    result = await sender.send(record())
    assert result.why == "env <name> not set" and "SECRETPATH" not in repr(result)
    assert "SECRETPATH" not in sender.check()
