"""The bare-process driver: a service that is just something listening on a local TCP port.

For `process{port}` (contract section 6). Clockbot can see it and nothing more: a bare process is fixed only
through the actions the owner declares for it (`run_action`), so every verb is refused here.

`connect(host, port, timeout_s) -> bool` is injected: True when something accepted a TCP connection.
"""
from __future__ import annotations

import socket
from dataclasses import dataclass
from typing import Callable, Mapping

from .base import Check, Clock, DriverError, SystemClock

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


@dataclass(frozen=True)
class PortTarget:
    port: int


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
    def __init__(self, connect: Connect | None = None, clock: Clock | None = None):
        self._connect = connect or tcp_connect
        self._clock = clock or SystemClock()  # kept for the shared driver shape; this driver reads no time

    def _answers(self, port: int) -> bool:
        return bool(self._connect(HOST, port, CONNECT_TIMEOUT_S))

    def resolve(self, service) -> PortTarget:
        port = port_of(service)
        if not self._answers(port):
            raise DriverError(f"nothing accepts TCP on {HOST}:{port} within {CONNECT_TIMEOUT_S:g} s")
        return PortTarget(port)

    def state(self, service) -> dict[str, int]:
        return {"running": 1 if self._answers(port_of(service)) else 0}

    def steps(self, verb: str, target: PortTarget, params: Mapping[str, str] | None = None, folder=None):
        raise DriverError(f"`{verb}` refused: {REFUSED}")

    def check(self, action, services: Mapping[str, object]) -> list[Check]:
        checks = []
        for sid in action.targets:
            svc = services.get(sid)
            if svc is None or getattr(getattr(svc, "platform", None), "kind", None) != "process":
                continue
            port = port_of(svc)
            up = self._answers(port)
            checks.append(Check(f"{sid}: port {port} answers", up,
                                f"something accepts TCP on {HOST}:{port}" if up
                                else f"nothing accepts TCP on {HOST}:{port} within {CONNECT_TIMEOUT_S:g} s"))
        return checks
