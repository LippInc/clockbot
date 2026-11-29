"""The reload seam the owner uses (`POST /v1/reload`, `reload_profile`) reaches the log routing too.

The real ops API, the real watcher and a real `ReadingsSource` on the launcher's tail (`log_tail_for`), a fake docker
driver that answers `logs_window`. A reload that adds or removes a service's `logs:` is read back through the source the
app now holds (`app.state.readings`), which is the one the poll and every template read from.
"""
from __future__ import annotations

import time

import pytest

from clockbot.readings import ReadingsSource, log_tail_for
from clockbot.readings.logs import LogSourceMissing

from . import test_watch_wiring as wiring
from .test_watch_wiring import T0, Rig, WorldDrv, doc, rig  # noqa: F401  (the `rig` fixture)

LINE = "2027-01-15T07:59:30.000000Z boom"


class LogDrv(WorldDrv):
    """The wiring tests' platform driver, and the one `logs_window` the docker log tail asks."""

    def __init__(self):
        super().__init__()
        self.asked: list[str] = []

    async def logs_window(self, service, *, tail, max_lines, since=None, max_bytes=None):
        self.asked.append(service.platform.service)
        return [LINE], False


class RoutedSource(ReadingsSource):
    """What the launchers build: the source's log tail is `log_tail_for(profile, drivers)`."""

    def __init__(self, profile, drivers, http, *, log_tail=None, **kw):
        super().__init__(profile, drivers, http, log_tail=log_tail_for(profile, drivers, clock=kw.get("clock", time.time)), **kw)


@pytest.fixture
def routed(rig, monkeypatch):  # noqa: F811
    monkeypatch.setattr(wiring, "WorldDrv", LogDrv)
    return lambda text, **kw: rig(text, source_cls=RoutedSource, **kw)


LOGS = {"web": ', logs: docker'}
NO_LOGS = {"web": ', logs: "none"'}


async def test_a_reload_through_the_ops_api_that_adds_logs_docker_reads_through_the_driver(routed):
    r = routed(doc(svc_extra=NO_LOGS))
    since = T0 - 60
    with pytest.raises(LogSourceMissing):
        await r.app.state.readings.log_tail.lines("web", since)
    resp = await r.reload(doc(svc_extra=LOGS))
    assert resp.status_code == 200 and "watch_failed" not in resp.json(), resp.text
    assert await r.app.state.readings.log_tail.lines("web", since) == [LINE]
    assert r.drv.asked == ["web"]


async def test_a_reload_through_the_ops_api_that_removes_logs_docker_stops_reading_through_the_driver(routed):
    r = routed(doc(svc_extra=LOGS))
    since = T0 - 60
    assert await r.app.state.readings.log_tail.lines("web", since) == [LINE]
    resp = await r.reload(doc(svc_extra=NO_LOGS))
    assert resp.status_code == 200 and "watch_failed" not in resp.json(), resp.text
    with pytest.raises(LogSourceMissing, match="web has no log source"):
        await r.app.state.readings.log_tail.lines("web", since)
    assert r.drv.asked == ["web"], "the driver was asked once, before the reload"
