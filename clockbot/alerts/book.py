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

    def would_change(self, alerts: Iterable[Alert]) -> list[Alert]:
        """The alerts `ingest` would count as changes, without changing anything: the intake writes each
        change's log line before the book keeps it (the one door, plan rule 7). It follows `ingest`'s own
        order, so two alerts of one key in one batch are judged one after the other."""
        after: dict[str, str] = {}
        changed: list[Alert] = []
        for a in alerts:
            held = after.get(a.key)
            if held is None and a.key in self._by_key:
                held = self._by_key[a.key]["status"]
            if held != a.status:
                changed.append(a)
            after[a.key] = a.status
        return changed

    def ingest(self, alerts: Iterable[Alert], now: float) -> list[Alert]:
        """Keep what the sender sent; return the alerts whose status changed (a first sighting
        counts). A repeated status refreshes the record but is not a change. Every sighting sets
        `last_seen`; `first_seen` is the first sighting of the key and survives a change of status."""
        changed: list[Alert] = []
        for a in alerts:
            prev = self._by_key.get(a.key)
            if prev is not None and prev["status"] == a.status:
                prev["alert"] = a
                prev["last_seen"] = now
                if a.status == "firing":
                    prev["last_firing"] = now  # a fresh firing resets its expiry deadline
                else:
                    prev["resolved_at"] = now
                    prev["resolved_seen"] = now
                continue
            self._by_key[a.key] = {"alert": a, "status": a.status,
                                   "last_firing": now if a.status == "firing" else None,
                                   "resolved_at": now if a.status == "resolved" else None,
                                   "first_seen": prev["first_seen"] if prev is not None else now,
                                   "last_seen": now,
                                   "resolved_seen": now if a.status == "resolved" else None}
            changed.append(a)
        return changed

    def status(self, key: str, now: float | None = None) -> str | None:
        """`firing`, `resolved` or `expired` for a key the book holds, else None. With `now`, a firing alert
        past its source's resolve_after_s reads `expired` before `expire()` has swept it (as `firing()` does)."""
        e = self._by_key.get(key)
        if e is None:
            return None
        if now is not None and e["status"] == "firing" and now - e["last_firing"] > self._deadline(e):
            return "expired"
        return e["status"]

    def entry(self, key: str) -> dict | None:
        """A copy of the record the book keeps for a key (`alert`, `status`, `first_seen`, `last_seen`,
        `resolved_seen`, `last_firing`, `resolved_at`), or None. Changing the copy changes nothing."""
        e = self._by_key.get(key)
        return dict(e) if e is not None else None

    def withdraw(self, key: str, now: float) -> Alert | None:
        """Mark a firing alert expired at once (a reload switched its rule off, or its target left the file):
        it leaves `firing()` and allows nothing from this moment, and `expire()` will not count it again. No
        resolve is made: nothing showed it cleared. Returns the alert, or None when the book holds no firing
        record of that key (a resolved or expired one, or none: nothing to do)."""
        e = self._by_key.get(key)
        if e is None or e["status"] != "firing":
            return None
        e["status"] = "expired"
        e["withdrawn_at"] = now
        return e["alert"]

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

    def due(self, now: float) -> list[Alert]:
        """The firing alerts `expire(now)` would flip, without changing anything: the intake writes each one's
        `alert_expired` line before it has the book expire that key (log first, then keep)."""
        return [e["alert"] for e in self._by_key.values()
                if e["status"] == "firing" and now - e["last_firing"] > self._deadline(e)]

    def expire_key(self, key: str) -> Alert | None:
        """Flip one firing alert to expired; returns it, or None when the book holds no firing record of that key."""
        e = self._by_key.get(key)
        if e is None or e["status"] != "firing":
            return None
        e["status"] = "expired"
        return e["alert"]

    def clear(self) -> None:
        """Forget every alert (the harness reset does this between epochs)."""
        self._by_key.clear()

    def _deadline(self, e: dict) -> float:
        return self._resolve_after.get(e["alert"].source, DEFAULT_RESOLVE_AFTER_S)
