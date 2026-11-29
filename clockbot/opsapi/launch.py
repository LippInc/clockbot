"""The launcher for `CLOCKBOT_PROFILE=<path>`: the ops API on an owner's own setup file, drivers built from env only.

`python -m clockbot.opsapi` calls `build(os.environ)` when CLOCKBOT_PROFILE names a file. It loads the file, builds one
driver per platform kind the file declares that can be built from this container's environment, builds the readings
package's `ReadingsSource` on them, and hands both to `create_app(drivers=..., readings=...)`, the calls
`sandbox/demo/opsapi.py` makes for the sandbox (the sandbox's `demo` kind is refused here).

Platform kinds (the list is `clockbot.profile.verbs.PLATFORM_KINDS`):

  docker    DockerDriver on DOCKER_URL (the socket proxy's address; there is no default).
  k8s       K8sDriver on CLOCKBOT_K8S_API; its service account token is read from CLOCKBOT_K8S_TOKEN_FILE (optional
            CLOCKBOT_K8S_CA_FILE). Both must be given: the container is not a pod, so there is no in-cluster default.
  vercel    VercelDriver on VERCEL_TOKEN (optional VERCEL_TEAM_ID).
  external  no driver: the service is watched through its `health` URL only.
  systemd   SystemdDriver (systemctl, and sudo for a restart), process   ProcessDriver (a TCP port on the host's loopback).
            Both run on the host, so they are built only when CLOCKBOT_HOST_DRIVERS=1 (deploy/host/'s ops API unit sets
            it); in a container (no flag) they are refused as before: a container has neither systemctl nor the host's
            loopback.
  render, railway, netlify, cloudflare, fly, heroku   no driver exists in Clockbot yet.

A kind that has an action needing its driver (restart, rollback, scale, compress_logs) and cannot be built stops the
start: every reason is printed, one per line, exit code 2, naming the kind and what it needs. A kind that no such
action uses and cannot be built is left out with a line on stderr saying so (those services are read through their
`health` URL only). Nothing is ever left out without a word.
"""
from __future__ import annotations

import os
import sys
from collections.abc import Callable, Mapping
from typing import Any

import httpx

from clockbot.opsapi.app import create_app
from clockbot.opsapi.registry import PLATFORM_VERBS
from clockbot.profile import Profile, ProfileError, Reason, load
from clockbot.readings import ReadingsSource, log_tail_for, mounts
from clockbot.readings.host import _compress_folders, declared_disk_paths

PORT = 7000
HOST_FLAG = "CLOCKBOT_HOST_DRIVERS"
HOST_ONLY = ("{kind} services run on the host (systemctl and sudo, or a port on the host's loopback); this ops API "
             "is not told it runs on the host, so it cannot build that driver here: a container has neither, and an "
             "ops API on the host is started by deploy/host/install.sh, which sets CLOCKBOT_HOST_DRIVERS=1")
NO_DRIVER = "Clockbot has no driver for the {kind} platform yet"


def _docker(env, http, clock):
    url = env.get("DOCKER_URL", "").strip()
    if not url:
        return None, "set DOCKER_URL to the socket proxy's address (compose.yml sets http://sockproxy:2375)"
    from clockbot.drivers.docker import DockerDriver
    return DockerDriver(url, http=http, clock=clock), ""


def _k8s(env, http, clock):
    api = env.get("CLOCKBOT_K8S_API", "").strip()
    token = env.get("CLOCKBOT_K8S_TOKEN_FILE", "").strip()
    if not api or not token:
        return None, "set CLOCKBOT_K8S_API (the API server's https URL) and CLOCKBOT_K8S_TOKEN_FILE (a mounted service account token)"
    if not os.path.isfile(token):
        return None, "CLOCKBOT_K8S_TOKEN_FILE names a file that is not there in this container"
    from clockbot.drivers.k8s import K8sDriver
    return K8sDriver(api_url=api, token_file=token, ca_file=env.get("CLOCKBOT_K8S_CA_FILE", "").strip() or None,
                     http=http, clock=clock), ""


def _vercel(env, http, clock):
    token = env.get("VERCEL_TOKEN", "").strip()
    if not token:
        return None, "set VERCEL_TOKEN (and VERCEL_TEAM_ID for a team project)"
    from clockbot.drivers.vercel import VercelDriver
    return VercelDriver(token=token, team_id=env.get("VERCEL_TEAM_ID", "").strip() or None, http=http, clock=clock), ""


def _on_host(env) -> bool:
    return str(env.get(HOST_FLAG, "")).strip() == "1"


def _systemd(env, http, clock):
    if not _on_host(env):
        return None, HOST_ONLY.format(kind="systemd")
    from clockbot.drivers.systemd import SystemdDriver
    return SystemdDriver(http=http, clock=clock), ""


def _process(env, http, clock):
    if not _on_host(env):
        return None, HOST_ONLY.format(kind="process")
    from clockbot.drivers.process import ProcessDriver
    return ProcessDriver(clock=clock), ""


BUILDERS: dict[str, Callable[..., tuple[Any, str]]] = {"docker": _docker, "k8s": _k8s, "vercel": _vercel,
                                                       "systemd": _systemd, "process": _process}


def drivers_for(profile: Profile, env: Mapping[str, str] = os.environ, http: httpx.AsyncClient | None = None,
                clock: Any = None, say: Callable[[str], None] | None = None) -> dict[str, Any]:
    """One driver per platform kind the file declares that this container can build from `env`. Raises ProfileError
    (every reason) for the sandbox's `demo` kind and for a kind some platform action needs that cannot be built."""
    say = say or (lambda line: print(line, file=sys.stderr))
    kinds: dict[str, list[str]] = {}
    for sid, svc in profile.services.items():
        kinds.setdefault(svc.platform.kind, []).append(sid)
    needed: dict[str, list[str]] = {}      # kind -> the actions that cannot run without its driver
    for aid, a in profile.actions.items():
        if a.verb in PLATFORM_VERBS:
            for t in a.targets:
                if t in profile.services:
                    needed.setdefault(profile.services[t].platform.kind, [])
                    if aid not in needed[profile.services[t].platform.kind]:
                        needed[profile.services[t].platform.kind].append(aid)
    reasons: list[Reason] = []
    out: dict[str, Any] = {}
    for kind in kinds:
        if kind == "demo":
            reasons.append(Reason("services." + kinds[kind][0] + ".platform.kind", None,
                                  "the `demo` platform kind belongs to the sandbox and is refused here; use the kind "
                                  "your app really runs on"))
            continue
        if kind == "external":
            continue                                   # watched through `health` only; it needs no driver
        build_one = BUILDERS.get(kind)
        why = ""
        if build_one is not None:
            try:
                driver, why = build_one(env, http, clock)
            except Exception as exc:                   # a constructor that refuses names its own reason
                driver, why = None, f"the {kind} driver refused its settings: {exc}"
            if driver is not None:
                out[kind] = driver
                continue
        else:
            why = NO_DRIVER.format(kind=kind)
        if kind in needed:
            acts = ", ".join(needed[kind])
            reasons.append(Reason("actions." + needed[kind][0], None,
                                  f"no driver for platform kind `{kind}` (needed by {acts}): {why}"))
        else:
            say(f"clockbot: no {kind} driver ({why}); {', '.join(kinds[kind])} will be read through its health URL only")
    if reasons:
        raise ProfileError(reasons)
    return out


def _folder_reason(where: str, path: str, writable: bool, verdict: mounts.Verdict) -> Reason:
    line = mounts.compose_line(path, writable)
    ro_note = ", read_only: true" if not writable else ""
    if verdict.code == "relative":
        return Reason(where, None, f"{path} must be an absolute path (the same path inside the ops API container as on "
                                   f"the host); see {mounts.DOCS}")
    if verdict.code == "not_writable":
        return Reason(where, None, f"{path} is mounted into the ops API container but is {verdict.why}; compress_logs "
                                   f"writes there. See {mounts.DOCS}")
    if verdict.code == "read_only":
        return Reason(where, None, f"{path} is on a read-only mount, and compress_logs needs the folder writable: make "
                                   f"its volumes line under `opsapi:` in deploy/docker/compose.yml writable (no "
                                   f"read_only), as {line} ; see {mounts.DOCS}")
    what = ("compress_logs needs it writable" if writable else
            "a disk reading is read-only" + ro_note.replace(", ", " (", 1) + ")")
    return Reason(where, None, f"{path} is not a folder the ops API container can see (it would read the container's "
                               f"own disk, not yours); {what}. Add under `opsapi:` `volumes:` in "
                               f"deploy/docker/compose.yml: {line} ; see {mounts.DOCS}")


def _check_folders(profile: Profile, env: Mapping[str, str], path: str,
                   view: mounts.ContainerView | None) -> list[Reason]:
    """The container install only (ops API not on the host): every declared disk path and compress_logs folder must be
    inside a mount the owner added to this container, a compress folder on a writable one. Sets the view the readings
    ask afterwards (`mounts.activate`). The host install reads its own disks: no view, no reasons."""
    if _on_host(env):
        mounts.activate(None)
        return []
    needs: dict[str, tuple[str, bool]] = {}
    for aid, action in profile.actions.items():
        for folder in _compress_folders(action):
            needs[folder] = (f"actions.{aid}.folder", True)
    for disk in declared_disk_paths(profile):
        needs.setdefault(disk, (f"disk.{disk}.used_ratio", False))
    if not needs:
        mounts.activate(None)
        return []
    unreadable = ""
    if view is None:
        try:
            view = mounts.load_view(own=mounts.own_mounts(env, path))
        except OSError as exc:
            view, unreadable = mounts.ContainerView([]), f"{type(exc).__name__}: {exc}"
    mounts.activate(view)
    reasons: list[Reason] = []
    for folder, (where, writable) in needs.items():
        if unreadable:
            reasons.append(Reason(where, None, f"cannot check that this container sees {folder}: "
                                               f"{mounts.MOUNTINFO} is unreadable ({unreadable}); if this ops API runs "
                                               f"on the host, not in a container, it is started with {HOST_FLAG}=1"))
            continue
        verdict = view.verdict(folder, writable)
        if not verdict.ok:
            reasons.append(_folder_reason(where, folder, writable, verdict))
    return reasons


def build(env: Mapping[str, str] = os.environ, http: httpx.AsyncClient | None = None, clock: Any = None,
          create: Any = create_app, say: Callable[[str], None] | None = None,
          view: mounts.ContainerView | None = None):
    """The app this launcher serves: the file named by env CLOCKBOT_PROFILE, its drivers, its readings source.
    `view` is the container's mounts (default: this process's /proc/self/mountinfo)."""
    path = env.get("CLOCKBOT_PROFILE", "").strip()
    if path in ("", "legacy"):
        raise ProfileError([Reason("", None, "launch.build needs CLOCKBOT_PROFILE=<path to the setup file>")])
    if create is create_app and os.environ.get("CLOCKBOT_PROFILE", "").strip() != path:
        # create_app reads CLOCKBOT_PROFILE from the process environment; a different `env` would start legacy mode
        # with drivers it ignores.
        raise ProfileError([Reason("", None, "CLOCKBOT_PROFILE must be set in the process environment")])
    profile = load(path)
    folder_reasons = _check_folders(profile, env, path, view)
    try:
        drivers = drivers_for(profile, env, http=http, clock=clock, say=say)
    except ProfileError as exc:
        raise ProfileError(exc.reasons + folder_reasons) from None
    if folder_reasons:
        raise ProfileError(folder_reasons)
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
    # proxy_headers off: uvicorn would otherwise let X-Forwarded-For rewrite the peer address the origin guard checks
    # whenever FORWARDED_ALLOW_IPS (which ops.env can set) trusts the sender; nothing sits in front of the ops API
    uvicorn.run(app, host="0.0.0.0", port=PORT, access_log=False, proxy_headers=False)
    return 0
