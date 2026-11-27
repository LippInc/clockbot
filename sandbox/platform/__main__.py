"""Run both platform apps in one process: proxy on 8080, admin on 8081.

Usage: python -m sandbox.platform
"""

import asyncio
import logging
import signal

import uvicorn

from sandbox.platform.app import create_apps


def stop_all(servers: list[uvicorn.Server]) -> None:
    for server in servers:
        server.should_exit = True


class SharedServer(uvicorn.Server):
    """A uvicorn server that skips its own signal handlers, so two servers share one process."""

    def install_signal_handlers(self) -> None:
        pass


async def main() -> None:
    logging.basicConfig(level=logging.INFO)
    proxy_app, admin_app = create_apps()
    servers = [
        SharedServer(
            uvicorn.Config(proxy_app, host="0.0.0.0", port=8080, access_log=False, log_level="warning")
        ),
        SharedServer(
            uvicorn.Config(admin_app, host="0.0.0.0", port=8081, access_log=False, log_level="warning")
        ),
    ]
    loop = asyncio.get_running_loop()
    try:
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, stop_all, servers)
    except NotImplementedError:
        pass
    await asyncio.gather(*(server.serve() for server in servers))


if __name__ == "__main__":
    asyncio.run(main())
