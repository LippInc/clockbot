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

__all__ = [
    "EBPF_RED_LINE",
    "KIT_DISK_DOC",
    "OBI_CAPABILITIES",
    "OPEN_PORTS_PLACEHOLDER",
    "compose_text",
    "kit_files",
    "prometheus_config",
]
