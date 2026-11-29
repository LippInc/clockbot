"""Health probes (contract section 5): one probe per service `health` URL, plus declared
`probe` and `http_body` readings.

http(s): one GET under one total deadline — httpx's own timeout is per read and never fires
while a body trickles in — redirects never followed; `up` 1 for status 200-399 else 0. A service's
`health` has `HEALTH_TIMEOUT_S` (8 s); a declared `probe` reading has its own `timeout_s` (default
`PROBE_TIMEOUT_S`, 3 s). `latency_s` is a number only for a working probe: a timeout, a transport
error or a bad status has no honest latency, so latency reads not_checked ("timeout", the exception
name or "http <status>"). tcp://host:port: a connect within the same deadline reads `up` 1 with the
measured latency; refused reads 0 with latency not_checked (the exception name); a timeout reads 0
and not_checked ("timeout"). An unparseable URL, including a bad port, reads not_checked
("bad url"). `http_body` keeps at most the first 2,000 characters of a response body and is
UNTRUSTED: it is app text, never compared against a number.

A failed connect also sets `Value.cause` on `up` and `latency_s`: `dns` (a name that does not
resolve), `refused`, or `connect` (any other failure to connect). A timeout, an HTTP status, a TLS
failure and any error after the connection was made leave it None. The `why` strings are unchanged.

When the caller asks for `tls_days` (the `tls_name=` argument), the same handshake's peer
certificate answers it too — days (fractional, e.g. 13.4; negative once expired) until its `notAfter` —
read from the response's network stream, never a second connection. No TLS (an `http://` or
`tcp://` URL), a stream with no certificate, or an unparseable `notAfter` reads not_checked
("no tls", "no certificate" or, when the client does not verify the peer, "certificate not verified"); a timeout or transport failure leaves it not_checked with the
same why as `latency_s`. A completed handshake answers the days even on a bad status: the
certificate is the handshake's, not the app's answer.

A declared `probe` reading may sample (contract z13): `samples` probes (default 1) `gap_s` apart
(default 1.0), each under `timeout_s` (default 3.0); the reading is `up` 0 when at least `fail_min`
samples failed (default 1), else 1. The keys are read from the reading object with `getattr`, so a
reading without them is one sample.

`follow: true` on a probe reading (contract z33) is the customer-path rule: a sample follows at most
`MAX_REDIRECTS` (5) redirects, each to the SAME host name (the scheme may go http to https, the port may
change only to that scheme's default or stay as the hop had it), all hops under the one `timeout_s`, and is up
only when the last answer is 2xx. A redirect to another host name, a sixth redirect, a `Location` that is not an
absolute http(s) URL or a path URL (starting with one `/`), and a last answer that is 3xx read 0 with cause
`redirect`; a hop that fails to connect after a redirect also reads 0 with cause `redirect` (the first hop
answered, so the failure is the site's and never a blind watcher); a certificate that does not verify reads 0 with
cause `tls`; the value's `why` names the hops (`301 to https://<host>/ then connect refused`). TLS is verified by
the client the caller gives. Without `follow` the rule above stays (200-399 is up, no redirect is followed).
"""
from __future__ import annotations

import asyncio
import codecs
import dataclasses
import socket
import ssl
import time
from urllib.parse import urlparse, urlsplit

import httpx

from .blind import CONNECT_CAUSES
from .value import OK, Value, not_checked, ok

HEALTH_TIMEOUT_S = 8.0  # a service's `health` probe: one total deadline, inside the 9 s tick
PROBE_TIMEOUT_S = 3.0   # a declared `probe` reading and `http_body`: the default per-sample deadline
PROBE_SAMPLES = 1       # the contract's (z13) defaults for a probe reading
PROBE_GAP_S = 1.0
PROBE_FAIL_MIN = 1
MAX_REDIRECTS = 5       # contract z33: a `follow` sample takes at most this many redirects
REDIRECT_STATUSES = (301, 302, 303, 307, 308)
BODY_MAX_CHARS = 2000
BODY_MAX_BYTES = BODY_MAX_CHARS * 4  # bytes to read: a UTF-8 code point is at most 4 bytes
READ_CAP_BYTES = 64 * 1024  # health probes stop reading after this; the status is what matters

# Swapped in tests for a connect that never finishes (the happy path uses a real loopback socket).
_open_connection = asyncio.open_connection
# Swapped in tests so the gap between samples is recorded, not slept.
_sleep = asyncio.sleep


def _peercert(response) -> dict | None:
    """The peer certificate of the handshake the response came in on, shaped as
    `ssl.SSLSocket.getpeercert()` gives it, or None when this connection has none (a plain
    `http://` stream has no ssl_object; a test transport has no network stream). An empty dict
    is kept as it is: the peer sent a certificate that this client did not verify. Swapped in
    tests, because the venv has neither cryptography nor trustme to mint a real one."""
    try:
        stream = response.extensions.get("network_stream")
        get_extra = getattr(stream, "get_extra_info", None)
        if get_extra is None:
            return None
        ssl_object = get_extra("ssl_object")
        if ssl_object is None:
            return None
        return ssl_object.getpeercert()
    except (ValueError, ssl.SSLError):
        return None


def _tls_days(name: str, now: float, cert: dict | None) -> Value:
    """Days (fractional, e.g. 13.4; negative once expired) until the certificate's `notAfter`, or
    not_checked when the handshake gave none or an unparseable one ("no certificate"), or an
    empty one because this client did not verify the peer ("certificate not verified"). The
    text is read with `ssl.cert_time_to_seconds`, which does not follow the process locale."""
    if cert is not None and not cert:
        return not_checked(name, "probe", "certificate not verified", now)
    text = (cert or {}).get("notAfter")
    try:
        epoch = ssl.cert_time_to_seconds(text) if text else None
    except ValueError:
        epoch = None
    if epoch is None:
        return not_checked(name, "probe", "no certificate", now)
    return ok(name, (epoch - now) / 86400.0, "probe", now)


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


def _connect_cause(exc: BaseException, tcp: bool) -> str | None:
    """`dns`, `refused` or `connect` when `exc` is a failure to connect, else None. A name that
    does not resolve is a `socket.gaierror` somewhere down the cause chain (httpx wraps httpcore
    wraps the OS error, and a group of attempts holds one per address); a refusal is a
    `ConnectionRefusedError`. Over http only an httpx `ConnectError` is a connect failure (a read
    error means the connection was made); over tcp any OSError raised while connecting is. A TLS error means the host answered: no cause."""
    if not (isinstance(exc, OSError) if tcp else isinstance(exc, httpx.ConnectError)):
        return None
    chain: list[BaseException] = []
    seen: set[int] = set()
    todo: list[BaseException] = [exc]
    while todo:
        cur = todo.pop()
        if id(cur) in seen:
            continue
        seen.add(id(cur))
        chain.append(cur)
        # A name with two addresses (localhost) is tried on both: anyio raises one OSError from
        # an ExceptionGroup of the per-address failures, so the group's members are walked too.
        todo.extend(e for e in (cur.__cause__ or cur.__context__,) if e is not None)
        if isinstance(cur, BaseExceptionGroup):
            todo.extend(cur.exceptions)
    if any(isinstance(e, ssl.SSLError) for e in chain):
        return None
    if any(isinstance(e, socket.gaierror) for e in chain):
        return "dns"
    if any(isinstance(e, ConnectionRefusedError) for e in chain):
        return "refused"
    return "connect"


async def _get(url: str, http: httpx.AsyncClient, cap: int,
               timeout_s: float | None = None) -> tuple[int, bytes, dict | None]:
    """(status, first `cap` bytes, the handshake's peer certificate or None) under one total
    deadline: httpx's timeout is per read, so a trickled body would never time out without the
    outer wait_for. The certificate is captured inside the stream context: once it closes, the
    ssl_object is gone."""
    limit = PROBE_TIMEOUT_S if timeout_s is None else timeout_s

    async def go():
        async with http.stream("GET", url, timeout=limit, follow_redirects=False) as r:
            buf = bytearray()
            async for chunk in r.aiter_bytes():
                buf += chunk
                if len(buf) >= cap:
                    break
            return r.status_code, bytes(buf[:cap]), _peercert(r)
    return await asyncio.wait_for(go(), limit)


async def _http(url: str, http: httpx.AsyncClient, now: float,
                up_name: str, latency_name: str, timeout_s: float,
                tls_name: str | None = None) -> tuple[Value, Value, Value | None]:
    started = time.monotonic()
    try:
        status, _body, cert = await _get(url, http, READ_CAP_BYTES, timeout_s)
    except (httpx.TimeoutException, asyncio.TimeoutError, TimeoutError):
        tls = not_checked(tls_name, "probe", "timeout", now) if tls_name else None
        return ok(up_name, 0, "probe", now), not_checked(latency_name, "probe", "timeout", now), tls
    except (httpx.HTTPError, OSError) as exc:
        cause = _connect_cause(exc, tcp=False)
        tls = not_checked(tls_name, "probe", type(exc).__name__, now, cause=cause) if tls_name else None
        return (ok(up_name, 0, "probe", now, cause=cause),
                not_checked(latency_name, "probe", type(exc).__name__, now, cause=cause), tls)
    def tls_of() -> Value | None:
        """The tls_days half of an http(s) probe: a plain `http://` URL has no TLS at all
        ("no tls"); an https URL reads the certificate the handshake gave, or the lack of one."""
        if tls_name is None:
            return None
        if not url.lower().startswith("https://"):
            return not_checked(tls_name, "probe", "no tls", now)
        return _tls_days(tls_name, now, cert)

    if not 200 <= status < 400:
        return (ok(up_name, 0, "probe", now), not_checked(latency_name, "probe", f"http {status}", now),
                tls_of())
    return (ok(up_name, 1, "probe", now), ok(latency_name, time.monotonic() - started, "probe", now),
            tls_of())


async def _tcp(host: str, port: int, now: float,
               up_name: str, latency_name: str, timeout_s: float,
               tls_name: str | None = None) -> tuple[Value, Value, Value | None]:
    started = time.monotonic()
    try:
        _reader, writer = await asyncio.wait_for(_open_connection(host, port), timeout_s)
    except (asyncio.TimeoutError, TimeoutError):
        tls = not_checked(tls_name, "probe", "timeout", now) if tls_name else None
        return ok(up_name, 0, "probe", now), not_checked(latency_name, "probe", "timeout", now), tls
    except OSError as exc:
        cause = _connect_cause(exc, tcp=True)
        tls = not_checked(tls_name, "probe", type(exc).__name__, now, cause=cause) if tls_name else None
        return (ok(up_name, 0, "probe", now, cause=cause),
                not_checked(latency_name, "probe", type(exc).__name__, now, cause=cause), tls)
    latency = time.monotonic() - started
    writer.close()
    try:
        await writer.wait_closed()
    except OSError:
        pass
    return (ok(up_name, 1, "probe", now), ok(latency_name, latency, "probe", now),
            not_checked(tls_name, "probe", "no tls", now) if tls_name else None)


async def probe_health(url: str, http: httpx.AsyncClient, now: float,
                       up_name: str, latency_name: str,
                       timeout_s: float | None = None,
                       tls_name: str | None = None) -> tuple[Value, Value, Value | None]:
    """The `up` and `latency_s` pair for one health URL, under `HEALTH_TIMEOUT_S` unless the
    caller gives its own `timeout_s`; with `tls_name`, also the days until the handshake's
    certificate expires (None on that third name when the caller does not ask for it)."""
    limit = HEALTH_TIMEOUT_S if timeout_s is None else timeout_s
    kind, host, port = _health_kind(url)
    if kind == "bad":
        tls = not_checked(tls_name, "probe", "bad url", now) if tls_name else None
        return (not_checked(up_name, "probe", "bad url", now),
                not_checked(latency_name, "probe", "bad url", now), tls)
    if kind == "tcp":
        return await _tcp(host, port, now, up_name, latency_name, limit, tls_name)
    return await _http(url, http, now, up_name, latency_name, limit, tls_name)


# ---- `follow: true` (contract z33) -------------------------------------------------------------------
_DEFAULT_PORT = {"http": 80, "https": 443}


def _shown(text: str, limit: int = 80) -> str:
    """App-supplied text (a Location) as it may appear in a reading's detail: printable ASCII, cut short."""
    clean = "".join(c if " " < c < "\x7f" else "?" for c in text)
    return clean if len(clean) <= limit else clean[:limit] + "..."


def _hop_label(url: str) -> str:
    """`scheme://host[:port]/path` of a hop, without query, fragment or user info, for the detail."""
    u = urlsplit(url)
    host = u.hostname or "?"
    port = f":{u.port}" if u.port else ""
    return _shown(f"{u.scheme}://{host}{port}{u.path or '/'}")


def _next_hop(current: str, location: str | None) -> tuple[str | None, str | None]:
    """(next URL, None) when a redirect from `current` to `location` may be followed, else (None, why).
    Allowed: an absolute http(s) URL or a path URL (one leading `/`); the same host name (compared without
    case); no user info; a scheme that stays or goes http to https; a port that is that scheme's default or the
    port the hop had."""
    here = urlsplit(current)
    if location is None or not location.strip():
        return None, "a redirect with no Location"
    loc = location.strip()
    if any(c < " " or c == "\x7f" for c in loc):
        return None, "a Location that is not an absolute or path URL"
    try:
        if loc.startswith("/") and not loc.startswith("//"):
            target = urlsplit(f"{here.scheme}://{here.netloc}{loc}")
        else:
            target = urlsplit(loc)
            if target.scheme.lower() not in ("http", "https") or not target.netloc or target.hostname is None:
                return None, "a Location that is not an absolute or path URL"
        port = target.port
        here_port = here.port
    except ValueError:
        return None, "a Location that is not an absolute or path URL"
    scheme = target.scheme.lower()
    if "@" in target.netloc:
        return None, "a Location with user info"
    if target.hostname != here.hostname:  # urlsplit lower-cases the host name
        return None, f"a redirect to another host name ({_shown(target.hostname, 60)})"
    if here.scheme == "https" and scheme == "http":
        return None, "a redirect from https down to http"
    effective = _DEFAULT_PORT[here.scheme] if here_port is None else here_port
    wanted = _DEFAULT_PORT[scheme] if port is None else port
    if wanted != _DEFAULT_PORT[scheme] and wanted != effective:
        return None, f"a redirect to another port ({wanted})"
    host = f"[{target.hostname}]" if ":" in target.hostname else target.hostname
    netloc = host + ("" if port is None else f":{port}")
    path = target.path or "/"
    return f"{scheme}://{netloc}{path}" + (f"?{target.query}" if target.query else ""), None


async def _hop(url: str, http: httpx.AsyncClient, limit: float) -> tuple[int, str | None]:
    """(status, Location) of one GET; the body is never read."""
    async with http.stream("GET", url, timeout=limit, follow_redirects=False) as r:
        return r.status_code, r.headers.get("location")


def _failure_word(exc: BaseException) -> tuple[str, str | None]:
    """(words for the detail, cause) of a hop that raised."""
    chain, cur = [], exc
    while cur is not None and len(chain) < 10:
        chain.append(cur)
        cur = cur.__cause__ or cur.__context__
    if any(isinstance(e, ssl.SSLError) for e in chain):
        return "the certificate or TLS handshake failed", "tls"
    cause = _connect_cause(exc, tcp=False)
    if cause == "dns":
        return "the name did not resolve", cause
    if cause == "refused":
        return "connect refused", cause
    if cause == "connect":
        return "connect failed", cause
    return type(exc).__name__, None


async def _follow_sample(url: str, http: httpx.AsyncClient, timeout_s: float) -> tuple[int, str | None, str | None]:
    """One `follow` sample: (up 0 or 1, cause, detail) under ONE deadline for all its hops."""
    hops: list[str] = []

    def said(tail: str) -> str:
        return " then ".join(hops + [tail])

    async def go() -> tuple[int, str | None, str | None]:
        current = url
        for n in range(MAX_REDIRECTS + 1):
            try:
                status, location = await _hop(current, http, timeout_s)
            except (httpx.TimeoutException, asyncio.TimeoutError, TimeoutError):
                raise
            except (httpx.HTTPError, OSError) as exc:
                words, cause = _failure_word(exc)
                if cause in CONNECT_CAUSES and hops:
                    cause = "redirect"  # the first hop answered: Clockbot is not blind, the site's own path is broken
                return 0, cause, said(words)
            if 200 <= status < 300:
                return 1, None, (said(f"answered {status}") if hops else None)
            if status in REDIRECT_STATUSES:
                if n == MAX_REDIRECTS:
                    return 0, "redirect", said(f"{status}: more than {MAX_REDIRECTS} redirects are not followed")
                target, why = _next_hop(current, location)
                if target is None:
                    return 0, "redirect", said(f"{status} with {why}")
                hops.append(f"{status} to {_hop_label(target)}")
                current = target
                continue
            if 300 <= status < 400:
                return 0, "redirect", said(f"ended on {status}")
            return 0, None, said(f"http {status}")
        raise AssertionError("the loop returns on its last turn")

    try:
        return await asyncio.wait_for(go(), timeout_s)
    except (httpx.TimeoutException, asyncio.TimeoutError, TimeoutError):
        return 0, None, said("timeout")


def _sampling(reading) -> tuple[int, float, int, float]:
    """(samples, gap_s, fail_min, timeout_s) of a declared probe reading: each from the reading
    object, with the contract's default when the object has no such key (or holds None)."""
    def pick(key: str, default):
        value = getattr(reading, key, None)
        return default if value is None else value

    return (pick("samples", PROBE_SAMPLES), pick("gap_s", PROBE_GAP_S),
            pick("fail_min", PROBE_FAIL_MIN), pick("timeout_s", PROBE_TIMEOUT_S))


async def probe_reading(url: str, http: httpx.AsyncClient, now: float, name: str,
                        reading=None) -> Value:
    """One declared `probe:` reading: the `up` half of a health probe, sampled as the reading
    asks (contract z13). `up` is 0 once `fail_min` samples have failed and 1 once too few samples
    are left to fail that many; sampling stops as soon as either is settled. Every sample's value
    carries the same `now`. A bad URL reads not_checked at once. A down reading's cause is None
    when any failed sample has no cause of its own. Otherwise it is the failed samples' cause when
    they all agree; when they differ it is `connect` if every one of them is connect-class, else
    None (a `redirect` or `tls` cause is never mixed into a connect-class one, which the blind
    check would count). With `follow: true` (z33) each sample is the redirect-following
    customer-path check, and a down reading's `why` names the hops of its last failed sample."""
    samples, gap_s, fail_min, timeout_s = _sampling(reading)
    follow = getattr(reading, "follow", False) is True
    causes: list[str | None] = []
    detail: str | None = None
    for i in range(samples):
        if i:
            await _sleep(gap_s)
        if follow:
            if _health_kind(url)[0] != "http":
                return not_checked(name, "probe", "bad url", now)
            up_value, cause, detail = await _follow_sample(url, http, timeout_s)
            if up_value == 0:
                causes.append(cause)
        else:
            up, _latency, _tls = await probe_health(url, http, now, name, name, timeout_s)
            if up.state != OK:
                return up
            if up.value == 0:
                causes.append(up.cause)
        if len(causes) >= fail_min or len(causes) + (samples - i - 1) < fail_min:
            break
    if len(causes) < fail_min:
        return ok(name, 1, "probe", now)
    if None in causes:
        cause = None
    elif all(c in CONNECT_CAUSES for c in causes):
        cause = causes[0] if len(set(causes)) == 1 else "connect"
    else:
        cause = causes[0] if len(set(causes)) == 1 else None  # redirect and tls are never blindness
    down = ok(name, 0, "probe", now, cause=cause)
    return dataclasses.replace(down, why=detail) if detail else down


async def probe_body(url: str, http: httpx.AsyncClient, now: float, name: str) -> Value:
    """One declared `http_body:` reading: the first 2,000 characters of the body, UNTRUSTED. Any
    completed response carries a body worth reading; only transport failure reads not_checked."""
    kind, _host, _port = _health_kind(url)
    if kind != "http":
        return not_checked(name, "http_body", "bad url", now)
    try:
        _status, raw, _cert = await _get(url, http, BODY_MAX_BYTES)
    except (httpx.TimeoutException, asyncio.TimeoutError, TimeoutError):
        return not_checked(name, "http_body", "timeout", now)
    except (httpx.HTTPError, OSError) as exc:
        return not_checked(name, "http_body", type(exc).__name__, now)
    body = codecs.getincrementaldecoder("utf-8")("replace").decode(raw, final=False)[:BODY_MAX_CHARS]
    return ok(name, body, "http_body", now)
