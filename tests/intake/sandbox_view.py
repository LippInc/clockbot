"""The demo shop as the app, for the intake tests that run on the sandbox.

Intake knows an app only through its app view. These tests are about intake's own behaviour (what a file claims, how a
claim is checked, one page per window), run on the sandbox file as the app: its view is what `profile_view` makes of
`sandbox/clockbot.yaml`, including the owner's own other names for the shop (`aka`, G14), and its ops API stand-in is
lane A's `ProfileOps` serving that view.
"""
from __future__ import annotations

from clockbot.agent.appview import AppView
from clockbot.opsapi.agentview import profile_view

from ..agent.c_rig import sandbox_profile
from ..agent.fakeops import ProfileOps, ViewClock


def sandbox_dict() -> dict:
    return profile_view(sandbox_profile())


def sandbox_view() -> AppView:
    return AppView(sandbox_dict())


def sandbox_ops(clock=None, red: bool = False, cls=ProfileOps) -> ProfileOps:
    """The ops API stand-in serving the sandbox file: the client readings holding (or `red`: customers hurt), every
    service up, the shop served by its green member."""
    ops = cls(sandbox_dict(), clock or ViewClock(), healthy=False)
    ops.set(**{"client.success_ratio": 0.41 if red else 0.998, "client.checkout_p95_s": 0.2, "shop-green.up": 1,
               "shop-blue.up": 1, "payments.up": 1, "shop.log_volume_ratio": 0.4, "shop.memory_used_ratio": 0.3})
    ops.resolved["shop"] = "shop-green"
    return ops
