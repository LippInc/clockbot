"""The Uptime Kuma adapter: the generic adapter with Kuma's webhook field map built in
(p3-docs.md section 4, UPTIME-KUMA-FACTS). Kuma posts `{"heartbeat": ..., "monitor": ...,
"msg": ...}` with the default JSON content type. The owner puts `{"Authorization":
"Bearer <token>"}` into the notifier's Additional Headers JSON (webhookAdditionalHeaders)."""
from __future__ import annotations

import json
from typing import Mapping

from . import Parsed, generic

# heartbeat.status: 0 = DOWN, 1 = UP, 2 = PENDING, 3 = MAINTENANCE (src/util.ts)
FIELDS = {
    "name": "monitor.name",
    "fingerprint": "monitor.id",
    "status": "heartbeat.status",
    "service": "monitor.name",  # counts only when the monitor is named after a declared service
    "starts_at": "heartbeat.time",
    "summary": "msg",
}
STATUS_VALUES = {"firing_values": ["0"], "resolved_values": ["1"], "ignored_values": ["2", "3"]}


def _merged(source: dict) -> dict:
    """The built-in map and status values, with single paths overridden by the source's own
    `fields`; an explicit auth or status list on the source wins over the built-in."""
    src = dict(source)
    src.setdefault("auth", "bearer")
    src["fields"] = {**FIELDS, **(source.get("fields") or {})}
    for key, values in STATUS_VALUES.items():
        src.setdefault(key, values)
    return src


def _is_test_body(raw: bytes) -> bool:
    """The test button (server.js testNotification) sends the same body with `heartbeat` and
    `monitor` left at their null defaults. A body without the keys is not Kuma-shaped: it
    skips this and fails loudly on the fields instead."""
    try:
        body = json.loads(raw)
    except (ValueError, RecursionError):  # generic.parse then refuses it by name
        return False
    return (isinstance(body, dict) and "heartbeat" in body and "monitor" in body
            and body["heartbeat"] is None and body["monitor"] is None)


def parse(raw: bytes, headers: Mapping[str, str], source: dict, secret: str,
          now: float) -> Parsed:
    """Size and auth here (generic's order), answer the test button, then delegate the body to
    the generic rules. The second size/auth/JSON pass inside generic.parse is the price of one
    shared implementation; it just re-reads a small body."""
    src = _merged(source)
    if len(raw) > generic.MAX_BODY_BYTES:
        return Parsed([], "too_large", None, None)
    refusal, replay_key = generic.auth(raw, headers, src, secret, now)
    if refusal:
        return Parsed([], refusal, None, None)
    if _is_test_body(raw):
        return Parsed([], None, replay_key, {"ok": True, "test": True})
    return generic.parse(raw, headers, src, secret, now)
