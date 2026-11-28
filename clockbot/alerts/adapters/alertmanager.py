"""The Alertmanager webhook adapter: a v4 body, bearer-authenticated (contract section 10).

Pure: no network, no clock, no env, no file reads. A refused body yields no alerts, and the
refusal names why from the closed list in section 10.
"""
from __future__ import annotations

import hmac
import json
from datetime import datetime, timezone
from typing import Mapping

from ..record import Alert, make_id
from . import Parsed

MAX_BODY_BYTES = 256 * 1024
MAX_DEPTH = 32


def _header(headers: Mapping[str, str], name: str) -> str:
    """Header names are case-insensitive on the wire; callers may hand a plain dict."""
    for k, v in headers.items():
        if k.lower() == name.lower():
            return v
    return ""


def _authorized(headers: Mapping[str, str], secret: str) -> bool:
    if not secret:  # no secret configured: refuse everything, never accept unsigned
        return False
    return hmac.compare_digest(_header(headers, "Authorization").encode(),
                               f"Bearer {secret}".encode())


def _ts(value) -> float | None:
    """RFC 3339 -> unix seconds; None when absent or unparseable. A value with no timezone
    reads as UTC, never as this machine's timezone."""
    if not isinstance(value, str) or not value:
        return None
    try:
        t = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return t.replace(tzinfo=timezone.utc).timestamp() if t.tzinfo is None else t.timestamp()


def _depth(node) -> int:
    """Deepest nesting level, counted iteratively so a deep body can never blow the walk."""
    deepest, stack = 0, [(node, 1)]
    while stack:
        item, d = stack.pop()
        deepest = max(deepest, d)
        if isinstance(item, dict):
            stack.extend((v, d + 1) for v in item.values())
        elif isinstance(item, list):
            stack.extend((v, d + 1) for v in item)
    return deepest


def _refuse(refusal: str) -> Parsed:
    return Parsed([], refusal, None, None)


def parse(raw: bytes, headers: Mapping[str, str], source: dict, secret: str, now: float) -> Parsed:
    """Alertmanager webhook v4 -> one Alert per entry of `alerts`. `source` carries `id`,
    `service_label` (default `service`) and `services` (the declared service ids)."""
    if not _authorized(headers, secret):
        return _refuse("bad_signature")  # auth failed: a wrong, missing or empty bearer
    if len(raw) > MAX_BODY_BYTES:
        return _refuse("too_large")
    try:
        body = json.loads(raw)
    except RecursionError:
        return _refuse("too_large")
    except ValueError:
        return _refuse("not_json")
    if not isinstance(body, dict):
        return _refuse("not_json")
    if _depth(body) > MAX_DEPTH:
        return _refuse("too_large")

    services = set(source.get("services") or [])
    label_name = source.get("service_label") or "service"
    alerts: list[Alert] = []
    entries = body.get("alerts")
    if not isinstance(entries, list):  # absent or not a list: a misaimed sender, said out loud
        return _refuse("missing_field:alerts")
    for entry in entries:
        if not isinstance(entry, dict):
            return _refuse("missing_field:alerts")
        status = entry.get("status")
        if status not in ("firing", "resolved"):
            return _refuse(f"unknown_status:{status}")
        fingerprint = str(entry.get("fingerprint") or "")
        if not fingerprint:
            return _refuse("missing_field:fingerprint")
        labels = entry.get("labels")
        if not isinstance(labels, dict):
            return _refuse("missing_field:alertname")
        labels = {str(k): str(v) for k, v in labels.items()}
        if not labels.get("alertname", ""):
            return _refuse("missing_field:alertname")
        raw_end = entry.get("endsAt")
        if isinstance(raw_end, str) and raw_end.startswith("0001-01-01"):
            raw_end = None  # Go's zero time: Alertmanager's way of saying "no end"
        starts_at, ends_at = _ts(entry.get("startsAt")), _ts(raw_end)
        if starts_at is None:
            return _refuse("missing_field:startsAt")
        if raw_end is not None and ends_at is None:
            return _refuse("missing_field:endsAt")
        service = labels.get(label_name)
        annotations = entry.get("annotations")
        alerts.append(Alert(
            id=make_id(source["id"], fingerprint, starts_at), source=source["id"],
            name=labels["alertname"], status=status, severity=labels.get("severity", ""),
            fingerprint=fingerprint, service=service if service in services else None,
            starts_at=starts_at, ends_at=ends_at, labels=labels,
            annotations={str(k): str(v) for k, v in annotations.items()}
            if isinstance(annotations, dict) else {}))
    return Parsed(alerts, None, None, None)
