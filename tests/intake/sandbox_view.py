"""The demo shop's app view for the intake tests that run on the sandbox, and what the legacy fake ops lacks.

Intake no longer carries any one app's words: it knows an app through its app view. These tests are about intake's own
behaviour (what a file claims, how a claim is checked, one page per window), run on the sandbox file as the app. The
words people use for the shop's services ("web shop", "checkout", "the router") are the owner's own other names for
them, so here they are `aka` on the sandbox services, as a sandbox owner would write them (G14).
"""
from __future__ import annotations

import inspect

from clockbot.agent.appview import AppView
from clockbot.agent.opsclient import SourceDown
from clockbot.opsapi.agentview import profile_view

from ..agent.c_rig import sandbox_profile

SANDBOX_AKA = {
    "shop": ["web shop", "online shop", "webshop", "store front", "storefront", "checkout", "check-out", "checkouts",
             "shopping cart", "cart", "our site", "our website", "our web site", "our store", "the site", "the website",
             "the web site", "website", "the platform", "router", "traffic switch", "blue/green", "blue-green",
             "deploy ledger"],
    "payments": ["payments service", "payments api", "payments provider", "payments gateway", "payments system",
                 "payments processing", "card payments"],
}


def sandbox_view() -> AppView:
    d = profile_view(sandbox_profile())
    for sid, words in SANDBOX_AKA.items():
        d["services"][sid]["aka"] = list(words)
    return AppView(d)


async def legacy_readings(self, names, range_s: int = 0):
    """`ops.readings([names])` for the legacy fake ops, from the state its tests already set: the two client readings
    from `metrics`, every `<service>.up` from `probes`. A dead metrics source raises, as the real client would."""
    out = {}
    for n in names:
        value = None
        if n in ("client.success_ratio", "client.checkout_p95_s"):
            self._down("metrics")
            value = (await self.metric(n.replace(".", "_"), None)).get("value")
        elif n.endswith(".up") and n[:-3] in self.probes:
            self._down(f"probe:{n[:-3]}")
            value = 1.0 if self.probes[n[:-3]] else 0.0
        source = "promql" if n.startswith("client.") else "probe"
        out[n] = ({"name": n, "value": value, "state": "ok", "source": source, "trust": "TRUSTED", "why": None}
                  if isinstance(value, (int, float)) else
                  {"name": n, "value": None, "state": "not_checked", "source": "probe", "trust": "TRUSTED",
                   "why": "no answer"})
    return out


def shop_ops_class():
    """The legacy fake ops whose `services()` also says which member the shop's router resolves to."""
    from ..agent.fakeops import FakeOps

    class _ShopOps(FakeOps):
        async def services(self):
            body = await super().services()
            body["services"].append({"service": "shop", "state": {}, "probe": None, "resolved": f"shop-{self.active}"})
            return body
    return _ShopOps


def takes_view_third(collect) -> bool:
    return list(inspect.signature(collect).parameters)[2] == "view"


ShopOps = shop_ops_class()

__all__ = ["sandbox_view", "legacy_readings", "takes_view_third", "ShopOps", "SourceDown"]
