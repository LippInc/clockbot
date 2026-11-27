"""Egress proxy: a minimal asyncio CONNECT proxy with an exact allow list.

The on-call agent reaches the internet only through this proxy. Only
CONNECT to an allowed host:port is forwarded; everything else is denied.
Standard library only.
"""

import asyncio
import os

READ_LIMIT = 8192
HEAD_TIMEOUT = 10.0
CONNECT_TIMEOUT = 10.0
DEFAULT_ALLOW = "api.anthropic.com:443"
DEFAULT_PORT = 3128
PUMP_CHUNK = 65536


def parse_connect(head: bytes) -> tuple[str, int] | None:
    """Parse a CONNECT request head. Returns (host, port) or None."""
    try:
        text = head.decode("ascii")
    except UnicodeDecodeError:
        return None
    if "\r\n\r\n" not in text:
        return None
    request_line = text.split("\r\n", 1)[0]
    parts = request_line.split(" ")
    if len(parts) != 3 or parts[0] != "CONNECT" or parts[2] != "HTTP/1.1":
        return None
    host, sep, port_text = parts[1].rpartition(":")
    if not sep or not host or ":" in host:
        return None
    try:
        port = int(port_text)
    except ValueError:
        return None
    if not 0 < port < 65536:
        return None
    return host, port


def is_allowed(host: str, port: int, allow: list[str]) -> bool:
    """Exact host:port match against the allow list, host case-insensitive."""
    target = f"{host.lower()}:{port}"
    allowed = {entry.strip().lower() for entry in allow}
    return target in allowed


def log(line: str) -> None:
    print(line, flush=True)


async def pump(source: asyncio.StreamReader, target_writer: asyncio.StreamWriter) -> None:
    try:
        while True:
            data = await source.read(PUMP_CHUNK)
            if not data:
                break
            target_writer.write(data)
            await target_writer.drain()
    except (ConnectionError, OSError):
        pass
    finally:
        try:
            target_writer.close()
        except (ConnectionError, OSError):
            pass


async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, allow: list[str]) -> None:
    try:
        head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), HEAD_TIMEOUT)
    except (asyncio.TimeoutError, asyncio.IncompleteReadError, asyncio.LimitOverrunError, OSError):
        head = b""
    if len(head) > READ_LIMIT:
        head = b""
    target = parse_connect(head) if head else None
    request_line = head.split(b"\r\n", 1)[0].decode("latin-1", "replace")

    if target is None or not is_allowed(target[0], target[1], allow):
        log("deny " + request_line[:200])
        writer.write(b"HTTP/1.1 403 Forbidden\r\nConnection: close\r\n\r\n")
        try:
            await writer.drain()
        except (ConnectionError, OSError):
            pass
        writer.close()
        return

    host, port = target
    log(f"allow {host}:{port}")
    try:
        up_reader, up_writer = await asyncio.wait_for(
            asyncio.open_connection(host, port), CONNECT_TIMEOUT
        )
    except (OSError, TimeoutError):
        writer.write(b"HTTP/1.1 502 Bad Gateway\r\nConnection: close\r\n\r\n")
        try:
            await writer.drain()
        except (ConnectionError, OSError):
            pass
        writer.close()
        return

    writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
    try:
        await writer.drain()
    except (ConnectionError, OSError):
        up_writer.close()
        return
    await asyncio.gather(pump(reader, up_writer), pump(up_reader, writer))
    writer.close()
    up_writer.close()


async def serve(host: str, port: int, allow: list[str]) -> asyncio.AbstractServer:
    return await asyncio.start_server(
        lambda reader, writer: handle(reader, writer, allow), host, port
    )


def main() -> None:
    raw = os.environ.get("EGRESS_ALLOW", DEFAULT_ALLOW)
    allow = [entry.strip() for entry in raw.split(",") if entry.strip()]
    port = int(os.environ.get("EGRESS_PORT", str(DEFAULT_PORT)))

    async def run() -> None:
        server = await serve("0.0.0.0", port, allow)
        async with server:
            await server.serve_forever()

    asyncio.run(run())


if __name__ == "__main__":
    main()
