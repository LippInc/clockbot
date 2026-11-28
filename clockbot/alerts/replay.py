"""Replay protection for signed alert bodies (contract section 10)."""
from __future__ import annotations


class ReplayGuard:
    """`seen(key, now)` answers: was this key already accepted inside the window? The caller
    refuses a key already seen (a replayed body); keys older than the window are dropped."""

    def __init__(self, window_s: float):
        self.window_s = window_s
        self._first: dict[str, float] = {}

    def seen(self, key: str, now: float) -> bool:
        for k, t in list(self._first.items()):
            if now - t > self.window_s:
                del self._first[k]
        first = self._first.get(key)
        if first is not None and now - first <= self.window_s:
            return True
        self._first[key] = now
        return False
