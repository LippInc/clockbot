"""Run one Clockbot service on this host, bound to 127.0.0.1 only.

    python serve.py ops | agent | dashboard | egress | opsegress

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
SERVICES = ("ops", "agent", "dashboard", "egress", "opsegress")
PORT_VARS = {"ops": "CLOCKBOT_OPS_PORT", "agent": "CLOCKBOT_AGENT_PORT", "dashboard": "CLOCKBOT_DASHBOARD_PORT",
             "egress": "CLOCKBOT_EGRESS_PORT", "opsegress": "CLOCKBOT_OPS_EGRESS_PORT"}
DEFAULT_PORTS = {"ops": 470, "agent": 7100, "dashboard": 8080, "egress": 3128, "opsegress": 3129}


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
    if which in ("egress", "opsegress"):
        # egress: the agent's proxy (EGRESS_ALLOW in its unit); opsegress: the ops API's, whose list install.sh renders
        # from the setup file into the file EGRESS_ALLOW_FILE names (clockbot-opsegress.service)
        import asyncio

        from clockbot.egress import allow_from_env, log, serve
        allow = allow_from_env(os.environ)
        log("allow list: " + (", ".join(allow) if allow else "empty (every CONNECT is refused)"))

        async def run() -> None:
            server = await serve(HOST, port, allow)
            async with server:
                await server.serve_forever()

        asyncio.run(run())
        return 0
    import uvicorn
    if which == "ops":
        # the ops API's page sends go through the ops egress proxy on this host's loopback (clockbot/opsapi/outbound.py)
        page_proxy = f"http://{HOST}:{port_of('opsegress')}"
        os.environ.setdefault("CLOCKBOT_OPS_EGRESS", page_proxy)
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
