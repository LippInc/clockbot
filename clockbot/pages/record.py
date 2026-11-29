"""The page a sender delivers, and the one result a sink may report.

`PageRecord` mirrors the page the ops API writes (the jsonl record of truth, unchanged by
this package); `SendResult` is the closed vocabulary a sink reports back — the sink is
named by kind only, so a URL, a secret or a response body can never ride out on a result.
"""
from __future__ import annotations

from dataclasses import dataclass

# How every page says who wrote it (SAFETY.md: "signed as written by Clockbot, an AI agent"). `SIGNED` rides in the webhook
# and file payloads (a field no cut can drop); `SIGNATURE_LINE` is the last line of a page the ops API writes itself
# (the agent adds its own longer line to the pages it writes). The ops API's local record says the same as `SIGNED`.
SIGNED = "Clockbot (an AI agent)"
SIGNATURE_LINE = "Written by Clockbot, an AI agent."


@dataclass(frozen=True)
class PageRecord:
    """One page: what the ops API wrote, ready for a sink. `at` is unix seconds."""
    incident_id: str
    kind: str  # fyi | decision | your_turn
    title: str
    lines: tuple[str, ...]
    key: str  # the idempotency key the page was written under ("" when unknown)
    source: str  # incident | intake ("" when unknown)
    at: float

    @classmethod
    def from_page_record(cls, record: dict) -> "PageRecord":
        """From the dict the ops API writes to pages.jsonl (`ts`, `incident_id`, `kind`,
        `title`, `lines`, `sink`, `signed`) — or from the richer webhook shape (`at`, `key`,
        `source` accepted too). Unknown key/source read as "", so a replayed record still
        sends with the fields every sink needs."""
        lines = record.get("lines") or []
        return cls(
            incident_id=str(record.get("incident_id", "")),
            kind=str(record.get("kind", "")),
            title=str(record.get("title", "")),
            lines=tuple(str(line) for line in lines),
            key=str(record.get("key", record.get("idempotency_key", "")) or ""),
            source=str(record.get("source", "") or ""),
            at=float(record.get("at", record.get("ts", 0.0)) or 0.0),
        )


@dataclass(frozen=True)
class SendResult:
    """One sink's outcome for one page. `why` (failed only) is a fixed reason that never
    carries the URL, its query, a secret, a header value or a response body. `attempts`
    counts HTTP requests made (0 for a refusal before any request; 1 for the file sink)."""
    status: str  # "sent" | "failed"
    sink: str  # "file" | "ntfy" | "slack" | "webhook"
    why: str | None = None
    http_status: int | None = None
    took_s: float = 0.0
    attempts: int = 0
