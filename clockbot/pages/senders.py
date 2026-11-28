"""Page senders: deliver a page to the sink the owner's setup file names (contract
section 3, amendment z9). `page: {kind: file, path: /abs/path}` or
`{kind: ntfy|slack|webhook, url_env: NAME}` (webhook optionally `secret_env: NAME`).

The rules every sink lives by: env values are read when `send` runs (a reloaded setup
file takes effect without a restart, and an unset or empty name fails the page without
any request); the URL may be `https` anywhere but `http` only to a loopback address, an
RFC 1918 address or a single-label host name (a container name), checked before any
request exists; redirects are never followed; each attempt gets a 10 s deadline around
the whole request (httpx times each phase, not the request: its read timeout resets per
read, so a response body dripping one byte every 2 s reads for 40 s unbounced — measured
2026-11-28), a send retries once after
429, 5xx, a connect error or a timeout, and never takes over 25 s in total; and no URL,
query, secret, header value or response body ever appears in a SendResult, an exception
message or a log line — the sink is named by kind only.

`send` never raises (z29): any exception from building or sending the request is a failed
SendResult naming the exception class, never the URL, and a local error is not retried.
A `url_env` value is stripped of surrounding whitespace; any other bad URL (bad port, port
0 or above 65535, no host, a bad international domain name) is refused with
`why="bad url in env NAME"` before any request, and `check()` returns the same refusal
(naming the env var) without sending, for a setup-file doctor. One sender serves one
event loop: its client and pool belong to the loop that first used it.

Wiring (not this package's job, z29): the ops API passes its own httpx client, routed
through the egress proxy, as `http=`; a sender uses the client it is given and never
adds proxy settings of its own (the client it builds when given none has `trust_env`
off, so it ignores proxy variables). Logging (z27): httpx logs each request line (URL,
query included) at INFO on its own `httpx` logger, so every sender built here sets the
`httpx` and `httpcore` loggers to WARNING; this package has no entry point of its own, so
`make_sender` is the one place that does it.
"""
from __future__ import annotations

import asyncio
import hmac
import ipaddress
import json
import logging
import os
import re
import time
from typing import Callable, Mapping
from urllib.parse import urlsplit, urlunsplit

import httpx

from .clean import clean_page, cut_note_line
from .record import PageRecord, SendResult

ATTEMPT_DEADLINE_S = 10.0  # per attempt, enforced by asyncio.timeout around the whole request
TOTAL_DEADLINE_S = 25.0    # a send never takes longer than this, the retry delay included
MAX_ATTEMPTS = 2           # the second only after 429, 5xx, a connect error or a timeout
RETRY_CAP_S = 5.0          # a Retry-After above this waits this long
RETRY_DEFAULT_S = 1.0      # a missing, negative or unreadable Retry-After waits one second

PRIORITY = {"your_turn": 5, "decision": 4, "fyi": 3}  # ntfy's 1..5 scale, your_turn most urgent

_sleep = asyncio.sleep  # patched by tests to keep retry-delay assertions instant

_RFC1918 = [
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
]

ENV_WHY = "env {name} not set"
BAD_URL_WHY = "bad url in env {name}"
ERROR_WHY = "error {cls}"
URL_WHY = "http only to loopback, private or single-label hosts"
BODY_READ_MAX = 65536  # a reply is read up to this many bytes, then dropped
NTFY_MESSAGE_MAX_BYTES = 4096  # ntfy: "Each message can be up to 4,096 bytes long."

# An env var name the loader would accept; anything else (a URL pasted into `url_env`) is
# never echoed back, so a mistake in the setup file cannot put a secret into a result.
_ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
# A single label made only of digits or a hex number is an IPv4 address in disguise
# (`134744072`, `0x08080808` resolve to a public IP), not a container name.
_NUMERIC_LABEL = re.compile(r"^(0x[0-9a-f]*|[0-9]+)$")


def _shown(name: str | None) -> str:
    return name if name and _ENV_NAME.match(name) else "<name>"


def quiet_http_loggers() -> None:
    """z27: httpx logs each request line (URL, query included) at INFO and httpcore logs
    below that; both loggers sit at WARNING so no sink URL reaches a log, whatever the
    host sets the root logger to."""
    for name in ("httpx", "httpcore"):
        logging.getLogger(name).setLevel(logging.WARNING)


def _url_problem(url: str) -> str | None:
    """None when the URL may be used; "bad" when it cannot be parsed into a request
    (no host, a port outside 1..65535, a bad international domain name, anything httpx's
    own parser refuses); "rule" when it parses but breaks the transport rule: https
    anywhere, http only to loopback, RFC 1918 or a single-label host name."""
    if any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in url):
        return "bad"  # a space or control character inside a URL is never meant (the
        # value's surrounding whitespace was stripped already); httpx would percent-encode it
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
        port = parts.port  # raises ValueError on a non-numeric or out-of-range port
        if not host:
            return "bad"
        if port is not None and not 1 <= port <= 65535:
            return "bad"
        httpx.Request("POST", url)  # httpx's own parser, IDNA and non-printables included
    except Exception:  # InvalidURL, ValueError, UnicodeError, IDNAError: all one answer
        return "bad"
    if parts.scheme == "https":
        return None
    if parts.scheme != "http":
        return "rule"
    try:
        ip = ipaddress.ip_address(host)  # brackets already stripped by urlsplit
    except ValueError:
        # `ntfy` (a container name) yes, `ntfy.example.com` no, `134744072` no
        return None if "." not in host and not _NUMERIC_LABEL.match(host) else "rule"
    if ip.version == 6:
        return None if ip.is_loopback else "rule"  # ::1; every other IPv6 target needs https
    return None if ip.is_loopback or any(ip in net for net in _RFC1918) else "rule"


async def _no_chunks():
    return
    yield b""  # an empty async generator


def _cut_bytes(text: str, limit: int, marker: str = " (cut)") -> str:
    """Cut `text` to at most `limit` UTF-8 bytes on a character boundary, the marker
    included in the budget."""
    data = text.encode("utf-8")
    if len(data) <= limit:
        return text
    room = limit - len(marker.encode("utf-8"))
    return data[:room].decode("utf-8", errors="ignore") + marker  # ignore drops a split tail


def _slack_escape(text: str) -> str:
    """Slack's "Escaping text" (api.slack.com/reference/surfaces/formatting, checked live
    2026-11-28): "Slack uses &, <, and > as control characters for special parsing in
    text objects, so they must be converted to HTML entities if they're not going to be
    used for their parsing purpose." The table pairs & -> &amp;, < -> &lt;, > -> &gt;,
    and & comes first so the entities themselves are never re-escaped. With this, page
    text holding `<!channel>` or `<@U123>` can never ping anyone."""
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _retry_after(headers: Mapping[str, str]) -> float:
    """The seconds form only, capped at RETRY_CAP_S; missing, negative or anything
    unreadable (the HTTP-date form) waits RETRY_DEFAULT_S."""
    value = headers.get("Retry-After")
    if value is None:
        return RETRY_DEFAULT_S
    try:
        seconds = int(value.strip())
    except (ValueError, AttributeError):
        return RETRY_DEFAULT_S
    if seconds < 0:
        return RETRY_DEFAULT_S
    return min(float(seconds), RETRY_CAP_S)


class _Sink:
    """Shared plumbing: env reads at send time, the HTTP attempt loop, the one SendResult
    vocabulary. An injected httpx client is used as given (the ops API's, routed through
    the egress proxy) but never allowed to follow a redirect on a page request; the client
    this module builds when given none has trust_env off and redirects off, and no proxy
    settings of its own."""

    kind = "?"

    def __init__(self, env: Mapping[str, str], http: httpx.AsyncClient | None = None,
                 clock: Callable[[], float] = time.monotonic,
                 wall: Callable[[], float] = time.time) -> None:
        quiet_http_loggers()  # z27: no request line (URL, query) may reach a log
        self._env = env
        self._http = http
        self._owns_http = http is None
        self._clock = clock
        self._wall = wall

    def _client(self) -> httpx.AsyncClient:
        if self._http is None:
            self._http = httpx.AsyncClient(trust_env=False, follow_redirects=False,
                                           timeout=ATTEMPT_DEADLINE_S)
        return self._http

    async def aclose(self) -> None:
        """Close the client this sink built lazily. A caller that injects its own client
        owns it and closes it itself."""
        if self._owns_http and self._http is not None:
            await self._http.aclose()

    def _result(self, status: str, started: float, attempts: int, why: str | None = None,
                http_status: int | None = None) -> SendResult:
        return SendResult(status=status, sink=self.kind, why=why, http_status=http_status,
                          took_s=max(0.0, self._clock() - started), attempts=attempts)

    def _env_value(self, name: str | None, strip: bool = False) -> tuple[str, str | None]:
        value = self._env.get(name) if name else None
        if value and strip:
            value = value.strip()  # a trailing newline in a .env or secret file is common
        if not value:
            return "", ENV_WHY.format(name=_shown(name))
        return value, None

    def check(self) -> str | None:
        """Why the page could not be sent with this setup right now, or None. Reads the
        env as `send` would, sends nothing; the text names the env var, never the value."""
        return None

    async def send(self, record: PageRecord) -> SendResult:
        """Never raises (z29): any exception, from cleaning the page to the transport, is a
        failed SendResult naming the exception class and nothing else."""
        started = self._clock()
        try:
            return await self._send(record)
        except Exception as exc:  # CancelledError is not an Exception: it still propagates
            return self._result("failed", started, 0, why=ERROR_WHY.format(cls=type(exc).__name__))

    async def _send(self, record: PageRecord) -> SendResult:
        raise NotImplementedError

    async def _post(self, url: str, headers: dict, content: bytes,
                    accept: Callable[[int], bool]) -> SendResult:
        """One send loop: at most MAX_ATTEMPTS requests, the second only after 429, 5xx,
        a connect error or a timeout, each attempt under ATTEMPT_DEADLINE_S by
        asyncio.timeout and the whole send under TOTAL_DEADLINE_S. Every failure lands
        in the closed `why` vocabulary; exception texts are never surfaced, because an
        httpx message can name the URL."""
        started = self._clock()
        attempt = 0
        why = "timeout"  # what a budget-exhausted send reports when no attempt ever ran
        delay = RETRY_DEFAULT_S
        while attempt < MAX_ATTEMPTS:
            budget = TOTAL_DEADLINE_S - (self._clock() - started)
            if budget <= 0:
                break
            if attempt:
                await _sleep(delay)
            budget = TOTAL_DEADLINE_S - (self._clock() - started)
            if budget <= 0:
                break
            attempt += 1
            try:
                client = self._client()
                request = client.build_request("POST", url, headers=headers, content=content)
                # asyncio.timeout, not wait_for: cancelling client.send mid-flight (its
                # transport runs on anyio cancel scopes) can surface a raw CancelledError
                # through wait_for, while this CM turns the deadline into TimeoutError.
                async with asyncio.timeout(min(ATTEMPT_DEADLINE_S, budget)):
                    # follow_redirects=False per request: an injected client built with
                    # redirects on must still not chase a page onto another host.
                    response = await client.send(request, stream=True, follow_redirects=False)
                    try:
                        # Read the body raw (no decoding, so a broken Content-Encoding on a
                        # 2xx cannot turn an accepted page into a retry) and only up to a
                        # cap, but still inside the deadline: a body dripping one byte per
                        # 2 s must run into the whole-request deadline.
                        seen = 0
                        # (a canned reply, e.g. a test transport's, arrives already read)
                        async for chunk in (response.aiter_raw()
                                            if not response.is_stream_consumed else _no_chunks()):
                            seen += len(chunk)
                            if seen > BODY_READ_MAX:
                                break
                    finally:
                        await response.aclose()
            except httpx.ConnectError:  # ConnectTimeout subclasses this: a refused or
                why = "connect failed"  # unhurried handshake is a connect failure
                continue
            except httpx.TimeoutException:  # httpx's read/write/pool phase timeouts
                why = "timeout"
                continue
            except TimeoutError:  # our asyncio.timeout: the whole-request deadline
                why = "timeout"   # (not an httpx error; asyncio.TimeoutError == TimeoutError)
                continue
            except httpx.TransportError:  # the wire broke mid-request; the vocabulary has
                why = "connect failed"    # no other name for a dead transport
                continue
            except httpx.HTTPError:      # anything left httpx can raise is a sink failure
                why = "connect failed"
                continue
            except Exception as exc:  # a local error (bad URL slipped past, a dead event
                # loop, a broken injected client): named by class, never retried, never the text
                return self._result("failed", started, attempt,
                                    why=ERROR_WHY.format(cls=type(exc).__name__))
            status = response.status_code
            if accept(status):
                return self._result("sent", started, attempt, http_status=status)
            if 300 <= status < 400:
                return self._result("failed", started, attempt,
                                    why="redirect not followed", http_status=status)
            if status == 429 or 500 <= status < 600:
                why = f"http {status}"
                delay = _retry_after(response.headers)
                continue
            return self._result("failed", started, attempt, why=f"http {status}",
                                http_status=status)
        return self._result("failed", started, attempt, why=why)


class _FileSink(_Sink):
    """One JSON line per page, appended with O_APPEND in a single write stream. A new file
    is created mode 0600 where the OS honours it (Windows keeps its own read-only mapping)."""

    kind = "file"

    def __init__(self, path: str, env: Mapping[str, str], **kw) -> None:
        super().__init__(env, **kw)
        self._path = path

    def _folder_ok(self) -> bool:
        return os.path.isdir(os.path.dirname(os.path.abspath(self._path)))

    def check(self) -> str | None:
        return None if self._folder_ok() else "folder missing"

    async def _send(self, record: PageRecord) -> SendResult:
        started = self._clock()
        if not self._folder_ok():
            return self._result("failed", started, 1, why="folder missing")
        title, lines, dropped = clean_page(record.title, record.lines)
        if dropped:
            lines = lines + [cut_note_line(dropped)]
        payload = {"at": record.at, "incident_id": record.incident_id, "kind": record.kind,
                   "title": title, "lines": lines, "key": record.key, "source": record.source}
        data = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_BINARY", 0)  # no CRLF
        try:
            fd = os.open(self._path, flags, 0o600)
        except OSError:
            return self._result("failed", started, 1, why="write failed")
        try:
            view = memoryview(data)
            while view:  # the append is one O_APPEND stream; os.write may still split
                view = view[os.write(fd, view):]
        except OSError:
            return self._result("failed", started, 1, why="write failed")
        finally:
            os.close(fd)
        return self._result("sent", started, 1)


class _HttpSink(_Sink):
    """Common env/URL handling for the three HTTP sinks."""

    def __init__(self, url_env: str, secret_env: str | None,
                 env: Mapping[str, str], **kw) -> None:
        super().__init__(env, **kw)
        self._url_env = url_env
        self._secret_env = secret_env

    def _checked_url(self) -> tuple[str, SendResult | None]:
        url, why = self._env_value(self._url_env, strip=True)
        if why:
            return "", self._result("failed", self._clock(), 0, why=why)
        # Refused before a request exists: nothing about the URL is echoed, so the refusal
        # itself cannot leak a token that rode in on the path or query string.
        problem = _url_problem(url)
        if problem == "bad":
            return "", self._result("failed", self._clock(), 0,
                                    why=BAD_URL_WHY.format(name=_shown(self._url_env)))
        if problem == "rule":
            return "", self._result("failed", self._clock(), 0, why=URL_WHY)
        return url, None

    def _extra_check(self, url: str) -> str | None:
        return None

    def check(self) -> str | None:
        url, refused = self._checked_url()
        if refused:
            why = refused.why or ""
            if why == URL_WHY:
                why = f"{why} (env {_shown(self._url_env)})"
            return why
        return self._extra_check(url)


class _NtfySink(_HttpSink):
    """ntfy by its documented JSON publish form, which carries a UTF-8 title safely (the
    header form needs RFC 2047 and hands page text to a header).

    ntfy publishing docs (docs.ntfy.sh/publish/, "Publish as JSON", checked live
    2026-11-28): "To publish as JSON, you must PUT/POST to the ntfy root URL, not to the
    topic URL." The JSON fields used are `topic` ("Target topic name"), `message`,
    `title` and `priority` ("1=min, 3=default and 5=max"). The topic URL's query moves
    onto the root URL: the docs publish "using the `auth` query parameter", so a token
    configured with the topic URL keeps riding the request. A server mounted under a
    path prefix (https://host/prefix/topic) keeps that prefix: its root is /prefix/.
    Limit (same page, "Limitations", checked live 2026-11-28): "Each message can be up to
    4,096 bytes long." The message is cut to that many UTF-8 bytes on a character
    boundary; `message` defaults to "triggered" when empty, so a title-only page sends
    its title as the message.
    """

    kind = "ntfy"

    @staticmethod
    def _root_and_topic(url: str) -> tuple[str, str]:
        parts = urlsplit(url)
        prefix, _, topic = parts.path.rstrip("/").rpartition("/")
        return urlunsplit((parts.scheme, parts.netloc, prefix + "/", parts.query, "")), topic

    def _extra_check(self, url: str) -> str | None:
        if not self._root_and_topic(url)[1]:
            return f"not a topic url in env {_shown(self._url_env)}"
        return None

    async def _send(self, record: PageRecord) -> SendResult:
        url, refused = self._checked_url()
        if refused:
            return refused
        root, topic = self._root_and_topic(url)
        if not topic:
            return self._result("failed", self._clock(), 0, why="not a topic url")
        title, lines, dropped = clean_page(record.title, record.lines)
        note = f" {cut_note_line(dropped)}" if dropped else ""
        message = "\n".join(lines) + note
        if not message and title:
            message = title
        message = _cut_bytes(message, NTFY_MESSAGE_MAX_BYTES)
        payload: dict = {"topic": topic, "priority": PRIORITY.get(record.kind, PRIORITY["fyi"])}
        if title:
            payload["title"] = title
        if message:
            payload["message"] = message
        content = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        return await self._post(root, {"Content-Type": "application/json"}, content,
                                lambda status: 200 <= status < 300)


class _SlackSink(_HttpSink):
    """A Slack incoming webhook: POST {"text": ...}; the docs' own success answer is 200,
    so that is the only status this sink reads as sent."""

    kind = "slack"

    async def _send(self, record: PageRecord) -> SendResult:
        url, refused = self._checked_url()
        if refused:
            return refused
        title, lines, dropped = clean_page(record.title, record.lines)
        note = f" {cut_note_line(dropped)}" if dropped else ""
        message = "\n".join(lines) + note
        text = title + ("\n" if title and message else "") + message
        content = json.dumps({"text": _slack_escape(text)}, ensure_ascii=False).encode("utf-8")
        return await self._post(url, {"Content-Type": "application/json"}, content,
                                lambda status: status == 200)


class _WebhookSink(_HttpSink):
    """The generic webhook: the same JSON shape the webhook test lane replays, signed the
    way `clockbot/alerts/adapters/generic.py` verifies — HMAC-SHA256 over
    `<timestamp>.<raw body bytes>`, header `X-Clockbot-Signature: sha256=<hex>` and
    `X-Clockbot-Timestamp: <unix seconds>`. The signature is derived from the secret, so
    no header ever carries the secret itself. A retry resends the same timestamp and
    signature, so a Clockbot generic receiver's replay guard sees the retry as a repeat of
    a page it may already have taken, which is the wanted dedupe."""

    kind = "webhook"

    def _extra_check(self, url: str) -> str | None:
        if self._secret_env:
            return self._env_value(self._secret_env)[1]
        return None

    async def _send(self, record: PageRecord) -> SendResult:
        url, refused = self._checked_url()
        if refused:
            return refused
        secret = None
        if self._secret_env:
            secret, why = self._env_value(self._secret_env)
            if why:
                return self._result("failed", self._clock(), 0, why=why)
        title, lines, dropped = clean_page(record.title, record.lines)
        if dropped:
            lines = lines + [cut_note_line(dropped)]
        payload = {"version": 1, "incident_id": record.incident_id, "kind": record.kind,
                   "title": title, "lines": lines, "key": record.key, "source": record.source,
                   "at": record.at}
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        if secret is not None:
            ts = str(int(self._wall()))
            digest = hmac.new(secret.encode(), ts.encode() + b"." + raw, "sha256").hexdigest()
            headers["X-Clockbot-Timestamp"] = ts
            headers["X-Clockbot-Signature"] = f"sha256={digest}"
        return await self._post(url, headers, raw, lambda status: 200 <= status < 300)


_KINDS = {"ntfy": _NtfySink, "slack": _SlackSink, "webhook": _WebhookSink}


def make_sender(page_cfg, env: Mapping[str, str], http: httpx.AsyncClient | None = None,
                clock: Callable[[], float] = time.monotonic,
                wall: Callable[[], float] = time.time) -> _Sink:
    """The one sender for the setup file's `page:` block. `page_cfg` is any object with
    attributes `kind`, `path`, `url_env`, `secret_env` (the loader's model or a test
    stub). The env mapping is stored, never read here: every value is fetched inside
    `send`. `wall` is wall time for the webhook signature; `clock` times durations."""
    kind = getattr(page_cfg, "kind", None)
    if kind == "file":
        path = getattr(page_cfg, "path", None)
        if not path:
            raise ValueError("kind file needs path")
        return _FileSink(path, env, http=http, clock=clock, wall=wall)
    sink_cls = _KINDS.get(kind)
    if sink_cls is None:
        raise ValueError(f"unknown page sink kind {kind!r}: file, ntfy, slack or webhook")
    url_env = getattr(page_cfg, "url_env", None)
    if not url_env:
        raise ValueError(f"kind {kind} needs url_env")
    return sink_cls(url_env, getattr(page_cfg, "secret_env", None), env,
                    http=http, clock=clock, wall=wall)
