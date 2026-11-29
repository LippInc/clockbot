"""The ops API's one client for sends that leave the box: a page to the setup file's sink.

`CLOCKBOT_OPS_EGRESS=http://<host>:<port>` names the ops egress proxy (`clockbot.egress`, its own allow list rendered
from the setup file by `clockbot.opsapi.egressallow`). With it set, every request this client makes, `http` and
`https` alike, goes through that proxy as a CONNECT tunnel to the request's own host and port: there is no other route
for it. TLS runs end to end inside the tunnel (the proxy sees the host name and port, never the page). A plain `http`
sink (the page senders allow it only to private addresses and names) is tunnelled the same way, because the proxy
forwards CONNECT and nothing else. Unset, the client goes straight out (a bare run, the tests).

Never through this client: the probes of the app's health URLs, the agent, the drivers. They keep the ops API's other
clients, so a proxy that is down or refuses never blinds the readings.

The client has `trust_env` off (no proxy variables, no `.netrc`), follows no redirect and times each phase at 10 s (the
senders put their own deadline around each whole attempt). The proxy's answer to a CONNECT is read by this module: a
403 (the host is not on the allow list) is `httpx.ProxyError`, which the senders report as refused and never retry.
Everything else that is not a 200 is a connect error, which they retry once: a 502 (the proxy could not reach the
host), a proxy that closes the connection or answers something odd (it restarted mid-handshake), a status that is not
a proxy's.
"""
from __future__ import annotations

import re
from typing import Mapping
from urllib.parse import urlsplit

import httpcore
import httpx

ENV = "CLOCKBOT_OPS_EGRESS"
TIMEOUT_S = 10.0
HEAD_MAX = 8192  # the proxy's answer to a CONNECT is a status line and a header or two
SHAPE = f"{ENV} must be http://<host>:<port> (the ops egress proxy's address), with nothing after the port"
# what the egress proxy's parse_connect takes: a host without ':' and a port 1..65535
_TARGET = re.compile(r"[A-Za-z0-9._-]{1,253}:[0-9]{1,5}")


class EgressSettingError(ValueError):
    """CLOCKBOT_OPS_EGRESS is set but is not a proxy address this module can use."""


def proxy_address(env: Mapping[str, str]) -> tuple[str, int] | None:
    """(host, port) of the ops egress proxy, None when the variable is unset or empty. Raises EgressSettingError,
    naming the variable and the shape it needs, for anything else: a scheme other than http, no host, no port, a
    path, a query, a user."""
    raw = str(env.get(ENV, "") or "").strip()
    if not raw:
        return None
    try:
        parts = urlsplit(raw)
        port = parts.port
    except ValueError:
        raise EgressSettingError(SHAPE) from None
    if (parts.scheme != "http" or not parts.hostname or port is None or not 1 <= port <= 65535
            or parts.path not in ("", "/") or parts.query or parts.fragment or parts.username or parts.password):
        raise EgressSettingError(SHAPE)
    return parts.hostname, port


class TunnelBackend(httpcore.AsyncNetworkBackend):
    """A network backend whose every TCP connect is a CONNECT tunnel through the proxy. httpcore runs TLS (for https)
    and HTTP/1.1 on the stream this returns exactly as it would on a direct socket, so the request itself is untouched."""

    def __init__(self, proxy_host: str, proxy_port: int, inner: httpcore.AsyncNetworkBackend | None = None) -> None:
        self._host, self._port = proxy_host, proxy_port
        self._inner = inner or httpcore.AnyIOBackend()

    async def connect_tcp(self, host: str, port: int, timeout: float | None = None, local_address: str | None = None,
                          socket_options=None) -> httpcore.AsyncNetworkStream:
        target = f"{host}:{port}"
        if not _TARGET.fullmatch(target):
            # an IPv6 literal or an odd name: the proxy would refuse it; say so here, without a connection
            raise httpcore.ProxyError("the egress proxy takes a host name or an IPv4 address")
        stream = await self._inner.connect_tcp(self._host, self._port, timeout=timeout, local_address=local_address,
                                               socket_options=socket_options)
        try:
            await stream.write(f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n\r\n".encode("ascii"), timeout=timeout)
            head = b""
            while b"\r\n\r\n" not in head:
                if len(head) > HEAD_MAX:
                    raise httpcore.ConnectError("the egress proxy's answer is too long")
                chunk = await stream.read(4096, timeout=timeout)
                if not chunk:
                    raise httpcore.ConnectError("the egress proxy closed the connection")
                head += chunk
            parts = head.split(b"\r\n", 1)[0].split(b" ", 2)
            code = int(parts[1]) if len(parts) >= 2 and parts[1].isdigit() else 0
            if code == 200 and head.endswith(b"\r\n\r\n"):
                return stream  # nothing after the head: the far end has not spoken (the client speaks first)
            if code == 403:  # the one answer that means "not on the allow list" (clockbot.egress)
                raise httpcore.ProxyError("the egress proxy refused the tunnel: the host is not on its allow list")
            # a 502 (it could not reach the host), a restart or a crash mid-handshake, an answer that is not a proxy's:
            # a failure of the path, not a refusal, so the senders retry it once as a connect failure
            raise httpcore.ConnectError(f"the egress proxy did not open the tunnel (status {code})")
        except BaseException:
            await stream.aclose()
            raise

    async def connect_unix_socket(self, path: str, timeout: float | None = None, socket_options=None):
        raise httpcore.ConnectError("no unix sockets through the egress proxy")

    async def sleep(self, seconds: float) -> None:
        await self._inner.sleep(seconds)


class _TunnelTransport(httpx.AsyncHTTPTransport):
    """httpx's own transport (its request mapping and its exception mapping) on a pool that connects through
    TunnelBackend. The pool is the transport's `_pool` (httpx 0.29 and httpcore 1.0.9, both pinned in requirements.txt);
    tests/opsapi/test_page_delivery.py proves every request crosses the proxy."""

    def __init__(self, proxy_host: str, proxy_port: int) -> None:
        super().__init__(trust_env=False)
        self._pool = httpcore.AsyncConnectionPool(
            ssl_context=httpx.create_ssl_context(trust_env=False),
            network_backend=TunnelBackend(proxy_host, proxy_port))


def page_client(env: Mapping[str, str]) -> httpx.AsyncClient:
    """The client a page is sent with: through the ops egress proxy when CLOCKBOT_OPS_EGRESS is set, else direct.
    Raises EgressSettingError for a setting it cannot use (the ops API then does not start)."""
    where = proxy_address(env)
    common = dict(trust_env=False, follow_redirects=False, timeout=TIMEOUT_S)
    if where is None:
        return httpx.AsyncClient(**common)
    return httpx.AsyncClient(transport=_TunnelTransport(*where), **common)
