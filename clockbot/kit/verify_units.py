"""Verify the kit's systemd units by holding each one equal to what the kit generates.

The same design as the compose check in `clockbot.kit.verify`. An owner may change three things in a unit
`tools/kit_install.py` writes: the ports OBI watches, whether node_exporter has `--collector.systemd`, and whether
OBI runs as root. `unit(name, text)` reads those choices out of the file, regenerates the unit from them and
refuses the first difference, naming the directive (`[Service] MemoryMax`) and both values. There is no list of
bad spellings to get around: whatever the file holds beyond the three choices is a difference, so an
`ExecStartPre=`, an `Environment=LD_PRELOAD=`, a second `[Service]` section or a `BindPaths=` is refused with no
rule written for it.

Before that comparison, named rules say which safety line a unit breaks, because "differs from generated" alone
tells an owner little. Each rule reads the file as systemd would (the last `User=` wins, an empty assignment resets
a list, `~` inverts a capability set):

    no_new_privileges_missing   `NoNewPrivileges=` is not yes
    root_user                   a service other than OBI runs as root (no `User=`, root, 0 or empty)
    bounding_set_not_empty      a service other than OBI has no empty `CapabilityBoundingSet=`
    ambient_capabilities        a service other than OBI has `AmbientCapabilities=`
    obi_capabilities            OBI's ambient or bounding set is not exactly the six (CAP_SYS_ADMIN named)
    listen_not_loopback         a listen address that is not loopback, or none (the default is every interface);
                                OBI, which documents no listen address, must be fenced by IPAddressDeny=any and
                                an IPAddressAllow= of loopback only
    admin_api_enabled           `--web.enable-admin-api`
    lifecycle_enabled           `--web.enable-lifecycle`
    exec_privileged_prefix      an `Exec*=` command starting with `+` or `!`, which keeps full privileges
    ebpf_red_line_missing       the OBI unit does not carry the red line word for word
    bad_open_ports              OBI's `OTEL_EBPF_OPEN_PORT` is missing or not a valid port list
    context_propagation         OBI's `OTEL_EBPF_BPF_CONTEXT_PROPAGATION` is set to anything but disabled
    differs_from_generated      the first difference from the regenerated unit

and for a unit name or a folder: `unknown_unit`, `not_a_unit`, `dropin` (a `<unit>.d` folder: systemd merges its
files into the unit, and this check cannot see them).

File-only: nothing here starts, enables or reads a service. Findings reuse `clockbot.kit.verify.Finding` and
`VerifyReport`, so `clockbot check` prints both halves of the kit the same way.
"""

from __future__ import annotations

import ipaddress
import re
import shlex
from collections.abc import Sequence
from pathlib import Path

from clockbot.kit import units
from clockbot.kit.generate import EBPF_RED_LINE, normalize_open_ports
from clockbot.kit.verify import Finding, VerifyReport

UNIT_RULES: frozenset[str] = frozenset({
    "unknown_unit", "not_a_unit", "dropin", "no_new_privileges_missing", "root_user", "bounding_set_not_empty",
    "ambient_capabilities", "obi_capabilities", "listen_not_loopback", "admin_api_enabled", "lifecycle_enabled",
    "exec_privileged_prefix", "ebpf_red_line_missing", "bad_open_ports", "context_propagation", "differs_from_generated",
})

_SHOW_LIMIT = 80
_TRUE = {"yes", "true", "1", "on"}
_LOOPBACK_ALLOW = {"localhost", "127.0.0.0/8", "127.0.0.1", "::1", "::1/128"}
_EXEC_KEYS = ("ExecStart", "ExecStartPre", "ExecStartPost", "ExecCondition", "ExecReload", "ExecStop", "ExecStopPost")
_SECTION = re.compile(r"\[([A-Za-z0-9_ -]+)\]")
_DIRECTIVE = re.compile(r"([A-Za-z0-9_.-]+)\s*=\s*(.*)")

Sections = dict[str, dict[str, list[str]]]


class _NotAUnit(ValueError):
    pass


# ---- reading the file --------------------------------------------------------------------------------------

def _logical_lines(text: str) -> list[tuple[int, str]]:
    """(first line number, text) per logical line: comments and blank lines dropped, `\\` continuations joined."""
    out: list[tuple[int, str]] = []
    pending: str | None = None
    start = 0
    for number, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if pending is None and (not line or line[0] in "#;"):
            continue
        if pending is not None and (not line or line[0] in "#;"):
            continue              # a comment or blank line inside a continuation is skipped, as systemd does
        if pending is None:
            start = number
        joined = (pending + " " if pending is not None else "") + line
        if joined.endswith("\\"):
            pending = joined[:-1].rstrip()
            continue
        pending = None
        out.append((start, joined))
    if pending is not None:
        out.append((start, pending))
    return out


def parse(text: str) -> Sections:
    """Section -> key -> every value in file order (repeated sections merge, repeated keys keep each value).
    A line that is neither a section header nor `Key=value`, or a directive before any section, is a _NotAUnit."""
    sections: Sections = {}
    current: str | None = None
    for number, line in _logical_lines(text):
        header = _SECTION.fullmatch(line)
        if header:
            current = header.group(1)
            sections.setdefault(current, {})
            continue
        if line.startswith("["):
            raise _NotAUnit(f"line {number}: {ascii(line[:40])} is not a section header like [Service]")
        directive = _DIRECTIVE.fullmatch(line)
        if not directive:
            raise _NotAUnit(f"line {number}: {ascii(line[:40])} is not a Key=value directive")
        if current is None:
            raise _NotAUnit(f"line {number}: the directive {ascii(directive.group(1))} comes before any section")
        sections[current].setdefault(directive.group(1), []).append(directive.group(2).strip())
    return sections


# ---- how systemd reads the values the named rules look at ---------------------------------------------------

def _last(values: list[str] | None) -> str | None:
    return values[-1] if values else None


def _capabilities(values: list[str] | None) -> tuple[set[str], bool] | None:
    """(the set the lines build, whether any line is an inversion with `~`); None when the key is absent. An empty
    assignment resets the set, as systemd does."""
    if values is None:
        return None
    caps: set[str] = set()
    inverted = False
    for value in values:
        tokens = value.split()
        if not tokens:
            caps.clear()
            continue
        if tokens[0].startswith("~"):
            inverted = True
            tokens[0] = tokens[0][1:]
        for token in tokens:
            if token:
                name = token.upper()
                caps.add(name if name.startswith("CAP_") else "CAP_" + name)
    return caps, inverted


def _list_values(values: list[str] | None) -> set[str] | None:
    """The words of a space-separated list directive after resets (IPAddressAllow=, IPAddressDeny=)."""
    if values is None:
        return None
    words: set[str] = set()
    for value in values:
        tokens = value.split()
        if not tokens:
            words.clear()
        words.update(tokens)
    return words


def _split_exec(value: str) -> tuple[str, list[str]]:
    """(the prefix characters, the command's words). Raises ValueError for a quote that never closes."""
    index = 0
    while index < len(value) and value[index] in "@-:+!":
        index += 1
    return value[:index], shlex.split(value[index:])


def _is_loopback(address: str) -> bool:
    if address.startswith("["):
        end = address.find("]")
        host = address[1:end] if end > 0 else ""
        rest = address[end + 1:] if end > 0 else ""
        if not rest.startswith(":"):
            return False
    elif ":" in address:
        host = address.rsplit(":", 1)[0]
    else:
        return False
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _flag_values(tokens: Sequence[str], flag: str) -> list[str | None]:
    """Every value given to `--flag=value` or `--flag value`; None for a bare `--flag`."""
    values: list[str | None] = []
    for index, token in enumerate(tokens):
        if token == flag:
            values.append(tokens[index + 1] if index + 1 < len(tokens) else None)
        elif token.startswith(flag + "="):
            values.append(token.split("=", 1)[1])
    return values


def _has_flag(tokens: Sequence[str], flag: str) -> bool:
    return any(token == flag or token.startswith(flag + "=") for token in tokens)


# ---- the named rules ----------------------------------------------------------------------------------------

def _named(service: str, svc: dict[str, list[str]], text: str) -> list[Finding]:
    found: list[Finding] = []

    def add(rule: str, detail: str) -> None:
        found.append(Finding(service, rule, detail))

    nnp = _last(svc.get("NoNewPrivileges"))
    if nnp is None or nnp.lower() not in _TRUE:
        add("no_new_privileges_missing",
            f"[Service] NoNewPrivileges is {ascii(nnp) if nnp is not None else 'missing'}; the kit's units set it to yes, "
            "so a process cannot gain privileges through a setuid program")

    obi = service == "obi"
    user = _last(svc.get("User"))
    if not obi and (user is None or user.strip() in ("", "root", "0")):
        add("root_user",
            f"[Service] User is {ascii(user) if user is not None else 'missing (systemd then runs it as root)'}; "
            f"only the obi unit may run as root; this one runs as {units.USER}")

    bounding = _capabilities(svc.get("CapabilityBoundingSet"))
    ambient = _capabilities(svc.get("AmbientCapabilities"))
    if not obi:
        if bounding is None:
            add("bounding_set_not_empty",
                "[Service] CapabilityBoundingSet is missing, so the service keeps every capability; the kit sets it empty")
        elif bounding[1] or bounding[0]:
            what = "inverted with ~ (every capability but the ones named)" if bounding[1] else "holds " + ", ".join(sorted(bounding[0]))
            add("bounding_set_not_empty", f"[Service] CapabilityBoundingSet is {what}; only the obi unit holds capabilities")
        if ambient is not None and (ambient[1] or ambient[0]):
            add("ambient_capabilities",
                "[Service] AmbientCapabilities is set; only the obi unit holds capabilities, and it holds exactly six")
    else:
        six = set(units.OBI_UNIT_CAPABILITIES)
        for key, caps in (("CapabilityBoundingSet", bounding), ("AmbientCapabilities", ambient)):
            if caps is None:
                add("obi_capabilities", f"[Service] {key} is missing; the obi unit holds exactly {' '.join(units.OBI_UNIT_CAPABILITIES)}")
            elif caps[1]:
                add("obi_capabilities", f"[Service] {key} is inverted with ~; it must list exactly the six capabilities")
            elif caps[0] != six:
                extra = sorted(caps[0] - six)
                missing = sorted(six - caps[0])
                parts = []
                if extra:
                    parts.append("holds " + ", ".join(extra) + ", which is not one of the six")
                if missing:
                    parts.append("lacks " + ", ".join(missing))
                add("obi_capabilities", f"[Service] {key} " + " and ".join(parts) + "; the obi unit holds exactly the six")

    tokens: list[str] = []
    for key in _EXEC_KEYS:
        for value in svc.get(key, []):
            try:
                prefix, words = _split_exec(value)
            except ValueError:
                raise _NotAUnit(f"[Service] {key} has a quote that never closes") from None
            if "+" in prefix or "!" in prefix:
                add("exec_privileged_prefix",
                    f"[Service] {key} starts with {ascii(prefix)}; a + or ! prefix runs the command with full privileges, "
                    "outside the user and capability limits")
            if key == "ExecStart":
                tokens.extend(words)

    if not obi:
        addresses = _flag_values(tokens, "--web.listen-address")
        if _has_flag(tokens, "--web.systemd-socket"):
            add("listen_not_loopback",
                "ExecStart uses --web.systemd-socket: the address then lives in a .socket file this check cannot see")
        if not addresses:
            add("listen_not_loopback",
                "ExecStart has no --web.listen-address, and the default is every interface; the kit listens on 127.0.0.1 only")
        for address in addresses:
            if address is None or not _is_loopback(address):
                add("listen_not_loopback",
                    f"ExecStart listens on {ascii(address)}, which is not a loopback address (127.x.x.x, [::1] or localhost "
                    "with a port); the kit listens on 127.0.0.1 only")
    else:
        deny = _list_values(svc.get("IPAddressDeny"))
        allow = _list_values(svc.get("IPAddressAllow"))
        if deny is None or "any" not in deny:
            add("listen_not_loopback",
                "OBI documents no listen address for its metrics port, so its unit must carry IPAddressDeny=any; it does not")
        if allow is not None and not allow <= _LOOPBACK_ALLOW:
            add("listen_not_loopback",
                "[Service] IPAddressAllow lets more than loopback through ("
                + ", ".join(sorted(allow - _LOOPBACK_ALLOW)) + "); it must be localhost")
        for line in svc.get("Environment", []):
            try:
                words = shlex.split(line)
            except ValueError:
                words = line.split()
            for word in words:
                if word.startswith("OTEL_EBPF_BPF_CONTEXT_PROPAGATION=") and word.split("=", 1)[1] != "disabled":
                    add("context_propagation",
                        f"{ascii(word)}: OBI's context propagation writes into the app's traffic; the unit pins it to disabled")
        if EBPF_RED_LINE not in text:
            add("ebpf_red_line_missing", f'the unit must carry the eBPF red line word for word: "{EBPF_RED_LINE}"')

    for token in tokens:
        if token == "--web.enable-admin-api" or token.startswith("--web.enable-admin-api="):
            add("admin_api_enabled", "ExecStart enables the admin API (--web.enable-admin-api); the kit never does")
        if token == "--web.enable-lifecycle" or token.startswith("--web.enable-lifecycle="):
            add("lifecycle_enabled", "ExecStart enables HTTP reload and shutdown (--web.enable-lifecycle); the kit never does")
    return found


# ---- the comparison -----------------------------------------------------------------------------------------

def _show(value: object) -> str:
    text = ascii(value)
    return text if len(text) <= _SHOW_LIMIT else text[: _SHOW_LIMIT - 3] + "..."


def _first_diff(expected: Sections, found: Sections) -> tuple[str, object, object] | None:
    """The first difference as (`[Section] Key` with `[i]` when the key repeats, expected, found); None when equal.
    Sections and keys compare by name whatever their order; a key's values compare by position."""
    missing, absent = "<missing>", "<absent>"
    for section, keys in expected.items():
        if section not in found:
            return f"[{section}]", "the section", missing
        for key, values in keys.items():
            if key not in found[section]:
                return f"[{section}] {key}", values[0] if len(values) == 1 else values, missing
            other = found[section][key]
            for index, value in enumerate(values):
                suffix = f"[{index}]" if len(values) > 1 or len(other) > 1 else ""
                if index >= len(other):
                    return f"[{section}] {key}{suffix}", value, missing
                if other[index] != value:
                    return f"[{section}] {key}{suffix}", value, other[index]
            if len(other) > len(values):
                return f"[{section}] {key}[{len(values)}]", absent, other[len(values)]
        for key, other in found[section].items():
            if key not in keys:
                return f"[{section}] {key}", absent, other[0]
    for section, keys in found.items():
        if section not in expected:
            return f"[{section}]", absent, "a section the generated unit does not have"
    return None


# ---- the choices --------------------------------------------------------------------------------------------

def _open_ports(svc: dict[str, list[str]]) -> tuple[int, ...] | Finding:
    value = None
    for line in svc.get("Environment", []):
        try:
            words = shlex.split(line)
        except ValueError:
            words = line.split()
        for word in words:
            if word.startswith("OTEL_EBPF_OPEN_PORT="):
                value = word.split("=", 1)[1]
    hint = 'write a comma list of ports from 1 to 65535, each once, like Environment=OTEL_EBPF_OPEN_PORT=80,443'
    if value is None:
        return Finding("obi", "bad_open_ports", f"the obi unit has no OTEL_EBPF_OPEN_PORT; {hint}")
    try:
        return normalize_open_ports(value.split(","))
    except ValueError as exc:
        return Finding("obi", "bad_open_ports", f"OTEL_EBPF_OPEN_PORT is {ascii(value)}: {exc}; {hint}")


def _regenerate(name: str, svc: dict[str, list[str]]) -> str | Finding:
    if name == units.PROMETHEUS_UNIT:
        return units.unit_files()[name]
    if name == units.NODE_EXPORTER_UNIT:
        tokens: list[str] = []
        for value in svc.get("ExecStart", []):
            try:
                tokens.extend(_split_exec(value)[1])
            except ValueError:
                pass
        return units.unit_files(systemd_collector="--collector.systemd" in tokens)[name]
    ports = _open_ports(svc)
    if isinstance(ports, Finding):
        return ports
    return units.unit_files(ebpf=True, open_ports=ports, obi_as_root=_last(svc.get("User")) == "root")[name]


# ---- the public checks --------------------------------------------------------------------------------------

def unit(name: str, text: str) -> VerifyReport:
    """Verify one unit. `name` is the file name (`clockbot-kit-prometheus.service`), which says which service it is."""
    service = units.UNIT_SERVICES.get(name)
    if service is None:
        known = ", ".join(sorted(units.UNIT_SERVICES))
        return VerifyReport((Finding(None, "unknown_unit", f"{ascii(name)} is not one of the kit's units ({known})"),))
    try:
        sections = parse(text)
    except _NotAUnit as exc:
        return VerifyReport((Finding(service, "not_a_unit", f"the text is not a systemd unit: {exc}"),))
    if "Service" not in sections:
        return VerifyReport((Finding(service, "not_a_unit", "the text has no [Service] section"),))
    try:
        findings = _named(service, sections["Service"], text)
    except _NotAUnit as exc:
        return VerifyReport((Finding(service, "not_a_unit", f"the text is not a systemd unit: {exc}"),))
    expected = _regenerate(name, sections["Service"])
    expected_text: str | None = None
    if isinstance(expected, Finding):
        findings.append(expected)
    else:
        expected_text = expected
        difference = _first_diff(parse(expected), sections)
        if difference:
            path, want, got = difference
            findings.append(Finding(service, "differs_from_generated",
                                    f"{path}: expected {_show(want)}, found {_show(got)}; to regenerate the unit run "
                                    "python tools/kit_install.py --write --force, from the same Clockbot version as `clockbot check`"))
    return VerifyReport(tuple(findings), expected_text)


def directory(path: str | Path) -> VerifyReport:
    """Verify every kit unit in a folder (`/etc/systemd/system`): each `clockbot-kit-*.service` through `unit`, a
    kit unit with a name the kit does not make, and any `clockbot-kit-*.service.d` folder (systemd merges its files
    into the unit). Files with other names are not the kit's and are left alone."""
    folder = Path(path)
    if not folder.is_dir():
        return VerifyReport((Finding(None, "not_a_unit", f"{ascii(str(folder))} is not a folder"),))
    findings: list[Finding] = []
    for entry in sorted(folder.iterdir(), key=lambda p: p.name):
        name = entry.name
        if not name.startswith("clockbot-kit-"):
            continue
        if name.endswith(".service.d") and entry.is_dir():
            findings.append(Finding(units.UNIT_SERVICES.get(name[: -len(".d")]), "dropin",
                                    f"{name} is a drop-in folder: systemd merges its files into the unit, and a unit with a "
                                    "drop-in is not the unit the kit generates; remove the folder"))
            continue
        if not name.endswith(".service"):
            continue
        if entry.is_symlink() or not entry.is_file():
            findings.append(Finding(units.UNIT_SERVICES.get(name), "not_a_unit", f"{name} is a link or not a plain file"))
            continue
        if name not in units.UNIT_SERVICES:
            findings.extend(unit(name, "").findings)
            continue
        try:
            body = entry.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            findings.append(Finding(units.UNIT_SERVICES[name], "not_a_unit", f"{name} cannot be read: {exc.strerror or 'error'}"))
            continue
        findings.extend(unit(name, body).findings)
    return VerifyReport(tuple(findings))
