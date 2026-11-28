"""Which network a request to the ops API came in on, and what a request from the owner's app network may reach.

In the Compose install (deploy/docker/compose.yml) the ops API sits on two kinds of network: Clockbot's own internal
ops network (the agent, the dashboard, oncall) and the owner's app network (so it can read the app's health URLs and
take the app's alerts). A request that comes in from the app network gets `/health` and the alert-intake routes
(`/v1/alerts/in/<source id>`, `/v1/alerts/webhook`; they keep their own bearer token) and nothing else: every other
route answers 403 "this route answers only on Clockbot's own network". On the ops network nothing changes.

How a request is told apart, with no pinned subnet (an owner's networks could collide with one):
- At start the ops API resolves CLOCKBOT_OPS_TRUSTED_ALIAS, a network-scoped alias that exists only on the ops
  network (compose: `aliases: [opsapi-ops]` under `opsnet`). That gives its own address there; the kernel's
  connected route for that address (/proc/net/route) gives the ops network's subnet.
- A request is from the ops network when the address it was accepted on (ASGI `scope["server"]`) is that address
  AND the peer (`scope["client"]`) is inside that subnet. The second half matters: Linux accepts a packet for any
  of its own addresses on any interface, so an app container that routes the ops-network address through the ops
  API's app-network interface would pass a check of the local address alone. Its source address is then still on
  the app network (an ops-network source would get its answer sent over the ops network, which it is not on).
- A loopback peer on a loopback address (a call made inside the ops API's own container) is trusted.

Off (nothing installed, every route as before) unless CLOCKBOT_OPS_TRUSTED_ALIAS is set; several aliases may be
given, comma-separated. A host install that binds loopback only needs none of this. If the setting is given and does
not resolve, the ops API does not start: SystemExit with a line that names the setting.
"""
from __future__ import annotations

import ipaddress
import json
import os
import re
import socket
import sys
import time
from typing import Callable, Iterable, Mapping

ENV = "CLOCKBOT_OPS_TRUSTED_ALIAS"
REASON = "this route answers only on Clockbot's own network"
OPEN_EXACT = frozenset({"/health", "/v1/alerts/webhook"})
OPEN_PATTERN = re.compile(r"/v1/alerts/in/[^/]+")
ROUTES = "/proc/net/route"

Net = tuple[ipaddress.IPv4Address, ipaddress.IPv4Network]


def open_to_all(path: str) -> bool:
    """The routes a request from the app network may reach."""
    return path in OPEN_EXACT or OPEN_PATTERN.fullmatch(path) is not None


def _route_path(scope) -> str:
    """The path the router matches on (the same rule as Starlette's get_route_path)."""
    path = scope.get("path", "")
    root = scope.get("root_path", "")
    if root and path.startswith(root) and (path == root or path[len(root)] == "/"):
        return path[len(root):]
    return path


def connected_networks(text: str) -> list[ipaddress.IPv4Network]:
    """The directly connected IPv4 networks (gateway 0.0.0.0) of /proc/net/route's text."""
    out = []
    for line in text.splitlines()[1:]:
        f = line.split()
        if len(f) < 8 or f[2] != "00000000":
            continue
        try:
            dest = ipaddress.IPv4Address(int(f[1], 16).to_bytes(4, "little"))
            mask = ipaddress.IPv4Address(int(f[7], 16).to_bytes(4, "little"))
            net = ipaddress.IPv4Network(f"{dest}/{mask}", strict=False)
        except ValueError:
            continue
        if net.prefixlen > 0:
            out.append(net)
    return out


def _read_routes() -> str:
    with open(ROUTES, encoding="ascii") as fh:
        return fh.read()


def _resolve_v4(name: str) -> list[ipaddress.IPv4Address]:
    infos = socket.getaddrinfo(name, None, family=socket.AF_INET, type=socket.SOCK_STREAM)
    return sorted({ipaddress.IPv4Address(i[4][0]) for i in infos})


def trusted_networks(aliases: Iterable[str], resolve: Callable[[str], list] | None = None,
                     routes: Callable[[], str] | None = None, tries: int = 5,
                     sleep: Callable[[float], None] | None = None) -> list[Net]:
    """Each alias's addresses with the connected subnet each sits in. SystemExit naming the setting when an alias
    does not resolve or an address has no connected route."""
    resolve, routes, sleep = resolve or _resolve_v4, routes or _read_routes, sleep or time.sleep
    out: list[Net] = []
    for alias in aliases:
        ips: list = []
        why = "no IPv4 address"
        for attempt in range(tries):       # Docker's DNS knows the alias before the process starts; a short wait
            try:                           # covers a slow start, never a wrong name
                ips = resolve(alias)
            except OSError as exc:
                why = exc.strerror or type(exc).__name__
            if ips:
                break
            if attempt + 1 < tries:
                sleep(1.0)
        if not ips:
            raise SystemExit(f"{ENV}={alias}: the name does not resolve ({why}). It must be an alias of the ops API "
                             f"on Clockbot's own network only (compose: aliases: [{alias}] under that network); "
                             f"unset {ENV} to answer every route on every network")
        nets = connected_networks(routes())
        for ip in ips:
            hits = sorted((n for n in nets if ip in n), key=lambda n: n.prefixlen, reverse=True)
            if not hits:
                raise SystemExit(f"{ENV}={alias}: {ip} is not an address of this container (no connected route); "
                                 f"the alias must name the ops API itself on Clockbot's own network")
            out.append((ip, hits[0]))
    return out


def from_trusted(scope, trusted: list[Net]) -> bool:
    server, client = scope.get("server"), scope.get("client")
    if not server or not client:
        return False
    try:
        local = ipaddress.ip_address(server[0])
        peer = ipaddress.ip_address(client[0])
    except (ValueError, TypeError, IndexError):
        return False
    if isinstance(local, ipaddress.IPv6Address) and local.ipv4_mapped:
        local = local.ipv4_mapped
    if isinstance(peer, ipaddress.IPv6Address) and peer.ipv4_mapped:
        peer = peer.ipv4_mapped
    if local.is_loopback and peer.is_loopback:
        return True
    return any(local == ip and peer in net for ip, net in trusted)


class OriginGuard:
    """ASGI middleware: a request not from a trusted network reaches only the routes open_to_all() names."""

    def __init__(self, app, trusted: list[Net]):
        self.app = app
        self.trusted = trusted

    async def __call__(self, scope, receive, send):
        kind = scope.get("type")
        if kind not in ("http", "websocket") or from_trusted(scope, self.trusted):
            return await self.app(scope, receive, send)
        if kind == "http" and open_to_all(_route_path(scope)):
            return await self.app(scope, receive, send)
        if kind == "websocket":
            return await send({"type": "websocket.close", "code": 1008, "reason": REASON})
        body = json.dumps({"detail": REASON}).encode()
        await send({"type": "http.response.start", "status": 403,
                    "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())]})
        await send({"type": "http.response.body", "body": body})


def install(app, env: Mapping[str, str] = os.environ, **kw) -> None:
    """The ops API's hook (clockbot/opsapi/app.py): add the guard when CLOCKBOT_OPS_TRUSTED_ALIAS is set."""
    aliases = [a.strip() for a in (env.get(ENV) or "").split(",") if a.strip()]
    if not aliases:
        return
    trusted = trusted_networks(aliases, **kw)
    print(f"ops API: routes other than /health and alert intake answer only on "
          f"{', '.join(f'{ip} ({net})' for ip, net in trusted)}", file=sys.stderr)
    app.add_middleware(OriginGuard, trusted=trusted)
