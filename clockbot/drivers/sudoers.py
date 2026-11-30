"""The generated sudoers lines: the host boundary of the systemd driver (contract section 2 (c)).

`render_sudoers(profile, user)` gives one line per declared systemd unit that some `restart` action targets,
and nothing else: no wildcard, no other command, no `ALL` as a command. A unit the file does not name never
appears. `python -m clockbot.drivers.sudoers <clockbot.yaml> --user <name> [--systemctl <path>]` prints it.

`visudo -cf` checks only that a file is valid sudoers syntax: it accepts `restart *` and an unknown alias. So the
content gate is here: every line is checked by `check_grant_line` before it is returned, and the setup check
(`SystemdDriver.check`) asks sudo itself what the ops user may run.
"""
from __future__ import annotations

import argparse
import os
import stat
import re
import sys

from .base import DriverError
from .systemd import SYSTEMCTL, check_command_path, unit_of

USER_RE = re.compile(r"^[a-z_][a-z0-9_-]{0,31}$")
USER_RULE = "a user name must match ^[a-z_][a-z0-9_-]{0,31}$"
# The one shape a grant line may have. A lower-case user cannot be an alias (aliases are upper case), the command is an
# absolute path with no wildcard character, the unit ends in .service: there is no `*`, `?`, `[`, `,`, `ALL` or alias.
GRANT_RE = re.compile(r"(?P<user>[a-z_][a-z0-9_-]{0,31}) ALL=\(root\) NOPASSWD: (?P<cmd>/(?:[A-Za-z0-9._+-]+/)*systemctl) restart "
                      r"(?P<unit>[A-Za-z0-9@._-]+\.service)")
# The start grant (a `start` action's unit): the same shape with `start`, never a wildcard, never a stop.
GRANT_START_RE = re.compile(GRANT_RE.pattern.replace(" restart ", " start "))


def check_grant_line(line: str, verb: str = "restart") -> None:
    """Refuse any grant line that is not exactly `<user> ALL=(root) NOPASSWD: <abs path> restart <one literal unit>`
    (`start` instead of `restart` with verb="start")."""
    m = (GRANT_START_RE if verb == "start" else GRANT_RE).fullmatch(line) if isinstance(line, str) else None
    if m is None or m["unit"].startswith("-") or ".." in m["cmd"].split("/") or "//" in m["cmd"]:
        shown = line if isinstance(line, str) and len(line) <= 120 else "(too long or not text)"
        raise DriverError(f"grant line {shown!r} refused: a grant is exactly "
                          f"`<user> ALL=(root) NOPASSWD: <absolute path> restart <one literal unit>.service`; "
                          f"wildcards, aliases, lists and ALL are never written (visudo -cf checks syntax only)")


def _check_systemctl_file(path: str) -> None:
    """Step one of `grant_systemctl`: sudo will run that file as root, so nobody else may be able to replace it. The file
    (the name given, and what a symlink leads to) and every folder from `/` down to it must be owned by root and not
    writable by group or others: a root-owned copy inside a folder another user owns could be swapped by that user."""
    check_command_path(path, "systemctl path", "systemctl")
    try:
        real = os.path.realpath(path)
        checked = [("it", os.lstat(path)), ("what it leads to", os.stat(path))]
        # the path as given too: every part of it that is a link must be owned by root, so nobody else can repoint it
        parts = path.split("/")
        for k in range(2, len(parts)):
            prefix = "/".join(parts[:k])
            if os.path.islink(prefix):
                checked.append((f"the link {prefix}", os.lstat(prefix)))
            else:
                checked.append((f"the folder {prefix}", os.stat(prefix)))
    except OSError:
        raise DriverError(f"systemctl path {path!r} refused: it does not exist on this host") from None
    folder = os.path.dirname(real)
    while True:
        checked.append((f"the folder {folder}", os.stat(folder)))
        if folder == os.path.dirname(folder):
            break
        folder = os.path.dirname(folder)
    for label, st in checked:
        if st.st_uid != 0 or (st.st_mode & 0o022 and not stat.S_ISLNK(st.st_mode)):
            raise DriverError(f"systemctl path {path!r} refused: {label} must be owned by root and not writable by group "
                              f"or others (sudo runs the file as root, and whoever can replace it or a folder above it "
                              f"could run their own file as root)")


def _resolved_systemctl(path: str) -> str:
    """Step two of `grant_systemctl`: the real path of what the given one leads to, so a link on the way can not be
    repointed after the check. It must still be a program named exactly `systemctl`."""
    real = os.path.realpath(path)
    check_command_path(real, "systemctl path (resolved)", "systemctl")
    return real


def grant_systemctl(path: str) -> str:
    """The ONE way to turn a systemctl path a human gave into the path a grant line may name: the CLI's `--systemctl`
    and the coming `grant` command both call it, and nothing else may call the two steps behind it (a test pins that).
    It refuses a path that is not an absolute plain path to a program named `systemctl`, that does not exist, or whose
    file, links or folders (every one from `/` down) are not owned by root and not writable by group or others, and
    returns the real path, which is what goes into the grant line and what the driver is built with. Call it before
    anything is written, on every path a grant may name."""
    _check_systemctl_file(path)
    return _resolved_systemctl(path)


def restart_units(profile) -> list[str]:
    """The declared systemd units some `restart` action targets, in file order, each once."""
    units: list[str] = []
    for action in profile.actions.values():
        if action.verb != "restart":
            continue
        for sid in action.targets:
            svc = profile.services.get(sid)
            if svc is None or svc.platform.kind != "systemd":
                continue
            try:
                unit = unit_of(svc)
            except DriverError as exc:
                raise DriverError(f"service {sid}: {exc}") from None
            if unit not in units:
                units.append(unit)
    return units


def start_units(profile) -> list[str]:
    """The declared systemd units some `start` action targets, in file order, each once (the start grant exists only for these)."""
    units: list[str] = []
    for action in profile.actions.values():
        if action.verb != "start":
            continue
        for sid in action.targets:
            svc = profile.services.get(sid)
            if svc is None or svc.platform.kind != "systemd":
                continue
            try:
                unit = unit_of(svc)
            except DriverError as exc:
                raise DriverError(f"service {sid}: {exc}") from None
            if unit not in units:
                units.append(unit)
    return units


def render_sudoers(profile, user: str, source: str | None = None, systemctl: str = SYSTEMCTL) -> str:
    if not isinstance(user, str) or not USER_RE.fullmatch(user):
        shown = user if isinstance(user, str) and re.fullmatch(r"[\w.-]{1,40}", user) else "(not a plain name)"
        raise DriverError(f"user {shown!r} refused: {USER_RULE}")
    systemctl = check_command_path(systemctl, "systemctl path", "systemctl")
    name = re.sub(r"[^A-Za-z0-9_.-]", "?", os.path.basename(source.replace("\\", "/")))[:80] if source else None
    origin = f"{name} (sha256 {profile.sha256[:12]})" if name else f"a setup file (sha256 {profile.sha256[:12]})"
    units = restart_units(profile)
    starts = start_units(profile)
    lines = [f"# Generated by clockbot.drivers.sudoers from {origin}. Do not edit; regenerate it."]
    if starts:       # a file with no start line keeps the header it always had, byte for byte
        lines.append("# One line per declared systemd unit that a restart action targets, and one `start` line per unit a "
                     "start action targets; nothing else is granted.")
        lines.append("# A `start` line starts a crashed unit; it never stops or restarts one.")
    else:
        lines.append("# One line per declared systemd unit that a restart action targets; nothing else is granted.")
    if not units and not starts:
        lines.append("# No restart action targets a systemd unit in that file: nothing is granted.")
    grants = [f"{user} ALL=(root) NOPASSWD: {systemctl} restart {unit}" for unit in units]
    for line in grants:
        check_grant_line(line)
    start_grants = [f"{user} ALL=(root) NOPASSWD: {systemctl} start {unit}" for unit in starts]
    for line in start_grants:
        check_grant_line(line, "start")
    grants += start_grants
    return "\n".join(lines + grants) + "\n"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m clockbot.drivers.sudoers",
                                 description="Print the sudoers lines for the systemd units a setup file restarts.")
    ap.add_argument("file", help="the clockbot.yaml")
    ap.add_argument("--user", required=True, help="the OS user that runs the ops API")
    ap.add_argument("--systemctl", default=None,
                    help=f"absolute path of systemctl on this host (default {SYSTEMCTL}); must exist, be named systemctl, "
                         f"be owned by root and not writable by group or others")
    args = ap.parse_args(sys.argv[1:] if argv is None else argv)
    from clockbot.profile import ProfileError, load
    try:
        profile = load(args.file)
    except ProfileError as exc:
        for reason in exc.reasons:
            print(reason, file=sys.stderr)
        return 1
    try:
        systemctl = grant_systemctl(args.systemctl) if args.systemctl is not None else SYSTEMCTL
        sys.stdout.write(render_sudoers(profile, args.user, source=args.file, systemctl=systemctl))
    except DriverError as exc:
        print(exc, file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
