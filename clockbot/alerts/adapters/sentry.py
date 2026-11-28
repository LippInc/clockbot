"""The Sentry integration-platform webhook adapter (p3-docs.md section 1).

`Sentry-Hook-Signature` is hex HMAC-SHA256 over the exact raw body bytes ("compute the digest
over the raw body as received" — a re-serialised JSON never matches); its hex is the replay
key. `Sentry-Hook-Resource` picks the payload shape: `event_alert` is one firing alert
(Sentry never resolves it, so it expires after the source's resolve_after_s), `metric_alert`
maps `action` critical/warning to firing with that severity and `resolved` to resolved; any
other resource (the install handshake, `issue`, `comment`, ...) is accepted with no alert and
answered `{"ignored": <resource>}` — the handshake must not fail.

Refusals name the leaf of the path they lack (`missing_field:issue_id` for
`data.event.issue_id`), the same style the two named refusals in the spec use. Sentry wants a
reply within 1 second; nothing here delays one.
"""
from __future__ import annotations

import hmac
import json
from typing import Mapping

from ..record import Alert, make_id
from . import Parsed
from .alertmanager import MAX_BODY_BYTES, MAX_DEPTH, _depth, _header, _refuse
from .generic import _lookup, _text

SIGNATURE_HEADER = "Sentry-Hook-Signature"
RESOURCE_HEADER = "Sentry-Hook-Resource"
ALERT_RESOURCES = ("event_alert", "metric_alert")


def _missing(value) -> bool:
    """Absent, null or "": none of them names anything (the generic adapter's rule)."""
    return value is None or (isinstance(value, str) and not value)


def _service_from_tags(body, label_name: str, services: set) -> str | None:
    """The event tag whose key is `label_name` (`data.event.tags` is [key, value] pairs);
    None when the tag is absent or the value is not a declared service id (page only)."""
    tags = _lookup(body, "data.event.tags")
    if not isinstance(tags, list):
        return None
    for pair in tags:
        if isinstance(pair, list) and len(pair) == 2 and _text(pair[0]) == label_name:
            value = _text(pair[1])
            return value if value in services else None
    return None


def _event_alert(body, source: dict, now: float):
    """One firing alert from an issue-alert webhook -> ([Alert], None) | ([], refusal)."""
    services = set(source.get("services") or [])
    name = _lookup(body, "data.triggered_rule")
    if _missing(name):
        return [], "missing_field:triggered_rule"
    issue_id = _lookup(body, "data.event.issue_id")
    if _missing(issue_id):
        return [], "missing_field:issue_id"
    level = _lookup(body, "data.event.level")
    title = _lookup(body, "data.event.title")
    fingerprint = f"issue:{_text(issue_id)}"
    alert = Alert(
        id=make_id(source["id"], fingerprint, now), source=source["id"],
        name=_text(name), status="firing",  # action "will always be triggered" (Sentry docs)
        severity=_text(level) if level is not None else "", fingerprint=fingerprint,
        service=_service_from_tags(body, source.get("service_label") or "service", services),
        starts_at=now,  # the payload carries no timestamp: now is the codebase's fallback
        ends_at=None, labels={},
        annotations={"summary": _text(title)} if title is not None else {})
    return [alert], None


def _metric_alert(body, source: dict, now: float):
    """One alert from a metric-alert webhook -> ([Alert], None) | ([], refusal)."""
    services = set(source.get("services") or [])
    raw_action = body.get("action")
    action = _text(raw_action) if raw_action is not None else ""  # null reads as absent
    if action in ("critical", "warning"):
        status, severity = "firing", action
    elif action == "resolved":
        status, severity = "resolved", ""  # resolved is the status itself, not a severity
    else:
        return [], f"unknown_status:{action}"
    name = _lookup(body, "data.metric_alert.alert_rule.name")
    if _missing(name):
        return [], "missing_field:name"
    rule_id = _lookup(body, "data.metric_alert.alert_rule.id")
    if _missing(rule_id):
        return [], "missing_field:id"
    fingerprint = f"metric:{_text(rule_id)}"
    service = None  # the FIRST project, when it is a declared service id; else page only
    projects = _lookup(body, "data.metric_alert.alert_rule.projects")
    if isinstance(projects, list) and projects:
        first = _text(projects[0])  # never search the list for one that fits
        service = first if first in services else None
    summary = _lookup(body, "data.description_title")
    alert = Alert(
        id=make_id(source["id"], fingerprint, now), source=source["id"],
        name=_text(name), status=status, severity=severity, fingerprint=fingerprint,
        service=service, starts_at=now, ends_at=None, labels={},
        annotations={"summary": _text(summary)} if summary is not None else {})
    return [alert], None


def parse(raw: bytes, headers: Mapping[str, str], source: dict, secret: str, now: float) -> Parsed:
    """Check order: size, signature, resource header, JSON, then the resource's own fields."""
    if len(raw) > MAX_BODY_BYTES:
        return _refuse("too_large")  # before any parsing: a giant body pays for no work
    if not secret:  # no secret configured: refuse everything, never accept unsigned
        return _refuse("bad_signature")
    expected = hmac.new(secret.encode(), raw, "sha256").hexdigest()
    sent = _header(headers, SIGNATURE_HEADER)
    if not sent or not hmac.compare_digest(sent.encode(), expected.encode()):
        return _refuse("bad_signature")
    resource = _header(headers, RESOURCE_HEADER)
    if not resource:
        return _refuse(f"missing_field:{RESOURCE_HEADER}")
    try:
        body = json.loads(raw)
    except RecursionError:
        return _refuse("too_large")
    except ValueError:
        body = None
    if body is not None and _depth(body) > MAX_DEPTH:
        return _refuse("too_large")  # every adapter, every resource: deeper than 32 is too large
    if resource not in ALERT_RESOURCES:
        # signed but not an alert payload: accepted with no alert, answered by name
        return Parsed([], None, expected, {"ignored": resource})
    if body is None:
        return _refuse("not_json")
    if not isinstance(body, dict):
        return _refuse("not_json")
    if _depth(body) > MAX_DEPTH:
        return _refuse("too_large")
    alerts, refusal = (_event_alert if resource == "event_alert" else _metric_alert)(body,
                                                                                     source, now)
    if refusal:
        return _refuse(refusal)
    return Parsed(alerts, None, expected, None)
