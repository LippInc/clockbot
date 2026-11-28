"""The Checkly webhook adapter (p3-docs.md section 2): the generic field map with Checkly's
template variables built in, so the body is the owner's own payload template (ours:
`docs/alerts/checkly-template.json`); single paths may be overridden per source.

`x-checkly-signature` is hex HMAC-SHA256 of the raw body only — the timestamp is NOT signed.
`x-checkly-timestamp` reads as unix seconds, unix milliseconds (a number above 10^11) or ISO
8601; when it reads, a send further than `max_skew_s` (default 900, above Checkly's ~310 s
retry span) from `now` refuses `stale_timestamp`. The docs do not state the header's format,
so when it is missing or unreadable there is no time check: the signature is the auth.
"""
from __future__ import annotations

import hmac
from typing import Mapping

from . import Parsed, generic
from .alertmanager import MAX_BODY_BYTES, _header, _refuse, _ts

SIGNATURE_HEADER = "x-checkly-signature"
TIMESTAMP_HEADER = "x-checkly-timestamp"
MS_THRESHOLD = 10 ** 11  # a number above this is unix milliseconds, not seconds
DEFAULT_MAX_SKEW_S = 900  # the loader's checkly default (schema.Checkly.max_skew_s)

# ALERT_TYPE values (Checkly docs); the template variables our field map reads.
FIELDS = {
    "name": "check_name",
    "fingerprint": "check_id",
    "status": "alert_type",
    "service": "group",  # GROUP_NAME: "the name of the group, if the check belongs to one"
    "starts_at": "started_at",
    "summary": "title",
}
STATUS_VALUES = {
    "firing_values": ["ALERT_FAILURE", "ALERT_DEGRADED", "ALERT_SSL"],
    "resolved_values": ["ALERT_RECOVERY", "ALERT_DEGRADED_RECOVERY"],
}


def header_seconds(value: str) -> float | None:
    """x-checkly-timestamp -> unix seconds, or None when it reads as none of the formats."""
    try:
        n = int(value.strip())
    except ValueError:
        n = None
    if n is not None:
        return n / 1000 if n > MS_THRESHOLD else float(n)
    return _ts(value.strip())  # ISO 8601, alertmanager's parser (no timezone: UTC)


def _merged(source: dict) -> dict:
    """The built-in map and status values, with single paths overridden by the source's own
    `fields`; an explicit auth or status list on the source wins over the built-in."""
    src = dict(source)
    src.setdefault("auth", "bearer")  # the x-checkly-signature above is this kind's real auth
    src["fields"] = {**FIELDS, **(source.get("fields") or {})}
    for key, values in STATUS_VALUES.items():
        src.setdefault(key, values)
    return src


def parse(raw: bytes, headers: Mapping[str, str], source: dict, secret: str, now: float) -> Parsed:
    """Size, the body-only signature, the optional timestamp window, then the generic rules
    whole (their second size/auth pass just re-reads a small body, as in uptime_kuma)."""
    if len(raw) > MAX_BODY_BYTES:
        return _refuse("too_large")  # before any parsing: a giant body pays for no work
    if not secret:  # no secret configured: refuse everything, never accept unsigned
        return _refuse("bad_signature")
    expected = hmac.new(secret.encode(), raw, "sha256").hexdigest()
    sent = _header(headers, SIGNATURE_HEADER)
    if not sent or not hmac.compare_digest(sent.encode(), expected.encode()):
        return _refuse("bad_signature")
    replay_key = expected
    ts_value = _header(headers, TIMESTAMP_HEADER)
    ts = header_seconds(ts_value) if ts_value else None
    if ts is not None and abs(now - ts) > source.get("max_skew_s", DEFAULT_MAX_SKEW_S):
        return _refuse("stale_timestamp")
    wire = {**headers, "Authorization": f"Bearer {secret}"}  # satisfy generic's own auth pass
    parsed = generic.parse(raw, wire, _merged(source), secret, now)
    return parsed._replace(replay_key=replay_key) if replay_key else parsed
