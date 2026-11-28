"""Alert intake: the record every adapter produces, the book that keeps it, replay protection.

Contract sections 4 and 10. The adapters themselves live in `clockbot.alerts.adapters`.
"""
from .book import AlertBook
from .record import Alert
from .replay import ReplayGuard

__all__ = ["Alert", "AlertBook", "ReplayGuard"]
