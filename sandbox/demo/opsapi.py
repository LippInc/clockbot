"""`python -m sandbox.demo.opsapi`: the demo stack's ops API, with the sandbox's own drivers (W3).

Product code never imports `sandbox` (tests/sandbox/test_no_sandbox_import.py), so the demo router driver reaches the
ops API through this launcher, the way `clockbot/opsapi/launch.py` starts it for an owner's app:
`CLOCKBOT_PROFILE=<path>` is loaded here to pick its drivers (`docker` for the Docker services, through `DOCKER_URL`;
the demo router driver for the one `kind: demo` service) and to build the readings package's `ReadingsSource` on them;
`create_app(drivers=..., readings=...)` then loads the same file and decides from it. The app runs the readings poll
for as long as it lives.

CLOCKBOT_PROFILE unset or `legacy` is refused with one line naming the setup file it needs (`app.NO_PROFILE` in
clockbot/opsapi), and a broken file with every reason, one per line; both exit with code 2. `OPSAPI_HOST` (default `0.0.0.0`) is the address it listens on, port 7000.
"""
from __future__ import annotations

import os
import sys
from collections.abc import Mapping
from typing import Any

import httpx

from clockbot.drivers.docker import DockerDriver
from clockbot.opsapi.app import create_app, profile_path
from clockbot.profile import Profile, ProfileError, Reason, load
from clockbot.readings import ReadingsSource, log_tail_for

from .driver import Driver as DemoDriver

DEFAULT_DOCKER_URL = "http://sockproxy-ops:2375"
PORT = 7000


def drivers_for(profile: Profile, env: Mapping[str, str] = os.environ, http: httpx.AsyncClient | None = None,
                clock: Any = None) -> dict[str, Any]:
    """One driver per platform kind the file uses that this launcher can serve: `docker` and `demo`. A kind with no
    driver here is left out, so an action on it fails the registry build naming the kind. Two demo routers are
    refused: the demo driver is built on one router block."""
    kinds = {s.platform.kind for s in profile.services.values()}
    out: dict[str, Any] = {}
    if "docker" in kinds:
        out["docker"] = DockerDriver(env.get("DOCKER_URL", DEFAULT_DOCKER_URL), http=http, clock=clock)
    routers = [s for s in profile.services.values() if s.platform.kind == "demo"]
    if len(routers) > 1:
        raise ProfileError([Reason("services", None, f"the demo driver serves one router; this file declares "
                                                       f"{len(routers)} services of kind demo")])
    if routers:
        out["demo"] = DemoDriver(routers[0].platform, http=http, clock=clock, env=env, services=profile.services)
    return out


def build(env: Mapping[str, str] = os.environ, http: httpx.AsyncClient | None = None, clock: Any = None,
          create: Any = create_app):
    """The app this launcher serves (see the module docstring). `http` and `clock` are for tests."""
    profile = load(profile_path(env.get("CLOCKBOT_PROFILE")))
    drivers = drivers_for(profile, env, http=http, clock=clock)
    readings = ReadingsSource(profile, drivers, http if http is not None else httpx.AsyncClient(),
                              log_tail=log_tail_for(profile, drivers))
    return create(drivers=drivers, readings=readings)


def main(env: Mapping[str, str] = os.environ) -> int:
    try:
        app = build(env)
    except ProfileError as exc:
        for reason in exc.reasons:
            print(reason, file=sys.stderr)
        return 2
    import uvicorn
    uvicorn.run(app, host=env.get("OPSAPI_HOST", "0.0.0.0"), port=PORT, access_log=False)
    return 0


if __name__ == "__main__":
    sys.exit(main())
