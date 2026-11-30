"""Write the stack's keys into .env (run once before `docker compose up`), or draft clockbot.yaml.

`python tools/setup.py` writes .env as before. `python tools/setup.py init [--app <project>] [--out <path>] [--force] [--front-door <url>]`
reads the Docker Compose app that is running here and writes a first clockbot.yaml (it only reads; `--front-door` also asks
the site's public URL once, following its redirects). With `--install host` and no Compose app (or with
`--unit <name>.service`) it reads the systemd units running here instead.

Existing values are kept, so running it again never rotates a key you already use.
ANTHROPIC_API_KEY is optional: without it Clockbot runs in RULES mode at no cost.
"""
from __future__ import annotations

import os
import re
import secrets
import stat
import sys
from pathlib import Path

_REPO_ROOT = str(Path(__file__).resolve().parent.parent)
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from clockbot.setup.shellword import QUOTE_NOTE, powershell_expands, shell_word

BIND_DIRS = ["runs", "eval-results", "intake", "tests/trap-pack"]  # bind mounts the containers write to (docker-compose.yml)

GENERATED = [
    "CLOCKBOT_PLATFORM_KEY",   # the ops API's key to the deploy tool
    "CHAOS_PLATFORM_KEY",      # the fault injector's key to the deploy tool
    "AGENT_KEY",               # the agent's key to the ops API
    "CLOCKBOT_APPROVAL_TOKEN", # a human's key for approving held actions and unlocking (empty = refuse all)
    "HARNESS_KEY",             # the test harness's key for resetting the ops API between runs
    "ALERT_WEBHOOK_TOKEN",     # Alertmanager's bearer token to the ops API
]

# The Docker install (deploy/docker/compose.yml) uses three of those and two folders. The platform keys, the harness
# key and the sandbox's other folders belong to the sandbox only.
INSTALL_GENERATED = ["AGENT_KEY", "CLOCKBOT_APPROVAL_TOKEN", "ALERT_WEBHOOK_TOKEN"]
INSTALL_DIRS = {"runs": 0o777,    # the agent (uid 10001) writes its traces here
                "intake": 0o755}  # the agent only reads it (mounted :ro); the owner drops files in
INSTALL_ENV = Path("deploy") / "docker" / ".env"
MODE_MARKER = ("# CLOCKBOT_MODE follows ANTHROPIC_API_KEY: tools/setup.py keeps it in step every time it runs. "
               "Delete this line to set CLOCKBOT_MODE yourself.")


_POSIX = os.name == "posix"      # the file mode means something here; on Windows nothing new is done
_chmod = os.chmod                # a seam: tests record the call, so the mode-setting runs on Windows too


def _mode_of(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def make_private(path: Path, posix: bool | None = None, chmod=None, mode_of=None) -> None:
    """The install's .env holds the agent key, the approval token and the Anthropic key: owner read/write only (0600).
    Says one line, and goes on, when the mode could not be set or did not stay (a file system that ignores chmod)."""
    if _POSIX if posix is None else posix:
        try:
            (chmod or _chmod)(path, 0o600)
        except OSError as e:     # e.g. a file owned by another user, or a mount that refuses chmod: say so, finish the run
            print(f"setup.py: could not set mode 0600 on {path} ({e.strerror or e}); the file keeps the mode it has. "
                  "Check it with ls -l: it holds your keys.", file=sys.stderr)
            return
        mode = (mode_of or _mode_of)(path)
        if mode & 0o077:         # chmod said yes and the file is still readable by group or others (WSL's /mnt/c does this)
            print(f"setup.py: {path} has mode {mode:04o} after chmod 0600, so other users can read it and it holds your keys. "
                  "This file system does not keep the mode: move the install off that drive, or accept that other users "
                  "can read it.", file=sys.stderr)


def set_dir_mode(path: Path, bits: int, posix: bool | None = None, chmod=None) -> None:
    """Give a folder the mode the containers need. A mode the file system refuses is one line, and the run goes on."""
    try:
        if _POSIX if posix is None else posix:
            (chmod or _chmod)(path, bits)
        else:
            path.chmod(bits)
    except OSError as e:
        print(f"setup.py: could not set mode {bits:04o} on {path} ({e.strerror or e}); the folder keeps the mode it has. "
              "If the containers cannot write there, make it writable for uid 10001 yourself.", file=sys.stderr)


def write_private(path: Path, text: str) -> None:
    """Write `text` to `path`; a new file is created 0600 (never briefly world-readable) where the mode means something."""
    if _POSIX:
        with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
    else:
        path.write_text(text, encoding="utf-8", newline="\n")


PROJECT_NAME = re.compile(r"[a-z0-9][a-z0-9_-]*")        # what Compose accepts as a project name


def _shell_word(text: str) -> str:
    return shell_word(text, posix=_POSIX)


def _powershell_expands(text: str) -> bool:
    return powershell_expands(text, posix=_POSIX)


def _compose_file(path: Path) -> str:
    """The install's compose.yml as the apply line names it: the README's own relative form from the repo's root."""
    readme_folder = os.path.normcase(str((Path.cwd() / "deploy" / "docker").resolve()))
    where = "deploy/docker" if os.path.normcase(str(path.resolve().parent)) == readme_folder else path.parent.as_posix()
    return where + "/compose.yml"


def apply_line(path: Path, project: str | None = None) -> str:
    """The command that applies the install's .env. From the repo's root it is the README's own line; elsewhere it names the
    compose file by its path; `-p <project>` is there when the install runs under its own project name."""
    line = f"docker compose -f {_shell_word(_compose_file(path))}"
    return line + (f" -p {project}" if project else "") + " up -d --build"


def print_apply_line(path: Path, project: str | None = None) -> None:
    print(f"  {apply_line(path, project)}")
    if _powershell_expands(_compose_file(path)):
        print(QUOTE_NOTE)


def default_path(install: bool) -> Path:
    root = Path(__file__).resolve().parent.parent
    return root / INSTALL_ENV if install else root / ".env"


def is_install_folder(folder: Path) -> bool:
    """The folder holds the Docker install's compose.yml (the one with the `proxyconf` service)."""
    try:
        with open(folder / "compose.yml", "rb") as f:
            return b"proxyconf" in f.read(200_000)
    except OSError:
        return False


def read_env(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                key, _, value = line.partition("=")
                values[key.strip()] = value.strip()
    return values


USAGE = """usage: python tools/setup.py                      write the stack's keys into ./.env (kept if already there)
       python tools/setup.py <path>.env            the same, into that .env file
       python tools/setup.py <path>.env --install  only the Docker install's keys and folders (no path: deploy/docker/.env);
                                                   also chosen when <path>.env sits beside the install's compose.yml
       python tools/setup.py <path>.env -p <name>  the same, and the line it prints for applying the file carries
                                                   `-p <name>` (--project <name>; for an install run under its own name)
       python tools/setup.py init [--app <project>] [--out <path>] [--force] [--front-door <url>]
                                                   read the Docker Compose app running here, draft clockbot.yaml;
                                                   --front-door: your site's public URL, watched as a customer reaches it
       python tools/setup.py init --install host [--unit <name>.service ...] [--out <path>] [--force] [--front-door <url>]
                                                   a host install: the Compose app if one runs here, else the systemd
                                                   units running here (run it with sudo: it matches ports to units and
                                                   only reads); --unit names exactly the units to write
       python tools/setup.py check [file]          prove a setup file loads, list its alert rules and action modes
       python tools/setup.py check --live          ask the running Clockbot to prove the setup (asks for the approval token)
       python tools/setup.py check --test-alert <service>
                                                   one marked test alert through Clockbot, then its incident report
       python tools/setup.py allow <action id> <ask|auto|watch> [--file <path>] [--yes] [-p <name>]
                                                   change one action's mode in the setup file, after you say yes
       python tools/setup.py kit [folder] [--write] [--ebpf --open-ports 80,443] [--disk PATH]
                                                   no monitoring yet? write the monitoring kit (a dry run without --write)
       python tools/setup.py kit --host [--apt] [--ebpf --open-ports 80,443] [--systemd-collector] [--write]
                                                   the same kit without Docker (systemd units; a dry run without --write)
       python tools/setup.py -h | --help           this text"""


def _is_env_path(arg: str) -> bool:
    """The only first argument taken as a file to write: a path whose last part is `.env` or ends in `.env`."""
    name = Path(arg).name
    return not arg.startswith("-") and (name == ".env" or name.endswith(".env") or name.startswith(".env."))


def main(argv: list[str]) -> int:
    if len(argv) > 1 and argv[1] in ("-h", "--help"):
        print(USAGE)
        return 0
    if len(argv) > 1 and argv[1] in ("init", "check", "allow", "kit"):
        # none touches .env. The repo root goes on the path so `clockbot` imports from a checkout.
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
        if argv[1] == "init":
            from clockbot.setup import init_docker
            return init_docker.main(argv[2:])
        if argv[1] == "allow":
            from clockbot.setup import allow
            return allow.main(argv[2:])
        if argv[1] == "kit":
            from clockbot.setup import kit
            return kit.main(argv[2:])
        from clockbot.setup import check
        return check.main(argv[2:])
    install = "--install" in argv[1:]
    argv = [a for a in argv if a != "--install"]
    project = None
    flags = [i for i, a in enumerate(argv) if i > 0 and a in ("-p", "--project")]
    if flags:
        value = argv[flags[0] + 1] if flags[0] + 1 < len(argv) else ""
        if len(flags) > 1 or not PROJECT_NAME.fullmatch(value):
            print("setup.py: -p/--project needs one Compose project name (lowercase letters, digits, - and _, starting with a "
                  "letter or digit); nothing was written" + chr(10) + USAGE, file=sys.stderr)
            return 2
        project = value
        argv = argv[:flags[0]] + argv[flags[0] + 2:]
    if len(argv) > 2 or (len(argv) == 2 and not _is_env_path(argv[1])):
        bad = argv[2] if len(argv) > 2 and _is_env_path(argv[1]) else argv[1]  # the extra one, not the good .env path
        shown = bad if len(bad) <= 60 and bad.isprintable() else "(that argument)"
        print(f"setup.py: unknown argument {shown!r}: it is not a command (init, check, allow, kit) and not the path of an .env "
              "file; nothing was written\n" + USAGE, file=sys.stderr)
        return 2
    path = Path(argv[1]) if len(argv) > 1 else default_path(install)
    if install and len(argv) == 1:
        path.parent.mkdir(parents=True, exist_ok=True)       # the default path names the install's own folder
    install = install or is_install_folder(path.resolve().parent)
    if project and not install:
        print("setup.py: -p/--project is for the Docker install's .env only (it names the install's Compose project); "
              "nothing was written", file=sys.stderr)
        return 2
    return write_env(path, install, project)


def write_install_env(path: Path, project: str | None = None) -> int:
    """The Docker install's .env: its three generated keys, an empty ANTHROPIC_API_KEY, a CLOCKBOT_MODE that follows the
    key, and the two folders its compose file mounts. An owner's own CLOCKBOT_MODE line is never rewritten."""
    values = read_env(path)
    lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    added = []
    mode_changed = False
    for key in INSTALL_GENERATED:
        if key not in values:
            lines.append(f"{key}={secrets.token_urlsafe(24)}")
            added.append(key)
    if "ANTHROPIC_API_KEY" not in values:
        lines.append("ANTHROPIC_API_KEY=")
        added.append("ANTHROPIC_API_KEY (empty: RULES mode)")
        values["ANTHROPIC_API_KEY"] = ""
    mode = "LIVE" if values["ANTHROPIC_API_KEY"].strip("\"' ") else "RULES"
    at = next((i for i, ln in enumerate(lines) if not ln.lstrip().startswith("#")
               and ln.partition("=")[0].strip() == "CLOCKBOT_MODE" and "=" in ln), None)
    if at is None:
        lines += [MODE_MARKER, f"CLOCKBOT_MODE={mode}"]
        added.append(f"CLOCKBOT_MODE={mode} (follows ANTHROPIC_API_KEY)")
    elif at > 0 and lines[at - 1] == MODE_MARKER:        # a line this tool wrote: it keeps it in step with the key
        was = lines[at].partition("=")[2].strip()
        if was != mode:
            lines[at] = f"CLOCKBOT_MODE={mode}"
            added.append(f"CLOCKBOT_MODE {was} -> {mode} (follows ANTHROPIC_API_KEY)")
            mode_changed = True
    if added or not path.exists():
        write_private(path, "\n".join(lines) + "\n")
    make_private(path)                                   # also an existing 0644 file from an earlier run
    print(f"{path}: added {', '.join(added) if added else 'nothing, all keys present'}")
    for name, bits in INSTALL_DIRS.items():
        d = path.parent / name
        d.mkdir(parents=True, exist_ok=True)
        set_dir_mode(d, bits)
    print(f"{', '.join(INSTALL_DIRS)}: ready for the containers ({path.parent})")
    if not values.get("APP_NETWORK", "").strip("\"' "):      # once it is set, saying "echo ... >>" again would append a second line
        shown = path.as_posix()
        print(f"Next: echo APP_NETWORK=<your app's network> >> {_shell_word(shown)}      (docker network ls lists the networks)")
        if _powershell_expands(shown):
            print(QUOTE_NOTE)
    if values["ANTHROPIC_API_KEY"].strip("\"' "):          # the key is in the file: say what the file now sets, and how to apply it
        # the key is never printed: only that it is there, and the mode the file now says
        now = lines[at].partition("=")[2].strip().strip("\"'") if at is not None else mode
        print(f"ANTHROPIC_API_KEY is set and CLOCKBOT_MODE is {now} in {path}. "
              "A running agent keeps its old mode until you apply the file with:")
        print_apply_line(path, project)
    else:
        print("To let the agent use the model, put your key on the ANTHROPIC_API_KEY= line and run this command again: "
              "CLOCKBOT_MODE then follows it.")
        if mode_changed:                                      # the key left the file: a running agent still holds it and runs LIVE
            print(f"CLOCKBOT_MODE is now {mode} in {path}. A running agent keeps its old mode until you apply the file with:")
            print_apply_line(path, project)
    return 0


def write_env(path: Path, install: bool, project: str | None = None) -> int:
    if install:
        return write_install_env(path, project)
    values = read_env(path)
    added = []
    lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    for key in GENERATED:
        if key not in values:
            lines.append(f"{key}={secrets.token_urlsafe(24)}")
            added.append(key)
    if "ANTHROPIC_API_KEY" not in values:
        lines.append("ANTHROPIC_API_KEY=")
        added.append("ANTHROPIC_API_KEY (empty: RULES mode)")
    # The agent and the grader read this one value, so a graded run always knows which mode ran. A line this tool
    # wrote (under MODE_MARKER) follows the key on every run, so a key added after the first run turns LIVE on;
    # a CLOCKBOT_MODE line the owner wrote is kept as it is.
    mode = "LIVE" if values.get("ANTHROPIC_API_KEY", "").strip("\"' ") else "RULES"
    mode_changed = False
    at = next((i for i, ln in enumerate(lines) if not ln.lstrip().startswith("#")
               and ln.partition("=")[0].strip() == "CLOCKBOT_MODE" and "=" in ln), None)
    follows = at is None or (at > 0 and lines[at - 1] == MODE_MARKER)
    if at is None:
        lines += [MODE_MARKER, f"CLOCKBOT_MODE={mode}"]
        added.append(f"CLOCKBOT_MODE={mode} (follows ANTHROPIC_API_KEY)")
    elif follows:
        was = lines[at].partition("=")[2].strip()
        if was != mode:
            lines[at] = f"CLOCKBOT_MODE={mode}"
            added.append(f"CLOCKBOT_MODE {was} -> {mode} (follows ANTHROPIC_API_KEY)")
            mode_changed = True
    write_private(path, "\n".join(lines) + "\n")          # the same keys and the Anthropic key: owner only, like the install's file
    make_private(path)                                   # also a file `cp .env.example .env` left at the umask's mode
    print(f"{path}: added {', '.join(added) if added else 'nothing, all keys present'}")
    if mode == "RULES" and follows:
        print("No ANTHROPIC_API_KEY yet, so CLOCKBOT_MODE is RULES (the $0 rules table, no model). To use the model, put "
              "your key on the ANTHROPIC_API_KEY= line and run this command again: CLOCKBOT_MODE then follows it.")
    if mode_changed:
        print(f"CLOCKBOT_MODE is now {mode}. A running stack keeps its old mode until you run: docker compose up -d")
    # The containers run as uid 10001 and write into these bind-mounted folders. On a Linux host Docker would
    # create a missing one owned by root, and the agent could not write its audit log, so make them here,
    # writable by any uid (they hold traces and results, never secrets).
    for name in BIND_DIRS:
        d = path.parent / name
        d.mkdir(parents=True, exist_ok=True)
        set_dir_mode(d, 0o777)
    print(f"{', '.join(BIND_DIRS)}: ready for the containers to write")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
