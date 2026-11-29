"""The setup test alert (`python tools/setup.py check --test-alert <service>`): one alert, marked so no gate reads it as real.

The owner sends it on a healthy app to see Clockbot's whole alert path work once before trusting it: the ops API keeps it
through the one door (`AlertIntake.accept`: its `alert` log line, the book, the agent is told), the agent opens an
incident for it, reads the app, decides with the rules table, writes a real report and sends one page. It never runs a
fix and never asks for one.

The mark is the alert's `source`, `TEST_SOURCE`. A setup file cannot declare it (a source id is `ID_RE`: a letter, then
letters, digits, `_` or `-`; this one holds a dot), and no adapter can produce it (an adapter's alerts carry the id of the
declared source they came in on), so nothing a sender posts can carry the mark, and the mark cannot be taken off an alert
the route made. Every reader of the mark goes through `is_test`:

- the runbook gate (`clockbot/opsapi/registry.py`, `Registry.gate`): a test alert releases nothing, firing or resolved, and
  the gate's detail names it, so `runbook_allows` stays NOT_MET however the app looks;
- the agent (`clockbot/agent/incident.py`): a test alert opens its own incident, never joins another, and a real alert never
  joins a test incident; the test incident decides once with the rules table, read-only (no op, no approval request, no
  model call), and closes with one `fyi` page whose title starts with `TEST`.

The route resolves the alert itself after `RESOLVE_AFTER_S`, so the book and the dashboard do not show it firing for long.
"""
from __future__ import annotations

from typing import Any

from .record import Alert

TEST_SOURCE = "clockbot.setup-test"   # holds a dot: never a legal source id in a setup file (schema ID_RE)
TEST_NAME = "ClockbotTestAlert"
TEST_SEVERITY = "info"
RESOLVE_AFTER_S = 120.0
SUMMARY = ("a test alert sent by `python tools/setup.py check --test-alert`; it is not a real alert and can never "
           "release a fix")


def make(service: str, now: float) -> Alert:
    """The firing test alert for one declared service. Its fingerprint carries the second it was sent, so each test is a
    new incident."""
    fp = f"setup-test-{service}-{int(now)}"
    return Alert(id=f"{TEST_SOURCE}:{fp}@{now:.3f}", source=TEST_SOURCE, name=TEST_NAME, status="firing",
                 severity=TEST_SEVERITY, fingerprint=fp, service=service, starts_at=float(now), ends_at=None,
                 labels={"service": service}, annotations={"summary": SUMMARY})


def resolved(alert: Alert, now: float) -> Alert:
    """The same test alert, resolved at `now`."""
    return Alert(id=alert.id, source=alert.source, name=alert.name, status="resolved", severity=alert.severity,
                 fingerprint=alert.fingerprint, service=alert.service, starts_at=alert.starts_at, ends_at=float(now),
                 labels=dict(alert.labels), annotations=dict(alert.annotations))


def is_test(alert: Any) -> bool:
    """True for the setup test alert: an `Alert` record, or the agent's view of one (a dict with `source`)."""
    if isinstance(alert, Alert):
        return alert.source == TEST_SOURCE
    if isinstance(alert, dict):
        return alert.get("source") == TEST_SOURCE
    return False
