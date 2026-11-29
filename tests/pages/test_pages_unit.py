"""Page sender unit tests: the clean/cap rules, the file sink, the HTTP loop and the URL rule.

The negative cases come first and the instruments are fed known-bads: every rule here has
a plant shown red in the lane's return note (escaping off, cleaning off, the URL in a
why, redirects followed, the overall deadline dropped, the Retry-After cap off, the URL rule
dropped, the signature over the body without the timestamp). No test leaves loopback:
the HTTP sinks run against httpx.MockTransport or a local receiver, and the only real
sockets are 127.0.0.1.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import socket
import threading
import time
from types import SimpleNamespace

import httpx
import pytest

from clockbot.pages import (PageRecord, clean_page, clean_text, cut_note_line,
                            make_sender)
from clockbot.pages import senders as page_senders
from tests.pages._receiver import Receiver
from clockbot.alerts.adapters import generic


# ---- helpers ------------------------------------------------------------------------------

def record(**over) -> PageRecord:
    base = dict(incident_id="inc-abc123", kind="decision", title="High error rate",
                lines=("web errors at 12%", "runbook: restart_web"),
                key="idem-key-12345", source="incident", at=1764320000.0)
    base.update(over)
    return PageRecord(**base)


def sink_cfg(kind, path=None, url_env=None, secret_env=None) -> SimpleNamespace:
    return SimpleNamespace(kind=kind, path=path, url_env=url_env, secret_env=secret_env)


def capture(status=200, headers=None, body=b"ok"):
    """An injected client on httpx.MockTransport; `calls` records every request."""
    calls: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        await request.aread()
        calls.append(request)
        return httpx.Response(status, headers=headers or {}, content=body)

    return httpx.AsyncClient(transport=httpx.MockTransport(handler)), calls


async def send_and_capture(cfg, env, status=200, headers=None, body=b"ok"):
    client, calls = capture(status, headers, body)
    sender = make_sender(cfg, env, http=client)
    result = await sender.send(record())
    return result, calls


@pytest.fixture
def sleep_recorder(monkeypatch):
    """Replace the retry delay with a recorder, so Retry-After assertions stay instant."""
    seen: list[float] = []

    async def fake_sleep(delay: float) -> None:
        seen.append(delay)

    monkeypatch.setattr(page_senders, "_sleep", fake_sleep)
    return seen


class DripServer:
    """A raw loopback server: the first `full_after` connections get a slow answer, later
    connections an instant 200. Slow answer = the response head never starts (one
    dribbled byte every `interval_s`), or with `drip_body` a complete head followed by a
    body that dribbles one byte per `interval_s` — every phase-level read succeeds fast
    while the request as a whole crawls, which is exactly the shape httpx's phase
    timeouts miss and the whole-request deadline must catch."""

    def __init__(self, interval_s: float = 2.0, full_after: int = 1,
                 drip_body: bool = False, drip_head: bool = False,
                 body_status: int = 200) -> None:
        self._interval = interval_s
        self._full_after = full_after
        self._drip_body = drip_body
        self._drip_head = drip_head
        self._body_status = body_status
        self._seen = 0
        self._stop = threading.Event()
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(4)
        self.port: int = self._sock.getsockname()[1]
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self) -> None:
        self._sock.settimeout(0.2)
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            self._seen += 1
            threading.Thread(target=self._handle, args=(conn, self._seen - 1),
                             daemon=True).start()

    def _handle(self, conn: socket.socket, index: int) -> None:
        try:
            conn.settimeout(30)
            buf = b""
            while b"\r\n\r\n" not in buf:
                chunk = conn.recv(4096)
                if not chunk:
                    return
                buf += chunk
            head, _, rest = buf.partition(b"\r\n\r\n")  # the body may ride this same segment
            length = 0
            try:
                for line in head.split(b"\r\n"):
                    if line.lower().startswith(b"content-length:"):
                        length = int(line.split(b":", 1)[1].strip() or 0)
            except ValueError:
                return
            body = rest[:length]
            while len(body) < length:
                chunk = conn.recv(min(length - len(body), 4096))
                if not chunk:
                    return
                body += chunk
            if index >= self._full_after:
                conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
                return
            if self._drip_body:
                # full head, then a 20-byte body one byte per interval: ~40 s of healthy
                # reads for a request that should have died at its 10 s deadline
                conn.sendall(f"HTTP/1.1 {self._body_status} X\r\nContent-Length: 20\r\n\r\n".encode())
                sent = 0
                while sent < 20 and not self._stop.wait(self._interval):
                    conn.sendall(b".")
                    sent += 1
                return
            if self._drip_head:
                # a VALID head, one byte per interval, never finished: every read succeeds
                # in time (httpx's read timeout is per read) while the head never completes.
                # (The old "." bytes were not HTTP at all: h11 refused them at once.)
                for byte in b"HTTP/1.1 200 OK\r\nX-Pad: " + b"a" * 200:
                    if self._stop.wait(self._interval):
                        return
                    conn.sendall(bytes([byte]))
                return
            while not self._stop.wait(self._interval):
                conn.sendall(b".")  # not HTTP: the peer is refused at once
        except OSError:
            pass
        finally:
            try:
                conn.close()
            except OSError:
                pass

    @property
    def connections(self) -> int:
        return self._seen

    def close(self) -> None:
        self._stop.set()
        self._thread.join(timeout=3)
        self._sock.close()


def a_closed_port() -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


# ---- record and clean: the shape every sink receives --------------------------------------

def test_from_page_record_reads_the_jsonl_record_and_the_webhook_shape():
    jsonl = PageRecord.from_page_record({"ts": 1764320000.5, "incident_id": "inc-abc123",
                                         "kind": "fyi", "title": "t", "lines": ["a", "b"],
                                         "sink": "local on-call sink", "signed": "Clockbot (an AI agent)"})
    assert jsonl.at == 1764320000.5 and jsonl.key == "" and jsonl.source == ""
    assert jsonl.lines == ("a", "b") and jsonl.kind == "fyi"
    rich = PageRecord.from_page_record({"at": 1, "incident_id": "inc-abc123", "kind": "decision",
                                        "title": "t", "lines": [], "key": "idem-key-12345",
                                        "source": "intake"})
    assert rich.at == 1.0 and rich.key == "idem-key-12345" and rich.source == "intake"


def test_clean_text_drops_controls_keeps_newlines_and_replaces_lone_surrogates():
    assert clean_text("a\x00b\x07c\td\re\nf", 100) == "abcde\nf"  # tab and \r are controls too
    assert clean_text("ok \ud800 broken", 100) == "ok � broken"  # lone surrogate
    assert "\n" in clean_text("line1\nline2", 100)
    assert clean_text("bad\r\nX-Evil: 1", 100, single_line=True) == "badX-Evil: 1"


def test_clean_text_cuts_to_max_len_with_the_cut_marker():
    out = clean_text("x" * 500, 200)
    assert len(out) == 200 and out.endswith(" (cut)")
    assert clean_text("short", 200) == "short"  # no marker without a cut


def test_clean_page_caps_lines_and_the_whole_message_with_a_counted_note():
    title, lines, dropped = clean_page("t", ["word" * 100] + ["l"] * 40)
    assert len(lines[0]) == 300 and lines[0].endswith(" (cut)")  # per-line cap
    assert len(lines) <= 30 and dropped == 11  # 40 + 1 over the 30-line cap
    title, lines, dropped = clean_page("t", ["y" * 290] * 20)  # 20 x ~291 > 3500: pops lines
    assert dropped > 0 and len("\n".join(lines)) <= 3500
    assert clean_page("t", ["a", "b"])[2] == 0  # nothing dropped, no note


def test_clean_page_cuts_the_title_and_counts_dropped_lines():
    title, lines, dropped = clean_page("t" * 250, ["a"])
    assert len(title) == 200 and title.endswith(" (cut)")
    title, lines, dropped = clean_page("t", ["a"] * 31)
    assert dropped == 1 and len(lines) == 30
    assert cut_note_line(1) == "(cut: 1 more lines, full page in the dashboard)"


# ---- env values are read at send time, and a missing one fails before any request ---------

async def test_an_unset_or_empty_env_fails_the_page_before_any_request():
    for kind, url_env in (("ntfy", "NTFY_URL"), ("slack", "SLACK_URL"), ("webhook", "HOOK_URL")):
        client, calls = capture()
        sender = make_sender(sink_cfg(kind, url_env=url_env), {}, http=client)
        result = await sender.send(record())
        assert result.status == "failed" and result.why == f"env {url_env} not set"
        assert result.attempts == 0 and result.sink == kind and calls == []
        client2, calls2 = capture()
        sender = make_sender(sink_cfg(kind, url_env=url_env), {url_env: ""}, http=client2)
        result = await sender.send(record())
        assert result.why == f"env {url_env} not set" and calls2 == []


async def test_env_is_read_at_send_time_not_at_make_sender_time():
    client, calls = capture()
    env = {"NTFY_URL": ""}
    sender = make_sender(sink_cfg("ntfy", url_env="NTFY_URL"), env, http=client)
    first = await sender.send(record())
    env["NTFY_URL"] = "https://127.0.0.1:1/mytopic"  # set between pages: the next send uses it
    second = await sender.send(record())
    assert first.why == "env NTFY_URL not set" and second.status == "sent" and len(calls) == 1


async def test_the_webhook_needs_its_secret_at_send_time_too():
    client, calls = capture()
    sender = make_sender(sink_cfg("webhook", url_env="HOOK_URL", secret_env="HOOK_SECRET"),
                         {"HOOK_URL": "http://127.0.0.1:1/hook"}, http=client)
    result = await sender.send(record())
    assert result.why == "env HOOK_SECRET not set" and calls == []


# ---- the file sink -------------------------------------------------------------------------

async def test_the_file_sink_appends_one_json_line_per_page(tmp_path):
    path = tmp_path / "pages.jsonl"
    sender = make_sender(sink_cfg("file", path=str(path)), {})
    first = await sender.send(record())
    second = await sender.send(record(kind="fyi", title="second"))
    assert first.status == "sent" and second.status == "sent"
    assert first.attempts == 1 and first.sink == "file" and first.http_status is None
    lines = path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    loaded = [json.loads(line) for line in lines]
    assert loaded[0]["incident_id"] == "inc-abc123" and loaded[0]["kind"] == "decision"
    assert loaded[0]["lines"] == ["web errors at 12%", "runbook: restart_web"]
    assert loaded[0]["key"] == "idem-key-12345" and loaded[0]["at"] == 1764320000.0
    assert loaded[1]["title"] == "second"


async def test_the_file_sink_refuses_a_missing_folder_loudly(tmp_path):
    path = tmp_path / "no-such-folder" / "pages.jsonl"
    sender = make_sender(sink_cfg("file", path=str(path)), {})
    result = await sender.send(record())
    assert result.status == "failed" and result.why == "folder missing"
    assert not path.exists()


async def test_a_new_file_is_created_0600_where_the_os_supports_it(tmp_path):
    path = tmp_path / "new.jsonl"
    sender = make_sender(sink_cfg("file", path=str(path)), {})
    result = await sender.send(record())
    assert result.status == "sent"
    if os.name != "posix":
        # Windows has no POSIX mode bits: stat() reports 0o666 or 0o444 whatever the open
        # call asked for, so there is nothing true to assert about 0600 here. It is
        # asserted on POSIX (the server, CI), where this test is red if the mode is wrong.
        pytest.skip("file mode 0600 is only observable on POSIX; checked on the server")
    assert (path.stat().st_mode & 0o777) == 0o600


# ---- ntfy: the JSON publish form -----------------------------------------------------------

async def test_ntfy_publishes_json_to_the_root_url_and_keeps_the_auth_query():
    # ntfy's docs: JSON publish goes to the root URL, never the topic URL; the auth query
    # parameter keeps riding the request.
    result, calls = await send_and_capture(
        sink_cfg("ntfy", url_env="NTFY_URL"),
        {"NTFY_URL": "https://ntfy.sh/mytopic?auth=TOKEN123"})
    assert result.status == "sent" and result.http_status == 200 and len(calls) == 1
    request = calls[0]
    assert request.url.scheme == "https" and request.url.host == "ntfy.sh"
    assert request.url.path == "/"
    assert request.url.params.get("auth") == "TOKEN123"  # the token moved with the request
    payload = json.loads(request.read())
    assert payload["topic"] == "mytopic" and payload["priority"] == 4  # decision
    assert payload["title"] == "High error rate"
    assert payload["message"] == "web errors at 12%\nrunbook: restart_web"


async def test_ntfy_under_a_path_prefix_keeps_the_prefix_on_the_root_url():
    # a server mounted at https://host/prefix/: its root URL is /prefix/, the topic the last segment
    result, calls = await send_and_capture(
        sink_cfg("ntfy", url_env="NTFY_URL"), {"NTFY_URL": "https://host.example.com/pre/fix/mytopic"})
    assert result.status == "sent"
    assert calls[0].url.path == "/pre/fix/"
    assert json.loads(calls[0].read())["topic"] == "mytopic"


async def test_ntfy_priority_follows_the_page_kind():
    client, calls = capture()
    sender = make_sender(sink_cfg("ntfy", url_env="NTFY_URL"),
                         {"NTFY_URL": "https://ntfy.sh/t"}, http=client)
    for kind, priority in (("your_turn", 5), ("decision", 4), ("fyi", 3)):
        await sender.send(record(kind=kind))
    assert [json.loads(call.read())["priority"] for call in calls] == [5, 4, 3]


async def test_ntfy_without_a_topic_fails_and_an_empty_page_still_sends():
    client, calls = capture()
    sender = make_sender(sink_cfg("ntfy", url_env="NTFY_URL"),
                         {"NTFY_URL": "https://ntfy.example.com/?auth=x"}, http=client)
    result = await sender.send(record())
    assert result.why == "not a topic url" and calls == []
    client2, calls2 = capture()
    sender2 = make_sender(sink_cfg("ntfy", url_env="NTFY_URL"),
                          {"NTFY_URL": "https://ntfy.sh/t"}, http=client2)
    result = await sender2.send(record(title="", lines=()))
    assert result.status == "sent"
    payload = json.loads(calls2[0].read())
    assert set(payload) == {"topic", "priority"}  # no empty title or message sent


# ---- slack: the documented escaping --------------------------------------------------------

async def test_slack_escapes_ampersands_and_angle_brackets():
    # Slack's "Escaping text": & -> &amp;, < -> &lt;, > -> &gt;. Page text holding
    # <!channel> or <@U123> arrives as text, never as a ping.
    client, calls = capture()
    sender = make_sender(sink_cfg("slack", url_env="SLACK_URL"),
                         {"SLACK_URL": "http://127.0.0.1:1/hook"}, http=client)
    await sender.send(record(title="<!channel> pay now", lines=("a & b < c",)))
    text = json.loads(calls[0].read())["text"]
    assert text.startswith("&lt;!channel&gt; pay now")
    assert "a &amp; b &lt; c" in text


async def test_slack_reads_exactly_200_as_sent():
    result, calls = await send_and_capture(sink_cfg("slack", url_env="SLACK_URL"),
                                           {"SLACK_URL": "http://127.0.0.1:1/hook"}, status=200)
    assert result.status == "sent" and result.attempts == 1
    result, calls = await send_and_capture(sink_cfg("slack", url_env="SLACK_URL"),
                                           {"SLACK_URL": "http://127.0.0.1:1/hook"}, status=201)
    assert result.status == "failed" and result.why == "http 201" and result.attempts == 1


# ---- webhook: the body and the generic source's own verifier -------------------------------

async def test_the_webhook_body_and_signature_match_the_generic_source_verifier():
    wall = 1764320000
    client, calls = capture()
    sender = make_sender(sink_cfg("webhook", url_env="HOOK_URL", secret_env="HOOK_SECRET"),
                         {"HOOK_URL": "https://hooks.example.com/x", "HOOK_SECRET": "s3cret"},
                         http=client, wall=lambda: wall)
    result = await sender.send(record())
    assert result.status == "sent"
    raw = calls[0].read()
    payload = json.loads(raw)
    assert payload == {"version": 1, "incident_id": "inc-abc123", "kind": "decision",
                       "title": "High error rate", "lines": ["web errors at 12%",
                       "runbook: restart_web"], "key": "idem-key-12345", "source": "incident",
                       "at": 1764320000.0, "signed": "Clockbot (an AI agent)"}
    headers = {name.lower(): value for name, value in calls[0].headers.items()}
    assert headers["x-clockbot-timestamp"] == str(wall)
    # the same verifier the generic alert source uses must accept what we send
    refusal, replay_key = generic.auth(raw, headers, {"auth": "hmac"}, "s3cret", float(wall))
    assert refusal is None and replay_key is not None
    refusal, _ = generic.auth(raw, headers, {"auth": "hmac"}, "wrong-secret", float(wall))
    assert refusal == "bad_signature"


async def test_the_webhook_sends_no_signature_headers_without_a_secret():
    client, calls = capture()
    sender = make_sender(sink_cfg("webhook", url_env="HOOK_URL"),
                         {"HOOK_URL": "http://127.0.0.1:1/hook"}, http=client)
    result = await sender.send(record())
    assert result.status == "sent"
    headers = dict(calls[0].headers)
    assert "X-Clockbot-Signature" not in headers and "X-Clockbot-Timestamp" not in headers


async def test_the_webhook_body_carries_the_cleaned_page_and_the_cut_line():
    client, calls = capture()
    sender = make_sender(sink_cfg("webhook", url_env="HOOK_URL"),
                         {"HOOK_URL": "http://127.0.0.1:1/hook"}, http=client)
    await sender.send(record(title="t\r\nbad", lines=[str(n) for n in range(40)]))
    payload = json.loads(calls[0].read())
    assert payload["title"] == "tbad"  # cleaned: no control characters ride out
    assert len(payload["lines"]) == 31
    assert payload["lines"][-1] == "(cut: 10 more lines, full page in the dashboard)"


# ---- the URL rule --------------------------------------------------------------------------

@pytest.mark.parametrize("url", [
    "http://example.com/t", "http://8.8.8.8/t", "http://192.0.2.10/t", "http://[2001:db8::1]/t",
    "ftp://127.0.0.1/t",
    # z30: only the reserved private suffixes, never a look-alike or a bare .lan
    "http://ntfy.lan/t", "http://ntfy.monitoring/t", "http://evil.internal.example.com/t", "http://a..local/t",
    "http://internal.example.com/t", "http://localhost.example.com/t",
    # outside the explicit networks (not is_private): documentation, benchmarking, CGNAT's
    # neighbours, site-local, a mapped public address, a public 172 neighbour
    "http://198.18.0.1/t", "http://100.128.0.1/t", "http://100.63.255.255/t",
    "http://172.32.0.1/t", "http://169.255.0.1/t", "http://[fec0::1]/t",
    "http://[::ffff:8.8.8.8]/t", "http://[2001:db8::1%25eth0]/t", "http://0.0.0.0/t",
])
async def test_http_is_refused_unless_loopback_private_or_single_label(url):
    client, calls = capture()
    sender = make_sender(sink_cfg("ntfy", url_env="NTFY_URL"), {"NTFY_URL": url}, http=client)
    result = await sender.send(record())
    assert result.status == "failed"
    assert result.why == page_senders.URL_WHY
    assert result.attempts == 0 and calls == []


@pytest.mark.parametrize("url", [
    "https://ntfy.sh/t", "https://anywhere.example.com/t",
    "http://127.0.0.1:8080/t", "http://localhost/t", "http://10.1.2.3/t",
    "http://172.16.0.9/t", "http://172.31.255.254/t", "http://192.168.1.20/t",
    "http://ntfy/t", "http://[::1]/t",
    # z30: carrier-grade NAT (Tailscale), IPv4 link-local, IPv6 unique-local and link-local
    # (a zone id is allowed), a mapped private address, and the reserved private suffixes,
    # any case, with or without the root dot
    "http://100.64.0.1/t", "http://100.127.255.254/t", "http://169.254.1.1/t",
    "http://[fd00::1]/t", "http://[fc00::5]/t", "http://[fe80::1]/t", "http://[fe80::1%25eth0]/t",
    "http://[::ffff:10.0.0.1]/t",
    "http://ntfy.internal/t", "http://NTFY.Internal./t", "http://ntfy.home.arpa/t",
    "http://ntfy.local/t", "http://ntfy.monitoring.svc.cluster.local/t",
    "http://ntfy./t",
])
async def test_https_anywhere_and_http_to_private_hosts_are_allowed(url):
    client, calls = capture()
    sender = make_sender(sink_cfg("ntfy", url_env="NTFY_URL"), {"NTFY_URL": url}, http=client)
    result = await sender.send(record())
    assert result.status == "sent" and len(calls) == 1


# ---- the HTTP loop: redirects, retries, deadlines, leaks -----------------------------------

async def test_a_redirect_is_failed_and_sends_exactly_one_request():
    # the redirect target stays on this same loopback receiver, so even a planted
    # follow-redirects never leaves 127.0.0.1
    with Receiver(script=[(302, {"Location": "/elsewhere"}, b"")]) as rx:
        sender = make_sender(sink_cfg("slack", url_env="SLACK_URL"),
                             {"SLACK_URL": f"{rx.url}/hook"}, clock=time.monotonic)
        result = await sender.send(record())
        assert result.status == "failed" and result.why == "redirect not followed"
        assert result.attempts == 1 and rx.count() == 1
        await sender.aclose()


async def test_a_429_retries_once_after_a_capped_delay(sleep_recorder):
    with Receiver(script=[(429, {"Retry-After": "60"}, b"slow down"), (200, {}, b"ok")]) as rx:
        sender = make_sender(sink_cfg("ntfy", url_env="NTFY_URL"),
                             {"NTFY_URL": f"http://127.0.0.1:{rx.port}/t?auth=x"})
        result = await sender.send(record())
        assert result.status == "sent" and result.attempts == 2
        assert sleep_recorder == [5.0]  # 60 requested, capped at 5
        await sender.aclose()


async def test_retry_after_honours_seconds_below_the_cap(sleep_recorder):
    with Receiver(script=[(429, {"Retry-After": "3"}, b""), (200, {}, b"ok")]) as rx:
        sender = make_sender(sink_cfg("ntfy", url_env="NTFY_URL"),
                             {"NTFY_URL": f"http://127.0.0.1:{rx.port}/t"})
        result = await sender.send(record())
        assert result.status == "sent" and sleep_recorder == [3.0]
        await sender.aclose()


async def test_a_missing_or_odd_retry_after_waits_one_second(sleep_recorder):
    with Receiver(script=[(500, {}, b""), (200, {}, b"ok"),          # no Retry-After header
                          (429, {"Retry-After": "Wed, 21 Oct 2015 07:28:00 GMT"}, b""),
                          (200, {}, b"ok")]) as rx:                  # the HTTP-date form
        sender = make_sender(sink_cfg("ntfy", url_env="NTFY_URL"),
                             {"NTFY_URL": f"http://127.0.0.1:{rx.port}/t"})
        first = await sender.send(record())
        second = await sender.send(record())
        assert first.status == "sent" and second.status == "sent"
        assert sleep_recorder == [1.0, 1.0]  # no header, then the date form
        await sender.aclose()


async def test_a_404_is_failed_without_a_retry():
    with Receiver(script=[(404, {}, b"nope")]) as rx:
        sender = make_sender(sink_cfg("ntfy", url_env="NTFY_URL"),
                             {"NTFY_URL": f"http://127.0.0.1:{rx.port}/t"})
        result = await sender.send(record())
        assert result.status == "failed" and result.why == "http 404" and result.attempts == 1
        await sender.aclose()


async def test_a_5xx_retries_once_then_fails(sleep_recorder):
    with Receiver(script=[(503, {}, b""), (503, {}, b"")]) as rx:
        sender = make_sender(sink_cfg("ntfy", url_env="NTFY_URL"),
                             {"NTFY_URL": f"http://127.0.0.1:{rx.port}/t"})
        result = await sender.send(record())
        assert result.status == "failed" and result.why == "http 503" and result.attempts == 2
        await sender.aclose()


async def test_the_attempt_deadline_stops_a_slow_drip_receiver():
    """A response HEAD dribbled one valid byte every 2 s defeats every httpx phase timeout:
    each read succeeds in time while the head never completes (~400 s of it). The overall
    deadline (asyncio.timeout around the request) is what ends each attempt: the first
    dies at its 10 s deadline (no status was ever seen, so a retry is right) and the whole
    send lands under the 25 s total. The 30 s guard only keeps a red run (the deadline
    dropped) from hanging the suite."""
    drip = DripServer(interval_s=2.0, full_after=1, drip_head=True)  # conn 1: head crawls
    try:
        sender = make_sender(sink_cfg("slack", url_env="SLACK_URL"),
                             {"SLACK_URL": f"http://127.0.0.1:{drip.port}/hook"})
        started = time.perf_counter()
        result = await asyncio.wait_for(sender.send(record()), timeout=30.0)
        elapsed = time.perf_counter() - started
        assert result.attempts == 2 and result.status == "sent"  # the retry got a fresh peer
        assert 10 <= result.took_s <= 25.5  # one 10 s deadline, plus the delay and attempt 2
        assert elapsed <= 26
        await sender.aclose()
    finally:
        drip.close()


async def test_a_2xx_status_is_delivery_even_if_the_body_trickles_and_is_never_retried():
    """z30/N1: once the status line says 2xx the page is delivered. A sink that answers 200
    and then trickles its body (one byte per 2 s for ~40 s) gets the page ONCE; the body is
    drained best-effort for at most a second and the outcome is never revisited."""
    drip = DripServer(interval_s=2.0, full_after=10**9, drip_body=True)
    try:
        sender = make_sender(sink_cfg("slack", url_env="SLACK_URL"),
                             {"SLACK_URL": f"http://127.0.0.1:{drip.port}/hook"})
        result = await asyncio.wait_for(sender.send(record()), timeout=30.0)
        assert result.status == "sent" and result.http_status == 200
        # The counts carry this test: one attempt and one connection mean the page went
        # once and was never retried. The time bound is only a sanity limit (the unfixed
        # code needed 10 s+), loose enough for a heavily loaded gate machine.
        assert result.attempts == 1
        assert drip.connections == 1  # the receiver took it once
        assert result.took_s < 15
        await sender.aclose()
    finally:
        drip.close()


async def test_a_5xx_head_with_a_trickling_body_is_still_retried_at_once(sleep_recorder):
    drip = DripServer(interval_s=2.0, full_after=1, drip_body=True, body_status=503)
    try:
        sender = make_sender(sink_cfg("slack", url_env="SLACK_URL"),
                             {"SLACK_URL": f"http://127.0.0.1:{drip.port}/hook"})
        result = await asyncio.wait_for(sender.send(record()), timeout=30.0)
        assert result.status == "sent" and result.attempts == 2  # 503 retried, then 200
        assert drip.connections == 2 and sleep_recorder == [1.0]  # the counts carry the test
        assert result.took_s < 15  # a sanity limit only (the unread 503 body would crawl ~40 s)
        await sender.aclose()
    finally:
        drip.close()


async def test_cancelling_the_send_stops_it_promptly():
    drip = DripServer(interval_s=2.0, full_after=10**9, drip_head=True)  # every attempt crawls
    try:
        sender = make_sender(sink_cfg("slack", url_env="SLACK_URL"),
                             {"SLACK_URL": f"http://127.0.0.1:{drip.port}/hook"})
        task = asyncio.create_task(sender.send(record()))
        await asyncio.sleep(0.5)
        started = time.perf_counter()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert time.perf_counter() - started < 5  # no swallowed cancellation, no retry
    finally:
        drip.close()


async def test_connect_refused_retries_once_then_fails():
    port = a_closed_port()
    sender = make_sender(sink_cfg("ntfy", url_env="NTFY_URL"),
                         {"NTFY_URL": f"http://127.0.0.1:{port}/t"})
    result = await sender.send(record())
    assert result.status == "failed" and result.why == "connect failed"
    assert result.attempts == 2
    await sender.aclose()


async def test_no_url_or_topic_ever_leaks_into_the_result_or_the_logs(caplog):
    with caplog.at_level(logging.INFO):
        result, calls = await send_and_capture(
            sink_cfg("ntfy", url_env="NTFY_URL"),
            {"NTFY_URL": "https://ntfy.sh/SECRETTOPIC?auth=TOK"}, status=404)
    assert result.why == "http 404" and result.attempts == 1
    surfaces = [str(result), repr(result), str(result.why)]
    assert all("SECRETTOPIC" not in s and "TOK" not in s for s in surfaces)
    # This package logs nothing at all (a future log line lands here and gets reviewed).
    assert not any(r.name.split(".")[0] == "clockbot" for r in caplog.records)
    # httpx records are NOT filtered out: with httpx/httpcore at WARNING (z27, set by
    # make_sender) and root at INFO, no record may carry the URL. The root-INFO version
    # of this check is test_pages_hardening.py::test_no_url_reaches_a_log_at_root_info...
    assert all("SECRETTOPIC" not in r.getMessage() and "TOK" not in r.getMessage()
               for r in caplog.records)


def test_the_built_client_never_trusts_the_environment_or_follows_redirects():
    sender = make_sender(sink_cfg("ntfy", url_env="NTFY_URL"), {"NTFY_URL": "https://x/t"})
    client = sender._client()
    assert client._trust_env is False
    assert client.follow_redirects is False


def test_make_sender_loudly_refuses_an_unknown_kind_and_missing_fields():
    with pytest.raises(ValueError, match="unknown page sink kind"):
        make_sender(sink_cfg("carrier-pigeon"), {})
    with pytest.raises(ValueError, match="needs path"):
        make_sender(sink_cfg("file"), {})
    with pytest.raises(ValueError, match="needs url_env"):
        make_sender(sink_cfg("ntfy"), {})


async def test_an_injected_client_is_used_as_given():
    client, calls = capture()
    sender = make_sender(sink_cfg("ntfy", url_env="NTFY_URL"),
                         {"NTFY_URL": "https://ntfy.sh/t"}, http=client)
    await sender.aclose()  # an injected client is the caller's; closing does nothing
    result = await sender.send(record())
    assert result.status == "sent" and len(calls) == 1
