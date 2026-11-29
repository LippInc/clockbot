"""The host boundary for Docker (contract section 2c): the socket-proxy rule, generated from the setup file.

`render_proxy_config(profile)` returns the haproxy file that sits in front of the Docker socket. It allows:

  GET  /containers/json                          any query (the driver finds containers by label)
  GET  /containers/<name>/json and /stats        every declared docker service
  GET  /containers/<name>/logs                   only a service that declares `logs: docker`, by name (any query)
  POST /containers/<name>/restart                only a service some `restart` action targets
  POST /containers/<name>/start                   only a service some `start` action targets (a file with none has no such line)

where `<name>` is `^<project>-<service>-[0-9]+$` (Compose's default container name) of that one service.
Everything else is `deny` (and a decoded path with anything but visible ASCII is refused first): create, exec, images, volumes, networks, build, any DELETE, any other container,
a declared name with a suffix, another project's container with the same service name. The match runs on the
URL-decoded path with whole-path anchors, so `%2F` and `..` tricks never reach a name.

    python -m clockbot.drivers.dockguard <clockbot.yaml> > dockguard.cfg

The rules use haproxy's predefined `METH_GET` (GET and HEAD, both read-only) and `METH_POST`.
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

VERSION_PREFIX = r"(/v[0-9]+[.][0-9]+)?"          # an optional API version segment, nothing else may sit before /containers
_SAFE_CHAR = re.compile(r"[A-Za-z0-9_@:-]")      # a literal in a regex; `.` is written [.]; the loader's id rule allows nothing else
_NAME_OK = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.@:-]*")

FRAME = """\
# The Docker API filter in front of the Docker socket, generated from {source}.
# Do not edit: regenerate with `python -m clockbot.drivers.dockguard <clockbot.yaml> > dockguard.cfg`.
# Everything not listed here is refused: no create, no exec, no images, no volumes, no networks, no build, no DELETE.
global
    log stdout format raw daemon info
    maxconn 200

defaults
    mode http
    log global
    option httplog
    option http-server-close
    timeout http-request 10s
    timeout connect 10s
    timeout client 2m
    timeout server 2m

backend dockerbackend
    server dockersocket /var/run/docker.sock

frontend dockerfrontend
    bind :2375
{rules}
    http-request deny
    default_backend dockerbackend
"""


def ere_literal(text: str) -> str:
    """`text` as a literal inside an extended regex that is also safe in a haproxy config line (no backslash,
    no space, no quote, no brace). Only the loader's id characters are carried; anything else is refused."""
    if not _NAME_OK.fullmatch(text):
        raise ValueError(f"{text!r} cannot be written into the proxy rule: only letters, digits and _ . @ : - are allowed")
    return "".join(c if _SAFE_CHAR.fullmatch(c) else "[" + c + "]" for c in text)


def name_pattern(project: str, service: str) -> str:
    return f"{ere_literal(project)}-{ere_literal(service)}-[0-9]+"


def _docker_services(profile) -> list[tuple[str, str, bool, bool, bool]]:
    """(project, service, restartable, logs_docker, startable) for every distinct declared docker service, in file order.
    `startable`: some `start` action targets it (G11: the start grant exists only for those)."""
    restart_targets = {t for a in profile.actions.values() if a.verb == "restart" for t in a.targets}
    start_targets = {t for a in profile.actions.values() if a.verb == "start" for t in a.targets}
    seen: dict[tuple[str, str], tuple[bool, bool, bool]] = {}
    for sid, svc in profile.services.items():
        plat = svc.platform
        if getattr(plat, "kind", None) != "docker":
            continue
        key = (plat.project, plat.service)
        was_restart, was_logs, was_start = seen.get(key, (False, False, False))
        seen[key] = (was_restart or sid in restart_targets, was_logs or getattr(svc, "logs", None) == "docker",
                     was_start or sid in start_targets)
    return [(p, s, r, lg, st) for (p, s), (r, lg, st) in seen.items()]


# First rule: a path with anything but visible ASCII once decoded (a control character, a space, a byte over 127) is
# refused before any allow rule runs, so a trailing newline can never ride on a regex `$`.
DENY_ODD_PATH = "    http-request deny if { path,url_dec -m reg [^!-~] }"


def allow_rules(profile) -> list[str]:
    rules = [DENY_ODD_PATH,
             f"    http-request allow if METH_GET {{ path,url_dec -m reg ^{VERSION_PREFIX}/containers/json$ }}"]
    for project, service, restartable, logs_docker, startable in _docker_services(profile):
        pat = name_pattern(project, service)
        rules.append(f"    http-request allow if METH_GET {{ path,url_dec -m reg ^{VERSION_PREFIX}/containers/{pat}/(json|stats)$ }}")
        if logs_docker:
            rules.append(f"    http-request allow if METH_GET {{ path,url_dec -m reg ^{VERSION_PREFIX}/containers/{pat}/logs$ }}")
        if restartable:
            rules.append(f"    http-request allow if METH_POST {{ path,url_dec -m reg ^{VERSION_PREFIX}/containers/{pat}/restart$ }}")
        if startable:
            rules.append(f"    http-request allow if METH_POST {{ path,url_dec -m reg ^{VERSION_PREFIX}/containers/{pat}/start$ }}")
    return rules


def render_proxy_config(profile) -> str:
    source = f"the setup file (sha256 {profile.sha256})" if getattr(profile, "sha256", "") else "the setup file"
    return FRAME.format(source=source, rules="\n".join(allow_rules(profile)))


def main(argv: list[str] | None = None) -> int:
    from clockbot.profile import ProfileError, load

    args = sys.argv[1:] if argv is None else argv
    if len(args) != 1:
        print("usage: python -m clockbot.drivers.dockguard <clockbot.yaml> > dockguard.cfg", file=sys.stderr)
        return 2
    try:
        profile = load(Path(args[0]))
    except ProfileError as exc:
        for reason in exc.reasons:
            print(reason, file=sys.stderr)
        return 1
    except OSError as exc:
        print(f"cannot read {args[0]}: {type(exc).__name__}", file=sys.stderr)
        return 1
    sys.stdout.buffer.write(render_proxy_config(profile).encode("utf-8"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
