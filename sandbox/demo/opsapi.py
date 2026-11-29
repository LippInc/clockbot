"""`python -m sandbox.demo.opsapi`: the demo stack's ops API, with the sandbox's own drivers (W3).

Product code never imports `sandbox` (tests/sandbox/test_no_sandbox_import.py), so the demo router driver reaches the
ops API through this launcher, the way `clockbot/opsapi/__main__.py` starts it for legacy mode:

- `CLOCKBOT_PROFILE` unset or `legacy`, no `CLOCKBOT_PROFILE_SHADOW`: today's built-in table, `create_app()` exactly
  as `python -m clockbot.opsapi` builds it.
- `CLOCKBOT_PROFILE=<path>`: the file is loaded here to pick its drivers (`docker` for the Docker services, through
  `DOCKER_URL`; the demo router driver for the one `kind: demo` service) and to build the readings package's
  `ReadingsSource` on them; `create_app(drivers=..., readings=...)` then loads the same file and decides from it. The
  app runs the readings poll for as long as it lives.
- `CLOCKBOT_PROFILE=legacy` with `CLOCKBOT_PROFILE_SHADOW=<path>`: legacy decides; the drivers and readings are built
  from the shadow file, so the app can log the file's decision beside each legacy one (`clockbot/opsapi/shadow.py`).

A broken file stops the start with every reason printed, one per line, and exit code 2 (never a fallback to legacy).
`OPSAPI_HOST` (default `0.0.0.0`) is the address it listens on, port 7000.
"""
from __future__ import annotations

import os
import sys
from collections.abc import Mapping
from typing import Any

import httpx

from clockbot.drivers.docker import DockerDriver
from clockbot.opsapi.app import create_app
from clockbot.profile import Profile, ProfileError, Reason, load
from clockbot.readings import ReadingsSource, log_tail_for

from .driver import Driver as DemoDriver

DEFAULT_DOCKER_URL = "http://sockproxy-ops:2375"
PORT = 7000


def _file(env: Mapping[str, str]) -> str:
    """The setup file the drivers are built from: CLOCKBOT_PROFILE's path, else the shadow file, else ""."""
    v = env.get("CLOCKBOT_PROFILE", "").strip()
    if v not in ("", "legacy"):
        return v
    return env.get("CLOCKBOT_PROFILE_SHADOW", "").strip()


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
    path = _file(env)
    if not path:
        return create()
    profile = load(path)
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
