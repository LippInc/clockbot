"""p4 readings fix re-review, round 2 (`build/returns/p4-opus-review.md`, "Fix round re-review").

N1 hung sync drivers must not starve host-name lookups; N3 the 1 MiB read-skip path; N4 the sync
driver deadline; N5 the log-tail race and a line cut mid-write; N6 a clock step back over the log
tail; N7 log file I/O off the event loop; L1 the 64 KB health read cap; L5 a slow sync `state()`
that returns an awaitable; L9 the Prometheus body cap.

Each test's docstring names the known-bad it must fail on.
"""
from __future__ import annotations

import asyncio
import os
import threading
import time

import httpx
import pytest

from clockbot.readings import (
    NOT_CHECKED, OK, FileLogTail, PromqlQueries, probe_health, runtime_readings,
)
from clockbot.readings import logs as logs_mod
from clockbot.readings import probe as probe_mod
from clockbot.readings import runtime as runtime_mod
from clockbot.readings.logs import LogIncomplete


class FakeClock:
    def __init__(self, now: float = 1000.0):
        self.now = now

    def __call__(self) -> float:
        return self.now


async def local_server():
    """A real loopback HTTP server that answers 200 at once."""
    async def handle(reader, writer):
        try:
            await reader.read(65536)
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok")
            await writer.drain()
        except OSError:
            pass
        finally:
            writer.close()
    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    return server, server.sockets[0].getsockname()[1]


class HungDriver:
    """A sync driver whose `state()` blocks on an event the test sets when it is done."""
    def __init__(self, release: threading.Event, sleep_s: float = 30.0):
        self.release = release
        self.sleep_s = sleep_s
        self.calls = 0

    def state(self, service):
        self.calls += 1
        self.release.wait(self.sleep_s)
        return {"running": True}


async def settle(predicate, timeout_s: float = 5.0):
    """Wait (on the loop) until `predicate()` is true."""
    t0 = time.monotonic()
    while not predicate():
        assert time.monotonic() - t0 < timeout_s, "condition never held"
        await asyncio.sleep(0.02)


# ---- N1: hung sync drivers and the shared executor -------------------------------------------

class TestHungSyncDrivers:
    async def test_a_health_probe_to_a_name_still_reads_up_after_many_hung_drivers(self, monkeypatch):
        """40 sync drivers hang (more than the default executor has workers). Host-name lookups
        for the health probes share that executor in the old code and queue behind them: every
        healthy service read `up 0` TRUSTED. Known-bad: `asyncio.to_thread` for the driver call."""
        release = threading.Event()
        monkeypatch.setattr(runtime_mod, "STATE_TIMEOUT_S", 0.2)
        before = threading.active_count()
        server, port = await local_server()
        http = httpx.AsyncClient()
        try:
            drivers = [HungDriver(release) for _ in range(40)]
            for _round in range(2):  # a poll after a poll, as in the field
                batches = await asyncio.gather(
                    *(runtime_readings(f"svc{i}", d, 1000.0) for i, d in enumerate(drivers)))
                assert all(v.state == NOT_CHECKED for batch in batches for v in batch)
            up, latency, _tls = await probe_health(f"http://localhost:{port}/h", http, 1000.0,
                                                   "w.up", "w.latency_s", timeout_s=2.0)
            grown = threading.active_count() - before
        finally:
            release.set()
            await http.aclose()
            server.close()
        assert up.value == 1 and latency.state == OK, (up, latency)
        assert grown <= 40 + 2, f"{grown} threads grew for 40 hung drivers (one per source, no more)"

    async def test_one_call_in_flight_per_source_and_the_rest_read_busy(self, monkeypatch):
        """Known-bad: a new thread for every poll of a source whose last call is still running."""
        release = threading.Event()
        monkeypatch.setattr(runtime_mod, "STATE_TIMEOUT_S", 0.1)
        driver = HungDriver(release)
        try:
            first = await runtime_readings("web", driver, 1000.0)
            assert all(v.why == "timeout" for v in first)
            for _ in range(3):
                again = await runtime_readings("web", driver, 1010.0)
                assert all(v.state == NOT_CHECKED and v.why == "busy" for v in again), again
            assert driver.calls == 1, "a busy source starts no new thread"
        finally:
            release.set()
        await settle(lambda: not runtime_mod._in_flight)
        monkeypatch.setattr(runtime_mod, "STATE_TIMEOUT_S", 2.0)
        done = await runtime_readings("web", driver, 1020.0)
        assert driver.calls == 2 and done[0].state == OK, "once the call returned, the source is asked again"

    async def test_two_sources_do_not_block_each_other(self, monkeypatch):
        release = threading.Event()
        monkeypatch.setattr(runtime_mod, "STATE_TIMEOUT_S", 0.2)

        class Quick:
            def state(self, service):
                return {"running": True}

        try:
            hung, quick = await asyncio.gather(runtime_readings("a", HungDriver(release), 1000.0),
                                               runtime_readings("b", Quick(), 1000.0))
        finally:
            release.set()
        assert hung[0].why == "timeout" and quick[0].state == OK


# ---- N4 and L5: the sync driver's deadline ---------------------------------------------------

class TestSyncDriverDeadline:
    async def test_hung_sync_driver_reads_timeout_within_the_deadline(self, monkeypatch):
        """Known-bad: the sync call awaited with no `wait_for` (a hung driver stalls the poll)."""
        release = threading.Event()
        monkeypatch.setattr(runtime_mod, "STATE_TIMEOUT_S", 0.3)
        try:
            t0 = time.monotonic()
            values = await runtime_readings("web", HungDriver(release), 1000.0)
            took = time.monotonic() - t0
        finally:
            release.set()
        assert took < 1.0, f"a hung sync driver held the poll for {took:.2f}s"
        assert all(v.state == NOT_CHECKED and v.why == "timeout" for v in values)

    async def test_slow_sync_state_then_a_hung_awaitable_gets_one_deadline_not_two(self, monkeypatch):
        """Known-bad: each half gets its own full deadline (here 2 x 1.0 s)."""
        monkeypatch.setattr(runtime_mod, "STATE_TIMEOUT_S", 1.0)

        async def hung():
            await asyncio.sleep(30)

        class SlowThenHung:
            def state(self, service):
                time.sleep(0.6)
                return hung()

        t0 = time.monotonic()
        values = await runtime_readings("web", SlowThenHung(), 1000.0)
        took = time.monotonic() - t0
        assert all(v.why == "timeout" for v in values)
        assert took < 1.3, f"the sync part and the awaitable got {took:.2f}s, one deadline is 1.0 s"


# ---- N3, N5, N6: the file log tail -----------------------------------------------------------

def started_tail(tmp_path, text="", clock=None):
    path = tmp_path / "web.log"
    path.write_text(text, encoding="utf-8")
    clock = clock or FakeClock(1000.0)
    tail = FileLogTail({"web": str(path)}, clock=clock)
    with pytest.raises(LogIncomplete):
        tail.lines("web", 940.0)        # the first call starts the tail
    return tail, path, clock


class TestFileLogTailRounds:
    def test_a_burst_over_the_1_mib_read_cap_reads_incomplete(self, tmp_path):
        """6,000 ERROR lines of 210 bytes (1.26 MB) land between two calls: the read skips the
        oldest bytes, so a count would be a guess. Known-bad: the skip is not recorded."""
        tail, path, clock = started_tail(tmp_path)
        clock.now = 1061.0
        assert tail.lines("web", 1001.0) == []
        with open(path, "a", encoding="utf-8") as f:
            f.write("".join(f"ERROR {i:05d} " + "x" * 200 + "\n" for i in range(6000)))
        clock.now = 1071.0
        with pytest.raises(LogIncomplete):
            tail.lines("web", 1011.0)

    def test_bytes_that_land_between_the_stat_and_the_read_are_counted_once(self, tmp_path, monkeypatch):
        """Known-bad: `f.read()` to EOF while the offset stores the earlier size: the late line
        is read now and again on the next call (probe R1 read 3 for 2 written lines)."""
        tail, path, clock = started_tail(tmp_path)
        with open(path, "a", encoding="utf-8") as f:
            f.write("ERROR a\nERROR b\n")
        real = os.path.getsize
        once = []

        def racing(p):
            size = real(p)
            if not once:
                once.append(1)
                with open(p, "a", encoding="utf-8") as f:
                    f.write("ERROR c\n")  # lands right after the stat
            return size

        monkeypatch.setattr(logs_mod.os.path, "getsize", racing)
        clock.now = 1010.0
        tail.lines("web", 1000.0)
        monkeypatch.setattr(logs_mod.os.path, "getsize", real)
        clock.now = 1020.0
        assert tail.lines("web", 1000.0) == ["ERROR a", "ERROR b", "ERROR c"]

    def test_a_line_cut_mid_write_is_one_line_when_it_is_finished(self, tmp_path):
        """Known-bad: the half line counts as a line now and its tail as another (probe R2)."""
        tail, path, clock = started_tail(tmp_path)
        with open(path, "a", encoding="utf-8") as f:
            f.write("ERROR one\nERROR par")
        clock.now = 1010.0
        assert tail.lines("web", 1000.0) == ["ERROR one"]
        with open(path, "a", encoding="utf-8") as f:
            f.write("tial\n")
        clock.now = 1020.0
        assert tail.lines("web", 1000.0) == ["ERROR one", "ERROR partial"]

    def test_a_full_read_cap_with_no_newline_is_taken_and_recorded_as_a_loss(self, tmp_path, monkeypatch):
        """A single line longer than the read cap can never finish inside one read: take it,
        and say the window is not whole."""
        monkeypatch.setattr(FileLogTail, "READ_MAX_BYTES", 1000)
        tail, path, clock = started_tail(tmp_path)
        with open(path, "a", encoding="utf-8") as f:
            f.write("x" * 5000)
        clock.now = 1010.0
        with pytest.raises(LogIncomplete):
            tail.lines("web", 1000.0)

    def test_a_clock_step_back_does_not_count_lines_from_the_future(self, tmp_path):
        """One ERROR line per poll at 1300..1390, then the clock steps back to 1100. The 60 s
        count read 10 TRUSTED (probe C2). Known-bad: the stamps are kept across the step."""
        tail, path, clock = started_tail(tmp_path)
        for t in range(1300, 1400, 10):
            with open(path, "a", encoding="utf-8") as f:
                f.write(f"ERROR at {t}\n")
            clock.now = float(t)
            tail.lines("web", t - 60.0)
        clock.now = 1100.0
        with pytest.raises(LogIncomplete):
            tail.lines("web", 1040.0)

    def test_after_a_step_back_the_tail_warms_up_again_and_then_counts_new_lines(self, tmp_path):
        tail, path, clock = started_tail(tmp_path)
        clock.now = 1500.0
        tail.lines("web", 1440.0)
        clock.now = 1100.0
        with pytest.raises(LogIncomplete):
            tail.lines("web", 1040.0)
        with open(path, "a", encoding="utf-8") as f:
            f.write("ERROR new\n")
        clock.now = 1110.0
        assert tail.lines("web", 1100.0) == ["ERROR new"]


# ---- N7: the log file read is off the loop ---------------------------------------------------

class TestLogTailOffLoop:
    async def heartbeat(self, stop: asyncio.Event) -> float:
        worst, last = 0.0, time.monotonic()
        while not stop.is_set():
            await asyncio.sleep(0.02)
            now = time.monotonic()
            worst, last = max(worst, now - last), now
        return worst

    async def test_a_slow_file_stat_does_not_stall_the_loop(self, tmp_path, monkeypatch):
        """Known-bad: `lines()` called on the loop (probe B1: a 3 s `getsize` left a 3.06 s gap)."""
        tail, path, clock = started_tail(tmp_path)
        real = os.path.getsize

        def slow(p):
            time.sleep(0.5)
            return real(p)

        monkeypatch.setattr(logs_mod.os.path, "getsize", slow)
        clock.now = 1061.0
        stop = asyncio.Event()
        beat = asyncio.create_task(self.heartbeat(stop))
        got = await tail.alines("web", 1001.0)
        stop.set()
        worst = await beat
        assert got == []
        assert worst < 0.25, f"the loop stalled for {worst:.2f}s while the log was read"

    async def test_a_hung_log_read_times_out_and_the_next_call_reads_busy(self, tmp_path, monkeypatch):
        tail, path, clock = started_tail(tmp_path)
        release = threading.Event()
        real = os.path.getsize
        calls = []

        def hung(p):
            calls.append(1)
            release.wait(30)
            return real(p)

        monkeypatch.setattr(logs_mod.os.path, "getsize", hung)
        monkeypatch.setattr(logs_mod, "LOG_READ_TIMEOUT_S", 0.2)
        clock.now = 1061.0
        try:
            with pytest.raises(TimeoutError):
                await tail.alines("web", 1001.0)
            with pytest.raises(logs_mod.LogBusy):
                await tail.alines("web", 1001.0)
            assert len(calls) == 1
        finally:
            release.set()


# ---- L1: the 64 KB health read cap -----------------------------------------------------------

class CountingStream(httpx.AsyncByteStream):
    def __init__(self, chunks: int, size: int = 1024):
        self.chunks, self.size, self.pulled = chunks, size, 0

    async def __aiter__(self):
        for _ in range(self.chunks):
            self.pulled += 1
            yield b"x" * self.size


async def test_a_health_probe_stops_reading_after_64_kb():
    """A 10 MB body: only the status matters. Known-bad: no `break` at the cap (reads it all)."""
    stream = CountingStream(10_000)
    http = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200, stream=stream)))
    up, latency, _tls = await probe_health("http://web:8000/h", http, 1000.0, "w.up", "w.latency_s")
    assert up.value == 1 and latency.state == OK
    assert stream.pulled * stream.size <= probe_mod.READ_CAP_BYTES + stream.size, stream.pulled


# ---- L9: the Prometheus body cap -------------------------------------------------------------

class TestPromqlBodyCap:
    profile = type("P", (), {"prometheus": type("Q", (), {"url": "http://prom:9090", "url_env": None})()})()

    async def test_a_huge_body_is_cut_off_and_reads_not_checked(self):
        """Known-bad: `http.get` buffers the whole body (here 10,000 chunks of 1 KiB)."""
        stream = CountingStream(10_000)
        http = httpx.AsyncClient(
            transport=httpx.MockTransport(lambda r: httpx.Response(200, stream=stream)))
        v = await PromqlQueries(self.profile, http).read("web.errors", "up", 1000.0)
        assert v.state == NOT_CHECKED and v.why == "too large"
        assert stream.pulled * stream.size <= 2 * 1024 * 1024, stream.pulled

    async def test_a_normal_answer_still_reads(self):
        body = {"status": "success", "data": {"resultType": "vector",
                                              "result": [{"metric": {}, "value": [1.0, "7"]}]}}
        http = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200, json=body)))
        v = await PromqlQueries(self.profile, http).read("web.errors", "up", 1000.0)
        assert v.state == OK and v.value == 7.0

    async def test_a_non_utf8_body_reads_bad_body(self):
        http = httpx.AsyncClient(
            transport=httpx.MockTransport(lambda r: httpx.Response(200, content=b"\xff\xfe{")))
        v = await PromqlQueries(self.profile, http).read("web.errors", "up", 1000.0)
        assert v.state == NOT_CHECKED and v.why == "bad body"


# ---- the disk stat is off the loop and off the shared executor (the call P5-5a's source makes) --

class TestDiskReadingAsync:
    async def test_a_hung_stat_reads_timeout_then_busy_and_never_stalls_the_loop(self, monkeypatch):
        """Known-bad: the stat run on the loop (a hung mount stalls everything), or started again
        on every poll while the last one hangs."""
        import shutil
        from collections import namedtuple
        from clockbot.readings.host import disk_reading_async
        release = threading.Event()
        calls = []
        DU = namedtuple("DU", ["total", "used", "free"])

        def hung(path):
            calls.append(path)
            release.wait(30)
            return DU(100, 10, 90)

        monkeypatch.setattr(shutil, "disk_usage", hung)
        gaps = []

        async def beat(stop):
            last = time.monotonic()
            while not stop.is_set():
                await asyncio.sleep(0.02)
                gaps.append(time.monotonic() - last)
                last = time.monotonic()

        stop = asyncio.Event()
        task = asyncio.create_task(beat(stop))
        try:
            first = await disk_reading_async("/data", 1000.0, timeout_s=0.2)
            second = await disk_reading_async("/data", 1010.0, timeout_s=0.2)
        finally:
            stop.set()
            await task
            release.set()
        assert first.state == NOT_CHECKED and first.why == "timeout"
        assert second.state == NOT_CHECKED and second.why == "busy" and len(calls) == 1
        assert max(gaps) < 0.2
        await settle(lambda: not runtime_mod._in_flight)
        monkeypatch.setattr(shutil, "disk_usage", lambda p: DU(100, 10, 90))
        ok_value = await disk_reading_async("/data", 1020.0)
        assert ok_value.state == OK and ok_value.value == pytest.approx(0.1)
