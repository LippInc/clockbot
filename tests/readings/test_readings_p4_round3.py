"""Round 3 (the p4 round 2 re-review, `build/returns/p4-opus-review.md` "Round 2").

R2-H1: a compress_logs `folder` map (contract z11) declares one disk per target and never makes the
readings source raise. R2-L2..L4, L6: the pools per kind, the pinned deadlines, the in-flight key,
a spent deadline closing its coroutine.

Tests 5 and 6 of the review's list need the loader with round 10 (folders stored in normal form);
they skip on a tree that does not have it and run on the merge.
"""
from __future__ import annotations

import asyncio
import shutil
import threading
import time
import warnings
from collections import namedtuple
from pathlib import Path
from types import SimpleNamespace

import pytest

from clockbot.readings import NOT_CHECKED, OK, ReadingsSource, declared_disk_paths, runtime_readings
from clockbot.readings import host as host_mod
from clockbot.readings import logs as logs_mod
from clockbot.readings import runtime as runtime_mod

DU = namedtuple("DU", ["total", "used", "free"])


def map_action(folder, targets=("web", "db")):
    """A compress_logs action as the loader stores it: `folder` is a path or a target map, and
    `folder_for(target)` answers the stored value (None for a target the map does not name)."""
    def folder_for(t):
        return folder.get(t) if isinstance(folder, dict) else folder
    return SimpleNamespace(verb="compress_logs", targets=list(targets), folder=folder,
                           folder_for=folder_for, when=[])


def fake_profile(*actions):
    return SimpleNamespace(
        services={}, readings={}, impact=[], prometheus=None,
        actions={f"a{i}": a for i, a in enumerate(actions)},
        alerts=SimpleNamespace(sources=[]))


class FakeClock:
    now = 1000.0

    def __call__(self):
        return self.now


# ---- R2-H1: tests 1-4 of the review ------------------------------------------------------------

class TestFolderMap:
    def test_a_compress_logs_folder_map_declares_one_disk_per_target(self):
        """Known-bad: the raw `folder` dict appended (TypeError: unhashable type: 'dict')."""
        p = fake_profile(map_action({"web": "/var/log/w", "db": "/var/log/d"}))
        assert declared_disk_paths(p) == ["/var/log/w", "/var/log/d"]

    async def test_the_source_builds_and_reads_both_folders_of_a_map(self, monkeypatch):
        """Known-bad: the source cannot be built, so every reading is dead."""
        monkeypatch.setattr(shutil, "disk_usage", lambda p: DU(100, 30, 70))
        p = fake_profile(map_action({"web": "/var/log/w", "db": "/var/log/d"}))
        src = ReadingsSource(p, {}, None, clock=FakeClock())
        await src.poll_once()
        for name in ("disk./var/log/w.used_ratio", "disk./var/log/d.used_ratio"):
            v = src.read(name)
            assert v.state == OK and v.value == pytest.approx(0.3), v

    def test_a_target_with_no_entry_in_the_map_adds_no_disk(self):
        p = fake_profile(map_action({"web": "/var/log/w"}))
        assert declared_disk_paths(p) == ["/var/log/w"]
        assert declared_disk_paths(fake_profile(map_action({}))) == []

    def test_the_disk_reading_is_named_from_the_stored_folder(self):
        """Known-bad: a host-side `rstrip("/")` or any other re-normalizing (the loader stores
        the form; host.py asks for exactly that)."""
        a = map_action({"web": "/var/log/w/", "db": "/data//d"})
        paths = declared_disk_paths(fake_profile(a))
        assert paths == [a.folder_for("web"), a.folder_for("db")] == ["/var/log/w/", "/data//d"]

    def test_a_single_folder_for_several_targets_is_one_disk(self):
        assert declared_disk_paths(fake_profile(map_action("/var/log/app"))) == ["/var/log/app"]

    def test_a_schema_without_folder_for_still_reads_a_plain_string_folder(self):
        """The p5-5b base schema: `folder: str`, no `folder_for`."""
        a = SimpleNamespace(verb="compress_logs", targets=["web"], folder="/var/log/app", when=[])
        assert declared_disk_paths(fake_profile(a)) == ["/var/log/app"]

    def test_a_kit_disk_and_a_map_folder_on_the_same_path_is_read_from_the_kit_only(self):
        p = fake_profile(map_action({"web": "/data"}))
        p.alerts = SimpleNamespace(sources=[SimpleNamespace(
            kind="builtin", disks=[{"path": "/data", "from": "kit"}])])
        assert declared_disk_paths(p) == []

    def test_other_verbs_never_declare_a_folder(self):
        a = map_action({"web": "/x"})
        a.verb = "restart"
        assert declared_disk_paths(fake_profile(a)) == []


# ---- R2-H1 tests 5 and 6: the real loader (round 10) ------------------------------------------

SANDBOX = Path(__file__).resolve().parents[1] / "profile" / "fixtures" / "sandbox" / "clockbot.yaml"


def stores_normal_form() -> bool:
    from clockbot.profile.schema import Action
    return hasattr(Action, "folder_for")


@pytest.mark.skipif(not SANDBOX.exists() or not stores_normal_form(),
                    reason="needs the loader with the sandbox fixture and `folder_for` (the merge)")
class TestWithTheLoader:
    def test_the_sandbox_fixture_builds_a_readings_source(self):
        from clockbot.profile import load
        profile = load(SANDBOX)
        src = ReadingsSource(profile, {}, None, clock=FakeClock())
        assert "/var/log/shop/blue" in src.disk_paths and "/var/log/shop/green" in src.disk_paths

    async def test_a_folder_with_a_trailing_slash_reads_under_the_normal_form_name(self, tmp_path, monkeypatch):
        from clockbot.profile import load
        from tests.readings.test_readings_unit import base_yaml, profile_from
        monkeypatch.setattr(shutil, "disk_usage", lambda p: DU(100, 30, 70))
        profile = profile_from(tmp_path, base_yaml(
            tmp_path, "\nactions:\n  tidy: {verb: compress_logs, targets: [web],"
                      " folder: '/var/log/app/', ratio: 0.8}\n"))
        stored = profile.actions["tidy"].folder_for("web")
        if stored != "/var/log/app":
            pytest.skip("the loader does not store folders in normal form yet (round 10)")
        src = ReadingsSource(profile, {}, None, clock=FakeClock())
        await src.poll_once()
        assert src.read("disk./var/log/app.used_ratio").state == OK
        assert src.disk_paths == ["/var/log/app"]


# ---- R2-L2: one pool per kind of blocking call ------------------------------------------------

class TestPools:
    async def test_hung_sync_drivers_do_not_block_a_disk_stat_or_a_log_read(self, monkeypatch, tmp_path):
        """Known-bad: one pool for every kind (eight dead drivers blind the other readings)."""
        release = threading.Event()
        monkeypatch.setattr(runtime_mod, "STATE_TIMEOUT_S", 0.2)

        class Hung:
            def state(self, service):
                release.wait(30)
                return {}

        monkeypatch.setattr(shutil, "disk_usage", lambda p: DU(100, 10, 90))
        try:
            await asyncio.gather(*(runtime_readings(f"s{i}", Hung(), 1000.0)
                                   for i in range(runtime_mod.POOL_WORKERS + 4)))
            v = await host_mod.disk_reading_async("/data", 1000.0, timeout_s=1.0)
            assert v.state == OK, v
            path = tmp_path / "w.log"
            path.write_text("", encoding="utf-8")
            tail = logs_mod.FileLogTail({"web": str(path)}, clock=FakeClock())
            with pytest.raises(logs_mod.LogIncomplete):  # the first call only starts the tail: it ran
                await tail.alines("web", 940.0)
        finally:
            release.set()

    async def test_every_source_may_have_a_thread_so_the_pool_is_not_the_limit(self):
        """One call in flight per source is the cap; the pool holds at least 64 sources."""
        assert runtime_mod.POOL_WORKERS >= 64


# ---- R2-L3: the deadlines are pinned ----------------------------------------------------------

def test_the_log_read_and_disk_deadlines_are_2_seconds():
    """Known-bad: either constant at 30 s (a hung mount held a poll for 30 s)."""
    assert logs_mod.LOG_READ_TIMEOUT_S == 2.0
    assert host_mod.DISK_TIMEOUT_S == 2.0


async def test_an_unpatched_hung_disk_stat_reads_timeout_within_2_5_s(monkeypatch):
    release = threading.Event()
    monkeypatch.setattr(shutil, "disk_usage", lambda p: release.wait(30))
    try:
        t0 = time.monotonic()
        v = await host_mod.disk_reading_async("/hung", 1000.0)
        took = time.monotonic() - t0
    finally:
        release.set()
    assert v.why == "timeout" and took < 2.5


# ---- R2-L4: the in-flight slot is per service -------------------------------------------------

async def test_one_sync_driver_for_two_services_polled_together_reads_both_ok():
    """`drivers` holds one driver object per platform kind and services poll at once. Known-bad:
    the slot keyed by the driver alone (every service after the first reads `busy`)."""
    class Slow:
        def state(self, service):
            time.sleep(0.3)
            return {"running": True}

    driver = Slow()
    a, b = await asyncio.gather(runtime_readings("web", driver, 1000.0),
                                runtime_readings("db", driver, 1000.0))
    assert a[0].state == OK and b[0].state == OK, (a[0], b[0])


# ---- R2-L6: an abandoned coroutine is closed ------------------------------------------------

async def test_a_coroutine_that_comes_back_after_the_deadline_is_closed_not_dropped(monkeypatch):
    """A sync `state()` that returns a coroutine just after the deadline: nobody awaits it any
    more. Known-bad: it is dropped (RuntimeWarning: coroutine ... was never awaited, in the log)."""
    monkeypatch.setattr(runtime_mod, "STATE_TIMEOUT_S", 0.1)

    async def late():
        return {"running": True}

    class ReturnsLate:
        def state(self, service):
            time.sleep(0.25)
            return late()

    import gc
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        values = await runtime_readings("web", ReturnsLate(), 1000.0)
        assert all(v.state == NOT_CHECKED and v.why == "timeout" for v in values)
        await settle(lambda: not runtime_mod._in_flight)
        gc.collect()
    assert not [w for w in caught if "never awaited" in str(w.message)], [str(w.message) for w in caught]


async def settle(predicate, timeout_s: float = 5.0):
    t0 = time.monotonic()
    while not predicate():
        assert time.monotonic() - t0 < timeout_s, "condition never held"
        await asyncio.sleep(0.02)
