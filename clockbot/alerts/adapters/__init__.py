"""Alert source adapters (contract section 10). Each module exposes one `parse` function."""
from __future__ import annotations

from typing import NamedTuple


class Parsed(NamedTuple):
    """One parse() result. `alerts` is empty when the body was refused. `replay_key` is set for
    signed bodies (the caller refuses a key its ReplayGuard has seen); alertmanager's bearer is
    not a signature, so it is None there. `reply` is a JSON body to answer with (usually none)."""
    alerts: list
    refusal: str | None
    replay_key: str | None
    reply: dict | None


from . import alertmanager, checkly, generic, grafana, sentry, uptime_kuma  # noqa: E402  (after Parsed: the module imports it from this namespace)

ADAPTERS = {"alertmanager": alertmanager, "checkly": checkly, "generic": generic,
            "grafana": grafana, "sentry": sentry, "uptime_kuma": uptime_kuma}
