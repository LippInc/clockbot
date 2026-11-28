"""The Clockbot monitoring kit: generate the Docker files, verify a compose.

Generation and verification only — nothing in this package starts a container;
`verify` reads files (`verify.normalized` runs `docker compose config`, a parse).
"""

from clockbot.kit.generate import (
    EBPF_RED_LINE,
    KIT_DISK_DOC,
    MAX_OPEN_PORTS,
    OBI_CAPABILITIES,
    OPEN_PORTS_PLACEHOLDER,
    compose_text,
    kit_files,
    normalize_open_ports,
    prometheus_config,
)
from clockbot.kit.verify import RULES, Finding, VerifyReport
from clockbot.kit.verify import compose as verify_compose
from clockbot.kit.verify import compose_config, normalized, normalized_with_reason

__all__ = [
    "EBPF_RED_LINE",
    "KIT_DISK_DOC",
    "MAX_OPEN_PORTS",
    "OBI_CAPABILITIES",
    "OPEN_PORTS_PLACEHOLDER",
    "compose_text",
    "kit_files",
    "normalize_open_ports",
    "prometheus_config",
    "RULES",
    "Finding",
    "VerifyReport",
    "verify_compose",
    "compose_config",
    "normalized",
    "normalized_with_reason",
]
