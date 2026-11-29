"""Run one Clockbot service on this host, bound to 127.0.0.1 only.

    python serve.py ops | agent | dashboard | egress

The container entry points (`python -m clockbot.opsapi`, `clockbot.agent`, `clockbot.dashboard`, `clockbot.egress`) bind
every address, which is right inside a container's own network and wrong on a server that other machines can reach. This
file starts the same apps on the loopback address. The address is a constant on purpose: no environment variable can
widen it. Ports come from /etc/clockbot/ports.env (CLOCKBOT_*_PORT).

It lives in /opt/clockbot/bin and imports the installed copy of Clockbot from /opt/clockbot/app (PYTHONPATH in the units).
"""
from __future__ import annotations

import os
import sys

HOST = "127.0.0.1"
SERVICES = ("ops", "agent", "dashboard", "egress")
PORT_VARS = {"ops": "CLOCKBOT_OPS_PORT", "agent": "CLOCKBOT_AGENT_PORT", "dashboard": "CLOCKBOT_DASHBOARD_PORT",
             "egress": "CLOCKBOT_EGRESS_PORT"}
DEFAULT_PORTS = {"ops": 7000, "agent": 7100, "dashboard": 8080, "egress": 3128}


def port_of(which: str) -> int:
    raw = os.environ.get(PORT_VARS[which], "").strip() or str(DEFAULT_PORTS[which])
    try:
        port = int(raw)
    except ValueError:
        port = 0
    if not 1 <= port <= 65535:
        raise SystemExit(f"{PORT_VARS[which]}={raw!r} is not a port number")
    return port


def main(argv: list[str]) -> int:
    if len(argv) != 2 or argv[1] not in SERVICES:
        print(f"usage: serve.py {{{', '.join(SERVICES)}}}", file=sys.stderr)
        return 2
    which = argv[1]
    port = port_of(which)
    if which == "egress":
        import asyncio

        from clockbot.egress import DEFAULT_ALLOW, serve
        allow = [e.strip() for e in os.environ.get("EGRESS_ALLOW", DEFAULT_ALLOW).split(",") if e.strip()]

        async def run() -> None:
            server = await serve(HOST, port, allow)
            async with server:
                await server.serve_forever()

        asyncio.run(run())
        return 0
    import uvicorn
    if which == "ops":
        # the same start as `python -m clockbot.opsapi` with CLOCKBOT_PROFILE set: every reason one per line, exit 2
        from clockbot.opsapi import launch
        from clockbot.profile import ProfileError
        try:
            app = launch.build(os.environ)
        except ProfileError as exc:
            for reason in exc.reasons:
                print(reason, file=sys.stderr)
            return 2
    elif which == "agent":
        from clockbot.agent.server import create_app
        app = create_app()
    else:
        from clockbot.dashboard.app import create_app
        app = create_app()
    # proxy_headers off: uvicorn would otherwise let X-Forwarded-For rewrite the peer address (as in launch.main)
    uvicorn.run(app, host=HOST, port=port, access_log=False, proxy_headers=False)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
