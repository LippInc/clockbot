"""The bare-process driver: a service that is just something listening on a local TCP port.

For `process{port}` (contract section 6). Clockbot can see it and nothing more: a bare process is fixed only
through the actions the owner declares for it (`run_action`), so every verb is refused here.

`connect(host, port, timeout_s) -> bool` is injected: True when something accepted a TCP connection.

What `running` means here: something accepts a TCP connection on 127.0.0.1:<port>. The driver reads no process id,
so a different program holding that port reads `running 1` as well. Nothing can be done wrongly because of it (no verb
runs), but the reading is only as good as the owner's claim that this port belongs to this service.
"""
from __future__ import annotations

import asyncio
import socket
from typing import Callable, Mapping

from .base import Check, DriverError, DriverRefused, SystemClock
from clockbot.opsapi.preconditions import MET, NOT_MET

HOST = "127.0.0.1"
CONNECT_TIMEOUT_S = 2.0
REFUSED = "a bare process is fixed only through the actions you declare for it (run_action)"

Connect = Callable[[str, int, float], bool]


def tcp_connect(host: str, port: int, timeout_s: float) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout_s):
            return True
    except OSError:
        return False


def port_of(service) -> int:
    platform = getattr(service, "platform", service)
    if getattr(platform, "kind", None) != "process":
        raise DriverError(f"the process driver runs `process{{port}}` services; got platform kind "
                          f"{getattr(platform, 'kind', None)!r}")
    port = getattr(platform, "port", None)
    if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
        raise DriverError(f"port {port!r} refused: a port is a whole number from 1 to 65535")
    return port


class ProcessDriver:
    def __init__(self, *, connect: Connect | None = None, clock=None):
        self._connect = connect or tcp_connect
        self._clock = clock or SystemClock()  # kept for the shared driver shape; this driver reads no time

    async def _answers(self, port: int) -> bool:
        return bool(await asyncio.to_thread(self._connect, HOST, port, CONNECT_TIMEOUT_S))

    async def resolve(self, service) -> str:
        port = port_of(service)
        if not await self._answers(port):
            raise DriverError(f"nothing accepts TCP on {HOST}:{port} within {CONNECT_TIMEOUT_S:g} s")
        return f"{HOST}:{port}"

    async def state(self, service) -> dict[str, int]:
        return {"running": 1 if await self._answers(port_of(service)) else 0}

    def steps(self, verb: str, target: str, params: Mapping[str, str] | None = None, folder=None):
        raise DriverRefused(f"`{verb}` refused: {REFUSED}")

    async def check(self, action, services: Mapping[str, object]) -> list[Check]:
        checks = []
        for sid in action.targets:
            svc = services.get(sid)
            if svc is None or getattr(getattr(svc, "platform", None), "kind", None) != "process":
                continue
            port = port_of(svc)
            up = await self._answers(port)
            checks.append(Check(f"{sid}: port {port} answers", MET if up else NOT_MET,
                                f"something accepts TCP on {HOST}:{port}" if up
                                else f"nothing accepts TCP on {HOST}:{port} within {CONNECT_TIMEOUT_S:g} s",
                                source="process"))
        return checks
