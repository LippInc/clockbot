"""Health probes (contract section 5): one probe per service `health` URL, plus declared
`probe` and `http_body` readings.

http(s): a GET with a 3 s timeout, redirects never followed; `up` 1 for status 200-399 else 0;
`latency_s` the time to the full response. A timeout reads `up` 0 and latency not_checked: a slow
page is not healthy, and it has no honest latency number either (probe success with a slow page
is not healthy — latency is its own reading). tcp://host:port: a connect within 3 s reads `up` 1;
refused or timed out reads 0. An unparseable URL reads not_checked ("bad url"). `http_body` keeps
at most the first 2,000 characters of a response body and is UNTRUSTED: it is app text, never
compared against a number.
"""
from __future__ import annotations

import asyncio
import time
from urllib.parse import urlparse

import httpx

from .value import Value, not_checked, ok

PROBE_TIMEOUT_S = 3.0
BODY_MAX_BYTES = 2000

# Swapped in tests for a connect that never finishes (the happy path uses a real loopback socket).
_open_connection = asyncio.open_connection


def _split(url: str):
    """(parsed, hostname, port); Nones when the URL does not parse at all."""
    try:
        u = urlparse(url)
    except ValueError:
        return None, None, None
    return u, u.hostname, u.port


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


async def _http(url: str, http: httpx.AsyncClient, now: float,
                up_name: str, latency_name: str) -> tuple[Value, Value]:
    started = time.monotonic()
    try:
        r = await http.get(url, timeout=PROBE_TIMEOUT_S, follow_redirects=False)
    except httpx.TimeoutException:
        return ok(up_name, 0, "probe", now), not_checked(latency_name, "probe", "timeout", now)
    except (httpx.HTTPError, OSError):
        return ok(up_name, 0, "probe", now), ok(latency_name, time.monotonic() - started, "probe", now)
    up = 1 if 200 <= r.status_code < 400 else 0
    return ok(up_name, up, "probe", now), ok(latency_name, time.monotonic() - started, "probe", now)


async def _tcp(host: str, port: int, now: float,
               up_name: str, latency_name: str) -> tuple[Value, Value]:
    started = time.monotonic()
    try:
        _reader, writer = await asyncio.wait_for(_open_connection(host, port), PROBE_TIMEOUT_S)
    except (asyncio.TimeoutError, TimeoutError):
        return ok(up_name, 0, "probe", now), not_checked(latency_name, "probe", "timeout", now)
    except OSError:
        return ok(up_name, 0, "probe", now), ok(latency_name, time.monotonic() - started, "probe", now)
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
        r = await http.get(url, timeout=PROBE_TIMEOUT_S, follow_redirects=False)
    except httpx.TimeoutException:
        return not_checked(name, "http_body", "timeout", now)
    except (httpx.HTTPError, OSError) as exc:
        return not_checked(name, "http_body", type(exc).__name__, now)
    body = r.content[:BODY_MAX_BYTES].decode("utf-8", "replace")
    return ok(name, body, "http_body", now)
