"""The alert as the agent reads it: the one place the `/v1/alerts` record and the forwarded record are built.

`agent_view(alert, entry)` keeps every key the legacy record had, so the agent reads it unchanged:
`alertname`, `fingerprint`, `labels`, `status`, `starts_at` and `ends_at` (RFC 3339 text), `annotations`,
`first_seen`, `last_seen`, `resolved_seen`. It adds `source`, `id`, `severity`, `key` and a top-level `service`
(the service id the adapter resolved, or None: page only).

`fingerprint` is the book key, `source:fingerprint`: the agent dedupes its incidents on `fingerprint`, and two
sources may send one sender fingerprint, so the key is what keeps them apart without any change in the agent
(map v2 section 4.2). The sender's own fingerprint is the part after the first colon; it stays in the alert log
line as `fingerprint`.

Label values and annotations are the sender's text (UNTRUSTED); they are copied for display, never read here.
"""
from __future__ import annotations

import math
from datetime import datetime, timezone

from .record import Alert


def rfc3339(t: float | None) -> str | None:
    """Unix seconds as RFC 3339 text in UTC (`2027-01-15T08:00:00Z`), None for None or a time that is not a date."""
    if t is None or isinstance(t, bool) or not isinstance(t, (int, float)):
        return None
    try:
        if not math.isfinite(t):  # inside the try: an int too big for a float raises OverflowError here
            return None
        return datetime.fromtimestamp(t, timezone.utc).isoformat().replace("+00:00", "Z")
    except (OverflowError, OSError, ValueError):
        return None


def agent_view(alert: Alert, entry: dict | None = None) -> dict:
    """The record the agent reads for `alert`. `entry` is the book's `entry(key)` for it (its sighting times);
    without one the three `*_seen` keys are None."""
    seen = entry or {}
    return {"fingerprint": alert.key, "alertname": alert.name, "labels": dict(alert.labels),
            "status": alert.status, "starts_at": rfc3339(alert.starts_at), "ends_at": rfc3339(alert.ends_at),
            "annotations": dict(alert.annotations), "first_seen": seen.get("first_seen"),
            "last_seen": seen.get("last_seen"), "resolved_seen": seen.get("resolved_seen"),
            "source": alert.source, "id": alert.id, "severity": alert.severity, "service": alert.service,
            "key": alert.key}
