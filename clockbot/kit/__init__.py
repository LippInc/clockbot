"""The Clockbot monitoring kit: generate the Docker files, verify a compose.

Generation and verification only — nothing in this package starts a container;
`verify` reads files.
"""

from clockbot.kit.generate import (
    EBPF_RED_LINE,
    KIT_DISK_DOC,
    OBI_CAPABILITIES,
    OPEN_PORTS_PLACEHOLDER,
    compose_text,
    kit_files,
    prometheus_config,
)
from clockbot.kit.verify import Finding, VerifyReport
from clockbot.kit.verify import compose as verify_compose

__all__ = [
    "EBPF_RED_LINE",
    "KIT_DISK_DOC",
    "OBI_CAPABILITIES",
    "OPEN_PORTS_PLACEHOLDER",
    "compose_text",
    "kit_files",
    "prometheus_config",
    "Finding",
    "VerifyReport",
    "verify_compose",
]
