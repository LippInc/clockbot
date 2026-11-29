"""Verify a kit compose file by holding it equal to what the kit generates.

The owner may change three things in the file `clockbot init` writes: whether the eBPF part is on (the
"obi" service is present), the ports OBI watches, and the read-only kit-disk mounts on node-exporter.
`compose(text)` reads those three choices out of the file, regenerates the file from them and refuses every
difference, each naming its dotted path (`services.prometheus.user`) and both values. There is no list of
bad spellings to get around: whatever the file holds beyond the three choices is a difference.

File-only: nothing here starts a container. Before the comparison, a gate refuses, each by name:
`interpolation` (any `$` in the file: Compose fills `${...}` from the shell and the .env file, so the
value a container runs with is unknown here), `yaml_indirection` (an anchor, alias, merge key or explicit
tag: read from the parser's events, so a `!` in a comment is not a tag), `duplicate_key` (a loader that
keeps the last one silently is refused, at any depth), `not_yaml`, `not_a_compose`,
`ebpf_red_line_missing` (the red line is a comment, so it is read from the raw text), `bad_open_ports`,
`bad_kit_disk`, then `differs_from_generated`. `kit_disk_not_mounted` is the one finding that is not a
safety refusal: its `kind` is "coverage". `.clean` is false on any finding.

The normalized second check, for `clockbot check`. Compose resolves a file its own way, so `check`
compares what Compose itself reads from the owner's file with what it reads from the regenerated one:

    text = compose_path.read_text(encoding="utf-8")
    report = compose(text, kit_disks=<the profile's disks with from == "kit">)
    if report.expected_text is None:     # a gate refused the file
        print report.findings; the normalized check needs a file that passed
    else:
        write report.expected_text to a temp file in a folder of its own
        found, reason = normalized_with_reason(compose_path)
        expected, reason2 = normalized_with_reason(temp_compose, project_directory=compose_path.parent)
        if found is None or expected is None: say "normalized check not run: <reason>"
        else: print compose_config(found, expected).findings

Always through `normalized`: it runs `-f <file> -p clockbot-kit`, so Compose never merges a
`compose.override.yml` from the same folder, and `--profile *`, so obi is resolved too (without a profile
flag Compose leaves obi out of its output). `project_directory` makes the regenerated file's relative bind
(`./prometheus.yml`) resolve against the owner's folder, as it does for the owner's file.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from collections.abc import Hashable
from dataclasses import dataclass
from typing import Sequence

import yaml

from clockbot.kit.generate import (
    EBPF_RED_LINE,
    MAX_OPEN_PORTS,
    compose_text,
    is_normal_kit_disk,
    kit_disk_paths,
    normalize_open_ports,
)

#: Every rule a finding can name.
RULES: frozenset[str] = frozenset({
    "interpolation", "yaml_indirection", "duplicate_key", "not_yaml", "not_a_compose", "ebpf_red_line_missing",
    "bad_open_ports", "bad_kit_disk", "differs_from_generated", "kit_disk_not_mounted",
})

REFUSAL = "refusal"      # a safety refusal: the file is not what the kit generates
COVERAGE = "coverage"    # a kit disk the compose does not mount: not a safety matter

_OPEN_PORT = "OTEL_EBPF_OPEN_PORT"
_MOUNT_MODE = "ro,rslave"
_SHOW_LIMIT = 80
_TIMEOUT_S = 30


@dataclass(frozen=True)
class Finding:
    """One finding: which service (None for the whole file), which rule, why, and whether it is a
    safety refusal or a kit-disk coverage gap."""

    service: str | None
    rule: str
    detail: str
    kind: str = REFUSAL

    def __post_init__(self) -> None:
        # a detail is printed on whatever console the owner has (cp1252 included): ASCII only, a character
        # that is not ASCII shows as its escape. The values are already shown through ascii(); this covers the
        # text a YAML error or a key name brings in.
        object.__setattr__(self, "detail", self.detail.encode("ascii", "backslashreplace").decode("ascii"))


@dataclass(frozen=True)
class VerifyReport:
    findings: tuple[Finding, ...] = ()
    #: the file regenerated from the three choices read out of the owner's file; None when a gate
    #: refused the file before they could be read
    expected_text: str | None = None

    @property
    def clean(self) -> bool:
        return not self.findings


class DuplicateKeyError(yaml.YAMLError):
    """A mapping key written twice; a plain loader keeps the last one silently."""


class _StrictLoader(yaml.SafeLoader):
    """PyYAML's safe loader, refusing a mapping key that appears twice at any depth. A merge key is
    refused before construction and an alias is never followed, so `flatten_mapping` is not called."""

    def construct_mapping(self, node, deep=False):
        seen: set = set()
        for key_node, _value_node in node.value:
            key = self.construct_object(key_node, deep=deep)
            if not isinstance(key, Hashable):
                raise yaml.constructor.ConstructorError(
                    "while constructing a mapping", node.start_mark, "found unhashable key", key_node.start_mark
                )
            if key in seen:
                raise DuplicateKeyError(
                    f'line {key_node.start_mark.line + 1}: the key "{key}" is written twice in one mapping; '
                    "a YAML loader keeps only the last one"
                )
            seen.add(key)
        return super().construct_mapping(node, deep)


# ---- the raw gate ---------------------------------------------------------------------------------------


def _interpolation(text: str) -> Finding:
    index = text.index("$")
    line = text.count("\n", 0, index) + 1
    column = index - text.rfind("\n", 0, index)
    excerpt = text[index:].split("\n", 1)[0][:60]
    return Finding(
        None,
        "interpolation",
        f'line {line}, column {column}: a "$" in the file (`$$` included), here: {ascii(excerpt)}. Compose fills '
        "${...} from the shell and the .env file, so the value a container runs with cannot be known here; "
        "the generated file holds none",
    )


def _indirection(text: str) -> Finding | None:
    """The first anchor, alias, merge key or explicit tag in the file, from the parser's event stream."""
    why = "; the generated file has none, so a file equal to it has none"
    for event in yaml.parse(text, Loader=_StrictLoader):
        line = event.start_mark.line + 1
        if isinstance(event, yaml.AliasEvent):
            return Finding(None, "yaml_indirection", f"line {line}: an alias (*{event.anchor}){why}")
        anchor = getattr(event, "anchor", None)
        if anchor:
            return Finding(None, "yaml_indirection", f"line {line}: an anchor (&{anchor}){why}")
        tag = getattr(event, "tag", None)
        if tag:
            return Finding(None, "yaml_indirection", f"line {line}: an explicit tag ({tag}){why}")
        if isinstance(event, yaml.ScalarEvent) and event.value == "<<":
            return Finding(None, "yaml_indirection", f'line {line}: a "<<" scalar, the merge key{why}')
    return None


def _not_yaml(exc: BaseException) -> Finding:
    reason = " ".join(str(exc).split())[:300]
    return Finding(None, "not_yaml", f"the file does not parse as YAML: {reason}")


def _load(text: str) -> object:
    return yaml.load(text, Loader=_StrictLoader)


# ---- the three choices ----------------------------------------------------------------------------------


def _is_root_mount(entry: object) -> bool:
    """The generated `/:/host` mount, in either spelling: it is not a kit disk, and any other spelling of it
    is left to the comparison to refuse."""
    if isinstance(entry, str):
        parts = entry.split(":")
        return len(parts) >= 2 and parts[0] == "/" and parts[1] == "/host"
    if isinstance(entry, dict):
        return entry.get("type") == "bind" and entry.get("source") == "/" and entry.get("target") == "/host"
    return False


def _kit_disk_shape(entry: object) -> tuple[str, object] | None:
    """(source, target) of a mount written with the generated mode, read_only and type; else None."""
    if isinstance(entry, str):
        parts = entry.split(":")
        if len(parts) != 3 or parts[2] != _MOUNT_MODE:
            return None
        return parts[0], parts[1]
    if isinstance(entry, dict):
        source = entry.get("source")
        if entry.get("type") != "bind" or entry.get("read_only") is not True or not isinstance(source, str):
            return None
        return source, entry.get("target")
    return None


def _bad_open_ports(problem: str) -> Finding:
    return Finding(
        "obi",
        "bad_open_ports",
        f"{problem}; write a quoted comma list of ports from 1 to 65535, each once, at most {MAX_OPEN_PORTS}, "
        'like "80,443"',
    )


def _bad_kit_disk(entry: object, source: str | None) -> Finding:
    if source is None:
        return Finding(
            "node-exporter",
            "bad_kit_disk",
            f"node-exporter mounts {ascii(entry)}, which is not a kit-disk mount; a kit disk is written "
            f"/data:/host/data:{_MOUNT_MODE} (the host path, read-only, at /host plus the same path)",
        )
    return Finding(
        "node-exporter",
        "bad_kit_disk",
        f"kit disk {ascii(source)} is not in normal form: a kit disk path is a path of the host the kit's "
        "node-exporter reads under /host, so it starts with / and holds no //, no /., no trailing / and no ..",
    )


def _choices(services: dict) -> tuple[bool, tuple[int, ...], tuple[str, ...]] | Finding:
    """The owner's three choices as the file states them, or the finding that refuses one of them."""
    ebpf = "obi" in services
    ports: tuple[int, ...] = ()
    if ebpf:
        environment = services["obi"].get("environment")
        value = environment.get(_OPEN_PORT) if isinstance(environment, dict) else None
        if not isinstance(environment, dict):
            return _bad_open_ports(f"obi's environment is {ascii(environment)}, not a mapping with {_OPEN_PORT}")
        if value is None:
            return _bad_open_ports(f"obi has no {_OPEN_PORT}")
        if not isinstance(value, str):
            return _bad_open_ports(f"obi's {_OPEN_PORT} is {ascii(value)}, not a string")
        try:
            ports = normalize_open_ports(value.split(","))
        except ValueError as exc:
            return _bad_open_ports(f"obi's {_OPEN_PORT} is {ascii(value)}: {exc}")
    node_exporter = services.get("node-exporter")
    disks: list[str] = []
    if isinstance(node_exporter, dict):
        volumes = node_exporter.get("volumes")
        if isinstance(volumes, list):
            for entry in volumes:
                if _is_root_mount(entry):
                    continue
                shape = _kit_disk_shape(entry)
                if shape is None or shape[1] != "/host" + shape[0]:
                    return _bad_kit_disk(entry, None)
                source = shape[0]
                if not is_normal_kit_disk(source):
                    return _bad_kit_disk(entry, source)
                try:
                    kit_disk_paths((source,))   # the generator's own limits: no colon, no control character
                except ValueError as exc:
                    return Finding("node-exporter", "bad_kit_disk", str(exc))
                if source in disks:
                    return Finding(
                        "node-exporter", "bad_kit_disk", f"kit disk {source} is mounted twice; each kit disk once"
                    )
                disks.append(source)
    return ebpf, ports, tuple(disks)


def _hand_edited_environment(services: dict) -> Finding | None:
    """obi is present and its environment is there but not the generated mapping, and it does not even state
    the ports in its own spelling: the choices cannot be read, so the whole-file comparison cannot run — but
    this difference is known, so the refusal names the hand-edited field. (When the list form states
    OTEL_EBPF_OPEN_PORT, the bad_open_ports refusal names the spelling instead, as the generated file never
    writes a list.)"""
    obi = services.get("obi")
    if not isinstance(obi, dict):
        return None
    environment = obi.get("environment")
    if environment is None or isinstance(environment, dict):
        return None
    if isinstance(environment, list) and any(
        isinstance(item, str) and item.split("=", 1)[0].strip() == _OPEN_PORT for item in environment
    ):
        return None
    return Finding(
        "obi",
        "differs_from_generated",
        f"services.obi.environment: expected the generated mapping ({_OPEN_PORT}, OTEL_EBPF_PROMETHEUS_PORT), "
        f"found {_show(environment)}",
    )


# ---- the comparison -------------------------------------------------------------------------------------

_MISSING = object()   # a key or item the file lacks
_ABSENT = object()    # a key or item the file holds and the generated file does not


def _show(value: object) -> str:
    if value is _MISSING:
        return "<missing>"
    if value is _ABSENT:
        return "<absent>"
    text = ascii(value)
    return text if len(text) <= _SHOW_LIMIT else text[: _SHOW_LIMIT - 3] + "..."


def _join(path: str, key: object) -> str:
    return f"{path}.{key}" if path else str(key)


def _all_diffs(expected: object, found: object, path: str = "") -> list[tuple[str, object, object]]:
    """Every difference between two parsed structures, as (dotted path, expected, found), in the order the walk
    meets them. Mappings compare by key whatever their order; lists by position; scalars by type and value
    (`True` is not `1`)."""
    if isinstance(expected, dict) and isinstance(found, dict):
        out: list[tuple[str, object, object]] = []
        for key, value in expected.items():
            if key not in found:
                out.append((_join(path, key), value, _MISSING))
            else:
                out.extend(_all_diffs(value, found[key], _join(path, key)))
        for key, value in found.items():
            if key not in expected:
                out.append((_join(path, key), _ABSENT, value))
        return out
    if isinstance(expected, list) and isinstance(found, list):
        out = []
        for index, (item, other) in enumerate(zip(expected, found)):
            out.extend(_all_diffs(item, other, f"{path}[{index}]"))
        if len(found) < len(expected):
            out.append((f"{path}[{len(found)}]", expected[len(found)], _MISSING))
        if len(found) > len(expected):
            out.append((f"{path}[{len(expected)}]", _ABSENT, found[len(expected)]))
        return out
    if type(expected) is not type(found) or expected != found:
        return [(path or "file", expected, found)]
    return []


def _difference(path: str, expected: object, found: object) -> Finding:
    service = path.split(".")[1].split("[")[0] if path.startswith("services.") else None
    detail = f"{path}: expected {_show(expected)}, found {_show(found)}"
    return Finding(service, "differs_from_generated", detail)


def _not_a_compose(doc: object) -> Finding:
    if not isinstance(doc, dict):
        what = "it is empty" if doc is None else f"its top level is {type(doc).__name__}, not a mapping"
        return Finding(None, "not_a_compose", f"the file is not a compose file: {what}")
    services = doc.get("services")
    if "services" not in doc:
        return Finding(None, "not_a_compose", "the file is not a compose file: it has no services")
    if not isinstance(services, dict) or not services:
        return Finding(None, "not_a_compose", f"the file is not a compose file: services is {ascii(services)}, not a mapping of services")
    for name, service in services.items():
        if not isinstance(service, dict):
            return Finding(None, "not_a_compose", f"the file is not a compose file: services.{name} is {ascii(service)}, not a mapping")
    raise AssertionError("called on a compose file")


# ---- kit-disk coverage ----------------------------------------------------------------------------------


def _as_list(value: object) -> list:
    if value is None:
        return []
    return value if isinstance(value, list) else [value]


def _command_tokens(command: object) -> list[str]:
    if command is None:
        return []
    if isinstance(command, list):
        return [str(token) for token in command]
    return str(command).split()


def _mounts(volumes: object) -> list[tuple[str | None, str | None, bool]]:
    """Mounts as (source, target, read_only), short and long syntax."""
    out: list[tuple[str | None, str | None, bool]] = []
    for entry in _as_list(volumes):
        if isinstance(entry, dict):
            out.append((entry.get("source"), entry.get("target"), entry.get("read_only") is True))
        elif isinstance(entry, str):
            parts = entry.split(":")
            if len(parts) < 2:
                continue
            options = parts[2] if len(parts) > 2 else ""
            out.append((parts[0], parts[1], "ro" in [option.strip() for option in options.split(",")]))
    return out


def _rootfs(tokens: list[str]) -> str:
    """The node-exporter --path.rootfs value (its default is /)."""
    for index, token in enumerate(tokens):
        if token == "--path.rootfs" and index + 1 < len(tokens):
            return tokens[index + 1].rstrip("/") or "/"
        if token.startswith("--path.rootfs="):
            return token.split("=", 1)[1].rstrip("/") or "/"
    return "/"


def _kit_disk_findings(node_exporter: dict, kit_disks: Sequence) -> list[Finding]:
    """Every kit disk path (`kit_disks`: plain paths or objects with a `.path`) that no read-only
    node-exporter mount covers. A kit disk is read by exact node_exporter mountpoint, so an uncovered path
    reads not_checked forever."""
    out: list[Finding] = []
    if not kit_disks:
        return out
    mounts = _mounts(node_exporter.get("volumes"))
    rootfs = _rootfs(_command_tokens(node_exporter.get("command")))
    prefix = "" if rootfs == "/" else rootfs
    for disk in kit_disks:
        path = str(getattr(disk, "path", disk))
        if not path.startswith("/"):
            out.append(
                Finding("node-exporter", "kit_disk_not_mounted",
                        f"kit disk {path}: disk paths must be absolute (start with /)", COVERAGE)
            )
            continue
        covered = any(
            source == "/" or path == source or path.startswith(source.rstrip("/") + "/")
            for source, target, read_only in mounts
            if source and str(source).startswith("/") and target == (rootfs if source == "/" else prefix + str(source))
            and read_only
        )
        if not covered:
            out.append(
                Finding(
                    "node-exporter",
                    "kit_disk_not_mounted",
                    f"kit disk {path}: no read-only node-exporter mount covers it "
                    f"(expected /:{rootfs}:{_MOUNT_MODE} or {path}:{prefix}{path}:{_MOUNT_MODE}); node_exporter has "
                    "no series for this mountpoint, so the kit disk reads not_checked forever",
                    COVERAGE,
                )
            )
    return out


# ---- the public checks ----------------------------------------------------------------------------------


def compose(text: str, kit_disks: Sequence = ()) -> VerifyReport:
    """Verify the compose text (see the module docstring). `kit_disks` are the profile's kit-disk paths,
    as plain strings or as the loader's disk objects (anything with a `.path`); each must be covered by a
    read-only node-exporter mount, or it is reported as a coverage finding."""
    if "$" in text:
        return VerifyReport((_interpolation(text),))
    try:
        indirection = _indirection(text)
    except yaml.YAMLError as exc:
        return VerifyReport((_not_yaml(exc),))
    if indirection:
        return VerifyReport((indirection,))
    try:
        doc = _load(text)
    except DuplicateKeyError as exc:
        return VerifyReport((Finding(None, "duplicate_key", str(exc)),))
    except RecursionError:
        return VerifyReport((Finding(None, "not_yaml", "the file does not parse as YAML: it is nested too deeply"),))
    except yaml.YAMLError as exc:
        return VerifyReport((_not_yaml(exc),))

    services = doc.get("services") if isinstance(doc, dict) else None
    if not isinstance(services, dict) or not services or not all(isinstance(service, dict) for service in services.values()):
        return VerifyReport((_not_a_compose(doc),))

    findings: list[Finding] = []
    if "obi" in services and EBPF_RED_LINE not in text:
        findings.append(
            Finding("obi", "ebpf_red_line_missing",
                    f'the compose must carry the eBPF red line word for word: "{EBPF_RED_LINE}"')
        )

    expected_text: str | None = None
    choices = _choices(services)
    if isinstance(choices, Finding):
        findings.append(choices)
        hand_edited = _hand_edited_environment(services)
        if hand_edited:
            findings.append(hand_edited)
    else:
        ebpf, open_ports, disks = choices
        expected_text = compose_text(ebpf=ebpf, open_ports=open_ports, kit_disks=disks)
        findings.extend(_difference(*d) for d in _all_diffs(_load(expected_text), doc))

    node_exporter = services.get("node-exporter")
    if isinstance(node_exporter, dict):
        findings.extend(_kit_disk_findings(node_exporter, kit_disks))
    return VerifyReport(tuple(findings), expected_text)


def compose_config(config_json: dict, expected_config_json: dict) -> VerifyReport:
    """The normalized second check: what `docker compose config` reads from the owner's file against the
    same command on the regenerated file, with the same every-difference rule as `compose`."""
    diffs = _all_diffs(expected_config_json, config_json)
    if not diffs:
        return VerifyReport()
    return VerifyReport(tuple(_difference(*d) for d in diffs))


def normalized_with_reason(path: os.PathLike[str] | str, project_directory: os.PathLike[str] | str | None = None
                           ) -> tuple[dict | None, str | None]:
    """What Compose reads from the compose file at `path`: the output of
    `docker compose -f <path> -p clockbot-kit --profile * [--project-directory <dir>] config --format json`.
    A parse only: nothing starts. (dict, None) when it ran; (None, reason) when docker is not on PATH, the
    command fails or times out, so the caller can say "normalized check not run: <reason>"."""
    docker = shutil.which("docker")
    if docker is None:
        return None, "docker is not on PATH, so docker compose config cannot run"
    argv = [docker, "compose", "-f", os.fspath(path), "-p", "clockbot-kit", "--profile", "*"]
    if project_directory is not None:
        argv += ["--project-directory", os.fspath(project_directory)]
    argv += ["config", "--format", "json"]
    try:
        run = subprocess.run(  # an argv list, never a shell: a path with spaces or `;` is one argument
            argv, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=_TIMEOUT_S
        )
    except subprocess.TimeoutExpired:
        return None, f"docker compose config did not finish in {_TIMEOUT_S} s"
    except OSError as exc:
        return None, f"docker could not be started: {exc}"
    if run.returncode != 0:
        reason = " ".join((run.stderr or run.stdout).split())
        return None, f"docker compose config refused the file: {reason[:300]}"
    try:
        return json.loads(run.stdout), None
    except ValueError:
        return None, "docker compose config printed something that is not JSON: " + " ".join(run.stdout.split())[:200]


def normalized(path: os.PathLike[str] | str, project_directory: os.PathLike[str] | str | None = None) -> dict | None:
    """`normalized_with_reason(path, project_directory)[0]`: what Compose reads from the file, or None when
    the command could not run (the caller then reports "normalized check not run")."""
    return normalized_with_reason(path, project_directory)[0]
