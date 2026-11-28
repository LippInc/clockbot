"""DriverLogTail and log_tail_for: the LogTail that reads docker and systemd services, and the one factory that picks file,
docker or systemd per service. Fake drivers for the honesty rules; the real drivers (on fakes) for the whole path."""
from __future__ import annotations

import json
import tempfile
from pathlib import Path

import httpx
import pytest

from clockbot.drivers import logshape
from clockbot.drivers.base import DriverError
from clockbot.drivers.docker import DockerDriver
from clockbot.drivers.systemd import SystemdDriver
from clockbot.profile import load
from clockbot.readings import log_count_value, log_text_value
from clockbot.readings.logs import DriverLogTail, FileLogTail, LogIncomplete, LogSourceMissing, RoutedLogTail, log_tail_for
from clockbot.readings.value import NOT_CHECKED

from ..drivers.fakes import JOURNAL_DENIED_REPLY, FakeClock, FakeRun

NOW = 1_800_000_000.0
SETUP = """\
version: 1
app: {name: notes}
services:
  web: {platform: {kind: docker, project: notes, service: web}, logs: docker}
  db: {platform: {kind: docker, project: notes, service: db}, logs: none}
  quiet: {platform: {kind: docker, project: notes, service: quiet}}
  job: {platform: {kind: systemd, unit: job.service}, logs: systemd}
  agent: {platform: {kind: systemd, unit: agent.service}, logs: "file:/var/log/agent.log"}
  mixed: {platform: {kind: docker, project: notes, service: mixed}, logs: systemd}
"""


@pytest.fixture(scope="module")
def profile():
    d = Path(tempfile.mkdtemp(prefix="driver-log-tail-"))
    (d / "clockbot.yaml").write_text(SETUP, encoding="utf-8")
    return load(d / "clockbot.yaml")


def stamp(at: float, text: str) -> str:
    from datetime import datetime, timezone
    return datetime.fromtimestamp(at, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ") + " " + text


class FakeDriver:
    def __init__(self, lines=(), cut=False, raises=None):
        self.lines, self.cut, self.raises = list(lines), cut, raises
        self.calls: list[tuple] = []

    async def logs_window(self, service, *, tail, max_lines, since=None, max_bytes=None):
        self.calls.append((service, tail, max_lines, since, max_bytes))
        if self.raises:
            raise self.raises
        return list(self.lines), self.cut


SVC = object()


def tail_of(driver) -> DriverLogTail:
    return DriverLogTail({"web": (driver, SVC)})


# ---- DriverLogTail ----------------------------------------------------------------------------------------------------
async def test_lines_asks_for_the_window_with_the_caps_and_returns_the_lines_in_it():
    drv = FakeDriver([stamp(NOW - 30, "a"), stamp(NOW - 10, "b")])
    got = await tail_of(drv).lines("web", NOW - 60)
    assert got == [stamp(NOW - 30, "a"), stamp(NOW - 10, "b")]
    assert drv.calls == [(SVC, 10_001, 10_000, NOW - 60, 1024 * 1024)]


async def test_a_line_older_than_the_window_is_not_counted_and_a_stampless_one_is_kept():
    drv = FakeDriver([stamp(NOW - 61.5, "too old"), stamp(NOW - 59.5, "inside"), "no stamp here"])
    assert await tail_of(drv).lines("web", NOW - 60) == [stamp(NOW - 59.5, "inside"), "no stamp here"]


async def test_a_cap_that_cut_inside_the_window_is_log_incomplete_not_a_short_list():
    with pytest.raises(LogIncomplete):
        await tail_of(FakeDriver([stamp(NOW - 5, "x")], cut=True)).lines("web", NOW - 60)


async def test_a_source_that_cannot_be_read_is_log_source_missing_never_zero_lines():
    for why in ("0 containers match", "journal_unreadable: this user cannot read", "docker GET x: status 403"):
        with pytest.raises(LogSourceMissing, match=why.split(":")[0].split(" ")[0]):
            await tail_of(FakeDriver(raises=DriverError(why))).lines("web", NOW - 60)


async def test_a_service_with_no_source_is_log_source_missing():
    with pytest.raises(LogSourceMissing):
        await tail_of(FakeDriver()).lines("nope", NOW - 60)


async def test_an_error_that_is_not_a_driver_error_is_not_turned_into_lines():
    with pytest.raises(RuntimeError):
        await tail_of(FakeDriver(raises=RuntimeError("bug"))).lines("web", NOW - 60)


def test_the_caps_are_the_ones_the_file_tail_has():
    assert DriverLogTail.MAX_LINES == FileLogTail.MAX_LINES == logshape.WINDOW_MAX_LINES == 10_000
    assert DriverLogTail.MAX_BYTES == FileLogTail.READ_MAX_BYTES == logshape.WINDOW_MAX_BYTES == 1024 * 1024


# ---- the factory ------------------------------------------------------------------------------------------------------
def test_the_factory_picks_file_docker_or_systemd_per_service(profile):
    docker, systemd = FakeDriver(), FakeDriver()
    tail = log_tail_for(profile, {"docker": docker, "systemd": systemd})
    assert isinstance(tail, RoutedLogTail)
    assert tail.kinds == {"web": "docker", "job": "systemd", "agent": "file"}
    assert set(tail.driver_tail.sources) == {"web", "job"}
    assert tail.driver_tail.sources["web"][0] is docker and tail.driver_tail.sources["job"][0] is systemd
    assert tail.file_tail.paths == {"agent": "/var/log/agent.log"}


async def test_none_unset_a_platform_mismatch_and_a_missing_driver_are_log_source_missing_with_a_reason(profile):
    tail = log_tail_for(profile, {"docker": FakeDriver()})
    for sid, word in (("db", "no log source"), ("quiet", "no log source"), ("mixed", "platform is docker"),
                      ("job", "no systemd driver"), ("ghost", "no log source")):
        with pytest.raises(LogSourceMissing, match=word):
            await tail.lines(sid, NOW - 60)


async def test_the_routed_tail_sends_each_service_to_its_own_source(profile):
    docker, systemd = FakeDriver([stamp(NOW - 5, "from docker")]), FakeDriver([stamp(NOW - 5, "from journal")])
    tail = log_tail_for(profile, {"docker": docker, "systemd": systemd})
    assert await tail.lines("web", NOW - 60) == [stamp(NOW - 5, "from docker")]
    assert await tail.alines("job", NOW - 60) == [stamp(NOW - 5, "from journal")]
    assert [c[0] for c in docker.calls] == [profile.services["web"]]
    with pytest.raises(LogSourceMissing):              # the file service is read as a file: this path does not exist here
        await tail.lines("agent", NOW - 60)


async def test_the_whole_path_with_the_real_drivers_on_fakes(profile):
    now = NOW

    def docker(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/containers/json":
            return httpx.Response(200, json=[{"Id": "ab", "Names": ["/notes-web-1"], "State": "running"}])
        if request.url.path == "/containers/notes-web-1/json":
            return httpx.Response(200, json={"State": {}, "Config": {"Labels": {"com.docker.compose.project": "notes",
                                                                                  "com.docker.compose.service": "web"}}})
        assert request.url.path == "/containers/notes-web-1/logs" and request.url.params["since"] == str(int(now - 60))
        def fr(t, b): return bytes([t, 0, 0, 0]) + len(b).to_bytes(4, "big") + b
        body = (fr(1, (stamp(now - 50, "ok") + "\n").encode()) + fr(2, (stamp(now - 40, "ERROR upstream down") + "\n").encode())
                + fr(2, (stamp(now - 30, "ERROR again") + "\n").encode()))
        return httpx.Response(200, content=body)

    us = int((now - 20) * 1_000_000)
    run = FakeRun((lambda a: a[0].endswith("journalctl"),
                   (0, json.dumps({"__REALTIME_TIMESTAMP": str(us), "MESSAGE": "ERROR disk"}) + "\n", "")))
    drivers = {"docker": DockerDriver("http://dockguard:2375", httpx.AsyncClient(transport=httpx.MockTransport(docker))),
               "systemd": SystemdDriver(run=run, clock=FakeClock())}
    tail = log_tail_for(profile, drivers)
    web = await tail.lines("web", now - 60)
    assert log_count_value("web_errors", "ERROR", web, now).value == 2
    assert log_text_value("web_text", "ERROR", web, now).value == [stamp(now - 40, "ERROR upstream down"), stamp(now - 30, "ERROR again")]
    job = await tail.lines("job", now - 60)
    assert log_count_value("job_errors", "ERROR", job, now).value == 1
    assert run.calls[0][0][-1] == f"--since=@{int(now - 60)}"


async def test_a_journal_nobody_may_read_reads_not_checked_never_zero_errors(profile):
    run = FakeRun((lambda a: a[0].endswith("journalctl"), JOURNAL_DENIED_REPLY))
    tail = log_tail_for(profile, {"systemd": SystemdDriver(run=run, clock=FakeClock())})
    with pytest.raises(LogSourceMissing, match="journal_unreadable"):
        await tail.lines("job", NOW - 60)


# ---- how ReadingsSource uses it ---------------------------------------------------------------------------------------
async def test_the_source_turns_every_raise_into_a_not_checked_value(profile):
    from clockbot.readings.source import ReadingsSource
    reading = type("R", (), {"kind": "log_count", "service": "web", "log_count": "ERROR", "log_text": None})()
    for exc in (LogSourceMissing("gone"), LogIncomplete("cut"), DriverError("x")):
        src = ReadingsSource.__new__(ReadingsSource)
        src.log_tail = RoutedLogTail({"web": "docker"}, {}, FileLogTail({}), tail_of(FakeDriver(raises=exc)))
        src.log_tail.driver_tail.sources["web"] = (FakeDriver(raises=exc), SVC)
        src._log_locks = {}
        v = await src._log_value("r1", reading, NOW)
        assert v.state == NOT_CHECKED and v.value is None, exc
