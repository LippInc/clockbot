"""Intake's tests run the sandbox as the app: an intake service built without a view (and on a manager that has
none) gets the sandbox file's app view."""
import pytest

from clockbot.intake import service as svcmod

from .sandbox_view import sandbox_view


@pytest.fixture(autouse=True)
def sandbox_is_the_app(monkeypatch):
    real = svcmod.IntakeService.__init__

    def init(self, manager, *a, **kw):
        if kw.get("view") is None and getattr(manager, "view", None) is None:
            kw["view"] = sandbox_view()
        real(self, manager, *a, **kw)
    monkeypatch.setattr(svcmod.IntakeService, "__init__", init)
