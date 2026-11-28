"""The Alert record every adapter produces (contract section 4).

Only `source`, `name`, `status`, `fingerprint`, `service` and the times are used by code.
Label values and annotations are UNTRUSTED text: kept for display, never read by a decision.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass


@dataclass(frozen=True)
class Alert:
    id: str
    source: str
    name: str
    status: str  # "firing" | "resolved" (an adapter refuses anything else)
    severity: str
    fingerprint: str
    service: str | None  # None = not a declared service id: page only
    starts_at: float  # unix seconds
    ends_at: float | None  # unix seconds, None when the sender sent none
    labels: dict[str, str]
    annotations: dict[str, str]

    @property
    def key(self) -> str:
        """The book's dedup identity: one alert per source and sender fingerprint."""
        return f"{self.source}:{self.fingerprint}"

    def to_dict(self) -> dict:
        """The section 4 fields plus `key`, ready for a log line or the agent payload."""
        out = asdict(self)
        out["key"] = self.key
        return out


def make_id(source: str, fingerprint: str, starts_at: float) -> str:
    """Per-episode id: re-sends of one firing keep it; a refire (new starts_at) is a new episode.
    One function so every adapter derives it the same way."""
    return f"{source}:{fingerprint}@{starts_at:.3f}"  # milliseconds: a refire in the same second is new
