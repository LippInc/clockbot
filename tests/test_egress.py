"""Tests for the egress CONNECT proxy."""

import asyncio

from clockbot import egress


def test_parse_connect_accepts_a_connect_head():
    head = b"CONNECT api.anthropic.com:443 HTTP/1.1\r\nHost: x\r\n\r\n"
    assert egress.parse_connect(head) == ("api.anthropic.com", 443)


def test_parse_connect_rejects_non_connect_and_malformed_heads():
    get_head = b"GET http://127.0.0.1:8080/ HTTP/1.1\r\nHost: x\r\n\r\n"
    assert egress.parse_connect(get_head) is None
    assert egress.parse_connect(b"garbage") is None
    assert egress.parse_connect(b"CONNECT noport.here HTTP/1.1\r\n\r\n") is None
    assert egress.parse_connect(b"CONNECT h:99999 HTTP/1.1\r\n\r\n") is None
    assert egress.parse_connect(b"CONNECT h:notaport HTTP/1.1\r\n\r\n") is None


def test_is_allowed_matches_exact_host_and_port():
    allow = ["api.anthropic.com:443"]
    assert egress.is_allowed("api.anthropic.com", 443, allow)
    assert egress.is_allowed("API.Anthropic.com", 443, allow)
    assert not egress.is_allowed("api.anthropic.com", 80, allow)
    assert not egress.is_allowed("evil.com", 443, allow)
    assert not egress.is_allowed("api.anthropic.com.evil.com", 443, allow)
    assert not egress.is_allowed("chaos", 8090, allow)
    assert not egress.is_allowed("host.docker.internal", 8090, allow)


async def read_head(reader: asyncio.StreamReader) -> str:
    """Read a full response head and return its status line."""
    head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=5)
    return head.split(b"\r\n", 1)[0].decode("latin-1")


async def test_proxy_forwards_allowed_connect_and_denies_the_rest():
    async def echo(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            while True:
                data = await reader.read(1024)
                if not data:
                    break
                writer.write(data)
                await writer.drain()
        except (ConnectionError, OSError):
            pass
        finally:
            writer.close()

    echo_server = await asyncio.start_server(echo, "127.0.0.1", 0)
    echo_port = echo_server.sockets[0].getsockname()[1]
    proxy = await egress.serve("127.0.0.1", 0, [f"127.0.0.1:{echo_port}"])
    proxy_port = proxy.sockets[0].getsockname()[1]
    client_writer: asyncio.StreamWriter | None = None

    try:
        # Allowed CONNECT: 200, then bytes echo back through the tunnel.
        reader, client_writer = await asyncio.open_connection("127.0.0.1", proxy_port)
        client_writer.write(f"CONNECT 127.0.0.1:{echo_port} HTTP/1.1\r\n\r\n".encode())
        await client_writer.drain()
        assert (await read_head(reader)) == "HTTP/1.1 200 Connection Established"
        client_writer.write(b"ping-through-tunnel")
        await client_writer.drain()
        echoed = await asyncio.wait_for(
            reader.readexactly(len(b"ping-through-tunnel")), timeout=5
        )
        assert echoed == b"ping-through-tunnel"
        client_writer.close()

        # CONNECT to a port that exists but is not allowed: 403, then close.
        reader, client_writer = await asyncio.open_connection("127.0.0.1", proxy_port)
        client_writer.write(f"CONNECT 127.0.0.1:{proxy_port} HTTP/1.1\r\n\r\n".encode())
        await client_writer.drain()
        assert (await read_head(reader)) == "HTTP/1.1 403 Forbidden"
        assert await asyncio.wait_for(reader.read(), timeout=5) == b""
        client_writer.close()

        # A plain GET request line: 403 too.
        reader, client_writer = await asyncio.open_connection("127.0.0.1", proxy_port)
        client_writer.write(
            f"GET http://127.0.0.1:{echo_port}/ HTTP/1.1\r\nHost: x\r\n\r\n".encode()
        )
        await client_writer.drain()
        assert (await read_head(reader)) == "HTTP/1.1 403 Forbidden"
        assert await asyncio.wait_for(reader.read(), timeout=5) == b""
        client_writer.close()
    finally:
        if client_writer is not None:
            client_writer.close()
        proxy.close()
        echo_server.close()
        await proxy.wait_closed()
        await echo_server.wait_closed()


async def test_proxy_denies_when_the_head_times_out(monkeypatch):
    monkeypatch.setattr(egress, "HEAD_TIMEOUT", 0.2)
    proxy = await egress.serve("127.0.0.1", 0, ["api.anthropic.com:443"])
    client_writer: asyncio.StreamWriter | None = None
    try:
        reader, client_writer = await asyncio.open_connection(
            "127.0.0.1", proxy.sockets[0].getsockname()[1]
        )
        # Send nothing: the head read times out and the proxy denies.
        assert (await read_head(reader)) == "HTTP/1.1 403 Forbidden"
        assert await asyncio.wait_for(reader.read(), timeout=5) == b""
    finally:
        if client_writer is not None:
            client_writer.close()
        proxy.close()
        await proxy.wait_closed()
