"""Reading values, rings and the source that fills them (contract section 5).

Every reading answers a `Value`: a number for TRUSTED sources, text for UNTRUSTED ones, and
`not_checked` — `value` None plus a short `why` — whenever the source is dead, slow, stale or
ambiguous. Trust is fixed by the source kind, never by the content, and nothing here invents
a number.
"""
from .host import declared_disk_paths, disk_reading, disk_reading_name
from .logs import (LOG_WINDOW_S, REGEX_BUDGET_S, FileLogTail, LogTail, log_count_value,
                   log_text_value, match_lines)
from .promql import PromqlQueries, QUERY_TIMEOUT_S
from .probe import BODY_MAX_BYTES, PROBE_TIMEOUT_S, probe_body, probe_health, probe_reading
from .ring import HELD_NOT_CHECKED, MET, NOT_MET, POLL_S, RING_KEEP_S, Ring, Rings
from .runtime import RUNTIME_KEYS, runtime_readings
from .source import READ_MAX_AGE_S, ReadingsSource
from .value import NOT_CHECKED, OK, TRUST_BY_SOURCE, Value, not_checked, ok

__all__ = [
    "ReadingsSource", "READ_MAX_AGE_S",
    "Value", "ok", "not_checked", "OK", "NOT_CHECKED", "TRUST_BY_SOURCE",
    "Ring", "Rings", "MET", "NOT_MET", "HELD_NOT_CHECKED", "POLL_S", "RING_KEEP_S",
    "probe_health", "probe_reading", "probe_body", "PROBE_TIMEOUT_S", "BODY_MAX_BYTES",
    "PromqlQueries", "QUERY_TIMEOUT_S",
    "RUNTIME_KEYS", "runtime_readings",
    "declared_disk_paths", "disk_reading", "disk_reading_name",
    "LogTail", "FileLogTail", "match_lines", "log_count_value", "log_text_value",
    "LOG_WINDOW_S", "REGEX_BUDGET_S",
]
