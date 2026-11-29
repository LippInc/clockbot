"""Unit tests for clockbot/readings: fakes only — httpx MockTransport, a fake driver, a fake
clock, temp files for logs. No network, no Docker.

Four of these are the lane's known-bad guards: the probe-timeout test, the two-sample Prometheus
test, the log_text trust test and the held-with-a-not_checked-sample test must each fail when
their guard is removed (shown failing in the lane return note).
"""
from __future__ import annotations

import asyncio
import os
import shutil
import socket
import time
from collections import namedtuple
from dataclasses import FrozenInstanceError
from types import SimpleNamespace

import httpx
import pytest

from clockbot.profile import load
from clockbot.readings import (
    MET, NOT_CHECKED, NOT_MET, OK, FileLogTail, PromqlQueries, Rings, RUNTIME_KEYS,
    ReadingsSource, Value, declared_disk_paths, disk_reading, log_count_value, log_text_value,
    match_lines, not_checked, ok, probe_body, probe_health, probe_reading, runtime_readings,
)
from clockbot.readings.logs import LogIncomplete, LogSourceMissing
from clockbot.readings import logs as logs_mod
from clockbot.readings import probe as probe_mod

DU = namedtuple("DU", ["total", "used", "free"])


# ---- fakes ----------------------------------------------------------------------------------

class FakeClock:
    def __init__(self, now: float = 1000.0):
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, s: float) -> None:
        self.now += s


DEFAULT_STATE = {
    "running": True, "starts_10m": 0, "oom": False,
    "memory_ratio": 0.4, "last_change_at": 900.0,
    "acting": False, "asleep": False, "release_at": 800.0, "rollout_at": 790.0,  # the hold-off keys
}


class FakeDriver:
    def __init__(self, state=None, error=None):
        self._state = DEFAULT_STATE if state is None else state
        self.error = error
        self.calls: list[str] = []

    def state(self, service):
        self.calls.append(service)
        if self.error is not None:
            raise self.error
        return self._state


class AsyncFakeDriver(FakeDriver):
    async def state(self, service):
        return super().state(service)


def closed_port() -> int:
    """A loopback port with nothing listening: connect is refused, fast."""
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def http_of(handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def prom_body(samples) -> dict:
    return {"status": "success", "data": {"resultType": "vector", "result": samples}}


def sample(v) -> dict:
    return {"metric": {"job": "web"}, "value": [1000.0, str(v)]}


async def trickle_server(chunks: int = 8, delay: float = 1.0):
    """A real loopback HTTP server: headers at once, then 1 byte every `delay` seconds — the
    shape httpx's per-read timeout never catches (no MockTransport can produce it)."""
    async def handle(reader, writer):
        try:
            await reader.read(65536)
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\nConnection: close\r\n\r\n"
                         % (chunks + 2))
            for _ in range(chunks):
                await asyncio.sleep(delay)
                writer.write(b" ")
            await writer.drain()
        except OSError:
            pass
        finally:
            writer.close()
    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    return server, server.sockets[0].getsockname()[1]


# ---- profiles -------------------------------------------------------------------------------

BASE = """\
version: 1
app:
  name: notes
services:
  web:
    platform: {kind: docker, project: notes, service: web}
    health: "http://web:8000/healthz"
    logs: "file:{log_path}"
  db:
    platform: {kind: docker, project: notes, service: db}
    health: "tcp://127.0.0.1:{db_port}"
"""

FULL_EXTRA = """
prometheus:
  url: "http://prom:9090"
impact:
  - reading: "disk./var/log.used_ratio"
    op: ">"
    value: 0.9
    for_s: 300
readings:
  web.errors:
    promql: "sum(rate(web_errors_total[5m]))"
  edge.probe:
    probe: "http://edge:9000/ready"
  edge.body:
    http_body: "http://edge:9000/status"
  web.bad_lines:
    log_count: "ERROR"
  web.bad_text:
    log_text: "ERROR"
"""

ENV_EXTRA = """
prometheus:
  url_env: CLOCKBOT_PROM_URL
readings:
  web.errors:
    promql: "up"
"""


def base_yaml(tmp_path, extra: str = "") -> str:
    return (BASE.replace("{log_path}", (tmp_path / "web.log").as_posix())
                .replace("{db_port}", str(closed_port()))
            + extra)


def full_yaml(tmp_path) -> str:
    return base_yaml(tmp_path, FULL_EXTRA)


def profile_from(tmp_path, text: str):
    p = tmp_path / "clockbot.yaml"
    p.write_text(text, encoding="utf-8")
    return load(p)


# ---- probe ----------------------------------------------------------------------------------

class TestProbe:
    async def test_200_is_up_1_with_measured_latency(self):
        seen = {}

        def handler(request):
            seen["timeout"] = request.extensions.get("timeout")
            return httpx.Response(200)

        up, latency, _tls = await probe_health("http://web:8000/healthz", http_of(handler), 1000.0,
                                               "web.up", "web.latency_s")
        assert up.value == 1 and up.state == OK
        assert up.source == "probe" and up.trust == "TRUSTED"
        assert latency.state == OK and latency.why is None
        assert 0 <= latency.value < 3
        assert seen["timeout"]["connect"] == 8.0 and seen["timeout"]["read"] == 8.0  # P5-5b: the 8 s health budget

    @pytest.mark.parametrize("status,expected", [(500, 0), (399, 1), (400, 0), (503, 0)])
    async def test_status_bands(self, status, expected):
        # Latency is a number only for a working probe (200-399): a bad status has none.
        up, latency, _tls = await probe_health(f"http://web:8000/{status}",
                                               http_of(lambda r: httpx.Response(status)), 1000.0,
                                               "web.up", "web.latency_s")
        assert up.value == expected
        if status == 399:
            assert latency.state == OK and latency.why is None
        else:
            assert latency.state == NOT_CHECKED and latency.why == f"http {status}"

    async def test_timeout_reads_up_0_and_latency_not_checked(self):
        # Known-bad guard: if the timeout branch ever returned up 1, a hung page would read
        # healthy. MockTransport cannot elapse a real timeout (httpx enforces timeouts below the
        # transport fake), so the fake raises the exact exception a real transport raises.
        def timed_out(request):
            raise httpx.ReadTimeout("timed out", request=request)

        up, latency, _tls = await probe_health("http://web:8000/healthz", http_of(timed_out), 1000.0,
                                               "web.up", "web.latency_s")
        assert up.value == 0 and up.state == OK
        assert latency.state == NOT_CHECKED and latency.value is None and latency.why == "timeout"

    async def test_connect_error_is_up_0_and_latency_not_checked(self):
        def boom(request):
            raise httpx.ConnectError("refused", request=request)

        up, latency, _tls = await probe_health("http://web:8000/healthz", http_of(boom), 1000.0,
                                               "web.up", "web.latency_s")
        assert up.value == 0 and up.state == OK
        assert latency.state == NOT_CHECKED and latency.value is None and latency.why == "ConnectError"

    async def test_redirect_is_not_followed(self):
        seen = []

        def redirect(request):
            seen.append(str(request.url))
            return httpx.Response(302, headers={"Location": "http://elsewhere:1/next"})

        up, _, _ = await probe_health("http://web:8000/healthz", http_of(redirect), 1000.0,
                                      "web.up", "web.latency_s")
        assert up.value == 1  # the 302 itself is a 3xx answer
        assert len(seen) == 1  # and the Location was never fetched

    @pytest.mark.parametrize("url", ["http:///nohost", "ftp://x", "tcp://127.0.0.1"])
    async def test_bad_url_reads_not_checked(self, url):
        up, latency, _tls = await probe_health(url, http_of(lambda r: httpx.Response(200)), 1000.0,
                                               "web.up", "web.latency_s")
        assert up.state == NOT_CHECKED and latency.state == NOT_CHECKED
        assert up.why == "bad url" and up.value is None

    async def test_tcp_open_is_up_1(self):
        server = await asyncio.start_server(lambda r, w: w.close(), "127.0.0.1", 0)  # p4 round 2 N2: 3.12 wait_closed() waits for every connection
        port = server.sockets[0].getsockname()[1]
        try:
            up, latency, _tls = await probe_health(f"tcp://127.0.0.1:{port}", None, 1000.0,
                                                   "db.up", "db.latency_s")
        finally:
            server.close()
            # A hang fails here instead of stalling the run (3.12's wait_closed() waits for every
            # connection to close).
            await asyncio.wait_for(server.wait_closed(), 5.0)
        assert up.value == 1 and latency.state == OK and latency.value >= 0

    async def test_tcp_refused_is_up_0_and_latency_not_checked(self):
        up, latency, _tls = await probe_health(f"tcp://127.0.0.1:{closed_port()}", None, 1000.0,
                                               "db.up", "db.latency_s")
        assert up.value == 0 and up.state == OK
        assert latency.state == NOT_CHECKED and latency.value is None
        assert latency.why == "ConnectionRefusedError"

    async def test_tcp_timeout_is_up_0_and_latency_not_checked(self, monkeypatch):
        async def never(host, port):
            await asyncio.sleep(5.0)

        monkeypatch.setattr(probe_mod, "_open_connection", never)
        monkeypatch.setattr(probe_mod, "HEALTH_TIMEOUT_S", 0.05)  # P5-5b: health has its own deadline
        up, latency, _tls = await probe_health("tcp://10.255.255.1:9", None, 1000.0,
                                               "db.up", "db.latency_s")
        assert up.value == 0 and up.state == OK
        assert latency.state == NOT_CHECKED and latency.why == "timeout"

    async def test_probe_reading_is_the_up_half(self):
        v = await probe_reading("http://edge:9000/ready",
                                http_of(lambda r: httpx.Response(200)), 1000.0, "edge.probe")
        assert v.name == "edge.probe" and v.value == 1 and v.trust == "TRUSTED"

    async def test_body_is_text_and_untrusted(self):
        v = await probe_body("http://edge:9000/status",
                             http_of(lambda r: httpx.Response(200, text="body-here")),
                             1000.0, "edge.body")
        assert v.value == "body-here" and v.trust == "UNTRUSTED" and v.source == "http_body"

    async def test_body_capped_at_2000_chars(self):
        v = await probe_body("http://edge:9000/status",
                             http_of(lambda r: httpx.Response(200, content=b"x" * 5000)),
                             1000.0, "edge.body")
        assert isinstance(v.value, str) and len(v.value) == 2000

    async def test_body_any_completed_status_has_a_body(self):
        v = await probe_body("http://edge:9000/status",
                             http_of(lambda r: httpx.Response(503, text="degraded")),
                             1000.0, "edge.body")
        assert v.value == "degraded" and v.state == OK

    async def test_body_timeout_reads_not_checked(self):
        def timed_out(request):
            raise httpx.ReadTimeout("timed out", request=request)

        v = await probe_body("http://edge:9000/status", http_of(timed_out), 1000.0, "edge.body")
        assert v.state == NOT_CHECKED and v.why == "timeout"

    async def test_body_rejects_non_http_url(self):
        v = await probe_body("tcp://127.0.0.1:1", http_of(lambda r: httpx.Response(200)),
                             1000.0, "edge.body")
        assert v.state == NOT_CHECKED and v.why == "bad url"

    async def test_trickled_body_times_out_within_3_5_s(self, monkeypatch):
        # Known-bad guard: httpx's per-read timeout never fires while a body trickles in, so the
        # probe needs one total deadline — remove it and this runs past 8 s reading up 1.
        monkeypatch.setattr(probe_mod, "HEALTH_TIMEOUT_S", 3.0)  # P5-5b: health is 8 s now; keep this test's 3 s
        server, port = await trickle_server()
        http = httpx.AsyncClient()
        try:
            t0 = time.monotonic()
            up, latency, _tls = await probe_health(f"http://127.0.0.1:{port}/h", http, 1000.0,
                                                   "w.up", "w.latency_s")
            took = time.monotonic() - t0
        finally:
            await http.aclose()
            server.close()
            await server.wait_closed()
        assert took < 3.5, f"a trickled body took {took:.2f}s, want the total 3 s deadline"
        assert up.value == 0 and up.state == OK
        assert latency.state == NOT_CHECKED and latency.value is None and latency.why == "timeout"

    async def test_body_keeps_2000_characters_of_multibyte_text(self):
        # 3000 x "é" is 6000 bytes: the cap must keep 2000 characters, not cut mid-code-point.
        v = await probe_body("http://edge:9000/status",
                             http_of(lambda r: httpx.Response(200, text="é" * 3000)),
                             1000.0, "edge.body")
        assert v.state == OK and v.value == "é" * 2000
        assert "�" not in v.value, "a cut code point leaked through as U+FFFD"

    async def test_bad_port_reads_bad_url(self):
        # The loader refuses bad-port URLs, but a caller that skips it must not crash the poll.
        up, latency, _tls = await probe_health("http://h:99999/x", http_of(lambda r: httpx.Response(200)),
                                               1000.0, "w.up", "w.latency_s")
        assert up.state == NOT_CHECKED and up.why == "bad url"
        assert latency.state == NOT_CHECKED
        body = await probe_body("http://h:abc/x", http_of(lambda r: httpx.Response(200)),
                                1000.0, "w.body")
        assert body.state == NOT_CHECKED and body.why == "bad url"


# ---- promql ---------------------------------------------------------------------------------

class TestPromql:
    async def test_one_finite_sample_is_ok(self, tmp_path):
        seen = {}

        def handler(request):
            seen["url"] = str(request.url)
            seen["query"] = request.url.params.get("query")
            return httpx.Response(200, json=prom_body([sample(7.5)]))

        profile = profile_from(tmp_path, full_yaml(tmp_path))
        v = await PromqlQueries(profile, http_of(handler)).read("web.errors", "sum(rate(x[5m]))", 1000.0)
        assert v.state == OK and v.value == 7.5
        assert v.source == "promql" and v.trust == "TRUSTED"
        assert seen["url"].split("?")[0].endswith("/api/v1/query")
        assert seen["query"] == "sum(rate(x[5m]))"

    @pytest.mark.parametrize("samples,why", [
        ([], "no sample"),
        ([sample(1), sample(2)], "2 samples"),
        ([sample("NaN")], "NaN"),
        ([sample("+Inf")], "Inf"),
    ])
    async def test_ambiguous_answers_are_not_checked(self, tmp_path, samples, why):
        # Known-bad guard: two samples must never read ok (which one would it even be?).
        profile = profile_from(tmp_path, full_yaml(tmp_path))
        http = http_of(lambda r: httpx.Response(200, json=prom_body(samples)))
        v = await PromqlQueries(profile, http).read("web.errors", "up", 1000.0)
        assert v.state == NOT_CHECKED and v.value is None and v.why == why

    async def test_non_200_names_the_status(self, tmp_path):
        profile = profile_from(tmp_path, full_yaml(tmp_path))
        http = http_of(lambda r: httpx.Response(503, text="nope"))
        v = await PromqlQueries(profile, http).read("web.errors", "up", 1000.0)
        assert v.state == NOT_CHECKED and v.why == "http 503"

    @pytest.mark.parametrize("body", [
        "<html>hi</html>",
        {"status": "error", "data": {}},
        {"status": "success", "data": {}},
        {"status": "success", "data": {"result": [{"metric": {}, "value": [1000.0, "oops"]}]}},
        {"status": "success", "data": {"result": [{"metric": {}, "value": [1000.0]}]}},
    ])
    async def test_bad_bodies_are_not_checked(self, tmp_path, body):
        profile = profile_from(tmp_path, full_yaml(tmp_path))
        if isinstance(body, str):
            http = http_of(lambda r: httpx.Response(200, text=body))
        else:
            http = http_of(lambda r: httpx.Response(200, json=body))
        v = await PromqlQueries(profile, http).read("web.errors", "up", 1000.0)
        assert v.state == NOT_CHECKED and v.why == "bad body"

    async def test_no_prometheus_block(self, tmp_path):
        profile = profile_from(tmp_path, base_yaml(tmp_path))
        v = await PromqlQueries(profile, http_of(lambda r: httpx.Response(200))).read(
            "web.errors", "up", 1000.0)
        assert v.state == NOT_CHECKED and v.why == "no prometheus url"

    async def test_url_env_missing(self, tmp_path, monkeypatch):
        monkeypatch.delenv("CLOCKBOT_PROM_URL", raising=False)
        profile = profile_from(tmp_path, base_yaml(tmp_path, ENV_EXTRA))
        v = await PromqlQueries(profile, http_of(lambda r: httpx.Response(200))).read(
            "web.errors", "up", 1000.0)
        assert v.state == NOT_CHECKED and v.why == "no prometheus url"

    async def test_url_env_is_read_once_at_construction(self, tmp_path, monkeypatch):
        profile = profile_from(tmp_path, base_yaml(tmp_path, ENV_EXTRA))
        seen = []

        def handler(request):
            seen.append(str(request.url))
            return httpx.Response(200, json=prom_body([sample(7)]))

        monkeypatch.setenv("CLOCKBOT_PROM_URL", "http://prom:9090")
        queries = PromqlQueries(profile, http_of(handler))
        monkeypatch.delenv("CLOCKBOT_PROM_URL")
        v = await queries.read("web.errors", "up", 1000.0)
        assert v.value == 7 and seen == ["http://prom:9090/api/v1/query?query=up"]

    async def test_timeout_is_not_checked(self, tmp_path):
        def timed_out(request):
            raise httpx.ReadTimeout("timed out", request=request)

        profile = profile_from(tmp_path, full_yaml(tmp_path))
        v = await PromqlQueries(profile, http_of(timed_out)).read("web.errors", "up", 1000.0)
        assert v.state == NOT_CHECKED and v.why == "timeout"

    async def test_trickled_body_times_out_within_3_5_s(self, tmp_path):
        # Known-bad guard: httpx's per-read timeout never fires while a body trickles in, so the
        # query needs one total deadline — remove it and this hangs past 8 s.
        server, port = await trickle_server()
        try:
            profile = profile_from(tmp_path,
                                   base_yaml(tmp_path, f'\nprometheus:\n  url: "http://127.0.0.1:{port}"\n'))
            http = httpx.AsyncClient()
            try:
                t0 = time.monotonic()
                v = await PromqlQueries(profile, http).read("web.errors", "up", 1000.0)
                took = time.monotonic() - t0
            finally:
                await http.aclose()
        finally:
            server.close()
            await server.wait_closed()
        assert took < 3.5, f"a trickled prometheus body took {took:.2f}s, want the total deadline"
        assert v.state == NOT_CHECKED and v.why == "timeout"


# ---- runtime --------------------------------------------------------------------------------

class TestRuntime:
    async def test_full_state_reads_nine_values(self):
        driver = FakeDriver()
        values = await runtime_readings("web", driver, 1000.0)
        assert [v.name for v in values] == [f"web.{k}" for k in RUNTIME_KEYS]
        assert all(v.state == OK and v.source == "runtime" for v in values)
        by_name = {v.name: v.value for v in values}
        assert by_name == {"web.running": 1, "web.starts_10m": 0, "web.oom": 0,
                           "web.memory_ratio": 0.4, "web.last_change_at": 900.0,
                           "web.acting": 0, "web.asleep": 0, "web.release_at": 800.0,
                           "web.rollout_at": 790.0}

    async def test_missing_key_is_not_checked_never_zero(self):
        state = {**DEFAULT_STATE, "oom": None}
        values = await runtime_readings("web", FakeDriver(state=state), 1000.0)
        by_name = {v.name: v for v in values}
        assert by_name["web.oom"].state == NOT_CHECKED
        assert by_name["web.oom"].why == "driver does not report it"
        assert by_name["web.running"].state == OK

    async def test_driver_that_raises_reads_all_five_not_checked(self):
        values = await runtime_readings("web", FakeDriver(error=RuntimeError("boom")), 1000.0)
        assert all(v.state == NOT_CHECKED and v.why == "RuntimeError" for v in values)

    async def test_async_driver_is_awaited(self):
        values = await runtime_readings("web", AsyncFakeDriver(), 1000.0)
        assert all(v.state == OK for v in values)

    async def test_no_driver_reads_not_checked(self):
        values = await runtime_readings("web", None, 1000.0)
        assert all(v.state == NOT_CHECKED and v.why == "no driver" for v in values)

    async def test_non_dict_state_reads_all_five_not_checked(self):
        values = await runtime_readings("web", FakeDriver(state="nope"), 1000.0)
        assert all(v.state == NOT_CHECKED and v.why == "bad state" for v in values)

    async def test_wrong_type_reads_not_checked(self):
        state = {**DEFAULT_STATE, "running": "yes"}
        values = await runtime_readings("web", FakeDriver(state=state), 1000.0)
        by_name = {v.name: v for v in values}
        assert by_name["web.running"].why == "wrong type"

    async def test_non_finite_reads_not_checked(self):
        state = {**DEFAULT_STATE, "memory_ratio": float("inf")}
        values = await runtime_readings("web", FakeDriver(state=state), 1000.0)
        by_name = {v.name: v for v in values}
        assert by_name["web.memory_ratio"].why == "non-finite"

    async def test_driver_gets_the_service_object(self, tmp_path):
        # fix 8: drivers are written against the platform's Service object, not a bare id string.
        profile = profile_from(tmp_path, base_yaml(tmp_path))
        svc = profile.services["web"]

        class PickyDriver:
            def state(self, arg):
                if not hasattr(arg, "platform"):
                    raise TypeError("driver needs the Service object")
                return dict(DEFAULT_STATE)

        values = await runtime_readings("web", PickyDriver(), 1000.0, svc=svc)
        assert all(v.state == OK for v in values)

    async def test_sync_driver_does_not_block_the_loop(self):
        # fix 8: a sync state() runs in a thread, so the loop keeps its 0.1 s heartbeat.
        class SlowDriver:
            def state(self, arg):
                time.sleep(2.0)
                return dict(DEFAULT_STATE)

        beats: list[float] = []

        async def heartbeat():
            loop = asyncio.get_running_loop()
            while True:
                beats.append(loop.time())
                await asyncio.sleep(0.1)

        hb = asyncio.create_task(heartbeat())
        try:
            await asyncio.sleep(0.3)  # a few beats land before the slow state call
            await runtime_readings("web", SlowDriver(), 1000.0)
        finally:
            hb.cancel()
        gaps = [b - a for a, b in zip(beats, beats[1:])]
        assert len(beats) > 10 and max(gaps) < 0.5

    async def test_hung_driver_reads_timeout_within_6_s(self):
        # fix 8: a driver that never answers reads not_checked "timeout" at the 5 s deadline.
        class HungDriver:
            async def state(self, arg):
                await asyncio.sleep(8.0)
                return dict(DEFAULT_STATE)

        started = time.monotonic()
        values = await runtime_readings("web", HungDriver(), 1000.0)
        took = time.monotonic() - started
        assert took < 6.0
        assert all(v.state == NOT_CHECKED and v.why == "timeout" for v in values)


# ---- host -----------------------------------------------------------------------------------

class TestHost:
    async def test_real_directory_reads_a_ratio(self, tmp_path):
        v = disk_reading(tmp_path.as_posix(), 1000.0)
        assert v.state == OK and 0.0 <= v.value <= 1.0
        assert v.name == f"disk.{tmp_path.as_posix()}.used_ratio"
        assert v.source == "host" and v.trust == "TRUSTED"

    async def test_missing_path_reads_not_checked(self, tmp_path):
        v = disk_reading(str(tmp_path / "nope"), 1000.0)
        assert v.state == NOT_CHECKED and v.why == "no such path"

    async def test_zero_size_reads_not_checked(self, monkeypatch):
        monkeypatch.setattr(shutil, "disk_usage", lambda p: DU(0, 0, 0))
        v = disk_reading("some_path", 1000.0)
        assert v.state == NOT_CHECKED and v.why == "no size"

    def test_declared_paths_come_from_impact(self, tmp_path):
        profile = profile_from(tmp_path, full_yaml(tmp_path))
        assert declared_disk_paths(profile) == ["/var/log"]


# ---- logs -----------------------------------------------------------------------------------

class TestMatchLines:
    def test_counts_matches_and_respects_the_line_cap(self):
        lines = ["ERROR a", "ok line", "x" * 2500 + "ERROR tail", "ERROR " + "y" * 3000]
        found, why = match_lines("ERROR", lines)
        assert why is None
        assert found == ["ERROR a", "ERROR " + "y" * 3000]  # the capped-away tail no longer matches

    def test_bad_regex_reads_not_checked_reason(self):
        found, why = match_lines("(unclosed", ["ERROR a"])
        assert found == [] and why == "bad regex"

    def test_over_budget_batch_is_stopped(self, monkeypatch):
        # The mechanism itself: the clock is checked between lines, so a slow regex on a batch
        # (the spec's "over 50 ms on a 1,000-line batch") stops with a named reason. p4 round 2 N2:
        # the clock is a counter that steps 10 ms per look, so the test does not depend on the
        # grain of the OS clock (15.6 ms on Windows with Python 3.12 let 500 matches pass unseen).
        ticks = iter(i * 0.01 for i in range(10_000))
        monkeypatch.setattr(logs_mod, "time", SimpleNamespace(monotonic=lambda: next(ticks)))
        found, why = match_lines("ERROR", ["ERROR"] * 500, budget_s=0.05)
        assert why == "regex too slow" and 0 < len(found) < 500

    def test_log_count_value_is_trusted(self):
        v = log_count_value("web.bad_lines", "ERROR", ["ERROR a", "ok", "ERROR b"], 1000.0)
        assert v.state == OK and v.value == 2 and v.trust == "TRUSTED"

    def test_log_text_value_keeps_last_five_and_is_untrusted(self):
        # Known-bad guard: if log_text ever read TRUSTED, app text could gate an action.
        lines = [f"ERROR {i}" for i in range(8)]
        v = log_text_value("web.bad_text", "ERROR", lines, 1000.0)
        assert v.state == OK and v.trust == "UNTRUSTED"
        assert v.value == ["ERROR 3", "ERROR 4", "ERROR 5", "ERROR 6", "ERROR 7"]

    def test_log_text_lines_cut_at_300(self):
        v = log_text_value("web.bad_text", "ERROR", ["ERROR " + "y" * 1000], 1000.0)
        assert len(v.value[0]) == 300

    def test_regex_failure_reads_not_checked(self):
        v = log_count_value("web.bad_lines", "(unclosed", ["ERROR a"], 1000.0)
        assert v.state == NOT_CHECKED and v.why == "bad regex"


class TestFileLogTail:
    # Rewritten for fix 7 (warm-up): the first call only records the offset and the start time;
    # a missing source raises LogSourceMissing; lost lines raise LogIncomplete. Never a silent
    # number.
    def test_first_call_only_starts_the_tail(self, tmp_path):
        path = tmp_path / "web.log"
        path.write_text("ERROR old\nok line\n", encoding="utf-8")
        clock = FakeClock(1000.0)
        tail = FileLogTail({"web": str(path)}, clock=clock)
        with pytest.raises(LogIncomplete):  # the tail has not watched the whole window yet
            tail.lines("web", 940.0)
        clock.advance(61.0)                 # start 1000 has left the 60 s window
        assert tail.lines("web", 1001.0) == []  # nothing new was appended

    def test_later_calls_answer_lines_written_since(self, tmp_path):
        path = tmp_path / "web.log"
        path.write_text("ERROR old\n", encoding="utf-8")
        clock = FakeClock(1000.0)
        tail = FileLogTail({"web": str(path)}, clock=clock)
        with pytest.raises(LogIncomplete):
            tail.lines("web", 940.0)
        with open(path, "a", encoding="utf-8") as f:
            f.write("ERROR new\n")
        clock.advance(10.0)
        assert tail.lines("web", 1005.0) == ["ERROR new"]

    def test_truncated_file_is_reread_from_the_start(self, tmp_path):
        path = tmp_path / "web.log"
        path.write_text("ERROR old\n", encoding="utf-8")
        clock = FakeClock(1000.0)
        tail = FileLogTail({"web": str(path)}, clock=clock)
        with pytest.raises(LogIncomplete):
            tail.lines("web", 940.0)
        clock.advance(61.0)                     # now 1061, warm-up over
        assert tail.lines("web", 1001.0) == []  # nothing new yet
        clock.advance(20.0)                     # now 1081
        path.write_text("fresh\n", encoding="utf-8")  # shorter than before: a real truncation
        assert tail.lines("web", 1021.0) == ["fresh"]

    def test_a_quiet_file_still_starts_the_tail_and_reads_later_appends(self, tmp_path):
        # The mtime skip is gone (fix 7): the first call records the offset whatever the file's
        # mtime; appends after the tail started are answered, appends before it were never seen
        # and the warm-up says so.
        path = tmp_path / "web.log"
        path.write_text("ERROR old\n", encoding="utf-8")
        old = time.time() - 3600
        os.utime(path, (old, old))  # quiet for an hour
        clock = FakeClock(1000.0)
        tail = FileLogTail({"web": str(path)}, clock=clock)
        with pytest.raises(LogIncomplete):
            tail.lines("web", 940.0)
        with open(path, "a", encoding="utf-8") as f:
            f.write("ERROR new\n")
        clock.advance(61.0)                     # now 1061, warm-up over
        assert tail.lines("web", 1001.0) == ["ERROR new"]

    def test_lines_leave_the_window(self, tmp_path):
        path = tmp_path / "web.log"
        path.write_text("base\n", encoding="utf-8")
        clock = FakeClock(1000.0)
        tail = FileLogTail({"web": str(path)}, clock=clock)
        with pytest.raises(LogIncomplete):      # warm-up: only records the offset
            tail.lines("web", 940.0)
        with open(path, "a", encoding="utf-8") as f:
            f.write("ERROR new\n")
        clock.advance(61.0)                     # now 1061, tail watching since 1000
        assert tail.lines("web", 1001.0) == ["ERROR new"]  # read at 1061
        clock.advance(100.0)                    # now 1161; the line was read at 1061 < since
        assert tail.lines("web", 1101.0) == []

    def test_missing_path_raises_log_source_missing(self, tmp_path):
        tail = FileLogTail({"web": str(tmp_path / "none.log")})
        with pytest.raises(LogSourceMissing):
            tail.lines("web", time.time() - 60)

    def test_lost_lines_raise_log_incomplete(self, tmp_path):
        # Known-bad guard: lines dropped by the line cap must never leave the count honest-
        # looking; the tail says the window is incomplete instead.
        path = tmp_path / "web.log"
        path.write_text("base\n", encoding="utf-8")
        clock = FakeClock(1000.0)
        tail = FileLogTail({"web": str(path)}, clock=clock)
        with pytest.raises(LogIncomplete):
            tail.lines("web", 940.0)
        clock.advance(61.0)                      # warm-up over
        assert tail.lines("web", 1001.0) == []
        with open(path, "a", encoding="utf-8") as f:
            f.write("".join(f"ERROR {i}\n" for i in range(11000)))  # over MAX_LINES 10,000
        clock.advance(10.0)                      # now 1071
        with pytest.raises(LogIncomplete):
            tail.lines("web", 1011.0)

    def test_from_profile_reads_file_declared_services(self, tmp_path):
        profile = profile_from(tmp_path, base_yaml(tmp_path))
        tail = FileLogTail.from_profile(profile)
        assert set(tail.paths) == {"web"}


# ---- value ----------------------------------------------------------------------------------

class TestValue:
    def test_not_checked_carries_no_number(self):
        v = not_checked("web.up", "probe", "timeout", 1000.0)
        assert v.value is None and v.state == NOT_CHECKED and v.why == "timeout"
        assert v.source == "probe" and v.trust == "TRUSTED" and v.at == 1000.0

    def test_trust_is_fixed_by_the_source_kind(self):
        assert ok("n", 1, "log_count", 1000.0).trust == "TRUSTED"
        assert ok("n", 1, "promql", 1000.0).trust == "TRUSTED"
        assert ok("n", "text", "log_text", 1000.0).trust == "UNTRUSTED"
        assert ok("n", "text", "http_body", 1000.0).trust == "UNTRUSTED"
        nc = not_checked("n", "log_text", "bad regex", 1000.0)
        assert nc.trust == "UNTRUSTED"

    def test_unknown_source_kind_is_untrusted(self):
        # fix 12: a source the contract never named has no earned trust, in either state.
        assert ok("x", 1, "mystery", 1000.0).trust == "UNTRUSTED"
        assert not_checked("x", "mystery", "why not", 1000.0).trust == "UNTRUSTED"

    def test_value_is_frozen(self):
        v = ok("n", 1, "probe", 1000.0)
        with pytest.raises(FrozenInstanceError):
            v.value = 2


# ---- ring -----------------------------------------------------------------------------------

class TestRing:
    def test_latest_returns_the_freshest_sample(self):
        rings = Rings()
        rings.append(ok("n", 1, "probe", 1000.0))
        rings.append(ok("n", 2, "probe", 1010.0))
        assert rings.latest("n", 1015.0, 30.0).value == 2

    def test_stale_sample_reads_not_checked(self):
        rings = Rings()
        rings.append(ok("n", 1, "probe", 1000.0))
        v = rings.latest("n", 1031.0, 30.0)
        assert v.state == NOT_CHECKED and v.why == "stale" and v.value is None

    def test_no_samples_reads_not_checked(self):
        v = Rings().latest("n", 1000.0, 30.0)
        assert v.state == NOT_CHECKED and v.why == "no samples"

    def test_clock_step_back_clears_the_series(self):
        # A wall-clock step back (NTP correction, VM resume) makes the old series a lie: the
        # first sample older than the newest clears the ring and the series restarts.
        # (Changed on purpose from `test_out_of_order_samples_are_dropped`, which dropped the
        # late sample and kept the stale series.)
        rings = Rings()
        rings.append(ok("n", 1, "probe", 1000.0))
        rings.append(ok("n", 2, "probe", 990.0))  # the clock stepped back 10 s between polls
        assert rings.latest("n", 995.0, 30.0).value == 2
        assert len(rings.ring("n")) == 1

    def test_future_stamp_reads_clock_moved(self):
        # Known-bad guard: a sample stamped ahead of now must never serve as fresh.
        rings = Rings()
        rings.append(ok("n", 1, "probe", 1310.0))
        v = rings.latest("n", 1000.0, 30.0)
        assert v.state == NOT_CHECKED and v.why == "clock moved" and v.value is None

    def _covered(self, rings, values, times):
        for t, val in zip(times, values):
            rings.append(ok("n", val, "probe", t) if not isinstance(val, str)
                         else not_checked("n", "probe", val, t))

    def test_held_met_when_every_sample_satisfies(self):
        rings = Rings()
        self._covered(rings, [0.5] * 4, [970.0, 980.0, 990.0, 1000.0])
        assert rings.held("n", ">", 0.2, 30.0, 1000.0) == MET

    def test_held_not_met_on_one_violation(self):
        rings = Rings()
        self._covered(rings, [0.5, 0.5, 0.5, 0.1], [970.0, 980.0, 990.0, 1000.0])
        assert rings.held("n", ">", 0.2, 30.0, 1000.0) == NOT_MET

    def test_held_not_checked_on_a_not_checked_sample(self):
        # Known-bad guard: one missing sample inside the window must never read MET.
        rings = Rings()
        self._covered(rings, [0.5, 0.5, 0.5, "timeout"], [970.0, 980.0, 990.0, 1000.0])
        assert rings.held("n", ">", 0.2, 30.0, 1000.0) == NOT_CHECKED

    def test_held_not_checked_on_a_text_sample(self):
        # Every numeric sample satisfies the comparison, so the only problem in the window is the
        # text reading — and that must read not_checked, never MET. (A window with a real
        # violation plus a text sample reads NOT_MET: the violation is proven.)
        rings = Rings()
        for t in (970.0, 980.0, 990.0):
            rings.append(ok("n", 1, "probe", t))
        rings.append(ok("n", ["some text"], "log_text", 1000.0))
        assert rings.held("n", "==", 1, 30.0, 1000.0) == NOT_CHECKED

    def test_held_not_checked_without_coverage(self):
        rings = Rings()
        self._covered(rings, [0.5, 0.5], [990.0, 1000.0])
        assert rings.held("n", ">", 0.2, 30.0, 1000.0) == NOT_CHECKED

    def test_held_not_checked_on_a_gap(self):
        rings = Rings()
        self._covered(rings, [0.5, 0.5], [960.0, 1000.0])  # 40 s apart, poll period 10 s
        assert rings.held("n", ">", 0.2, 30.0, 1000.0) == NOT_CHECKED

    def test_held_for_s_zero_uses_the_boundary_sample(self):
        rings = Rings()
        rings.append(ok("n", 0.5, "probe", 1000.0))
        assert rings.held("n", ">", 0.2, 0.0, 1000.0) == MET
        assert rings.held("n", ">", 0.6, 0.0, 1000.0) == NOT_MET

    def test_held_not_checked_when_samples_stop_before_now(self):
        # Known-bad guard: the window must reach `now` — polls that stopped answering are not
        # proof. Today this reads MET off a window that ended 100 s ago.
        rings = Rings()
        self._covered(rings, [0.5, 0.5], [980.0, 990.0])
        assert rings.held("n", ">", 0.2, 105.0, 1090.0) == NOT_CHECKED

    def test_held_not_checked_when_no_sample_lies_inside_the_window(self):
        # The only sample predates the window start; the `or samples[:1]` fallback read it as if
        # it proved the window. It proves nothing.
        rings = Rings()
        self._covered(rings, [0.5], [980.0])
        assert rings.held("n", ">", 0.2, 105.0, 1090.0) == NOT_CHECKED

    def test_held_violation_wins_over_a_not_checked_sample_in_any_order(self):
        # A proven violation reads NOT_MET no matter where the not_checked sample sits in the
        # window; today the order decides the answer.
        for order in ([0.1, "timeout"], ["timeout", 0.1]):
            rings = Rings()
            self._covered(rings, order, [970.0, 980.0])
            assert rings.held("n", ">", 0.2, 30.0, 1000.0) == NOT_MET, order

    def test_ring_keeps_15_minutes_and_held_respects_it(self):
        rings = Rings()
        t = 50.0
        while t <= 1000.0:
            rings.append(ok("n", 0.5, "probe", t))
            t += 10.0
        assert len(rings.ring("n")) == 91  # 100..1000 survive the prune
        assert rings.held("n", ">", 0.2, 940.0, 1000.0) == NOT_CHECKED  # start 60 is gone
        assert rings.held("n", ">", 0.2, 880.0, 1000.0) == MET          # start 120 is covered


# ---- source ---------------------------------------------------------------------------------

def integration_router(state, seen_hosts):
    def handler(request: httpx.Request) -> httpx.Response:
        seen_hosts.append(request.url.host)
        if request.url.host == "web":
            return httpx.Response(200 if state["web_ok"] else 500, text="ok")
        if request.url.host == "prom":
            return httpx.Response(200, json=prom_body([sample(7)]))
        if request.url.host == "edge":
            return httpx.Response(200, text="body-here")
        return httpx.Response(500)

    return handler


def make_source(tmp_path, monkeypatch, text=None, state=None):
    monkeypatch.setattr(shutil, "disk_usage", lambda p: DU(10.0, 4.2, 5.8))
    yaml_text = full_yaml(tmp_path) if text is None else text
    profile = profile_from(tmp_path, yaml_text)
    (tmp_path / "web.log").write_text("ERROR x\nok line\n", encoding="utf-8")
    driver = FakeDriver()
    state = state if state is not None else {"web_ok": True}
    seen_hosts: list = []
    src = ReadingsSource(profile, {"docker": driver}, http_of(integration_router(state, seen_hosts)),
                         clock=FakeClock(1000.0))
    return src, driver, state, seen_hosts


class TestSource:
    async def test_poll_once_fills_every_kind(self, tmp_path, monkeypatch):
        # Rewritten for fix 7: the first poll only starts the log tail, so the assert poll comes
        # after the 60 s warm-up, with a fresh ERROR line written for the log readings.
        src, driver, state, seen_hosts = make_source(tmp_path, monkeypatch)
        await src.poll_once()
        src.clock.advance(61.0)
        seen_hosts.clear()
        driver.calls.clear()
        with open(tmp_path / "web.log", "a", encoding="utf-8") as f:
            f.write("ERROR x\n")
        await src.poll_once()

        assert src.read("web.up").value == 1 and src.read("web.up").source == "probe"
        assert src.read("web.latency_s").state == OK and 0 <= src.read("web.latency_s").value < 3
        assert src.read("db.up").value == 0  # refused: nothing listens there
        assert src.read("db.up").state == OK
        assert src.read("web.running").value == 1 and src.read("web.running").source == "runtime"
        assert src.read("web.memory_ratio").value == 0.4
        assert src.read("web.errors").value == 7 and src.read("web.errors").source == "promql"
        assert src.read("edge.probe").value == 1
        body = src.read("edge.body")
        assert body.value == "body-here" and body.trust == "UNTRUSTED"
        disk = src.read("disk./var/log.used_ratio")
        assert disk.state == OK and disk.value == pytest.approx(0.42)
        assert src.read("web.bad_lines").value == 1 and src.read("web.bad_lines").trust == "TRUSTED"
        text = src.read("web.bad_text")
        assert text.value == ["ERROR x"] and text.trust == "UNTRUSTED"
        # fix 8: Service objects. The services are polled concurrently, so their order is not a contract.
        assert sorted(c.platform.service for c in driver.calls) == ["db", "web"]
        assert sorted(seen_hosts) == ["edge", "edge", "prom", "web"]

    async def test_read_does_no_io(self, tmp_path, monkeypatch):
        src, driver, state, seen_hosts = make_source(tmp_path, monkeypatch)
        await src.poll_once()
        seen_hosts.clear()
        driver.calls.clear()
        for name in ("web.up", "web.latency_s", "db.up", "web.running", "web.errors",
                     "edge.probe", "edge.body", "disk./var/log.used_ratio",
                     "web.bad_lines", "web.bad_text"):
            src.read(name)
        assert seen_hosts == [] and driver.calls == []

    async def test_read_before_poll_reads_no_samples(self, tmp_path, monkeypatch):
        src, _driver, _state, _hosts = make_source(tmp_path, monkeypatch)
        v = src.read("web.up")
        assert v.state == NOT_CHECKED and v.why == "no samples"

    @pytest.mark.parametrize("name", ["web2.up", "nope", "web.not_a_builtin"])
    async def test_unknown_reading_reads_not_checked(self, tmp_path, monkeypatch, name):
        src, _d, _s, _h = make_source(tmp_path, monkeypatch)
        v = src.read(name)
        assert v.state == NOT_CHECKED and v.why == "unknown reading"

    async def test_undeclared_disk_path_reads_not_declared(self, tmp_path, monkeypatch):
        src, _d, _s, _h = make_source(tmp_path, monkeypatch)
        v = src.read("disk./other/path.used_ratio")
        assert v.state == NOT_CHECKED and v.why == "not declared"

    async def test_compress_logs_folder_is_a_declared_disk_path(self, tmp_path, monkeypatch):
        # fix 10 / probe D1: compress_logs checks disk.<folder>.used_ratio. A folder named by a
        # compress_logs action must be a declared disk path, or the verb can never pass its check.
        src, _d, _s, _h = make_source(
            tmp_path, monkeypatch,
            text=base_yaml(tmp_path, '\nactions:\n'
                                    '  tidy: {verb: compress_logs, targets: [web],'
                                    ' folder: /var/log/web, ratio: 0.8}\n'))
        await src.poll_once()
        v = src.read("disk./var/log/web.used_ratio")
        assert v.state == OK and v.value == pytest.approx(0.42)

    async def test_read_goes_stale_after_30s(self, tmp_path, monkeypatch):
        src, _d, _s, _h = make_source(tmp_path, monkeypatch)
        await src.poll_once()
        clock = src.clock
        clock.advance(29.0)
        assert src.read("web.up").state == OK
        clock.advance(2.0)
        v = src.read("web.up")
        assert v.state == NOT_CHECKED and v.why == "stale"

    async def test_held_over_polls(self, tmp_path, monkeypatch):
        src, _d, state, _h = make_source(tmp_path, monkeypatch)
        await src.poll_once()  # t=1000
        src.clock.advance(10.0)
        await src.poll_once()  # t=1010
        assert src.held("web.up", "==", 1, 10.0) == MET
        state["web_ok"] = False
        src.clock.advance(10.0)
        await src.poll_once()  # t=1020, web answers 500
        assert src.held("web.up", "==", 1, 20.0) == NOT_MET
        assert src.held("web.up", "==", 1, 0.0) == NOT_MET
        assert src.held("web.up", "==", 1, 40.0) == NOT_CHECKED  # start 980 predates every sample

    async def test_clock_step_back_never_serves_the_old_value(self, tmp_path, monkeypatch):
        # M1, the probe_clock scenario: an NTP step / VM resume walks the wall clock back 5 min
        # while the service goes down. Today the old up=1 series survives and read() answers
        # ok 1 stamped 230 s in the future.
        monkeypatch.setattr(shutil, "disk_usage", lambda p: DU(10.0, 4.2, 5.8))
        yaml_text = f"""version: 1
app:
  name: notes
services:
  web:
    platform: {{kind: docker, project: notes, service: web}}
    health: "http://web:8000/healthz"
    logs: "file:{(tmp_path / 'web.log').as_posix()}"
"""
        profile = profile_from(tmp_path, yaml_text)
        (tmp_path / "web.log").write_text("", encoding="utf-8")
        state = {"web_ok": True}
        clock = FakeClock(1000.0)
        src = ReadingsSource(profile, {"docker": FakeDriver()},
                             http_of(integration_router(state, [])), clock=clock)
        for _ in range(3):
            await src.poll_once()
            clock.advance(10.0)
        clock.now -= 300.0        # the wall clock steps back 5 minutes
        state["web_ok"] = False   # and the service is now down
        for _ in range(6):
            await src.poll_once()
            clock.advance(10.0)
        v = src.read("web.up")
        assert v.value == 0 and v.state == OK, f"read {v.state} {v.value} for a down service"
        assert v.at <= clock.now, f"a sample stamped {v.at - clock.now:.0f} s in the future"

    async def test_held_window_of_1800_s_can_read_met(self, tmp_path, monkeypatch):
        # Known-bad guard: a profile whose longest `for_s` is 1800 s needs a ring that keeps
        # that window plus two poll periods; the 15-minute default loses the window's start and
        # held reads not_checked forever.
        yaml_text = f"""version: 1
app:
  name: notes
services:
  web:
    platform: {{kind: docker, project: notes, service: web}}
    health: "http://web:8000/healthz"
    logs: "file:{(tmp_path / 'web.log').as_posix()}"
impact:
  - reading: "web.up"
    op: "=="
    value: 1
    for_s: 1800
"""
        profile = profile_from(tmp_path, yaml_text)
        (tmp_path / "web.log").write_text("", encoding="utf-8")
        src = ReadingsSource(profile, {"docker": FakeDriver()},
                             http_of(integration_router({"web_ok": True}, [])),
                             clock=FakeClock(1000.0))
        for _ in range(183):  # 183 polls, 10 s apart: just over the 1800 s window
            await src.poll_once()
            src.clock.advance(10.0)
        assert src.held("web.up", "==", 1, 1800.0) == MET

    async def test_run_polls_until_the_stop_event(self, tmp_path, monkeypatch):
        src, driver, _s, _h = make_source(tmp_path, monkeypatch)
        src.poll_s = 0.02
        stop = asyncio.Event()
        task = asyncio.create_task(src.run(stop))
        # Each poll pays this Windows machine's ~2 s refused-connect wait for the db port, so
        # wait on real time for the second full poll instead of sleeping a fixed span.
        deadline = time.monotonic() + 20.0
        while len(driver.calls) < 4 and time.monotonic() < deadline:
            await asyncio.sleep(0.05)
        stop.set()
        await asyncio.wait_for(task, 5.0)
        assert len(driver.calls) >= 4  # at least two full polls happened before the stop

    async def test_run_survives_a_raising_poll(self, tmp_path, monkeypatch):
        # Known-bad guard: one tick that raises must not end the loop — run() keeps ticking.
        # (P5-5a, changed on purpose: run() now calls `tick(now)`, not `poll_once()`.)
        src, driver, _s, _h = make_source(tmp_path, monkeypatch)
        src.poll_s = 0.02
        real_poll = src.tick
        polls = {"n": 0}

        async def flaky(now):
            polls["n"] += 1
            if polls["n"] == 1:
                raise RuntimeError("boom")
            await real_poll(now)

        src.tick = flaky
        stop = asyncio.Event()
        task = asyncio.create_task(src.run(stop))
        await asyncio.sleep(0.5)  # the first, raising poll has happened by now
        assert not task.done(), f"run() ended on the raising poll: {task.exception()}"
        deadline = time.monotonic() + 20.0  # Windows: each poll pays ~2 s of refused connect
        while len(driver.calls) < 4 and time.monotonic() < deadline:
            await asyncio.sleep(0.05)
        stop.set()
        await asyncio.wait_for(task, 5.0)
        assert polls["n"] >= 2  # the second poll ran after the raising one

    async def test_disk_reading_that_raises_value_error_reads_not_checked(self, tmp_path, monkeypatch):
        # Known-bad guard: an exotic disk_usage failure must not kill the whole poll; the
        # reading answers not_checked naming the error.
        src, _d, _s, _h = make_source(tmp_path, monkeypatch)

        def bad_usage(p):
            raise ValueError("no disk")

        monkeypatch.setattr(shutil, "disk_usage", bad_usage)
        await src.poll_once()
        v = src.read(f"disk.{src.disk_paths[0]}.used_ratio")
        assert v.state == NOT_CHECKED and v.why == "ValueError" and v.value is None

    async def test_two_slow_sources_do_not_add_up(self, tmp_path, monkeypatch):
        # fix 11: services poll concurrently — two 2.5 s health answers overlap, not add up.
        async def slow_handler(request):
            await asyncio.sleep(2.5)
            return httpx.Response(200)

        monkeypatch.setattr(shutil, "disk_usage", lambda p: DU(10.0, 4.2, 5.8))
        yaml_text = f"""version: 1
app:
  name: notes
services:
  web:
    platform: {{kind: docker, project: notes, service: web}}
    health: "http://web:8000/healthz"
  db:
    platform: {{kind: docker, project: notes, service: db}}
    health: "http://db:8000/healthz"
"""
        profile = profile_from(tmp_path, yaml_text)
        src = ReadingsSource(profile, {"docker": FakeDriver()}, http_of(slow_handler),
                             clock=FakeClock(1000.0))
        started = time.monotonic()
        await src.poll_once()
        took = time.monotonic() - started
        assert took < 4.0, f"two 2.5 s sources took {took:.1f}s: they add up"
        assert src.read("web.up").value == 1 and src.read("db.up").value == 1

    async def test_service_without_health_reads_no_health_url(self, tmp_path, monkeypatch):
        yaml_text = base_yaml(tmp_path).replace('    health: "http://web:8000/healthz"\n', "")
        src, _d, _s, _h = make_source(tmp_path, monkeypatch, text=yaml_text)
        await src.poll_once()
        up = src.read("web.up")
        assert up.state == NOT_CHECKED and up.why == "no health url"
        assert src.read("web.running").state == OK

    async def test_a_raising_source_never_stops_the_poll(self, tmp_path, monkeypatch):
        def broken(request):
            raise RuntimeError("exploded")

        src, _d, _s, _h = make_source(tmp_path, monkeypatch)
        src.promql = PromqlQueries(src.profile, http_of(broken))
        await src.poll_once()
        v = src.read("web.errors")
        assert v.state == NOT_CHECKED and v.why == "RuntimeError"
        assert src.read("web.up").state == OK  # the rest of the poll went through

    async def test_log_poll_uses_the_window(self, tmp_path, monkeypatch):
        # Rewritten for fix 7: poll one starts the tail (warm-up reads not_checked); the count
        # only becomes a number once the tail has watched a whole window.
        src, _d, _s, _h = make_source(tmp_path, monkeypatch)
        await src.poll_once()
        assert src.read("web.bad_lines").state == NOT_CHECKED
        src.clock.advance(61.0)
        with open(tmp_path / "web.log", "a", encoding="utf-8") as f:
            f.write("ERROR new\n")
        await src.poll_once()
        assert src.read("web.bad_lines").value == 1

    async def test_service_without_file_log_reads_not_checked(self, tmp_path, monkeypatch):
        # Known-bad guard: a service with no `logs:` path counted zero lines of nothing and read
        # ok 0 TRUSTED — silence must not read as "no errors".
        src, _d, _s, _h = make_source(
            tmp_path, monkeypatch, text=base_yaml(tmp_path, '\nreadings:\n  db.bad_lines:\n    log_count: "ERROR"\n'))
        await src.poll_once()
        src.clock.advance(61.0)
        await src.poll_once()
        v = src.read("db.bad_lines")
        assert v.state == NOT_CHECKED and v.value is None

    async def test_missing_log_file_reads_not_checked(self, tmp_path, monkeypatch):
        # Known-bad guard: a deleted log file read ok 0 — the source is gone, not empty.
        src, _d, _s, _h = make_source(tmp_path, monkeypatch)
        (tmp_path / "web.log").unlink()
        await src.poll_once()
        src.clock.advance(61.0)
        await src.poll_once()
        v = src.read("web.bad_lines")
        assert v.state == NOT_CHECKED and v.value is None

    async def test_burst_under_the_read_cap_counts_every_line(self, tmp_path, monkeypatch):
        # Known-bad guard: 2000 ERROR lines then 2000 INFO land in one burst; today the first
        # read skipped the oldest 64 KB, saw only INFO, and read ok 0 TRUSTED during the storm.
        # The fixed 1 MiB cap carries the whole burst once the warm-up is over.
        src, _d, _s, _h = make_source(tmp_path, monkeypatch)
        await src.poll_once()                 # starts the tail
        src.clock.advance(61.0)               # warm-up over
        await src.poll_once()
        burst = "".join(f"ERROR {i} " + "x" * 22 + "\n" for i in range(2000))
        burst += "".join(f"INFO {i} " + "y" * 22 + "\n" for i in range(2000))
        with open(tmp_path / "web.log", "a", encoding="utf-8") as f:
            f.write(burst)                    # ~134 KB, ERROR lines first
        src.clock.advance(10.0)
        await src.poll_once()
        v = src.read("web.bad_lines")
        assert v.state == OK and v.value == 2000

    async def test_more_lines_than_the_cap_reads_not_checked(self, tmp_path, monkeypatch):
        # Known-bad guard: 11,000 lines land between polls; the 10,000-line cap drops the oldest,
        # so any count is a floor, not a count — today it silently read ok 2000.
        src, _d, _s, _h = make_source(tmp_path, monkeypatch)
        await src.poll_once()
        src.clock.advance(61.0)
        await src.poll_once()
        with open(tmp_path / "web.log", "a", encoding="utf-8") as f:
            f.write("".join(f"ERROR {i}\n" for i in range(11000)))
        src.clock.advance(10.0)
        await src.poll_once()
        v = src.read("web.bad_lines")
        assert v.state == NOT_CHECKED and v.value is None

    async def test_first_window_after_start_reads_not_checked(self, tmp_path, monkeypatch):
        # Known-bad guard: until the tail has watched a whole 60 s window, a count is a guess.
        src, _d, _s, _h = make_source(tmp_path, monkeypatch)
        await src.poll_once()                 # starts the tail
        with open(tmp_path / "web.log", "a", encoding="utf-8") as f:
            f.write("ERROR x\n")
        src.clock.advance(10.0)
        await src.poll_once()                 # inside the warm-up: the answer must not be 1
        v = src.read("web.bad_lines")
        assert v.state == NOT_CHECKED and v.value is None
        src.clock.advance(61.0)               # now 1081; started 1000 has left the window
        with open(tmp_path / "web.log", "a", encoding="utf-8") as f:
            f.write("ERROR fresh\n")
        src.clock.advance(10.0)
        await src.poll_once()                 # now 1091
        v = src.read("web.bad_lines")
        assert v.state == OK and v.value == 1  # honest count of the new line
