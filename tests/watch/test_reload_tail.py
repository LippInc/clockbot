"""A reload builds the log routing from the NEW setup file (the train 4 worker's finding).

Since train 4 the launchers hand the readings source a `RoutedLogTail` (`log_tail_for(profile, drivers)`): which service
reads which log, and the driver and container or unit it is read through, are all fixed from the file when the tail is
built. `Watcher.reload` used to keep the old tail (and `_same_inputs` saw no `paths` on it, so it called the inputs "the
same"), so a reload that changed a service's `logs:` kept reading the old routing. Each test reads lines through the
source the reload returns, never through the watcher's own bookkeeping.

Every check has a known-bad: the fix put back to the old code (or planted wrong) must make the same check fail; they are
listed in the build return.
"""
from __future__ import annotations

from types import SimpleNamespace

import httpx
import pytest

from clockbot.profile import load
from clockbot.readings import ReadingsSource
from clockbot.readings.logs import FileLogTail, LogSourceMissing, RoutedLogTail, log_tail_for
from clockbot.watch.watcher import Watcher

from ..readings.test_driver_log_tail import FakeDriver, stamp

T0 = 1_800_000_000.0


class Clock:
    def __init__(self, t: float = T0):
        self.t = t

    def __call__(self) -> float:
        return self.t


def setup_text(*, web_logs: str | None = "none", container: str = "web", kind: str = "docker", unit: str = "web.service",
               worker: bool = True, rules: str = "on", disks=()) -> str:
    """A setup file: `web` (docker or systemd, its `logs:` and container or unit as given) and a `worker`."""
    plat = (f"{{kind: docker, project: notes, service: {container}}}" if kind == "docker"
            else f"{{kind: systemd, unit: {unit}}}")
    logs = "" if web_logs is None else f", logs: {web_logs!r}".replace("'", '"')
    lines = ["version: 1", "app: {name: notes}", "services:", f"  web: {{platform: {plat}{logs}}}"]
    if worker:
        lines.append('  worker: {platform: {kind: docker, project: notes, service: worker}, logs: "none"}')
    disk_text = f", disks: [{', '.join(disks)}]" if disks else ""
    lines += ["alerts:", "  sources:", f"    - {{id: builtin, kind: builtin, rules: {rules}{disk_text}}}"]
    return "\n".join(lines) + "\n"


def write(tmp_path, text: str, name: str):
    p = tmp_path / name
    p.write_text(text, encoding="utf-8")
    return load(p)


class Rig:
    """A real `ReadingsSource` on the launcher's tail (`log_tail_for`) and a real `Watcher`, no event loop running."""

    def __init__(self, tmp_path, text: str, drivers=None, *, clock=None):
        self.tmp = tmp_path
        self.clock = clock or Clock()
        self.drivers = {} if drivers is None else drivers
        self.profile = write(tmp_path, text, "old.yaml")
        self.http = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200)))
        self.src = ReadingsSource(self.profile, self.drivers, self.http, clock=self.clock,
                                  log_tail=log_tail_for(self.profile, self.drivers, clock=self.clock))
        self.watcher = Watcher(self.profile, self.src, SimpleNamespace(), None, self.clock)

    def reload(self, text: str, name: str = "new.yaml") -> ReadingsSource:
        return self.watcher.reload(write(self.tmp, text, name), self.clock())


async def read_web(src, *, ago: float = 60.0):
    """The lines the source's tail gives for `web` over the last `ago` seconds."""
    return await src.log_tail.lines("web", src.clock() - ago)




# ---- a. a service with no `logs:` gets `logs: docker` ---------------------------------------------------------------
async def test_a_reload_that_adds_logs_docker_reads_through_the_driver(tmp_path):
    drv = FakeDriver([stamp(T0 - 5, "boom")])
    rig = Rig(tmp_path, setup_text(web_logs=None), {"docker": drv})
    with pytest.raises(LogSourceMissing):
        await read_web(rig.src)
    src = rig.reload(setup_text(web_logs="docker"))
    assert await read_web(src) == [stamp(T0 - 5, "boom")]
    assert [c[0].platform.service for c in drv.calls] == ["web"]
    assert rig.watcher.readings is src


# ---- b. `logs: docker` removed ---------------------------------------------------------------------------------------
async def test_a_reload_that_removes_logs_docker_raises_log_source_missing_and_says_why(tmp_path):
    drv = FakeDriver([stamp(T0 - 5, "boom")])
    rig = Rig(tmp_path, setup_text(web_logs="docker"), {"docker": drv})
    assert await read_web(rig.src) == [stamp(T0 - 5, "boom")]
    src = rig.reload(setup_text(web_logs="none"))
    before = len(drv.calls)
    with pytest.raises(LogSourceMissing, match=r"web has no log source \(logs: none\)"):
        await read_web(src)
    assert len(drv.calls) == before, "the driver is not asked once the file stopped saying docker"


async def test_a_reload_that_removes_the_service_raises_log_source_missing(tmp_path):
    drv = FakeDriver([stamp(T0 - 5, "boom")])
    rig = Rig(tmp_path, setup_text(web_logs="docker"), {"docker": drv})
    src = rig.reload(setup_text(web_logs="docker", worker=True).replace("  web:", "  other:", 1))
    with pytest.raises(LogSourceMissing):
        await read_web(src)


async def test_a_reload_that_moves_logs_from_docker_to_a_platform_that_is_not_docker_says_so(tmp_path):
    drv = FakeDriver([stamp(T0 - 5, "boom")])
    rig = Rig(tmp_path, setup_text(web_logs="docker"), {"docker": drv})
    src = rig.reload(setup_text(web_logs="docker", kind="systemd"))
    with pytest.raises(LogSourceMissing, match="platform is systemd"):
        await read_web(src)


# ---- c. a `file:` path edited ----------------------------------------------------------------------------------------
async def test_a_reload_that_edits_the_file_path_reads_lines_from_the_new_file(tmp_path):
    first, second = tmp_path / "first.log", tmp_path / "second.log"
    first.write_text("", encoding="utf-8")
    second.write_text("", encoding="utf-8")
    clock = Clock()
    rig = Rig(tmp_path, setup_text(web_logs=f"file:{first.as_posix()}"), clock=clock)
    with pytest.raises(Exception):      # the first call only starts watching (LogIncomplete)
        await read_web(rig.src)
    src = rig.reload(setup_text(web_logs=f"file:{second.as_posix()}"))
    with pytest.raises(Exception):      # the new file's tail starts watching afresh
        await read_web(src)
    clock.t += 30
    with open(first, "a", encoding="utf-8") as f:
        f.write("from the OLD file\n")
    with open(second, "a", encoding="utf-8") as f:
        f.write("from the NEW file\n")
    clock.t += 1
    assert await src.log_tail.lines("web", T0) == ["from the NEW file"]


# ---- d. the container or unit named differently, the same `logs:` kind -----------------------------------------------
async def test_a_reload_that_renames_the_container_asks_the_driver_for_the_new_name(tmp_path):
    drv = FakeDriver([stamp(T0 - 5, "boom")])
    rig = Rig(tmp_path, setup_text(web_logs="docker", container="web-old"), {"docker": drv})
    await read_web(rig.src)
    src = rig.reload(setup_text(web_logs="docker", container="web-new"))
    await read_web(src)
    assert [c[0].platform.service for c in drv.calls] == ["web-old", "web-new"]


async def test_a_reload_that_renames_the_systemd_unit_asks_the_driver_for_the_new_unit(tmp_path):
    drv = FakeDriver([stamp(T0 - 5, "boom")])
    rig = Rig(tmp_path, setup_text(web_logs="systemd", kind="systemd", unit="old.service"), {"systemd": drv})
    await read_web(rig.src)
    src = rig.reload(setup_text(web_logs="systemd", kind="systemd", unit="new.service"))
    await read_web(src)
    assert [c[0].platform.unit for c in drv.calls] == ["old.service", "new.service"]


# ---- e. a reload that changes nothing about logs keeps today's behaviour ---------------------------------------------
def test_a_reload_that_changes_only_a_rule_keeps_the_source_and_the_tail_and_its_state(tmp_path):
    drv = FakeDriver([])
    rig = Rig(tmp_path, setup_text(web_logs="docker"), {"docker": drv})
    tail, rings = rig.src.log_tail, rig.src.rings
    src = rig.reload(setup_text(web_logs="docker", rules="{MemoryHigh: {above: 0.8}}"))
    assert src is rig.src and src.rings is rings
    assert src.log_tail is tail, "nothing about the logs changed: the tail (and each file's warm-up in it) stays"
    assert src.profile is rig.watcher.profile


def test_a_reload_that_changes_a_disk_but_not_the_logs_rebuilds_the_source_with_the_same_tail_and_the_history(tmp_path):
    rig = Rig(tmp_path, setup_text(web_logs="docker"), {"docker": FakeDriver([])})
    old, tail, rings, ticks = rig.src, rig.src.log_tail, rig.src.rings, rig.src.ticks
    src = rig.reload(setup_text(web_logs="docker", disks=("/data",)))
    assert src is not old and rig.watcher.readings is src
    assert src.log_tail is tail and src.rings is rings and src.ticks is ticks


def test_a_reload_that_changes_logs_and_a_disk_builds_a_new_source_on_the_new_routing(tmp_path):
    drv = FakeDriver([stamp(T0 - 5, "boom")])
    rig = Rig(tmp_path, setup_text(web_logs=None), {"docker": drv})
    old, rings = rig.src, rig.src.rings
    src = rig.reload(setup_text(web_logs="docker", disks=("/data",)))
    assert src is not old and src.rings is rings
    assert isinstance(src.log_tail, RoutedLogTail) and src.log_tail.kinds == {"web": "docker"}


def test_a_plain_file_tail_still_behaves_as_before(tmp_path):
    """A source on a `FileLogTail` (no routing): same paths keeps the source, a new path rebuilds it."""
    clock = Clock()
    profile = write(tmp_path, setup_text(web_logs="file:/var/log/a.log"), "old.yaml")
    http = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200)))
    src = ReadingsSource(profile, {}, http, clock=clock, log_tail=FileLogTail.from_profile(profile, clock=clock))
    w = Watcher(profile, src, SimpleNamespace(), None, clock)
    assert w.reload(write(tmp_path, setup_text(web_logs="file:/var/log/a.log", rules="{MemoryHigh: {above: 0.8}}"),
                          "same.yaml"), T0) is src
    moved = w.reload(write(tmp_path, setup_text(web_logs="file:/var/log/b.log"), "moved.yaml"), T0)
    assert moved is not src and isinstance(moved.log_tail, FileLogTail) and moved.log_tail.paths == {"web": "/var/log/b.log"}


def test_a_tail_a_test_injected_that_is_neither_is_kept_through_a_reload(tmp_path):
    class Injected:
        def lines(self, service, since):
            return ["injected"]

    profile = write(tmp_path, setup_text(web_logs="docker"), "old.yaml")
    http = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200)))
    tail = Injected()
    src = ReadingsSource(profile, {}, http, log_tail=tail)
    w = Watcher(profile, src, SimpleNamespace(), None, lambda: T0)
    assert w.reload(write(tmp_path, setup_text(web_logs="none", rules="{MemoryHigh: {above: 0.8}}"), "n1.yaml"), T0).log_tail is tail
    rebuilt = w.reload(write(tmp_path, setup_text(web_logs="none", disks=("/data",)), "n2.yaml"), T0)
    assert rebuilt is not src and rebuilt.log_tail is tail


# ---- the launchers' drivers map is the one the source holds -----------------------------------------------------------
async def test_the_reload_uses_the_drivers_the_source_was_built_with(tmp_path):
    """No driver map is passed to `reload`: the new tail takes the source's own, the one the launcher gave both."""
    drv = FakeDriver([stamp(T0 - 5, "boom")])
    rig = Rig(tmp_path, setup_text(web_logs=None), {"docker": drv})
    src = rig.reload(setup_text(web_logs="docker"))
    assert src.drivers is rig.drivers and await read_web(src) == [stamp(T0 - 5, "boom")]


# ---- a reload that also rebuilds the source (a disk changed) takes the new routing into the new source -------------------
async def test_a_reload_that_removes_logs_docker_and_adds_a_disk_reads_nothing_through_the_driver(tmp_path):
    drv = FakeDriver([stamp(T0 - 5, "boom")])
    rig = Rig(tmp_path, setup_text(web_logs="docker", container="web-old"), {"docker": drv})
    src = rig.reload(setup_text(web_logs="none", container="web-old", disks=("/data",)))
    assert src is not rig.src
    with pytest.raises(LogSourceMissing):
        await read_web(src)
    assert drv.calls == []


async def test_a_reload_that_renames_the_container_and_adds_a_disk_asks_for_the_new_name(tmp_path):
    drv = FakeDriver([stamp(T0 - 5, "boom")])
    rig = Rig(tmp_path, setup_text(web_logs="docker", container="web-old"), {"docker": drv})
    src = rig.reload(setup_text(web_logs="docker", container="web-new", disks=("/data",)))
    assert src is not rig.src
    await read_web(src)
    assert [c[0].platform.service for c in drv.calls] == ["web-new"]
