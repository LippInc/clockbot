"""The Grafana Alerting webhook adapter (p3-docs.md section 3): Grafana posts an
Alertmanager-shaped body (`alerts[]` with `status`, `labels`, `annotations`, `startsAt`,
`endsAt`, `fingerprint`; unresolved `endsAt` defaults to the same `0001-01-01T00:00:00Z`
zero time), so the body parser is Alertmanager's, reused whole.

Auth is the source's `auth`. `signature`: hex HMAC-SHA256 of the raw body in
`signature_header` (default `X-Grafana-Alerting-Signature`), or of `<timestamp>:<raw body>`
when `timestamp_header` is set — that header then holds unix seconds and the `max_skew_s`
window applies (default 300; missing or outside = `stale_timestamp`). The signature hex is
the replay key. `bearer`: the Alertmanager Authorization check, replay key none.
"""
from __future__ import annotations

import hmac
from typing import Mapping

from . import Parsed, alertmanager
from .alertmanager import MAX_BODY_BYTES, _authorized, _header, _refuse

DEFAULT_MAX_SKEW_S = 300  # the loader's grafana default (schema.Grafana.max_skew_s)
DEFAULT_SIGNATURE_HEADER = "X-Grafana-Alerting-Signature"


def auth(raw: bytes, headers: Mapping[str, str], source: dict, secret: str, now: float):
    """-> (refusal, replay_key), the same shape as generic.auth. A missing `auth` reads as
    `signature` (the kind's own auth); an unknown one refuses everything, never accepts
    unsigned."""
    kind = source.get("auth") or "signature"
    if kind == "bearer":
        return (None, None) if _authorized(headers, secret) else ("bad_signature", None)
    if kind != "signature":
        return "bad_signature", None
    if not secret:  # no secret configured: refuse everything, never accept unsigned
        return "bad_signature", None
    signed = raw  # "if no timestamp header is specified, the signature is calculated just
    ts_header = source.get("timestamp_header")  # from the request body" (Grafana docs)
    if ts_header:
        ts_value = _header(headers, ts_header)
        try:
            ts = int(ts_value)  # unix seconds, an integer string
        except (TypeError, ValueError):
            return "stale_timestamp", None  # missing or non-integer: an unreadable send time
        if abs(now - ts) > source.get("max_skew_s", DEFAULT_MAX_SKEW_S):
            return "stale_timestamp", None
        signed = f"{ts_value}:".encode() + raw  # HMAC(timestamp + ":" + body), as sent
    expected = hmac.new(secret.encode(), signed, "sha256").hexdigest()
    sent = _header(headers, source.get("signature_header") or DEFAULT_SIGNATURE_HEADER)
    if not sent or not hmac.compare_digest(sent.encode(), expected.encode()):
        return "bad_signature", None
    return None, expected


def parse(raw: bytes, headers: Mapping[str, str], source: dict, secret: str, now: float) -> Parsed:
    """Size, Grafana's auth, then the Alertmanager body parser whole. With signature auth the
    parser's own bearer check is satisfied by injecting the `Authorization` header the auth
    has just proven equivalent; the signature hex rides back as the replay key."""
    if len(raw) > MAX_BODY_BYTES:
        return _refuse("too_large")  # before any parsing: a giant body pays for no work
    refusal, replay_key = auth(raw, headers, source, secret, now)
    if refusal:
        return _refuse(refusal)
    wire = {**headers, "Authorization": f"Bearer {secret}"} if replay_key else headers
    parsed = alertmanager.parse(raw, wire, source, secret, now)
    return parsed._replace(replay_key=replay_key) if replay_key else parsed
