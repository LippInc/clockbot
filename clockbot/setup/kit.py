"""`python tools/setup.py kit`: write the monitoring kit's files (Docker), so an app with no monitoring of its own can have some.

The kit is Prometheus and node_exporter in two hardened containers, and, only when asked for, the eBPF tier (OBI). The
files come from `clockbot.kit.generate.kit_files`; this command is the way an owner gets them. It

* is a dry run unless `--write` is given: it prints what it would write and writes nothing;
* never overwrites a file that is already there and differs: it shows the difference and stops (nothing is written);
* checks what it wrote with `clockbot.kit.verify` and prints the result (plus Compose's own reading of the file, when
  `docker` is on the PATH);
* prints the lines the owner adds to `clockbot.yaml` so Clockbot reads the kit, after the real loader has accepted
  exactly those lines.

Besides the kit's two files it writes `clockbot-join.yml`, a small Compose override that puts the ops API on the kit's
network, because the kit's network is internal and nothing else could ask Prometheus.

`--host` is the no-Docker kit (systemd units, or the distro's packages): it calls `tools/kit_install.py`'s `main`, which is a
dry run unless `--write` is given. Like `check`, this runs in Clockbot's own Python environment (the loader needs pydantic and
PyYAML); where it cannot import them, `--host` prints the sudo command with the virtualenv's Python and exits 2.
"""
from __future__ import annotations

import argparse
import difflib
import importlib
import json
import re
import shlex
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Callable

DEFAULT_PROJECT = "clockbot-kit"
DEFAULT_DIR = "deploy/docker/kit"                  # beside the Docker install (deploy/docker/compose.yml)
INSTALL_COMPOSE = "deploy/docker/compose.yml"
JOIN_FILE = "clockbot-join.yml"
HOST_TOOL = Path("tools") / "kit_install.py"
PROMETHEUS_PORT = 9090
DIFF_LINES = 40                                    # per file; the rest is counted, not shown
_PROJECT = re.compile(r"[a-z0-9][a-z0-9_-]{0,62}")

USAGE = """usage: python tools/setup.py kit [folder] [--write] [--ebpf --open-ports 80,443] [--disk PATH]... [--project NAME]
       python tools/setup.py kit --host [--apt] [--ebpf --open-ports 80,443] [--systemd-collector] [--write]
                                       (dry run unless --write; the options are those of tools/kit_install.py)
  folder         where the kit's files go (default deploy/docker/kit, beside the Docker install)
  --write        write the files; without it this is a dry run that writes nothing
  --ebpf         also add the eBPF tier (OBI), off unless you ask; it needs --open-ports
  --open-ports   the ports OBI watches, like 80,443 (only with --ebpf)
  --disk PATH    a host disk Clockbot should watch through the kit, one flag per disk (/ is always read)
  --project NAME the Compose project name the kit runs under (default clockbot-kit)
  --host         the kit without Docker (systemd units); see tools/kit_install.py"""


class Refused(Exception):
    """The input breaks a limit this command names. Exit 2; nothing was written."""


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        raise Refused(message)

    def exit(self, status=0, message=None):  # -h is handled before parsing
        raise Refused(message or "")


def _parser() -> argparse.ArgumentParser:
    p = _Parser(prog="python tools/setup.py kit", add_help=False)
    p.add_argument("folder", nargs="?")
    p.add_argument("--write", action="store_true")
    p.add_argument("--ebpf", action="store_true")
    p.add_argument("--open-ports", "--ports", dest="open_ports", action="append", default=None)
    p.add_argument("--disk", action="append", default=[], dest="disks")
    p.add_argument("--project", default=DEFAULT_PROJECT)
    return p


# ---- the pieces of text ---------------------------------------------------------------------------------------


def join_text(project: str) -> str:
    """The override that puts the ops API on the kit's network (`<project>_<network>`, which Compose names)."""
    return (
        "# Clockbot kit: lets the ops API ask the kit's Prometheus. The kit's network is internal, so only the ops API\n"
        "# joins it, here; nothing else of Clockbot does. Start the kit first (the network must exist), then use this\n"
        "# file beside the install's compose file:  docker compose -f deploy/docker/compose.yml -f clockbot-join.yml up -d\n"
        "services:\n"
        "  opsapi:\n"
        "    networks:\n"
        "      kit: {}\n"
        "networks:\n"
        "  kit:\n"
        "    external: true\n"
        f"    name: {project}_kit\n"
    )


def prometheus_url(project: str) -> str:
    """The container's own name (Compose: <project>-<service>-1), which only the kit has: the service name `prometheus` could
    also be the owner's own Prometheus on the app's network, which the ops API is on too."""
    return f"http://{project}-prometheus-1:{PROMETHEUS_PORT}"


def _q(text: str) -> str:
    return json.dumps(text)       # a double-quoted YAML scalar


def disk_paths(extra: list[str]) -> list[str]:
    """`/` first (node_exporter already reads the host's root through its own /host mount), then each --disk once."""
    out = ["/"]
    for path in extra:
        if path not in out:
            out.append(path)
    return out


def yaml_lines(project: str, disks: list[str]) -> tuple[str, str]:
    """The two things the owner adds: the top-level `prometheus` line, and the builtin source's `disks` entry."""
    prom = f"prometheus: {{url: {_q(prometheus_url(project))}}}"
    entries = ", ".join(f"{{path: {_q(p)}, from: kit}}" for p in disks)
    return prom, f"disks: [{entries}]"


def builtin_line(disk_entry: str) -> str:
    """The whole line the owner puts in place of the one `init` writes (init_docker.py: `- {id: "builtin", kind: "builtin",
    rules: "on"}`). `disks:` on a line of its own, or beside `sources:`, does not load; inside these braces it does."""
    return f'- {{id: "builtin", kind: "builtin", rules: "on", {disk_entry}}}'


def loader_check(prom: str, disks: str) -> list[str]:
    """Load a small setup file that holds exactly the printed lines; the loader's reasons, or [] when it accepts it."""
    from clockbot.profile import ProfileError, load
    skeleton = (
        "version: 1\n"
        'app: {name: kitcheck, description: "Stand-in app for checking the kit lines."}\n'
        "services:\n"
        '  web: {platform: {kind: docker, project: kitcheck, service: web}, health: "http://web:8000/healthz"}\n'
        f"{prom}\n"
        f"alerts:\n  sources:\n    {builtin_line(disks)}\n"
    )
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "clockbot.yaml"
        path.write_text(skeleton, encoding="utf-8", newline="\n")
        try:
            load(path)
        except ProfileError as e:
            return [str(r) for r in e.reasons] or [str(e)]
    return []


# ---- the files ------------------------------------------------------------------------------------------------


def _norm(text: str) -> str:
    return text.replace("\r\n", "\n")


def plan_files(folder: Path, files: dict[str, str]) -> list[tuple[str, Path, str, str, str | None]]:
    """(name, path, new text, state, text on disk). state: new | same | changed. Line endings alone do not make a change."""
    plan = []
    for name, text in files.items():
        path = folder / name
        if not path.exists():
            plan.append((name, path, text, "new", None))
            continue
        if path.is_dir():
            raise Refused(f"{path} is a folder, not a file; move it away or name another folder")
        try:
            on_disk = path.read_bytes().decode("utf-8")
        except UnicodeDecodeError:
            on_disk = path.read_bytes().decode("utf-8", errors="replace")
            plan.append((name, path, text, "changed", on_disk))
            continue
        plan.append((name, path, text, "same" if _norm(on_disk) == text else "changed", on_disk))
    return plan


def _diff(name: str, on_disk: str, new: str) -> list[str]:
    lines = list(difflib.unified_diff(_norm(on_disk).splitlines(), new.splitlines(),
                                      f"{name} (what is there)", f"{name} (what this command writes)", lineterm="", n=1))
    if len(lines) > DIFF_LINES:
        lines = lines[:DIFF_LINES] + [f"... {len(lines) - DIFF_LINES} more lines"]
    return ["    " + ln for ln in lines]


def _findings(report) -> list[str]:
    out = [f"{f.rule}{' on ' + f.service if f.service else ''}: {f.detail}" for f in report.findings]
    if len(out) > 10:
        out = out[:10] + [f"and {len(out) - 10} more"]
    return out


def _normalized_line(compose_path: Path, expected_text: str | None) -> str:
    """Compose's own reading of the file against the regenerated one (the recipe in clockbot.kit.verify's docstring)."""
    from clockbot.kit import verify
    if expected_text is None:
        return "Compose's own reading: not compared, a check above refused the file"
    if shutil.which("docker") is None:
        return "Compose's own reading: normalized check not run: docker is not on PATH, so docker compose config cannot run"
    with tempfile.TemporaryDirectory() as tmp:
        expected_path = Path(tmp) / "compose.yml"
        expected_path.write_text(expected_text, encoding="utf-8", newline="\n")
        found, why = verify.normalized_with_reason(compose_path)
        expected, why2 = verify.normalized_with_reason(expected_path, project_directory=compose_path.parent)
    if found is None or expected is None:
        return f"Compose's own reading: normalized check not run: {why or why2}"
    report = verify.compose_config(found, expected)
    if report.clean:
        return "Compose's own reading: the same as the regenerated file (clean)"
    return "Compose's own reading differs: " + "; ".join(_findings(report))


# ---- the command ----------------------------------------------------------------------------------------------


def host_args(argv: list[str]) -> list[str]:
    """The words after `--host`, in the names tools/kit_install.py takes: `--open-ports` is its `--ports`, in both spellings
    (`--open-ports 80,443` and `--open-ports=80,443`)."""
    out = []
    for a in argv:
        if a == "--open-ports":
            a = "--ports"
        elif a.startswith("--open-ports="):
            a = "--ports=" + a.split("=", 1)[1]
        out.append(a)
    return out


def _venv_python(root: Path) -> str:
    return next((str(c) for c in (root / ".venv" / "bin" / "python", root / "venv" / "bin" / "python",
                                  root / ".venv" / "Scripts" / "python.exe") if c.exists()),
                "<path to Clockbot's virtualenv>/bin/python")


def run_host(argv: list[str], root: Path, say: Callable[[str], None]) -> int:
    """`--host`: hand the rest of the command line to `tools/kit_install.py` (the kit without Docker: systemd units, or the
    distro's own packages with `--apt`), which is a dry run unless it is given `--write`. Where this Python cannot import
    the Clockbot packages, say so with the one command that will work (the venv's Python under sudo), as that tool does."""
    rest = host_args(argv)
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))
    try:
        tool = importlib.import_module("tools.kit_install")
    except ImportError as missing:
        tool_path = root / HOST_TOOL
        print(f"kit_install.py: this Python ({sys.executable}) cannot import the Clockbot packages ({missing}). "
              "Run the installer with the Python of Clockbot's virtualenv, where its requirements are installed:\n"
              f"  sudo {_venv_python(root)} {tool_path} {' '.join(shlex.quote(a) for a in rest)}", file=sys.stderr)
        return 2
    return tool.main(rest)


def main(argv: list[str], say: Callable[[str], None] = print, root: Path | None = None) -> int:
    root = root or Path(__file__).resolve().parents[2]
    if any(a in ("-h", "--help") for a in argv):
        say(USAGE)
        return 0
    if "--host" in argv:
        return run_host([a for a in argv if a != "--host"], root, say)
    try:
        return _kit(argv, root, say)
    except Refused as e:
        print(f"setup.py kit: {e}; nothing was written\n" + USAGE, file=sys.stderr)
        return 2


def _kit(argv: list[str], root: Path, say: Callable[[str], None]) -> int:
    from clockbot.kit import EBPF_RED_LINE, KIT_DISK_DOC, kit_files, verify_compose

    args = _parser().parse_args(argv)
    if not _PROJECT.fullmatch(args.project):
        raise Refused(f"--project {args.project!r} is not a Compose project name: lowercase letters, digits, - and _, "
                      "starting with a letter or digit")
    if args.open_ports is not None and len(args.open_ports) > 1:
        raise Refused("--open-ports is given once: list every port in that one flag, like --open-ports 80,443")
    open_ports = None if args.open_ports is None else args.open_ports[0]
    ports = [] if open_ports is None else open_ports.split(",")
    if args.ebpf and open_ports is None:
        raise Refused("--ebpf needs --open-ports: OBI watches only the ports you name (for example --open-ports 80,443)")
    if open_ports is not None and not args.ebpf:
        raise Refused("--open-ports are the ports the eBPF tier watches, and the eBPF tier is off: add --ebpf, or drop --open-ports")
    disks = disk_paths(args.disks)
    try:
        files = kit_files(ebpf=args.ebpf, open_ports=ports, kit_disks=disks)
    except ValueError as e:
        raise Refused(str(e)) from None
    files[JOIN_FILE] = join_text(args.project)

    prom, disk_entry = yaml_lines(args.project, disks)
    problems = loader_check(prom, disk_entry)
    if problems:
        say("The kit lines for clockbot.yaml were refused by the loader, so nothing was written:")
        for p in problems:
            say(f"  {p}")
        return 1

    folder = Path(args.folder) if args.folder else root / DEFAULT_DIR
    shown = args.folder or DEFAULT_DIR
    if folder.exists() and not folder.is_dir():
        raise Refused(f"{folder} is a file, not a folder")
    plan = plan_files(folder, files)

    changed = [item for item in plan if item[3] == "changed"]
    if changed:
        say(f"Not writing: {', '.join(item[0] for item in changed)} in {shown} differs from what this command writes, "
            "and this command never overwrites a file that differs. The difference:")
        for name, path, text, _, on_disk in changed:
            for ln in _diff(name, on_disk, text):
                say(ln)
            if name == "compose.yml":
                held = verify_compose(on_disk, kit_disks=disks)
                say("    " + ("the file as it is passes verify (it holds to the three choices you may change)" if held.clean
                             else "the file as it is is refused by verify: " + "; ".join(_findings(held))))
        say("Nothing was written. If the change is yours and you want to keep it, leave the file: running "
            "`python tools/setup.py kit <the same flags>` again says whether verify still holds it. If what is there is the kit "
            "with other choices than the flags you gave now (another --disk, --ebpf or its ports), or you want this command's "
            "version, delete the generated files and run this again to write the new ones.")
        return 1

    # what this command will leave behind, checked before anything is written
    expected = verify_compose(files["compose.yml"], kit_disks=disks)
    if not expected.clean:
        say("The generated compose is refused by verify, so nothing was written: " + "; ".join(_findings(expected)))
        return 1

    verb = "Wrote" if args.write else "Would write"
    if args.write:
        folder.mkdir(parents=True, exist_ok=True)
    for name, path, text, state, _ in plan:
        if state == "new":
            if args.write:
                path.write_text(text, encoding="utf-8", newline="\n")
            say(f"{verb} {shown}/{name}")
        else:
            say(f"{shown}/{name} is already what this command writes; left as it is")

    if args.write:
        compose_path = folder / "compose.yml"
        report = verify_compose(compose_path.read_text(encoding="utf-8"), kit_disks=disks)
        if report.clean:
            say("verify: the written compose.yml holds to the kit's three choices (clean)")
            say(_normalized_line(compose_path, report.expected_text))
        else:
            say("verify refuses the written compose.yml: " + "; ".join(_findings(report)))
            say(f"the files are left in {shown}; delete them and run this again, or report this")
            return 1
    else:
        say("Dry run: nothing was written. verify on the text this command would write: clean. Add --write to write it.")

    project = args.project
    profile = " --profile ebpf" if args.ebpf else ""
    say("")
    say("Add these to your clockbot.yaml (the loader accepts exactly these lines):")
    say(f"  at the top level:                          {prom}")
    say("  replace the `builtin` line under alerts: sources: with this one (keep any other keys your line has):")
    say(f"      {builtin_line(disk_entry)}")
    if len(disks) > 1:
        say(f"  ({KIT_DISK_DOC})")
    say("  `/` is the host's root disk, read by the kit's node_exporter (a plain `disks: [\"/\"]` without `from: kit` is the "
        "disk of the container Clockbot runs in).")
    say("")
    say("Then, from the Clockbot folder:")
    say(f"  1. start the kit:   docker compose -f {shlex.quote(shown + '/compose.yml')} -p {project}{profile} up -d")
    if project != DEFAULT_PROJECT:
        say(f"     start the kit only with the printed command (-p {project}): the file's own header and `name:` say "
            f"{DEFAULT_PROJECT}, and without -p the network would not be called {project}_kit, the one the join file names.")
    say("  2. edit clockbot.yaml as above, then:   python tools/setup.py check <your clockbot.yaml>")
    say(f"  3. let the ops API reach it and read the file:   docker compose -f {INSTALL_COMPOSE} "
        f"-f {shlex.quote(shown + '/' + JOIN_FILE)} up -d --force-recreate proxyconf sockproxy opsapi")
    say(f"From now on, add `-f {shlex.quote(shown + '/' + JOIN_FILE)}` to every `docker compose -f {INSTALL_COMPOSE} ...` "
        "command, the one `allow` prints included; without it the ops API leaves the kit's network and the kit readings "
        "read not_checked.")
    say("To remove the kit: take the lines out of clockbot.yaml, run step 3 again without the `-f ... clockbot-join.yml` part, "
        f"then docker compose -f {shlex.quote(shown + '/compose.yml')} -p {project} --profile ebpf down -v, and delete the folder.")
    if args.ebpf:
        say("")
        say(f"RED LINE: {EBPF_RED_LINE}")
        say("The eBPF tier gets six capabilities and no privileged fallback: if it will not start on this host, the tier is "
            "not available there. Clockbot reads OBI's numbers only through `promql:` readings you write; this command "
            "does not write them.")
    return 0
