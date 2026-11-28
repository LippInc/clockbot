"""Verify a kit compose file: the section-5 refusals, by name.

File-only: verify reads the compose text and never starts a container. Every
item on the kit map's section-5 refusal list is refused with a finding naming
the service and the rule; an obi-bearing compose must carry the eBPF red line
word for word; and every kit disk path the compose's node-exporter does not
mount read-only is reported naming the path (a kit disk is read by exact
node_exporter mountpoint, so an uncovered path reads not_checked forever).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Sequence

import yaml

from clockbot.kit.generate import EBPF_RED_LINE, OBI_CAPABILITIES

_DIGEST = re.compile(r"@sha256:[0-9a-fA-F]{64}$")
_CONTEXT_PROPAGATION = "OTEL_EBPF_BPF_CONTEXT_PROPAGATION"
_DOCKER_SOCK = "docker.sock"
_UNCONFINED = ("seccomp=unconfined", "apparmor=unconfined")


@dataclass(frozen=True)
class Finding:
    """One refusal: which service (None for file-level), which rule, why."""

    service: str | None
    rule: str
    detail: str


@dataclass(frozen=True)
class VerifyReport:
    findings: tuple[Finding, ...] = ()

    @property
    def clean(self) -> bool:
        return not self.findings


def compose(text: str, kit_disks: Sequence[str] = ()) -> VerifyReport:
    """Verify the compose text. `kit_disks` are the profile's `{path, from: kit}`
    paths (the loader on this base carries no disks yet, so the caller passes
    them); each must be covered by a read-only node-exporter mount."""
    try:
        doc = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        return VerifyReport(
            (Finding(None, "not_yaml", f"the file does not parse as YAML: {exc}"),)
        )
    if not isinstance(doc, dict):
        return VerifyReport(
            (Finding(None, "not_yaml", "the file is not a YAML mapping"),)
        )
    services = doc.get("services")
    if not isinstance(services, dict) or not services:
        return VerifyReport(
            (
                Finding(None, "missing_service", 'no services found — the kit compose has no "prometheus" service'),
                Finding(None, "missing_service", 'no services found — the kit compose has no "node-exporter" service'),
            )
        )

    findings: list[Finding] = []
    for required in ("prometheus", "node-exporter"):
        if required not in services:
            findings.append(
                Finding(None, "missing_service", f'the kit compose has no "{required}" service')
            )

    for name, svc in services.items():
        if not isinstance(svc, dict):
            findings.append(Finding(name, "not_yaml", "the service entry is not a mapping"))
            continue
        findings.extend(_service_findings(name, svc))

    if "obi" in services and EBPF_RED_LINE not in text:
        findings.append(
            Finding(
                "obi",
                "ebpf_red_line_missing",
                f'the compose must carry the eBPF red line word for word: "{EBPF_RED_LINE}"',
            )
        )

    node_exporter = services.get("node-exporter")
    if isinstance(node_exporter, dict):
        findings.extend(_kit_disk_findings(node_exporter, kit_disks))

    return VerifyReport(tuple(findings))


def _as_list(value: object) -> list:
    if value is None:
        return []
    if isinstance(value, list):
        return value
    return [value]


def _command_tokens(command: object) -> list[str]:
    if command is None:
        return []
    if isinstance(command, list):
        return [str(token) for token in command]
    return str(command).split()


def _norm_cap(cap: object) -> str:
    text = str(cap).strip().upper()
    return text[4:] if text.startswith("CAP_") else text


def _mounts(volumes: object) -> list[tuple[str | None, str | None, bool]]:
    """Mounts as (source, target, read_only), short and long syntax."""
    out: list[tuple[str | None, str | None, bool]] = []
    for entry in _as_list(volumes):
        if isinstance(entry, dict):
            out.append(
                (
                    entry.get("source"),
                    entry.get("target"),
                    entry.get("read_only") is True,
                )
            )
        elif isinstance(entry, str):
            parts = entry.split(":")
            if len(parts) < 2:
                continue
            src, dst = parts[0], parts[1]
            opts = parts[2] if len(parts) > 2 else ""
            ro = "ro" in [o.strip() for o in opts.split(",")]
            out.append((src, dst, ro))
    return out


def _env(environment: object) -> dict[str, str | None]:
    out: dict[str, str | None] = {}
    if isinstance(environment, dict):
        for key, value in environment.items():
            out[str(key)] = None if value is None else str(value)
    elif isinstance(environment, list):
        for item in environment:
            key, sep, value = str(item).partition("=")
            out[key] = value if sep else None
    return out


def _service_findings(name: str, svc: dict) -> list[Finding]:
    out: list[Finding] = []
    is_obi = name == "obi"

    if str(svc.get("privileged") or "").lower() == "true":
        out.append(
            Finding(name, "privileged", "privileged: true gives the container every host capability")
        )

    image = svc.get("image")
    if not isinstance(image, str) or not _DIGEST.search(image):
        out.append(
            Finding(
                name,
                "image_without_digest",
                f"the image {image!r} is not pinned by digest (expected name:tag@sha256:<64 hex>)",
            )
        )

    cap_add = _as_list(svc.get("cap_add"))
    if cap_add and not is_obi:
        out.append(
            Finding(
                name,
                "cap_add_outside_obi",
                f"{name} adds capabilities ({', '.join(map(str, cap_add))}); only obi may add capabilities",
            )
        )
    elif cap_add:
        bad = [str(c) for c in cap_add if _norm_cap(c) not in OBI_CAPABILITIES]
        if bad:
            out.append(
                Finding(
                    name,
                    "obi_capability",
                    f"obi keeps capabilities outside the six it needs: {', '.join(bad)} "
                    f"(allowed: {', '.join(OBI_CAPABILITIES)})",
                )
            )

    drops = [str(d).strip().upper() for d in _as_list(svc.get("cap_drop"))]
    if "ALL" not in drops:
        out.append(Finding(name, "missing_cap_drop", "cap_drop must list ALL"))

    if not is_obi:
        user = svc.get("user")
        if user is None:
            out.append(
                Finding(
                    name,
                    "root_user",
                    'no "user:" — the image default is root; pin user: "65534:65534"',
                )
            )
        elif str(user).split(":")[0].strip().lower() in ("0", "root"):
            out.append(
                Finding(name, "root_user", f"user: {user!r} runs as root; pin user: \"65534:65534\"")
            )

    tokens = _command_tokens(svc.get("command"))
    for flag in ("--web.enable-admin-api", "--web.enable-lifecycle"):
        if any(t == flag or t.startswith(flag + "=") for t in tokens):
            out.append(
                Finding(name, "admin_or_lifecycle_flag", f"the command enables {flag} — an admin/lifecycle endpoint")
            )

    for src, dst, ro in _mounts(svc.get("volumes")):
        if _DOCKER_SOCK in str(src) or _DOCKER_SOCK in str(dst):
            out.append(
                Finding(name, "docker_sock_mount", f"a docker.sock mount ({src}:{dst}) is the host's Docker admin socket")
            )
        if (src == "/" or dst == "/") and not ro:
            out.append(
                Finding(name, "rw_root_mount", f"the mount {src}:{dst} is read-write at the filesystem root")
            )

    if svc.get("ports"):
        out.append(
            Finding(name, "published_port", "ports publish the service on the host; the kit network is internal")
        )

    env = _env(svc.get("environment"))
    if _CONTEXT_PROPAGATION in env:
        value = env[_CONTEXT_PROPAGATION]
        if value != "disabled":
            out.append(
                Finding(
                    name,
                    "context_propagation",
                    f"{_CONTEXT_PROPAGATION} is {value!r}, not \"disabled\" — context propagation "
                    "links traces to arbitrary host processes",
                )
            )

    if svc.get("network_mode") == "host":
        out.append(
            Finding(name, "network_mode_host", "network_mode: host shares the host network namespace")
        )

    unconfined = [o for o in (str(o).strip() for o in _as_list(svc.get("security_opt"))) if o in _UNCONFINED]
    if unconfined:
        out.append(
            Finding(name, "unconfined_security_opt", f"security_opt turns off a safety profile: {', '.join(unconfined)}")
        )

    if name == "prometheus" and str(svc.get("pid")) == "host":
        out.append(
            Finding(
                name,
                "pid_host_on_prometheus",
                "pid: host shares the host process namespace; only node-exporter and obi need it",
            )
        )

    return out


def _rootfs(tokens: list[str]) -> str:
    """The node-exporter --path.rootfs value (its default is /)."""
    for i, token in enumerate(tokens):
        if token == "--path.rootfs" and i + 1 < len(tokens):
            return tokens[i + 1].rstrip("/") or "/"
        if token.startswith("--path.rootfs="):
            return token.split("=", 1)[1].rstrip("/") or "/"
    return "/"


def _kit_disk_findings(node_exporter: dict, kit_disks: Sequence[str]) -> list[Finding]:
    out: list[Finding] = []
    if not kit_disks:
        return out
    mounts = _mounts(node_exporter.get("volumes"))
    rootfs = _rootfs(_command_tokens(node_exporter.get("command")))
    prefix = "" if rootfs == "/" else rootfs
    for path in kit_disks:
        p = str(path)
        if not p.startswith("/"):
            out.append(
                Finding(
                    "node-exporter",
                    "kit_disk_not_mounted",
                    f"kit disk {p}: disk paths must be absolute (start with /)",
                )
            )
            continue
        covered = any(
            src == "/" or p == src or p.startswith(src.rstrip("/") + "/")
            for src, dst, ro in mounts
            if src
            and str(src).startswith("/")
            and dst == (rootfs if src == "/" else prefix + str(src))
            and ro
        )
        if not covered:
            out.append(
                Finding(
                    "node-exporter",
                    "kit_disk_not_mounted",
                    f"kit disk {p}: no read-only node-exporter mount covers it "
                    f"(expected /:{rootfs}:ro or {p}:{prefix}{p}:ro); node_exporter has no series "
                    "for this mountpoint, so the kit disk reads not_checked forever",
                )
            )
    return out
