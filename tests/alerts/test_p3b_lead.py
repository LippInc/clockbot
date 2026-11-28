"""Lead review tests for part 3 packet b (found in review, not in the builder's or the blind set)."""
from __future__ import annotations

from clockbot.alerts.adapters import ADAPTERS

KUMA = ADAPTERS["uptime_kuma"]
SECRET = "kuma-webhook-secret"
NOW = 1_000_000.0
SOURCE = {"id": "kuma", "kind": "uptime_kuma", "secret_env": "KUMA_TOKEN", "services": ["web"]}
BEARER = {"Authorization": f"Bearer {SECRET}"}


def test_kuma_refuses_a_deeply_nested_body_instead_of_raising():
    """The test-button check reads the JSON before generic.parse does; a nesting deep enough
    to hit Python's recursion limit must come back as a refusal, never an exception."""
    raw = b"[" * 100_000 + b"]" * 100_000  # under the size cap, far past any depth cap
    out = KUMA.parse(raw, BEARER, SOURCE, SECRET, NOW)
    assert out[0] == [] and out[1] == "too_large"
