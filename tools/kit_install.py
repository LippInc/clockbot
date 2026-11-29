"""Install the Clockbot monitoring kit on a Linux host without Docker: Prometheus and node_exporter (and, opt-in,
OBI) from pinned release tarballs, run by systemd units, or the distro's own packages (`--apt`).

    python tools/kit_install.py [--ebpf --ports 80,443] [--systemd-collector] [--obi-as-root] [--arch amd64|arm64]
                                [--root DIR] [--force] [--write]
    python tools/kit_install.py --apt [--systemd-collector] [--root DIR] [--write]

It is a dry run unless you add --write: it prints every file, every download (URL and the sha256 this kit pins)
and the commands you run yourself, and it writes, downloads and starts nothing. With --write it downloads each
tarball, checks its sha256 against the value pinned in `clockbot.kit.units.PINS` (OBI's also against the release's
own SHA256SUMS), and only when every file passes does it write anything:

    /opt/clockbot-kit/<name>-<version>/<binary>             the binary (root-owned, mode 755)
    /etc/clockbot-kit/prometheus.yml                         the scrape file
    /etc/systemd/system/clockbot-kit-<name>.service          the units

The `--apt` path writes none of that. It prints `apt install prometheus prometheus-node-exporter`, the scrape jobs
to add and the `ARGS` lines for /etc/default/prometheus and /etc/default/prometheus-node-exporter; with --write it
saves that text under /etc/clockbot-kit/apt/ for you to copy. It never writes /etc/prometheus/, /etc/default/ or
any other file of the distro's. If Prometheus or node_exporter is already installed, its version must be at least
2.31 and 1.3.1 (the oldest in a supported Ubuntu LTS): a minimum, not an exact match.

The installer creates no user, runs no `systemctl` and starts no service; it prints the three commands you run.
Every file it writes is also checked by `clockbot.kit.verify_units`. `--root DIR` writes under DIR instead of /
(tests, and staging an image). Exit 0 done, 2 refused (the message names the limit), 1 could not do it.
"""

import argparse
import hashlib
import io
import os
import platform
import re
import shlex
import shutil
import socket
import subprocess
import sys
import tarfile
import tempfile
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path

sys.dont_write_bytecode = True       # run as root from a user's checkout, it must not leave root-owned __pycache__ in it
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

try:
    from clockbot.kit import generate, units  # noqa: E402
except ImportError as _missing:
    if __name__ != "__main__":
        raise
    _repo = Path(__file__).resolve().parent.parent
    _venv = next((str(c) for c in (_repo / ".venv" / "bin" / "python", _repo / "venv" / "bin" / "python",
                                   _repo / ".venv" / "Scripts" / "python.exe") if c.exists()),
                 "<path to Clockbot's virtualenv>/bin/python")
    _args = " ".join(shlex.quote(a) for a in sys.argv[1:])
    sys.stderr.write(
        f"kit_install.py: this Python ({sys.executable}) cannot import the Clockbot packages ({_missing}). "
        "Run the installer with the Python of Clockbot's virtualenv, where its requirements are installed:\n"
        f"  sudo {_venv} {Path(__file__).resolve()} {_args}\n"
    )
    raise SystemExit(2)

#: A tarball over this is not downloaded; a binary over this inside it is not extracted (OBI's is about 150 MB).
MAX_TARBALL_BYTES = 400 * 1024 * 1024
MAX_BINARY_BYTES = 500 * 1024 * 1024
MAX_SUMS_BYTES = 1024 * 1024
COPY_CHUNK = 1024 * 1024      # the binary is copied and hashed in pieces of this size, never held whole in memory

ARCHES = {"x86_64": "amd64", "amd64": "amd64", "aarch64": "arm64", "arm64": "arm64"}
OBI_MIN_KERNEL = (5, 8)
BTF_FILE = "/sys/kernel/btf/vmlinux"
CGROUP2_FILE = "/sys/fs/cgroup/cgroup.controllers"

USAGE = """usage: python tools/kit_install.py [--ebpf --ports 80,443] [--systemd-collector] [--obi-as-root]
                                   [--arch amd64|arm64] [--root DIR] [--force] [--write]
       python tools/kit_install.py --apt [--systemd-collector] [--root DIR] [--write]
  no --write   dry run: print every file, download and command; write and download nothing
  --write      download, check every sha256, then write (run as root for the real root /)
  --ebpf       add OBI, the opt-in eBPF tier; --ports names the ports it watches (needs Linux 5.8+ with BTF)
  --obi-as-root  run OBI as root, if it will not start as the kit user (the same six capabilities, never more)
  --systemd-collector  node_exporter also reports systemd unit states
  --apt        use the distro's packages: print the commands, jobs and ARGS lines; never write the distro's files
  --root DIR   write under DIR instead of / (tests, staging)
  --force      overwrite a file that is already there and differs"""


class Refused(Exception):
    """The input or the system breaks a limit this tool names. Exit 2; nothing was written."""


class Failed(Exception):
    """The tool could not do what was asked (network, disk, permission). Exit 1."""


@dataclass
class Env:
    """Everything the tool reads from the machine, so a test can supply its own."""

    fetch: Callable[[str, int], bytes]
    pins: Mapping[str, units.Pin]
    machine: str
    system: str
    kernel_release: str
    btf_present: bool
    read_version: Callable[[str], str | None]
    cgroup2: bool = True
    is_root: bool = False
    stat: Callable = os.stat
    port_in_use: Callable[[int], bool] = lambda port: False


def _fetch(url: str, max_bytes: int) -> bytes:
    if not url.startswith("https://"):
        raise OSError("only https downloads are made")
    request = urllib.request.Request(url, headers={"User-Agent": "clockbot-kit-install"})
    with urllib.request.urlopen(request, timeout=60) as response:   # noqa: S310 (https only, checked above)
        data = response.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise OSError(f"the file is larger than {max_bytes} bytes")
    return data


def _read_version(binary: str) -> str | None:
    """The version an installed binary reports (`<binary> --version`), or None when it is not installed. Read-only."""
    path = shutil.which(binary)
    if path is None:
        return None
    try:
        run = subprocess.run([path, "--version"], capture_output=True, text=True, timeout=10, errors="replace")
    except (OSError, subprocess.SubprocessError):
        return None
    text = (run.stdout or run.stderr).strip()
    found = re.search(r"version\s+v?(\S+)", text)
    return found.group(1) if found else (text.splitlines()[0] if text else "")


def _port_in_use(port: int) -> bool:
    """True when something already accepts connections on 127.0.0.1:port (a local connect, nothing leaves the machine)."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.settimeout(0.5)
        return probe.connect_ex(("127.0.0.1", port)) == 0


def default_env(sys_root: Path = Path("/")) -> Env:
    """The real machine. `sys_root` is where /sys is looked for (a test passes a folder of its own)."""
    return Env(
        fetch=_fetch, pins=units.PINS, machine=platform.machine(), system=platform.system(),
        kernel_release=platform.release(), btf_present=_target(sys_root, BTF_FILE).exists(), read_version=_read_version,
        cgroup2=_target(sys_root, CGROUP2_FILE).exists(),
        is_root=hasattr(os, "geteuid") and os.geteuid() == 0,
        port_in_use=_port_in_use,
    )


# ---- the command line --------------------------------------------------------------------------------------

class _Parser(argparse.ArgumentParser):
    def error(self, message: str):  # argparse would print and exit; every refusal goes through Refused instead
        raise Refused(f"{message}\n{USAGE}")


def _parser() -> argparse.ArgumentParser:
    parser = _Parser(prog="kit_install.py", add_help=False)
    parser.add_argument("-h", "--help", action="store_true")
    parser.add_argument("--write", action="store_true")
    parser.add_argument("--apt", action="store_true")
    parser.add_argument("--ebpf", action="store_true")
    parser.add_argument("--ports")
    parser.add_argument("--systemd-collector", action="store_true", dest="systemd_collector")
    parser.add_argument("--obi-as-root", action="store_true", dest="obi_as_root")
    parser.add_argument("--arch", choices=("amd64", "arm64"))
    parser.add_argument("--root", default="/")
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--host", action="store_true")   # `python tools/setup.py kit --host ...` passes its words through
    return parser


# ---- the plan ----------------------------------------------------------------------------------------------

@dataclass
class TextFile:
    path: str            # the path on the machine, like /etc/clockbot-kit/prometheus.yml
    text: str
    mode: int
    state: str = "new"   # new | same


@dataclass
class Binary:
    pin: units.Pin
    arch: str
    state: str = "new"   # new | present (its hash matches the pin) | stale (there, but it does not)

    @property
    def path(self) -> str:
        return self.pin.binary_path


@dataclass
class Plan:
    root: Path
    apt: bool
    ebpf: bool
    files: list[TextFile]
    binaries: list[Binary]
    versions: list[str]
    busy_ports: list[tuple[int, str]] = field(default_factory=list)


def _target(root: Path, path: str) -> Path:
    return root / path.lstrip("/")


def _is_real_root(root: Path) -> bool:
    try:
        return root.resolve() == Path(Path.cwd().anchor)
    except OSError:
        return False


def _kernel_check(env: Env) -> None:
    found = re.match(r"(\d+)\.(\d+)", env.kernel_release)
    if not found:
        raise Refused(f"cannot read a kernel version from {ascii(env.kernel_release)}; OBI needs Linux "
                      f"{OBI_MIN_KERNEL[0]}.{OBI_MIN_KERNEL[1]} or later")
    if (int(found.group(1)), int(found.group(2))) < OBI_MIN_KERNEL:
        raise Refused(f"OBI needs Linux {OBI_MIN_KERNEL[0]}.{OBI_MIN_KERNEL[1]} or later; this kernel is "
                      f"{env.kernel_release}. RHEL-family kernels 4.18+ with eBPF backports are not detected here, "
                      "so the eBPF tier is not offered on them")
    if not env.btf_present:
        raise Refused(f"OBI needs kernel BTF, and {BTF_FILE} is missing on this machine, so the eBPF tier is not offered")
    if not env.cgroup2:
        raise Refused(f"OBI's metrics port can only be fenced to loopback on a cgroup v2 host, and {CGROUP2_FILE} is missing "
                      "here: systemd's IPAddressDeny/IPAddressAllow then have no effect and OBI would listen unfenced, "
                      "so the eBPF tier is not offered")


def _min_text(component: str) -> str:
    return ".".join(str(part) for part in units.MIN_VERSIONS[component])


def _check_installed(env: Env) -> list[str]:
    """One line per package: not installed yet, or its version and that it meets the minimum. A version below the
    minimum, or one that cannot be read, is a Refused."""
    lines = []
    for binary, component in (("prometheus", "prometheus"), ("prometheus-node-exporter", "node_exporter")):
        found = env.read_version(binary)
        if found is None:
            lines.append(f"{binary}: not installed yet (it must be at least {_min_text(component)} once it is)")
            continue
        try:
            ok = units.version_at_least(component, found)
        except ValueError as exc:
            raise Refused(f"{binary}: {exc}") from None
        if not ok:
            raise Refused(f"{binary} {found} is older than the minimum {_min_text(component)}; the kit's queries need at "
                          "least that. Install a newer release, or use the tarball path (without --apt)")
        lines.append(f"{binary} {found}: at least the minimum {_min_text(component)}")
    return lines


def _state_of(root: Path, item: TextFile, force: bool) -> None:
    where = _target(root, item.path)
    if not where.exists():
        return
    try:
        current = where.read_bytes()
    except OSError as exc:
        raise Failed(f"cannot read {item.path}: {exc.strerror or exc}") from None
    if current == item.text.encode("utf-8"):
        item.state = "same"
    elif force:
        item.state = "new"
    else:
        raise Refused(f"{item.path} is already there and differs from what this kit writes; it is not overwritten "
                      "(read it, then add --force to replace it)")


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(COPY_CHUNK):
            digest.update(chunk)
    return digest.hexdigest()


def _sidecar(path: Path) -> Path:
    return path.with_name(path.name + ".sha256")


def _binary_state(root: Path, binary: Binary, force: bool) -> str:
    """new: nothing there (or --force); present: the binary's hash is the one recorded beside it when this kit installed
    it from this pin; stale: a file is there that this kit did not install from this pin (another architecture or
    version, a hand-copied or changed file)."""
    where = _target(root, binary.path)
    if force or not where.exists():
        return "new"
    pinned = binary.pin.files[binary.arch][1]
    try:
        recorded = _sidecar(where).read_text(encoding="utf-8")
        current = _file_sha256(where)
    except OSError:
        return "stale"
    return "present" if recorded == f"{current}  {pinned}\n" else "stale"


def build_plan(opts: argparse.Namespace, env: Env) -> Plan:
    root = Path(opts.root)
    ports: tuple[int, ...] = ()
    if opts.apt and opts.ebpf:
        raise Refused("the eBPF tier (OBI) has no distro package, so --apt cannot install it; use the tarball path "
                      "(without --apt) for OBI")
    if opts.ebpf and opts.ports is None:
        raise Refused("--ebpf needs --ports with the ports OBI watches, like --ports 80,443")
    if opts.ports is not None and not opts.ebpf:
        raise Refused("--ports are the ports OBI watches; add --ebpf, or leave --ports out")
    if opts.obi_as_root and not opts.ebpf:
        raise Refused("--obi-as-root chooses the user of the OBI unit; add --ebpf, or leave it out")
    if opts.ebpf:
        try:
            ports = generate.normalize_open_ports(opts.ports.split(","))
        except ValueError as exc:
            raise Refused(f"--ports: {exc}") from None
    if opts.write and _is_real_root(root) and env.system != "Linux":
        raise Refused(f"this would write systemd units into this machine's real root, but this machine is {env.system}, "
                      "not Linux; run it on the Linux host, or use --root DIR to write somewhere else")

    files: list[TextFile] = []
    binaries: list[Binary] = []
    versions: list[str] = []
    if opts.apt:
        versions = _check_installed(env)
        for name, text in units.apt_files(opts.systemd_collector).items():
            files.append(TextFile(f"{units.APT_DIR}/{name}", text, 0o644))
    else:
        arch = opts.arch or ARCHES.get(env.machine.lower())
        if arch is None:
            raise Refused(f"no pinned release for the architecture {ascii(env.machine)}; the kit pins amd64 and arm64")
        if opts.ebpf and env.system == "Linux":
            _kernel_check(env)
        wanted = ["prometheus", "node_exporter"] + (["obi"] if opts.ebpf else [])
        for name in wanted:
            pin = env.pins[name]
            if arch not in pin.files:
                raise Refused(f"{name} {pin.version} has no pinned file for {arch}")
            binaries.append(Binary(pin, arch))
        files.append(TextFile(f"{units.CONFIG_DIR}/prometheus.yml", units.host_prometheus_config(opts.ebpf), 0o644))
        for name, text in units.unit_files(opts.ebpf, ports, opts.systemd_collector, opts.obi_as_root).items():
            files.append(TextFile(f"{units.UNIT_DIR}/{name}", text, 0o644))

    for item in files:
        _state_of(root, item, opts.force)
    for binary in binaries:
        binary.state = _binary_state(root, binary, opts.force)
    busy: list[tuple[int, str]] = []
    if not opts.apt:
        needed = [(9090, "Prometheus"), (9100, "node_exporter")] + ([(units.OBI_METRICS_PORT, "OBI")] if opts.ebpf else [])
        busy = [(port, what) for port, what in needed if env.port_in_use(port)]
    return Plan(root, opts.apt, opts.ebpf, files, binaries, versions, busy)


def replaceable_by_others(paths, stat) -> list[Path]:
    """Every path, or folder above one, that a user other than root could replace: not owned by root, or writable by
    group or others. Root runs the checkout's Python files and interpreter, so each of these is a way to root."""
    found: list[Path] = []
    for start in paths:
        current = Path(start)
        while True:
            try:
                info = stat(current)
            except OSError:
                info = None
            if info is not None and (info.st_uid != 0 or info.st_mode & 0o022) and current not in found:
                found.append(current)
            if current.parent == current:
                break
            current = current.parent
    return found


def warn_if_tree_is_not_root_only(env: Env) -> None:
    if not env.is_root:
        return
    risky = replaceable_by_others(
        [Path(__file__).resolve(), Path(units.__file__).resolve(), Path(sys.executable)], env.stat)
    if risky:
        shown = ", ".join(str(p) for p in risky[:4]) + (" ..." if len(risky) > 4 else "")
        print(f"kit_install.py: warning: you are root, and this tool runs Python files and an interpreter that another user "
              f"can replace ({shown}). Anyone who can write them gets root at the next --write. Run it from a copy that only "
              "root can write, with the virtualenv's Python.", file=sys.stderr)


# ---- the output --------------------------------------------------------------------------------------------

def _say(text: str = "") -> None:
    print(text)


def _current_args(root: Path, name: str) -> str | None:
    """The ARGS lines of the distro's /etc/default/<name>, read only; None when the file is not there."""
    try:
        text = _target(root, f"/etc/default/{name}").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    lines = [line.strip() for line in text.splitlines() if line.strip().startswith("ARGS")]
    return " ".join(lines) if lines else "(no ARGS line)"


def show_plan(plan: Plan, write: bool) -> None:
    mode = "Writing" if write else "This is a dry run: nothing is downloaded, written or started. Add --write to do this"
    _say(f"Clockbot kit, {'distro packages (apt)' if plan.apt else 'host install'}. {mode}.")
    _say(f"Root folder: {plan.root}")
    _say()
    if plan.apt:
        _say("1. Install the packages (you run this; this tool runs no package manager):")
        _say(f"     sudo {units.apt_install_command()}")
        for line in plan.versions:
            _say(f"     {line}")
        for name in ("prometheus", "prometheus-node-exporter"):
            args = _current_args(plan.root, name)
            _say(f"     Your current ARGS in /etc/default/{name} (read-only, never changed): "
                 + (args if args else f"no /etc/default/{name} found"))
        _say("2. Copy the scrape job into your own file; the /etc/default texts are optional (read each: it says what to add, "
             "and why it is optional). This tool never writes the distro's files "
             "(/etc/prometheus/prometheus.yml, /etc/default/prometheus, /etc/default/prometheus-node-exporter):")
    else:
        _say("Downloads (each file's sha256 must equal the value pinned in this kit, or nothing is written):")
        for binary in plan.binaries:
            pin = binary.pin
            if binary.state == "present":
                _say(f"  {pin.name} {pin.version}: already at {binary.path}, its hash matches the pin, kept "
                     "(add --force to download it again)")
                continue
            if binary.state == "stale":
                _say(f"  {pin.name} {pin.version}: {binary.path} is there but its hash does not match the pin, "
                     "so it is downloaded again")
            _say(f"  {pin.name} {pin.version}  {pin.url(binary.arch)}")
            _say(f"    sha256 {pin.files[binary.arch][1]}  ->  {binary.path} (mode 755)")
            if pin.sums_name:
                _say(f"    also checked against the release's own {pin.sums_name}")
        for port, what in plan.busy_ports:
            _say(f"Warning: port {port} is already in use on 127.0.0.1 and the kit's {what} needs it. If it is a {what} you "
                 "already run, point clockbot.yaml at your own and leave this kit unit out; if it is this kit from an earlier "
                 "run, ignore this.")
        _say()
        _say("Files:")
    for item in plan.files:
        note = ", already there with this content, kept" if item.state == "same" else ""
        _say(f"--- {item.path} (mode {item.mode:o}{note})")
        _say(item.text.rstrip("\n"))
    _say()


def show_next_steps(plan: Plan) -> None:
    if plan.apt:
        _say("3. Check your config, then restart the two services so the added jobs, and any flag you chose to add, take effect:")
        _say("     promtool check config /etc/prometheus/prometheus.yml")
        _say("     sudo systemctl restart prometheus prometheus-node-exporter")
        _say('4. In clockbot.yaml: prometheus: {url: "http://127.0.0.1:9090"}')
        return
    names = " ".join(item.path.rsplit("/", 1)[1] for item in plan.files if item.path.endswith(".service"))
    _say("Next steps. This tool starts nothing and creates no user; run these as root:")
    paths = " ".join(item.path for item in plan.files if item.path.endswith(".service"))
    _say(f"  id {units.USER} >/dev/null 2>&1 || useradd --system --user-group --no-create-home "
         f"--shell /usr/sbin/nologin {units.USER}")
    _say("  systemctl daemon-reload")
    _say(f"  systemctl enable --now {names}")
    _say('Then in clockbot.yaml: prometheus: {url: "http://127.0.0.1:9090"}')
    _say("To confirm it works:")
    _say(f"  systemctl status {names}")
    _say("  curl -s http://127.0.0.1:9090/-/ready")
    _say("  python tools/setup.py check")
    _say("To remove it later:")
    _say(f"  systemctl disable --now {names}")
    _say(f"  rm {paths}")
    _say("  systemctl daemon-reload")
    _say(f"  rm -r {units.INSTALL_DIR} {units.CONFIG_DIR} {units.STATE_DIR}")
    _say(f"  userdel {units.USER}")
    if plan.ebpf:
        _say()
        _say(f"RED LINE: {generate.EBPF_RED_LINE}")


# ---- downloading and checking ---------------------------------------------------------------------------------

def make_dirs(folder: Path) -> None:
    """Create `folder` and any missing parents, each 0755 whatever the caller's umask: mkdir's mode is cut by the
    umask, and a folder of 0750 or 0700 root:root would keep the service user from reaching its binary and config."""
    missing = []
    current = folder
    while not current.exists():
        missing.append(current)
        if current.parent == current:
            break
        current = current.parent
    for created in reversed(missing):
        created.mkdir(exist_ok=True)
        os.chmod(created, 0o755)


def write_atomic(path: Path, data: bytes, mode: int) -> None:
    """Write `data` to `path` through a temporary file in the same folder, then rename it into place."""
    make_dirs(path.parent)
    staging = path.with_name(path.name + ".kit-tmp")
    staging.write_bytes(data)
    try:
        os.chmod(staging, mode)
        os.replace(staging, path)
    except BaseException:
        staging.unlink(missing_ok=True)
        raise


def install_staged(source: Path, path: Path, mode: int) -> None:
    """Copy a staged file into place through a temporary file next to it, then rename it over `path`."""
    make_dirs(path.parent)
    staging = path.with_name(path.name + ".kit-tmp")
    with source.open("rb") as src, staging.open("wb") as out:
        shutil.copyfileobj(src, out, COPY_CHUNK)
    try:
        os.chmod(staging, mode)
        os.replace(staging, path)
    except BaseException:
        staging.unlink(missing_ok=True)
        raise


def _sums_entry(sums: str, filename: str) -> str | None:
    for line in sums.splitlines():
        found = re.fullmatch(r"([0-9a-fA-F]{64})\s+\*?(\S+)", line.strip())
        if found and found.group(2) == filename:
            return found.group(1).lower()
    return None


def _download(binary: Binary, env: Env, stage: Path) -> tuple[Path, str]:
    """The binary from its pinned tarball, after every check, as a file in `stage` and its sha256; raises Refused
    or Failed. Only the staging folder is written; the tarball is held in memory one at a time."""
    pin, arch = binary.pin, binary.arch
    filename, pinned = pin.files[arch]
    url = pin.url(arch)
    try:
        data = env.fetch(url, MAX_TARBALL_BYTES)
    except OSError as exc:
        raise Failed(f"could not download {url}: {exc}") from None
    got = hashlib.sha256(data).hexdigest()
    if got != pinned:
        raise Refused(f"{pin.name}: {filename} has sha256 {got}, but this kit pins {pinned}; the file at {url} is not the "
                      "release this kit was built against, so nothing was written")
    if pin.sums_name:
        sums_url = f"{pin.base_url}/{pin.sums_name}"
        try:
            sums = env.fetch(sums_url, MAX_SUMS_BYTES).decode("utf-8", errors="replace")
        except OSError as exc:
            raise Failed(f"could not download {sums_url}: {exc}") from None
        listed = _sums_entry(sums, filename)
        if listed is None:
            raise Refused(f"{pin.name}: the release's {pin.sums_name} does not list {filename}, so the pin cannot be "
                          "cross-checked; nothing was written")
        if listed != pinned:
            raise Refused(f"{pin.name}: the release's {pin.sums_name} says {listed} for {filename}, but this kit pins "
                          f"{pinned}; the release changed or the pin is stale; nothing was written")
    staged = stage / f"{pin.name}-{arch}.bin"
    return staged, _extract(data, pin.member(arch), pin.name, staged)


def _extract(data: bytes, member: str, label: str, dest: Path) -> str:
    """Only the one binary the pin names, read out of the tarball by that exact name and copied in chunks to `dest`
    (returns its sha256): no other member is extracted and no path from the tarball is used."""
    try:
        tar = tarfile.open(fileobj=io.BytesIO(data), mode="r:gz")
    except (tarfile.TarError, OSError, EOFError):
        raise Refused(f"{label}: the download is not a gzip tar file; nothing was written") from None
    with tar:
        try:
            info = tar.getmember(member)
        except KeyError:
            raise Refused(f"{label}: the tarball holds no {member}; nothing was written") from None
        except (tarfile.TarError, OSError, EOFError):
            raise Refused(f"{label}: the tarball cannot be read to the end; nothing was written") from None
        if not info.isreg():
            raise Refused(f"{label}: {member} in the tarball is not a plain file (a link or device); nothing was written")
        if info.size == 0:
            raise Refused(f"{label}: {member} in the tarball is empty; nothing was written")
        if info.size > MAX_BINARY_BYTES:
            raise Refused(f"{label}: {member} is {info.size} bytes, over the limit of {MAX_BINARY_BYTES} bytes; "
                          "nothing was written")
        handle = tar.extractfile(info)
        digest = hashlib.sha256()
        size = 0
        with dest.open("wb") as out:
            while handle is not None and (chunk := handle.read(COPY_CHUNK)):
                size += len(chunk)
                if size > MAX_BINARY_BYTES:
                    raise Refused(f"{label}: {member} is over the limit of {MAX_BINARY_BYTES} bytes; nothing was written")
                digest.update(chunk)
                out.write(chunk)
    if size == 0:
        raise Refused(f"{label}: {member} in the tarball is empty; nothing was written")
    return digest.hexdigest()


# ---- running -------------------------------------------------------------------------------------------------

def run(opts: argparse.Namespace, env: Env) -> int:
    plan = build_plan(opts, env)
    show_plan(plan, opts.write)
    if not opts.write:
        show_next_steps(plan)
        command = " ".join(shlex.quote(part) for part in
                           [sys.executable, str(Path(__file__).resolve()), *opts.argv, "--write"])
        _say()
        _say("To do this for real, run as root with this same Python:")
        _say(f"  sudo {command}")
        return 0
    warn_if_tree_is_not_root_only(env)
    with tempfile.TemporaryDirectory(prefix="clockbot-kit-") as folder:      # root-only, removed whatever happens
        stage = Path(folder)
        staged: list[tuple[Binary, Path, str]] = []
        for binary in plan.binaries:
            if binary.state == "present":
                continue
            path, digest = _download(binary, env, stage)     # every download and check before the first write
            staged.append((binary, path, digest))
        try:
            for binary, path, digest in staged:
                where = _target(plan.root, binary.path)
                install_staged(path, where, 0o755)
                write_atomic(_sidecar(where), f"{digest}  {binary.pin.files[binary.arch][1]}\n".encode("ascii"), 0o644)
                _say(f"wrote {binary.path}")
            for item in plan.files:
                if item.state == "same":
                    _say(f"kept {item.path} (already there, same content)")
                    continue
                write_atomic(_target(plan.root, item.path), item.text.encode("utf-8"), item.mode)
                _say(f"wrote {item.path}")
        except PermissionError as exc:
            raise Failed(f"{exc.strerror or exc}: {exc.filename or ''} cannot be written by this user; run this command "
                         "with sudo (root)") from None
        except OSError as exc:
            raise Failed(f"could not write {exc.filename or 'a file'}: {exc.strerror or exc}") from None
    _say()
    show_next_steps(plan)
    return 0


def main(argv: list[str], env: Env | None = None) -> int:
    try:
        opts = _parser().parse_args(argv)
        opts.argv = list(argv)
        if opts.help:
            print(USAGE)
            return 0
        return run(opts, env or default_env())
    except Refused as exc:
        print(f"kit_install.py: refused: {exc}", file=sys.stderr)
        return 2
    except Failed as exc:
        print(f"kit_install.py: failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
