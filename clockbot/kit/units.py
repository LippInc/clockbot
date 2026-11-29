"""Generate the Clockbot monitoring kit for a host without Docker: systemd units, the host prometheus.yml and
the text for the distro-package (apt) path.

Generation only: nothing here installs, downloads or starts anything (`tools/kit_install.py` does the writing,
and only when the owner says `--write`). The unit text is written by hand so the files an owner receives are
byte-stable goldens, like the Docker compose in `clockbot.kit.generate`.

What the units hold (map v2 M6a/M6c, v1 5.5):
- every service runs as the one non-root user `clockbot-kit`, with `NoNewPrivileges=yes`, `ProtectSystem=strict`
  and `PrivateTmp=yes`; Prometheus and node_exporter hold no capability at all (`CapabilityBoundingSet=` empty);
- Prometheus and node_exporter listen on 127.0.0.1 only; neither web flag that lets a caller act
  (`--web.enable-admin-api`, `--web.enable-lifecycle`) is ever written;
- OBI (opt-in) holds exactly the six capabilities `generate.OBI_CAPABILITIES` names, as ambient and bounding set,
  and never `CAP_SYS_ADMIN`. OBI documents no listen address for its metrics port, so its unit fences the socket
  to loopback with `IPAddressDeny=any` and `IPAddressAllow=localhost`. If OBI will not start as the kit user, the
  owner may choose root (`obi_as_root`); the bounding set stays the same six, never more.

OBI also gets `LimitMEMLOCK=infinity` (before kernel 5.11 BPF memory counts against the locked-memory limit, and
raising it needs CAP_SYS_RESOURCE, which is not one of the six; systemd sets the limit before it drops privileges),
`OTEL_EBPF_BPF_CONTEXT_PROPAGATION=disabled` written out (so no future default can make it write into the app's
traffic), and, when it runs as root, the four `ProtectKernel*`/`ProtectControlGroups` lines (a root process can write
sysctls without any capability).

Departures from the map's unit sketch, each on purpose: the state folder comes from `StateDirectory=` (systemd
creates it owned by the service user, so the installer needs no chown and `ReadWritePaths=` would repeat it);
node_exporter has `MemoryMax=128M` and uses `ProtectHome=read-only`, because with `yes` a separate /home mount is hidden and a kit disk
declared on it would read the wrong numbers; OBI has no `ProtectHome` (the map lists none for it) and no memory
limit (its footprint is not measured yet: the live lane P5-10 sets one).

The host `prometheus.yml` is the Docker kit's own file (`generate.prometheus_config`) with the scrape targets
changed from container names to loopback addresses. It is never a second copy of the scrape jobs.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass

import yaml

from clockbot.kit import generate
from clockbot.kit.generate import EBPF_RED_LINE, OBI_CAPABILITIES

USER = "clockbot-kit"
INSTALL_DIR = "/opt/clockbot-kit"
CONFIG_DIR = "/etc/clockbot-kit"
STATE_DIR = "/var/lib/clockbot-kit"
UNIT_DIR = "/etc/systemd/system"
APT_DIR = f"{CONFIG_DIR}/apt"

PROMETHEUS_LISTEN = "127.0.0.1:9090"
NODE_EXPORTER_LISTEN = "127.0.0.1:9100"
OBI_METRICS_PORT = 9400

#: The same two retention flags the Docker compose carries (a test holds the two files equal).
RETENTION_FLAGS = ("--storage.tsdb.retention.time=2d", "--storage.tsdb.retention.size=1GB")

PROMETHEUS_UNIT = "clockbot-kit-prometheus.service"
NODE_EXPORTER_UNIT = "clockbot-kit-node-exporter.service"
OBI_UNIT = "clockbot-kit-obi.service"
UNIT_SERVICES = {PROMETHEUS_UNIT: "prometheus", NODE_EXPORTER_UNIT: "node-exporter", OBI_UNIT: "obi"}

#: The capability names as systemd writes them.
OBI_UNIT_CAPABILITIES = tuple(f"CAP_{cap}" for cap in OBI_CAPABILITIES)

#: The oldest versions `check` and the installer's apt path take: the oldest in a supported Ubuntu LTS (map v2 L6).
MIN_VERSIONS: dict[str, tuple[int, ...]] = {"prometheus": (2, 31), "node_exporter": (1, 3, 1)}

APT_PACKAGES = ("prometheus", "prometheus-node-exporter")


@dataclass(frozen=True)
class Pin:
    """One pinned release tarball per architecture: (file name, sha256). `flat` is a tarball whose binary sits
    at its top; otherwise the binary is inside a folder named like the file without `.tar.gz`. `sums_name` is the
    release's own checksum file, when the installer should check the pin against it too."""

    name: str
    version: str
    binary: str
    files: Mapping[str, tuple[str, str]]
    base_url: str
    flat: bool = False
    sums_name: str | None = None

    @property
    def dirname(self) -> str:
        return f"{self.name}-{self.version}"

    @property
    def binary_path(self) -> str:
        return f"{INSTALL_DIR}/{self.dirname}/{self.binary}"

    def url(self, arch: str) -> str:
        return f"{self.base_url}/{self.files[arch][0]}"

    def member(self, arch: str) -> str:
        """The path of the binary inside the tarball."""
        if self.flat:
            return self.binary
        return f"{self.files[arch][0].removesuffix('.tar.gz')}/{self.binary}"


#: Checked against each release's own checksum file on 2026-11-29 (Prometheus and node_exporter `sha256sums.txt`,
#: OBI `SHA256SUMS`); the obi amd64 file was also downloaded and hashed.
PINS: dict[str, Pin] = {
    "prometheus": Pin(
        name="prometheus", version="3.16.0", binary="prometheus",
        base_url="https://github.com/prometheus/prometheus/releases/download/v3.16.0",
        files={
            "amd64": ("prometheus-3.16.0.linux-amd64.tar.gz",
                      "68727009472a2c02e1ff7f062fd5b3e637285bffc8fc2d340c76fb449d6e0f34"),
            "arm64": ("prometheus-3.16.0.linux-arm64.tar.gz",
                      "fd8571b8162f4020232d886f17340bcf92e1722985ae3b4c1d096157826c0fbe"),
        },
    ),
    "node_exporter": Pin(
        name="node_exporter", version="1.13.1", binary="node_exporter",
        base_url="https://github.com/prometheus/node_exporter/releases/download/v1.13.1",
        files={
            "amd64": ("node_exporter-1.13.1.linux-amd64.tar.gz",
                      "5c00c5234f1ee45900b25539a5a0ab82146a098c15c16a4ec3bc855b597a6477"),
            "arm64": ("node_exporter-1.13.1.linux-arm64.tar.gz",
                      "96d82b3b261803f89815b325601cbbc58f49cd8265617bfde1527211934bdd48"),
        },
    ),
    "obi": Pin(
        name="obi", version="1.0.0", binary="obi", flat=True, sums_name="SHA256SUMS",
        base_url="https://github.com/open-telemetry/opentelemetry-ebpf-instrumentation/releases/download/v1.0.0",
        files={
            "amd64": ("obi-v1.0.0-linux-amd64.tar.gz",
                      "962a7f05245ccfec0c1c54c4d3671fa22cd497d807e78fc23eddffbe5593a10f"),
            "arm64": ("obi-v1.0.0-linux-arm64.tar.gz",
                      "1d1de239301bd257e93ca2c89e5876888d1327dfa181ea6f77bf429992f4bed0"),
        },
    ),
}


# ---- versions ----------------------------------------------------------------------------------------------

_VERSION = re.compile(r"\s*v?([0-9]+(?:\.[0-9]+){0,3})")


def parse_version(text: str) -> tuple[int, ...]:
    """The leading dotted number of a version text (`2.45.3+ds1` is 2.45.3). Anything else is a ValueError."""
    found = _VERSION.match(text)
    if not found:
        raise ValueError(f"cannot read a version from {ascii(text)}: it does not start with a dotted number like 2.31.2")
    return tuple(int(part) for part in found.group(1).split("."))


def version_at_least(component: str, text: str) -> bool:
    """True when `text` is at least the minimum for `component` (a key of MIN_VERSIONS). A minimum, not an exact
    match: 2.31 and 2.45.3 pass for Prometheus, 2.30.9 does not."""
    pad = lambda parts: parts + (0,) * (4 - len(parts))
    return pad(parse_version(text)) >= pad(MIN_VERSIONS[component])


# ---- the units ---------------------------------------------------------------------------------------------

_UNIT_HEADER = "# Clockbot monitoring kit, host install (clockbot.kit.units; written by tools/kit_install.py).\n"

_INSTALL_SECTION = "\n[Install]\nWantedBy=multi-user.target\n"


def _lines(*parts: str) -> str:
    return "".join(f"{part}\n" for part in parts)


def prometheus_unit() -> str:
    pin = PINS["prometheus"]
    exec_start = " ".join([
        pin.binary_path,
        f"--config.file={CONFIG_DIR}/prometheus.yml",
        f"--storage.tsdb.path={STATE_DIR}/prometheus",
        *RETENTION_FLAGS,
        f"--web.listen-address={PROMETHEUS_LISTEN}",
    ])
    return (
        _UNIT_HEADER
        + "# Prometheus, the kit's metrics store: loopback only, no capabilities, not root. clockbot check verifies this unit.\n"
        + _lines(
            "[Unit]",
            "Description=Clockbot kit: Prometheus (metrics store, read-only to Clockbot)",
            "After=network.target",
            "",
            "[Service]",
            "Type=simple",
            f"User={USER}",
            f"Group={USER}",
            f"ExecStart={exec_start}",
            f"StateDirectory={USER}",
            "Restart=on-failure",
            "RestartSec=5",
            "NoNewPrivileges=yes",
            "ProtectSystem=strict",
            "ProtectHome=yes",
            "PrivateTmp=yes",
            "CapabilityBoundingSet=",
            "MemoryMax=256M",
        )
        + _INSTALL_SECTION
    )


def node_exporter_unit(systemd_collector: bool = False) -> str:
    pin = PINS["node_exporter"]
    exec_start = " ".join([pin.binary_path, f"--web.listen-address={NODE_EXPORTER_LISTEN}"]
                          + (["--collector.systemd"] if systemd_collector else []))
    return (
        _UNIT_HEADER
        + "# node_exporter, the kit's host numbers (memory, disks): loopback only, no capabilities, not root. "
        "clockbot check verifies this unit.\n"
        + "# ProtectHome is read-only, not yes: with yes a separate /home mount would be hidden and its disk would read wrong.\n"
        + _lines(
            "[Unit]",
            "Description=Clockbot kit: node_exporter (host memory and disks, read-only)",
            "After=network.target",
            "",
            "[Service]",
            "Type=simple",
            f"User={USER}",
            f"Group={USER}",
            f"ExecStart={exec_start}",
            "Restart=on-failure",
            "RestartSec=5",
            "NoNewPrivileges=yes",
            "ProtectSystem=strict",
            "ProtectHome=read-only",
            "PrivateTmp=yes",
            "CapabilityBoundingSet=",
            "MemoryMax=128M",
        )
        + _INSTALL_SECTION
    )


def obi_unit(open_ports: Iterable[int | str], as_root: bool = False) -> str:
    ports = generate.normalize_open_ports(open_ports)
    if not ports:
        raise ValueError("OBI needs at least one port to watch (open_ports is empty)")
    pin = PINS["obi"]
    who = "root" if as_root else USER
    runs = ("It runs as root (you chose that: OBI would not start as the kit user), with exactly six capabilities."
            if as_root else "It runs not as root, with exactly six capabilities.")
    caps = " ".join(OBI_UNIT_CAPABILITIES)
    return (
        _UNIT_HEADER
        + f"# OBI, the opt-in eBPF tier: request rate, errors and latency per port. {runs}\n"
        + f'# RED LINE (eBPF tier, service "obi"): {EBPF_RED_LINE}\n'
        + "# OBI documents no listen address for its metrics port, so the unit fences it: only loopback traffic may "
        "reach it. clockbot check verifies this unit.\n"
        + _lines(
            "[Unit]",
            "Description=Clockbot kit: OBI (eBPF request metrics, opt-in)",
            "After=network.target",
            "ConditionPathExists=/sys/kernel/btf/vmlinux",
            "",
            "[Service]",
            "Type=simple",
            f"User={who}",
            f"Group={who}",
            f"Environment=OTEL_EBPF_OPEN_PORT={','.join(str(port) for port in ports)}",
            f"Environment=OTEL_EBPF_PROMETHEUS_PORT={OBI_METRICS_PORT}",
            "Environment=OTEL_EBPF_BPF_CONTEXT_PROPAGATION=disabled",
            f"ExecStart={pin.binary_path}",
            "Restart=on-failure",
            "RestartSec=5",
            "LimitMEMLOCK=infinity",
            f"AmbientCapabilities={caps}",
            f"CapabilityBoundingSet={caps}",
            "NoNewPrivileges=yes",
            "ProtectSystem=strict",
            "PrivateTmp=yes",
            *(["ProtectKernelTunables=yes", "ProtectKernelModules=yes", "ProtectControlGroups=yes",
               "ProtectKernelLogs=yes"] if as_root else []),
            "IPAddressDeny=any",
            "IPAddressAllow=localhost",
        )
        + _INSTALL_SECTION
    )


def unit_files(
    ebpf: bool = False,
    open_ports: Iterable[int | str] = (),
    systemd_collector: bool = False,
    obi_as_root: bool = False,
) -> dict[str, str]:
    """The kit's units by file name. Tier 1 is Prometheus and node_exporter; `ebpf` adds OBI, which needs
    `open_ports` (the ports it watches). `systemd_collector` adds node_exporter's `--collector.systemd`;
    `obi_as_root` runs OBI as root, for a host where it will not start as the kit user. Each choice that does not
    fit is a ValueError naming it."""
    ports = generate.normalize_open_ports(open_ports)
    if ports and not ebpf:
        raise ValueError("open_ports are the ports OBI watches, but ebpf is off (no obi unit); pass ebpf=True or no ports")
    if obi_as_root and not ebpf:
        raise ValueError("obi_as_root chooses the user of the obi unit, but ebpf is off; pass ebpf=True or leave obi_as_root off")
    files = {
        PROMETHEUS_UNIT: prometheus_unit(),
        NODE_EXPORTER_UNIT: node_exporter_unit(systemd_collector),
    }
    if ebpf:
        files[OBI_UNIT] = obi_unit(ports, as_root=obi_as_root)
    return files


# ---- prometheus.yml ----------------------------------------------------------------------------------------

_PROM_HOST_HEADER = (
    "# Clockbot kit Prometheus for the host install (clockbot.kit.units, from the same generator as the Docker kit's file).\n"
    "# The kit's services listen on loopback, so the scrape targets are 127.0.0.1. tools/kit_install.py writes this file.\n"
)


def host_prometheus_config(ebpf: bool = False) -> str:
    """The Docker kit's `prometheus.yml` (read from `generate.prometheus_config` at call time, never copied) with
    the scrape targets changed from container names to loopback addresses. If the generator's targets are not the
    ones this expects, that is a ValueError naming the target, not a silently wrong file."""
    text = generate.prometheus_config(ebpf)
    lines = text.splitlines(keepends=True)
    start = next((i for i, line in enumerate(lines) if not line.startswith("#")), len(lines))
    body = "".join(lines[start:])
    moves = [("localhost:9090", PROMETHEUS_LISTEN), ("node-exporter:9100", NODE_EXPORTER_LISTEN)]
    if ebpf:
        moves.append(("obi:9400", f"127.0.0.1:{OBI_METRICS_PORT}"))
    for old, new in moves:
        line = f"          - {old}\n"
        if body.count(line) != 1:
            raise ValueError(
                f"the Docker kit's prometheus.yml no longer holds the scrape target {old} exactly once, "
                "so the host file cannot be derived from it"
            )
        body = body.replace(line, f"          - {new}\n")
    return _PROM_HOST_HEADER + body


# ---- the apt path ------------------------------------------------------------------------------------------

def apt_install_command() -> str:
    return "apt install " + " ".join(APT_PACKAGES)


_APT_JOBS_HEADER = (
    "# Clockbot kit scrape jobs for a distro Prometheus. Clockbot never writes /etc/prometheus/prometheus.yml: add these\n"
    "# under scrape_configs: yourself, indented to match the entries already there. A distro default file may already scrape\n"
    "# localhost:9100 (check your scrape_configs); if yours does, the job below is not needed.\n"
    "# scrape_interval is on the job, so your own global setting stays as it is: 15 s gives four samples a minute, so a\n"
    "# 1-minute rate has data (our own choice).\n"
)


def _apt_scrape_jobs() -> str:
    doc = yaml.safe_load(host_prometheus_config())
    interval = doc["global"]["scrape_interval"]
    out = _APT_JOBS_HEADER
    for job in doc["scrape_configs"]:
        if job["job_name"] == "prometheus":
            continue          # the distro's own file already scrapes Prometheus itself
        out += f"- job_name: {job['job_name']}\n  scrape_interval: {interval}\n  static_configs:\n"
        for config in job["static_configs"]:
            out += "    - targets:\n" + "".join(f"        - {target}\n" for target in config["targets"])
    return out


def apt_files(systemd_collector: bool = False) -> dict[str, str]:
    """What the apt path prints (and, with --write, saves under /etc/clockbot-kit/apt/): the scrape jobs to add, and a text
    for each of the distro's two /etc/default files. The kit needs no change to either: it asks 127.0.0.1, which the distro's
    default listen address (all interfaces) and loopback both answer. The one flag the kit does need is the systemd collector,
    and only when the owner asked for it. Loopback is an optional hardening line that says what it cuts off: the owner's own
    setup is not changed to suit Clockbot. The owner keeps every flag already there; no retention flag is ever suggested,
    because a shorter retention deletes the owner's older data (the kit needs 2 days, Prometheus keeps 15 by default).
    Clockbot writes none of the distro's own files."""
    if systemd_collector:
        node_head = (
            "# For /etc/default/prometheus-node-exporter. Clockbot never writes that file. You asked for the systemd collector, so ADD this\n"
            "# flag inside the quotes of the ARGS line there, and keep every flag you already have:\n"
            "#   --collector.systemd\n"
            "# Then: sudo systemctl restart prometheus-node-exporter\n"
            "# Optional hardening, only if you want it. ADD this flag too, inside the same quotes:\n"
        )
    else:
        node_head = (
            "# For /etc/default/prometheus-node-exporter. Clockbot never writes that file, and the kit needs no change to it: its scrape job\n"
            "# asks 127.0.0.1:9100, which works with the distro's default listen address (all interfaces) and with loopback.\n"
            "# Optional hardening, only if you want it. ADD this flag inside the quotes of the ARGS line there, and keep every flag you\n"
            "# already have:\n"
        )
    return {
        "scrape-jobs.yml": _apt_scrape_jobs(),
        "etc-default-prometheus": (
            "# For /etc/default/prometheus. Clockbot never writes that file, and the kit needs no change to it: it reads Prometheus at\n"
            "# 127.0.0.1:9090, which works with the distro's default listen address (all interfaces) and with loopback.\n"
            "# History: the kit needs at least 2 days of history, and Prometheus keeps 15 days by default. Keep your own retention flags and\n"
            "# never set a shorter one: a shorter value deletes older data at the next retention run.\n"
            "# Optional hardening, only if you want it. ADD this flag inside the quotes of the ARGS line there, and keep every flag you\n"
            "# already have:\n"
            f"#   --web.listen-address={PROMETHEUS_LISTEN}\n"
            "# What it does: Prometheus then listens on loopback only. It cuts off remote readers: a Grafana, or anything on another host,\n"
            "# can no longer reach it. If anything on another host reads your Prometheus, leave it out.\n"
            "# If you add it: promtool check config /etc/prometheus/prometheus.yml && sudo systemctl restart prometheus\n"
        ),
        "etc-default-prometheus-node-exporter": (
            node_head
            + f"#   --web.listen-address={NODE_EXPORTER_LISTEN}\n"
            "# What it does: node_exporter then listens on loopback only. It cuts off remote readers: a Prometheus, or anything on another\n"
            "# host, can no longer reach it. If another host scrapes this node_exporter, leave it out.\n"
            "# If you add it: sudo systemctl restart prometheus-node-exporter\n"
        ),
    }
