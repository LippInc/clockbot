"""The generic JSON webhook adapter: any tool that can POST JSON can raise alerts (section 10).

The setup file's `fields` maps the sender's body onto the Alert with dotted paths, so a cron
job, a status page, a cloud monitor or a home-made script needs no Alertmanager. Auth is the
source's choice: a bearer token, or HMAC-SHA256 over `<timestamp>.<raw body>` with a send-time
window. The shared rules (size cap, depth cap, case-insensitive headers, ISO times) live once
in `adapters/alertmanager.py` and are reused from there.
"""
from __future__ import annotations

import hmac
import json
import math
from typing import Mapping

from ..record import Alert, make_id
from . import Parsed
from .alertmanager import MAX_BODY_BYTES, MAX_DEPTH, _depth, _header, _refuse, _ts

DEFAULT_MAX_SKEW_S = 300  # a signed send further from `now` than this is stale: replay protection


def _text(value) -> str:
    """A non-string value reads as its JSON text before any comparison: 0 -> "0",
    true -> "true", 1.5 -> "1.5". A sender that sends numbers is not refused for it."""
    return value if isinstance(value, str) else json.dumps(value)


def _lookup(node, path):
    """Follow a dotted path (`a.b.0.c`); a number segment indexes a list. None when any step
    is missing or mistyped: absent and null read the same everywhere this module decides."""
    if not isinstance(path, str) or not path:
        return None
    cur = node
    for seg in path.split("."):
        if isinstance(cur, dict):
            cur = cur.get(seg)
        elif isinstance(cur, list):
            try:
                i = int(seg)
            except ValueError:
                return None
            cur = cur[i] if 0 <= i < len(cur) else None
        else:
            return None
    return cur


def auth(raw: bytes, headers: Mapping[str, str], source: dict, secret: str, now: float):
    """-> (refusal, replay_key). No secret, no `auth` setting or an unknown one refuses
    everything (never accepts unsigned). Bearer keeps replay_key None; HMAC's replay_key is
    the signature hex, for the caller's ReplayGuard to refuse a second time."""
    if not secret:
        return "bad_signature", None
    kind = source.get("auth")
    if kind == "bearer":
        ok = hmac.compare_digest(_header(headers, "Authorization").encode(),
                                 f"Bearer {secret}".encode())
        return (None, None) if ok else ("bad_signature", None)
    if kind == "hmac":
        ts_value = _header(headers, "X-Clockbot-Timestamp")
        try:
            ts = int(ts_value)  # unix seconds, an integer string
        except (TypeError, ValueError):
            return "stale_timestamp", None  # missing or non-integer: an unreadable send time
        if abs(now - ts) > source.get("max_skew_s", DEFAULT_MAX_SKEW_S):
            return "stale_timestamp", None
        expected = hmac.new(secret.encode(), f"{ts_value}.".encode() + raw,
                            "sha256").hexdigest()  # the signed bytes are <timestamp>.<raw body>
        sent = _header(headers, "X-Clockbot-Signature")
        if not hmac.compare_digest(sent.encode(), f"sha256={expected}".encode()):
            return "bad_signature", None
        return None, expected
    return "bad_signature", None


def _starts_at(value, now: float) -> float:
    """ISO 8601 reads the way alertmanager reads startsAt (no timezone = UTC); a number is
    unix seconds; anything else falls back to `now`: a sender's time format must never block
    an alert — an unparsed time costs a wrong sort order, a refused body costs the outage."""
    if isinstance(value, bool):
        return now
    if isinstance(value, (int, float)):
        try:
            seconds = float(value)  # an int too big for a float raises OverflowError
        except OverflowError:
            return now
        return seconds if math.isfinite(seconds) else now  # 1e400 reads as inf, NaN as nan: no time at all
    if isinstance(value, str):
        parsed = _ts(value)
        if parsed is not None:
            return parsed
    return now


def _build(element, fields: dict, source: dict, services: set, now: float):
    """One element -> (Alert, None), (None, None) for an ignored status, or (None, refusal).
    A required field absent, null, or an empty string (which names nothing) refuses the whole
    body naming the first field it lacks. An absent or null status refuses missing_field:status;
    an empty or unknown status text goes through the value lists and refuses unknown_status
    naming the text."""
    values: dict[str, str] = {}
    for key in ("name", "status", "fingerprint"):
        value = _lookup(element, fields.get(key))
        if value is None:
            return None, f"missing_field:{key}"
        text = _text(value)
        if key != "status" and not text:  # "" names nothing (alertmanager refuses it the same way)
            return None, f"missing_field:{key}"
        values[key] = text
    if values["status"] in (source.get("firing_values") or []):
        status = "firing"
    elif values["status"] in (source.get("resolved_values") or []):
        status = "resolved"
    elif values["status"] in (source.get("ignored_values") or []):
        return None, None  # pending/maintenance: accepted, no alert; not an outage or a recovery
    else:
        return None, f"unknown_status:{values['status']}"
    raw_service = _lookup(element, fields.get("service"))
    service = _text(raw_service) if raw_service is not None else None
    if service is not None and service not in services:
        service = None  # not a declared service id: page only
    starts_at = _starts_at(_lookup(element, fields.get("starts_at")), now)
    severity = _lookup(element, fields.get("severity"))
    summary = _lookup(element, fields.get("summary"))
    return Alert(
        id=make_id(source["id"], values["fingerprint"], starts_at), source=source["id"],
        name=values["name"], status=status,
        severity=_text(severity) if severity is not None else "",
        fingerprint=values["fingerprint"], service=service, starts_at=starts_at,
        ends_at=None, labels={},
        annotations={"summary": _text(summary)} if summary is not None else {}), None


def parse(raw: bytes, headers: Mapping[str, str], source: dict, secret: str, now: float) -> Parsed:
    """Generic JSON webhook -> Alerts per `source["fields"]`. Check order: size, auth, JSON,
    fields. `source` carries `id`, `auth`, optional `max_skew_s`, the status value lists
    (`firing_values`, `resolved_values`, `ignored_values`), `services` (the declared service
    ids) and `fields` (dotted paths; `items` names a list to fan out over)."""
    if len(raw) > MAX_BODY_BYTES:
        return _refuse("too_large")  # before any parsing: a giant body pays for no work
    refusal, replay_key = auth(raw, headers, source, secret, now)
    if refusal:
        return _refuse(refusal)
    try:
        body = json.loads(raw)
    except RecursionError:
        return _refuse("too_large")
    except ValueError:
        return _refuse("not_json")
    if not isinstance(body, (dict, list)):
        return _refuse("not_json")
    if _depth(body) > MAX_DEPTH:
        return _refuse("too_large")

    fields = source.get("fields") or {}
    if isinstance(body, list):  # a list root: one alert per element
        elements = body
    elif fields.get("items"):
        elements = _lookup(body, fields["items"])
        if not isinstance(elements, list):  # a misaimed items path, said out loud
            return _refuse("missing_field:items")
    else:
        elements = [body]  # an object root without items: the body is the one alert

    services = set(source.get("services") or [])
    alerts: list[Alert] = []
    for element in elements:
        alert, refusal = _build(element, fields, source, services, now)
        if refusal:
            return _refuse(refusal)  # one bad element refuses the whole body
        if alert is not None:
            alerts.append(alert)
    return Parsed(alerts, None, replay_key, None)
