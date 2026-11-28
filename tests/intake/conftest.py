"""Intake's tests run the sandbox as the app: its app view (with the owner's other names for its services), and, until
the agent's own fake ops and collector speak the app view (lane A), two small adapters. Each adapter steps aside
by itself once the thing it stands in for exists."""
import pytest

from clockbot.intake import service as svcmod

from ..agent.fakeops import FakeOps
from .sandbox_view import legacy_readings, sandbox_view, takes_view_third


@pytest.fixture(autouse=True)
def sandbox_is_the_app(monkeypatch):
    # the intake service takes the sandbox view unless a test (or the manager) gives another
    real = svcmod.IntakeService.__init__

    def init(self, manager, *a, **kw):
        if kw.get("view") is None and getattr(manager, "view", None) is None:
            kw["view"] = sandbox_view()
        real(self, manager, *a, **kw)
    monkeypatch.setattr(svcmod.IntakeService, "__init__", init)
    if not hasattr(FakeOps, "readings"):
        monkeypatch.setattr(FakeOps, "readings", legacy_readings, raising=False)
        plain = FakeOps.services

        async def services(self):   # the shop's router also says which member it resolves to now
            body = await plain(self)
            body["services"].append({"service": "shop", "state": {}, "probe": None, "resolved": f"shop-{self.active}"})
            return body
        monkeypatch.setattr(FakeOps, "services", services)
    collect = svcmod.collect
    if not takes_view_third(collect):   # the collector still takes a runbook there: it gets None, as it always did here
        async def legacy_collect(ops, alert, view, now, *a, **kw):
            return await collect(ops, alert, None, now, *a, **kw)
        monkeypatch.setattr(svcmod, "collect", legacy_collect)
