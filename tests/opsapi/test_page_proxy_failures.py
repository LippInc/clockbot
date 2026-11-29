"""What a page's send reports when the ops egress proxy itself misbehaves.

Only a 403 from the proxy means "that host is not on my allow list": the senders report it as refused and never retry it.
A proxy that closes the connection, answers too much, or answers anything else (it restarted mid-handshake, a 5xx, a
status that is not a proxy's) is a failure of the path: reported as what it was ("connect failed") and retried once.

Known-bad (the code before this change): every one of those was `httpcore.ProxyError`, so the page was reported as
"refused by the egress proxy (the host is not on its allow list)" with one attempt, and never retried.
"""
from __future__ import annotations

import asyncio

import pytest

from clockbot.opsapi import outbound
from clockbot.pages import make_sender
from clockbot.pages import senders as page_senders
from tests.pages._receiver import Receiver
from tests.pages.test_pages_unit import record, sink_cfg


@pytest.fixture(autouse=True)
def no_retry_wait(monkeypatch):
    async def instant(_s):
        return None
    monkeypatch.setattr(page_senders, "_sleep", instant)


class FakeProxy:
    """A proxy that reads the CONNECT and then does `script[n]` for the n-th connection (the last one repeats):
    `close` (hang up), `status:<line>` (answer that and hang up), `long` (an answer past the head limit), or
    `forward` (a real tunnel to `target`)."""

    def __init__(self, script: list[str], target: int | None = None) -> None:
        self.script, self.target, self.connects = script, target, 0

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        how = self.script[min(self.connects, len(self.script) - 1)]
        self.connects += 1
        try:
            await reader.readuntil(b"\r\n\r\n")
            if how == "close":
                return
            if how == "long":
                writer.write(b"HTTP/1.1 200 " + b"x" * (outbound.HEAD_MAX + 100))
                await writer.drain()
                return
            if how.startswith("status:"):
                writer.write(f"HTTP/1.1 {how[7:]}\r\nConnection: close\r\n\r\n".encode())
                await writer.drain()
                return
            up_r, up_w = await asyncio.open_connection("127.0.0.1", self.target)
            writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            await writer.drain()

            async def pump(src, dst):
                try:
                    while data := await src.read(4096):
                        dst.write(data)
                        await dst.drain()
                except (ConnectionError, OSError):
                    pass
                finally:
                    dst.close()
            await asyncio.gather(pump(reader, up_w), pump(up_r, writer))
        except (asyncio.IncompleteReadError, ConnectionError, OSError):
            pass
        finally:
            writer.close()

    async def __aenter__(self) -> "FakeProxy":
        self.server = await asyncio.start_server(self._serve, "127.0.0.1", 0)
        self.url = f"http://127.0.0.1:{self.server.sockets[0].getsockname()[1]}"
        return self

    async def __aexit__(self, *exc) -> None:
        self.server.close()
        if hasattr(self.server, "close_clients"):
            self.server.close_clients()


async def send_through(proxy_url: str, sink_port: int):
    client = outbound.page_client({outbound.ENV: proxy_url})
    try:
        sender = make_sender(sink_cfg("webhook", url_env="U"), {"U": f"http://127.0.0.1:{sink_port}/x"}, http=client)
        return await sender.send(record())
    finally:
        await client.aclose()


@pytest.mark.parametrize("how", ["close", "long", "status:500 Internal Server Error", "status:502 Bad Gateway",
                                 "status:400 Bad Request", "status:407 Proxy Authentication Required"])
async def test_a_proxy_that_hangs_up_or_answers_oddly_is_a_connect_failure_and_is_retried(how):
    async with FakeProxy([how]) as proxy:
        result = await send_through(proxy.url, 9)
    assert result.status == "failed"
    assert result.why == "connect failed", result
    assert result.attempts == 2 and proxy.connects == 2


async def test_a_proxy_that_restarted_mid_handshake_gets_the_page_through_on_the_retry():
    with Receiver() as rx:
        async with FakeProxy(["close", "forward"], target=rx.port) as proxy:
            result = await send_through(proxy.url, rx.port)
    assert result.status == "sent" and result.attempts == 2 and rx.count() == 1


async def test_a_403_from_the_proxy_is_still_the_allow_list_refusal_and_is_not_retried():
    async with FakeProxy(["status:403 Forbidden"]) as proxy:
        result = await send_through(proxy.url, 9)
    assert result.status == "failed" and result.why == page_senders.PROXY_WHY
    assert result.attempts == 1 and proxy.connects == 1
