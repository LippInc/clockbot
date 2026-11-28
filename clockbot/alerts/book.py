"""The alert book: what is firing, what just resolved, what died silently (contract section 10).

All time comes in through the `now` arguments — the book never reads a clock.
"""
from __future__ import annotations

import math
from typing import Iterable, Mapping

from .record import Alert

DEFAULT_RESOLVE_AFTER_S = 900.0  # a sender that never resolves expires after 15 minutes


class AlertBook:
    """One record per alert key. A record's status is firing | resolved | expired; an expired
    alert is neither firing nor resolved, so it can open nothing and allow nothing."""

    def __init__(self, resolve_after: Mapping[str, float] | None = None):
        """`resolve_after` maps a source id to its resolve_after_s; unnamed sources use the
        default. The loader bounds the value (60-86400); this class only refuses what is not a
        source id and a finite positive number of seconds (`set_resolve_after`)."""
        self._resolve_after: dict[str, float] = {}
        self.set_resolve_after(resolve_after or {})
        self._by_key: dict[str, dict] = {}

    def set_resolve_after(self, resolve_after: Mapping[str, float]) -> None:
        """Replace the per-source resolve_after_s (a reload does this: the book and its alerts stay,
        each source's expiry follows the new file). Every key must be a non-empty source id and
        every value a finite number of seconds above 0; anything else raises and changes nothing."""
        if not isinstance(resolve_after, Mapping):
            raise TypeError(f"resolve_after must map source ids to seconds, not {type(resolve_after).__name__}")
        checked: dict[str, float] = {}
        for sid, secs in resolve_after.items():
            if not isinstance(sid, str) or not sid:
                raise ValueError(f"resolve_after: a source id must be a non-empty string, not {sid!r}")
            if isinstance(secs, bool) or not isinstance(secs, (int, float)) or not math.isfinite(secs) or secs <= 0:
                raise ValueError(f"resolve_after: {sid} needs a finite number of seconds above 0, not {secs!r}")
            checked[sid] = float(secs)
        self._resolve_after = checked

    def ingest(self, alerts: Iterable[Alert], now: float) -> list[Alert]:
        """Keep what the sender sent; return the alerts whose status changed (a first sighting
        counts). A repeated status refreshes the record but is not a change."""
        changed: list[Alert] = []
        for a in alerts:
            prev = self._by_key.get(a.key)
            if prev is not None and prev["status"] == a.status:
                prev["alert"] = a
                if a.status == "firing":
                    prev["last_firing"] = now  # a fresh firing resets its expiry deadline
                else:
                    prev["resolved_at"] = now
                continue
            self._by_key[a.key] = {"alert": a, "status": a.status,
                                   "last_firing": now if a.status == "firing" else None,
                                   "resolved_at": now if a.status == "resolved" else None}
            changed.append(a)
        return changed

    def firing(self, now: float) -> list[Alert]:
        """Firing and not yet past its source's resolve_after_s: a silent sender's stale firing
        must allow nothing even before expire() has swept it."""
        return [e["alert"] for e in self._by_key.values()
                if e["status"] == "firing" and now - e["last_firing"] <= self._deadline(e)]

    def recently_resolved(self, within_s: float, now: float) -> list[Alert]:
        cut = now - within_s
        return [e["alert"] for e in self._by_key.values()
                if e["status"] == "resolved" and e["resolved_at"] is not None
                and e["resolved_at"] >= cut]

    def expire(self, now: float) -> list[Alert]:
        """Flip firing alerts past their source's resolve_after_s with no new firing to expired,
        each exactly once; the caller logs what comes back."""
        expired: list[Alert] = []
        for e in self._by_key.values():
            if e["status"] == "firing" and now - e["last_firing"] > self._deadline(e):
                e["status"] = "expired"
                expired.append(e["alert"])
        return expired

    def clear(self) -> None:
        """Forget every alert (the harness reset does this between epochs)."""
        self._by_key.clear()

    def _deadline(self, e: dict) -> float:
        return self._resolve_after.get(e["alert"].source, DEFAULT_RESOLVE_AFTER_S)
