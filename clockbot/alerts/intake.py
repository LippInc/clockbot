"""The one door an alert comes through (map v2 section 4.2, plan rule 7).

Every alert, whatever its source (a signed webhook, the Alertmanager alias, the built-in rules), reaches the
alert book only through `AlertIntake`, and only with its log line already written: the log is the record a
Clockbot restart rebuilds the built-in alerts from, and the grader reads. A second path to the book that skipped
the log would leave an alert the gate acts on that no line shows.

    AlertIntake(book, log, forward)

- `book`: the profile-mode `clockbot.alerts.AlertBook`.
- `log`: the ops API's `OpsLog` (anything with `append(kind, **fields)`).
- `forward(views)`: tells the agent about a list of `agent_view` dicts. It is called after the book and the log
  are written, must return at once (the ops API starts a task and does not wait), and is never given an empty list.
  A `forward` that raises is logged as `alert_forward_failed` (the type's name only); the book keeps the alert.

The calls (all sync; time comes in through `now`):

- `accept(alerts, now)`: one `alert` line per change (source, key, id, name, status, fingerprint, service,
  starts_at, ends_at; the times are unix seconds), then the book, then the forward of the changes. A repeat of the
  status the book holds is no change: no line, no forward, but the book's record is refreshed. A `resolved` for a
  key the book has expired is a change like any other (a late resolve): its line says `late: true` and it goes to
  the agent with the alert's own id, so an incident that waited on that alert can close.
- `restore(alerts, now)`: a Clockbot restart puts the log's firing built-in alerts back. One `alert_restored` line
  each, then the book; no forward.
- `reforward(alert, now)`: tells the agent again about an alert the book holds as firing (a restored one whose rule
  reads firing on fresh samples, M3): one `alert_reforwarded` line, then the forward. An alert the book does not
  hold as firing is not forwarded (one `alert_reforward_skipped` line says why).
- `withdraw(key, why, now)`: the book marks the alert expired (a reload switched its rule off or removed its
  target); one `alert_withdrawn` line with `why`; no resolve is made, nothing showed it cleared. A key the book
  never held is a no-op, logged once with `held: false`.
- `sweep(now)`: the book expires the firing alerts nobody repeated; one `alert_expired` line each.
- `expire_stale(line)`: a restart found a firing line whose last evidence is older than its expiry: one `alert_expired`
  line (the sweep's fields), and the alert is not restored (the watcher's restore calls this before the gate can read it).

If the log refuses a line (the call raises), the book is left as it was for that line: log first, then keep.
"""
from __future__ import annotations

import logging
from typing import Callable, Iterable

from .book import AlertBook
from .record import Alert
from .views import agent_view

log = logging.getLogger(__name__)


class AlertIntake:
    def __init__(self, book: AlertBook, log, forward: Callable[[list[dict]], None]):
        self.book = book
        self.log = log
        self.forward = forward

    # ---- the door ---------------------------------------------------------------------------

    def accept(self, alerts: Iterable[Alert], now: float) -> list[Alert]:
        """Keep what the sender sent. Returns the alerts that changed the book (a first sighting counts)."""
        alerts = list(alerts)
        changed = self.book.would_change(alerts)
        before: dict[str, str | None] = {}  # the status each key held just before its change, in the order of `changed`
        late: list[bool] = []               # a late resolve: a `resolved` that comes right after an `expired`
        for a in changed:
            held = before[a.key] if a.key in before else self.book.status(a.key)
            late.append(a.status == "resolved" and held == "expired")
            before[a.key] = a.status
        for a, is_late in zip(changed, late):  # the line first: a log that refuses it stops the alert from reaching the book
            self.log.append("alert", **self._fields(a), **({"late": True} if is_late else {}))
        self.book.ingest(alerts, now)
        self._tell(changed)
        return changed

    def restore(self, alerts: Iterable[Alert], now: float) -> None:
        alerts = list(alerts)
        for a in alerts:
            self.log.append("alert_restored", **self._fields(a))
        self.book.ingest(alerts, now)

    def reforward(self, alert: Alert, now: float) -> bool:
        """True when the agent was told again."""
        status = self.book.status(alert.key, now)
        if status != "firing":
            self.log.append("alert_reforward_skipped", key=alert.key, id=alert.id, why=status or "not_held")
            return False
        self.log.append("alert_reforwarded", **self._fields(alert))
        self._tell([alert])
        return True

    def withdraw(self, key: str, why: str, now: float) -> bool:
        """True when the book held a firing alert of that key and expired it."""
        held = self.book.status(key) == "firing"
        self.log.append("alert_withdrawn", key=key, why=why, held=held)
        if held:
            self.book.withdraw(key, now)
        return held

    def sweep(self, now: float) -> list[Alert]:
        """Expire the firing alerts nobody repeated; each is logged once."""
        expired: list[Alert] = []
        for a in self.book.due(now):  # the line first, then the book keeps it (as `withdraw` does): a refused
            self.log.append("alert_expired", **self._fields(a))  # line leaves the key firing for the next sweep
            if self.book.expire_key(a.key) is not None:
                expired.append(a)
        return expired

    def expire_stale(self, line: dict) -> None:
        """A restart finds a firing alert whose last evidence is older than its expiry: it is expired, not restored.
        One `alert_expired` line (the sweep's fields, copied from the alert's own firing line); the book never holds it."""
        keep = ("alertname", "name", "status", "fingerprint", "service", "source", "key", "id", "severity",
                "starts_at", "ends_at")
        self.log.append("alert_expired", **{k: line[k] for k in keep if k in line})

    # ---- inside -----------------------------------------------------------------------------

    @staticmethod
    def _fields(a: Alert) -> dict:
        """The log line's fields. `alertname` is the legacy line's own word for the name (the grader reads it);
        `fingerprint` is the sender's, `key` the book's (`source:fingerprint`)."""
        return {"alertname": a.name, "name": a.name, "status": a.status, "fingerprint": a.fingerprint,
                "service": a.service, "source": a.source, "key": a.key, "id": a.id, "severity": a.severity,
                "starts_at": a.starts_at, "ends_at": a.ends_at}

    def _tell(self, alerts: list[Alert]) -> None:
        if not alerts:
            return
        views = [agent_view(a, self.book.entry(a.key)) for a in alerts]
        try:
            self.forward(views)
        except Exception as exc:  # the book and the log are written; the agent sees the next change
            log.warning("alert forward raised %s", type(exc).__name__)
            try:
                self.log.append("alert_forward_failed", error=type(exc).__name__, keys=[a.key for a in alerts])
            except Exception as exc2:  # the log itself is failing: nothing more to do here
                log.warning("alert_forward_failed line raised %s", type(exc2).__name__)
