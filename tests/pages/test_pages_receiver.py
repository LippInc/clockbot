"""Page-sender wire tests: the exact bytes a real local receiver gets from each sink.

The receiver is a threaded http.server on 127.0.0.1 (ephemeral port, see _receiver.py);
the senders use the client this module builds for them (no injection), so these tests
prove the whole path: the URL rule, the cleaning, the escaping, the signature, and what
never lands in a header. No test here reaches beyond loopback.
"""
from __future__ import annotations

import json
import socket
import time

import pytest

from clockbot.pages import make_sender
from clockbot.pages import senders as page_senders
from tests.pages._receiver import Receiver
from clockbot.alerts.adapters import generic

from tests.pages.test_pages_unit import record, sink_cfg


SECRET = "wire-test-secret"


def assert_clean_headers(rx: Receiver) -> None:
    """No header name or value the receiver saw may carry CR or LF: a control character
    in page text must never survive into the request head."""
    for req in rx.requests:
        for name, value in req["headers"].items():
            assert "\r" not in name and "\n" not in name
            assert "\r" not in value and "\n" not in value


async def test_ntfy_bytes_on_the_wire():
    with Receiver() as rx:
        sender = make_sender(sink_cfg("ntfy", url_env="NTFY_URL"),
                             {"NTFY_URL": f"http://127.0.0.1:{rx.port}/mytopic?auth=tok321"})
        result = await sender.send(record(kind="your_turn"))
        await sender.aclose()
    assert result.status == "sent" and rx.count() == 1
    req = rx.requests[0]
    assert req["method"] == "POST"
    # JSON publish goes to the root URL; the auth query parameter kept riding along
    assert req["path"] == "/?auth=tok321"
    payload = json.loads(req["body"])
    assert payload["topic"] == "mytopic"
    assert payload["priority"] == 5  # your_turn
    assert payload["title"] == "High error rate"
    assert payload["message"] == "web errors at 12%\nrunbook: restart_web"
    names = {name.lower(): value for name, value in req["headers"].items()}
    assert names.get("content-type") == "application/json"
    assert_clean_headers(rx)


async def test_a_title_carrying_crlf_never_lands_a_header_at_the_receiver():
    with Receiver() as rx:
        sender = make_sender(sink_cfg("ntfy", url_env="NTFY_URL"),
                             {"NTFY_URL": f"http://127.0.0.1:{rx.port}/mytopic"})
        result = await sender.send(record(title="bad\r\nX-Evil: 1"))
        await sender.aclose()
    assert result.status == "sent" and rx.count() == 1
    names = {name.lower() for name in rx.requests[0]["headers"]}
    assert "x-evil" not in names  # the injected header never materialised
    assert json.loads(rx.requests[0]["body"])["title"] == "badX-Evil: 1"  # cleaned, not dropped
    assert_clean_headers(rx)


async def test_slack_bytes_on_the_wire():
    with Receiver() as rx:
        sender = make_sender(sink_cfg("slack", url_env="SLACK_URL"),
                             {"SLACK_URL": f"http://127.0.0.1:{rx.port}/services/hooks/x"})
        result = await sender.send(record(title="<!channel> pay now", lines=("a & b < c",)))
        await sender.aclose()
    assert result.status == "sent" and rx.count() == 1
    req = rx.requests[0]
    assert req["method"] == "POST" and req["path"] == "/services/hooks/x"
    payload = json.loads(req["body"])
    assert set(payload) == {"text"}
    assert payload["text"] == "&lt;!channel&gt; pay now\na &amp; b &lt; c"
    assert_clean_headers(rx)


async def test_webhook_bytes_on_the_wire():
    with Receiver() as rx:
        sender = make_sender(sink_cfg("webhook", url_env="HOOK_URL", secret_env="HOOK_SECRET"),
                             {"HOOK_URL": f"http://127.0.0.1:{rx.port}/page",
                              "HOOK_SECRET": SECRET})
        result = await sender.send(record())
        await sender.aclose()
    assert result.status == "sent" and rx.count() == 1
    req = rx.requests[0]
    assert req["method"] == "POST" and req["path"] == "/page"
    payload = json.loads(req["body"])
    assert payload["version"] == 1 and payload["incident_id"] == "inc-abc123"
    assert payload["lines"] == ["web errors at 12%", "runbook: restart_web"]
    assert payload["key"] == "idem-key-12345" and payload["source"] == "incident"
    # the receiver's verdict comes from the generic source's own verifier
    refusal, replay_key = generic.auth(req["body"], req["headers"], {"auth": "hmac"},
                                       SECRET, time.time())
    assert refusal is None and replay_key is not None
    # and the verifier bites: a wrong secret and a tampered body must both fail
    refusal, _ = generic.auth(req["body"], req["headers"], {"auth": "hmac"},
                              "not-the-secret", time.time())
    assert refusal == "bad_signature"
    tampered = req["body"] + b"x"
    refusal, _ = generic.auth(tampered, req["headers"], {"auth": "hmac"}, SECRET, time.time())
    assert refusal == "bad_signature"
    assert_clean_headers(rx)


def test_the_receiver_instrument_sees_an_injected_header():
    """Feed the instrument a known-bad: a hand-rolled request with an X-Evil header must
    be recorded, so the no-header assertions above are live checks, not vacuous ones."""
    with Receiver() as rx:
        raw = (f"POST /probe HTTP/1.1\r\nHost: 127.0.0.1:{rx.port}\r\n"
               "Content-Length: 2\r\nX-Title: bad\r\nX-Evil: 1\r\n\r\nhi").encode()
        with socket.create_connection(("127.0.0.1", rx.port), timeout=5) as sock:
            sock.sendall(raw)
            sock.recv(4096)
        deadline = time.monotonic() + 5
        while rx.count() == 0 and time.monotonic() < deadline:
            time.sleep(0.02)
    assert rx.count() == 1
    assert rx.requests[0]["headers"].get("X-Evil") == "1"


async def test_an_http_url_to_a_public_name_never_reaches_the_wire():
    with Receiver() as rx:
        sender = make_sender(sink_cfg("slack", url_env="SLACK_URL"),
                             {"SLACK_URL": "http://public.example.com/hook"})
        result = await sender.send(record())
        await sender.aclose()
        assert result.status == "failed"
        assert result.why == page_senders.URL_WHY
        assert result.attempts == 0
        assert rx.count() == 0  # refused before any request existed
