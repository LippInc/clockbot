"""Health probes (contract section 5): one probe per service `health` URL, plus declared
`probe` and `http_body` readings.

http(s): one GET with a 3 s total deadline — httpx's own timeout is per read and never fires
while a body trickles in — redirects never followed; `up` 1 for status 200-399 else 0.
`latency_s` is a number only for a working probe: a timeout, a transport error or a bad status
has no honest latency, so latency reads not_checked ("timeout", the exception name or
"http <status>"). tcp://host:port: a connect within 3 s reads `up` 1 with the measured latency;
refused reads 0 with latency not_checked (the exception name); a timeout reads 0 and
not_checked ("timeout"). An unparseable URL, including a bad port, reads not_checked
("bad url"). `http_body` keeps at most the first 2,000 characters of a response body and is
UNTRUSTED: it is app text, never compared against a number.
"""
from __future__ import annotations

import asyncio
import codecs
import time
from urllib.parse import urlparse

import httpx

from .value import Value, not_checked, ok

PROBE_TIMEOUT_S = 3.0
BODY_MAX_CHARS = 2000
BODY_MAX_BYTES = BODY_MAX_CHARS * 4  # bytes to read: a UTF-8 code point is at most 4 bytes
READ_CAP_BYTES = 64 * 1024  # health probes stop reading after this; the status is what matters

# Swapped in tests for a connect that never finishes (the happy path uses a real loopback socket).
_open_connection = asyncio.open_connection


def _split(url: str):
    """(parsed, hostname, port); Nones when the URL does not parse, including a bad port
    (`u.port` itself raises ValueError for a port outside 0-65535 or not numeric)."""
    try:
        u = urlparse(url)
        return u, u.hostname, u.port
    except ValueError:
        return None, None, None


def _health_kind(url: str) -> tuple[str, str | None, int | None]:
    """("http"|"tcp", host, port) for a usable URL, else ("bad", None, None)."""
    u, host, port = _split(url)
    if u is None or not host:
        return "bad", None, None
    scheme = (u.scheme or "").lower()
    if scheme in ("http", "https"):
        return "http", host, port
    if scheme == "tcp":
        if port is None:
            return "bad", None, None
        return "tcp", host, port
    return "bad", None, None


async def _get(url: str, http: httpx.AsyncClient, cap: int) -> tuple[int, bytes]:
    """(status, first `cap` bytes) under one total deadline: httpx's timeout is per read, so a
    trickled body would never time out without the outer wait_for."""
    async def go():
        async with http.stream("GET", url, timeout=PROBE_TIMEOUT_S, follow_redirects=False) as r:
            buf = bytearray()
            async for chunk in r.aiter_bytes():
                buf += chunk
                if len(buf) >= cap:
                    break
            return r.status_code, bytes(buf[:cap])
    return await asyncio.wait_for(go(), PROBE_TIMEOUT_S)


async def _http(url: str, http: httpx.AsyncClient, now: float,
                up_name: str, latency_name: str) -> tuple[Value, Value]:
    started = time.monotonic()
    try:
        status, _body = await _get(url, http, READ_CAP_BYTES)
    except (httpx.TimeoutException, asyncio.TimeoutError, TimeoutError):
        return ok(up_name, 0, "probe", now), not_checked(latency_name, "probe", "timeout", now)
    except (httpx.HTTPError, OSError) as exc:
        return ok(up_name, 0, "probe", now), not_checked(latency_name, "probe", type(exc).__name__, now)
    if not 200 <= status < 400:
        return ok(up_name, 0, "probe", now), not_checked(latency_name, "probe", f"http {status}", now)
    return ok(up_name, 1, "probe", now), ok(latency_name, time.monotonic() - started, "probe", now)


async def _tcp(host: str, port: int, now: float,
               up_name: str, latency_name: str) -> tuple[Value, Value]:
    started = time.monotonic()
    try:
        _reader, writer = await asyncio.wait_for(_open_connection(host, port), PROBE_TIMEOUT_S)
    except (asyncio.TimeoutError, TimeoutError):
        return ok(up_name, 0, "probe", now), not_checked(latency_name, "probe", "timeout", now)
    except OSError as exc:
        return ok(up_name, 0, "probe", now), not_checked(latency_name, "probe", type(exc).__name__, now)
    latency = time.monotonic() - started
    writer.close()
    try:
        await writer.wait_closed()
    except OSError:
        pass
    return ok(up_name, 1, "probe", now), ok(latency_name, latency, "probe", now)


async def probe_health(url: str, http: httpx.AsyncClient, now: float,
                       up_name: str, latency_name: str) -> tuple[Value, Value]:
    """The `up` and `latency_s` pair for one health URL."""
    kind, host, port = _health_kind(url)
    if kind == "bad":
        return (not_checked(up_name, "probe", "bad url", now),
                not_checked(latency_name, "probe", "bad url", now))
    if kind == "tcp":
        return await _tcp(host, port, now, up_name, latency_name)
    return await _http(url, http, now, up_name, latency_name)


async def probe_reading(url: str, http: httpx.AsyncClient, now: float, name: str) -> Value:
    """One declared `probe:` reading: just the `up` half of a health probe."""
    up, _latency = await probe_health(url, http, now, name, name)
    return up


async def probe_body(url: str, http: httpx.AsyncClient, now: float, name: str) -> Value:
    """One declared `http_body:` reading: the first 2,000 characters of the body, UNTRUSTED. Any
    completed response carries a body worth reading; only transport failure reads not_checked."""
    kind, _host, _port = _health_kind(url)
    if kind != "http":
        return not_checked(name, "http_body", "bad url", now)
    try:
        _status, raw = await _get(url, http, BODY_MAX_BYTES)
    except (httpx.TimeoutException, asyncio.TimeoutError, TimeoutError):
        return not_checked(name, "http_body", "timeout", now)
    except (httpx.HTTPError, OSError) as exc:
        return not_checked(name, "http_body", type(exc).__name__, now)
    body = codecs.getincrementaldecoder("utf-8")("replace").decode(raw, final=False)[:BODY_MAX_CHARS]
    return ok(name, body, "http_body", now)
