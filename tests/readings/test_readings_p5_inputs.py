"""P5-5b: the readings inputs (map section 6, packet P5-5b).

What this file pins:
- the 8 s health deadline (health probes only; a declared `probe` reading keeps its own limit),
  on a real loopback server;
- `Value.cause` for a connect-class probe failure (`dns`, `refused`, `connect`), with today's
  `why` strings untouched;
- contract (z13), the probe-reading side: `samples`, `gap_s`, `fail_min`, `timeout_s`, read from
  the reading object with `getattr` and the contract's defaults (the loader may not carry the
  keys yet, so every test here passes a fake reading object);
- the runtime reading keeps `acting`, `asleep` and `release_at`;
- `disk.<path>.used_ratio` = 1 - available/total (the blocks reserved for root count as used,
  not as free), the builtin source's `disks`, and the kit-disk used query.

Every check names the known-bad it must fail on in its docstring ("Known-bad:"). The module
attributes the lane adds are read as `probe_mod.X` inside the tests, so a missing one fails that
test only.
"""
from __future__ import annotations

import asyncio
import shutil
import socket
import ssl
import time
from collections import namedtuple
from types import SimpleNamespace

import httpx
import pytest

from clockbot.readings import (
    NOT_CHECKED, OK, RUNTIME_KEYS, Value, disk_reading, declared_disk_paths, not_checked, ok,
    probe_health, probe_reading, runtime_readings,
)
from clockbot.readings import host as host_mod
from clockbot.readings import probe as probe_mod

DU = namedtuple("DU", ["total", "used", "free"])


def http_of(handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def closed_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


async def slow_server(delay_s: float):
    """A real loopback HTTP server that answers 200 after `delay_s` seconds."""
    async def handle(reader, writer):
        try:
            await reader.read(65536)
            await asyncio.sleep(delay_s)
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok")
            await writer.drain()
        except OSError:
            pass
        finally:
            writer.close()
    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    return server, server.sockets[0].getsockname()[1]


def reading(**kw):
    return SimpleNamespace(**kw)


def connect_error(cause: BaseException | None):
    """The exception a transport raises for a failed connect, with its cause chain."""
    def handler(request):
        exc = httpx.ConnectError("connect failed", request=request)
        if cause is not None:
            exc.__cause__ = cause
        raise exc
    return handler


# ---- the 8 s health deadline ----------------------------------------------------------------

class TestHealthDeadline:
    def test_the_constants(self):
        assert probe_mod.HEALTH_TIMEOUT_S == 8.0
        assert probe_mod.PROBE_TIMEOUT_S == 3.0  # a declared probe reading keeps its own default

    async def test_a_6_s_page_is_up_and_an_8_5_s_page_is_down_on_a_real_server(self):
        """Known-bad: the old 3 s health deadline reads the 6 s page `up 0`; a deadline of 10 s
        reads the 8.5 s page `up 1`."""
        s6, p6 = await slow_server(6.0)
        s85, p85 = await slow_server(8.5)
        http = httpx.AsyncClient()
        try:
            (up6, lat6, _tls6), (up85, lat85, _tls85) = await asyncio.gather(
                probe_health(f"http://127.0.0.1:{p6}/h", http, 1000.0, "a.up", "a.latency_s"),
                probe_health(f"http://127.0.0.1:{p85}/h", http, 1000.0, "b.up", "b.latency_s"))
        finally:
            await http.aclose()
            for s in (s6, s85):
                s.close()
        assert up6.value == 1 and up6.state == OK
        assert lat6.state == OK and 5.8 < lat6.value < 7.5, lat6
        assert up85.value == 0 and up85.state == OK
        assert lat85.state == NOT_CHECKED and lat85.why == "timeout"

    async def test_a_declared_probe_reading_keeps_its_own_limit(self):
        """Known-bad: the probe reading riding on the health deadline reads the 6 s page up
        under its default 3 s; and `timeout_s` 7 must let the same page through."""
        server, port = await slow_server(6.0)
        http = httpx.AsyncClient()
        url = f"http://127.0.0.1:{port}/h"
        try:
            default, long = await asyncio.gather(
                probe_reading(url, http, 1000.0, "edge.probe"),
                probe_reading(url, http, 1000.0, "edge.probe", reading(timeout_s=7.0)))
        finally:
            await http.aclose()
            server.close()
        assert default.value == 0, "a probe reading with no timeout_s keeps the 3 s limit"
        assert long.value == 1, "timeout_s 7 lets a 6 s page through"

    async def test_the_health_deadline_covers_tcp_health_too(self, monkeypatch):
        """Known-bad: a tcp health probe still on PROBE_TIMEOUT_S (3 s)."""
        async def never(host, port):
            await asyncio.sleep(5.0)

        monkeypatch.setattr(probe_mod, "_open_connection", never)
        monkeypatch.setattr(probe_mod, "HEALTH_TIMEOUT_S", 0.05)
        monkeypatch.setattr(probe_mod, "PROBE_TIMEOUT_S", 30.0)
        t0 = time.monotonic()
        up, latency, _tls = await probe_health("tcp://10.255.255.1:9", None, 1000.0, "db.up", "db.latency_s")
        assert time.monotonic() - t0 < 1.0
        assert up.value == 0 and latency.why == "timeout"

    async def test_the_http_budget_sent_to_httpx_is_the_health_deadline(self):
        seen = {}

        def handler(request):
            seen["timeout"] = request.extensions.get("timeout")
            return httpx.Response(200)

        await probe_health("http://web:8000/healthz", http_of(handler), 1000.0, "w.up", "w.latency_s")
        assert seen["timeout"]["connect"] == 8.0 and seen["timeout"]["read"] == 8.0


# ---- Value.cause ----------------------------------------------------------------------------

class TestCause:
    async def probe(self, handler):
        return await probe_health("http://web:8000/healthz", http_of(handler), 1000.0,
                                  "web.up", "web.latency_s")

    def test_a_value_has_a_cause_that_defaults_to_none(self):
        assert ok("x", 1, "probe", 1.0).cause is None
        assert not_checked("x", "probe", "timeout", 1.0).cause is None
        assert Value(value=1, state=OK, source="probe", at=1.0, trust="TRUSTED").cause is None
        assert ok("x", 0, "probe", 1.0, cause="dns").cause == "dns"

    async def test_connect_error_caused_by_gaierror_is_dns(self):
        """Known-bad: every ConnectError read as `refused`, or no cause at all."""
        up, latency, _tls = await self.probe(connect_error(socket.gaierror(-2, "Name or service not known")))
        assert up.value == 0 and up.cause == "dns"
        assert latency.cause == "dns" and latency.why == "ConnectError"

    async def test_connect_error_caused_by_a_refusal_is_refused(self):
        up, latency, _tls = await self.probe(connect_error(ConnectionRefusedError(111, "refused")))
        assert up.cause == "refused" and latency.cause == "refused"

    async def test_the_cause_is_found_deeper_in_the_chain(self):
        inner = socket.gaierror(-2, "x")
        middle = OSError("wrapped")
        middle.__cause__ = inner
        up, _, _ = await self.probe(connect_error(middle))
        assert up.cause == "dns"

    async def test_a_name_with_two_addresses_that_refuses_on_both_is_refused(self):
        """anyio tries both addresses and raises `OSError("All connection attempts failed")` from
        an ExceptionGroup of the refusals; the group is not a `__cause__`.
        Known-bad: the walk follows only `__cause__` and `__context__` (reads `connect`)."""
        group = ExceptionGroup("attempts", [ConnectionRefusedError(111, "refused"),
                                            ConnectionRefusedError(111, "refused")])
        outer = OSError("All connection attempts failed")
        outer.__cause__ = group
        up, latency, _tls = await self.probe(connect_error(outer))
        assert up.cause == "refused" and latency.cause == "refused"

    async def test_a_group_with_a_name_failure_among_the_attempts_is_dns(self):
        group = ExceptionGroup("attempts", [ConnectionRefusedError(111, "refused"),
                                            socket.gaierror(-2, "x")])
        outer = OSError("All connection attempts failed")
        outer.__cause__ = group
        up, _, _ = await self.probe(connect_error(outer))
        assert up.cause == "dns"

    async def test_a_group_of_other_connect_failures_is_connect(self):
        group = ExceptionGroup("attempts", [OSError(101, "unreachable"), OSError(113, "no route")])
        outer = OSError("All connection attempts failed")
        outer.__cause__ = group
        up, _, _ = await self.probe(connect_error(outer))
        assert up.cause == "connect"

    async def test_a_real_closed_port_on_localhost_is_refused_over_http(self):
        """`localhost` is 127.0.0.1 and ::1 on most machines: the real two-address path through
        anyio (VERIFIED on Python 3.12.16 Linux: an ExceptionGroup of two refusals).
        A tcp health URL on such a name goes through asyncio itself, which on 3.12 raises one
        plain `OSError("Multiple exceptions: ...")` with no chain: it reads `connect` there."""
        port = closed_port()
        http = httpx.AsyncClient()
        try:
            up, _, _ = await probe_health(f"http://localhost:{port}/h", http, 1000.0, "w.up", "w.latency_s")
        finally:
            await http.aclose()
        assert up.value == 0 and up.cause == "refused", up

    async def test_any_other_connect_error_is_connect(self):
        up, _, _ = await self.probe(connect_error(None))
        assert up.cause == "connect"
        up, _, _ = await self.probe(connect_error(OSError(101, "network unreachable")))
        assert up.cause == "connect"

    async def test_a_tls_failure_is_not_a_connect_cause(self):
        """The host answered the connect; a bad certificate is not blindness.
        Known-bad: a ConnectError over an ssl error reads `connect`."""
        up, _, _ = await self.probe(connect_error(ssl.SSLCertVerificationError("bad cert")))
        assert up.value == 0 and up.cause is None

    async def test_timeouts_and_statuses_never_carry_a_cause(self):
        """Known-bad: a timeout read as a connect-class cause."""
        def timed_out(request):
            raise httpx.ReadTimeout("t", request=request)

        up, latency, _tls = await self.probe(timed_out)
        assert up.cause is None and latency.cause is None and latency.why == "timeout"

        def connect_timed_out(request):
            raise httpx.ConnectTimeout("t", request=request)

        up, latency, _tls = await self.probe(connect_timed_out)
        assert up.cause is None and latency.why == "timeout"
        up, latency, _tls = await self.probe(lambda r: httpx.Response(503))
        assert up.cause is None and latency.cause is None and latency.why == "http 503"

    async def test_a_read_error_after_connecting_has_no_cause(self):
        def broken(request):
            raise httpx.ReadError("reset", request=request)

        up, _, _ = await self.probe(broken)
        assert up.cause is None

    async def test_a_good_probe_has_no_cause(self):
        up, latency, _tls = await self.probe(lambda r: httpx.Response(200))
        assert up.cause is None and latency.cause is None

    async def test_a_real_refused_port_through_httpx_is_refused(self):
        """The cause chain of a real httpx connect, not a fake. Known-bad: classifying on
        `__cause__` alone, or on the exception's name."""
        http = httpx.AsyncClient()
        try:
            up, latency, _tls = await probe_health(f"http://127.0.0.1:{closed_port()}/h", http, 1000.0,
                                                   "w.up", "w.latency_s")
        finally:
            await http.aclose()
        assert up.value == 0 and up.cause == "refused", (up, latency)
        assert latency.why == "ConnectError"

    async def test_a_real_unresolvable_name_through_httpx_is_dns(self):
        """RFC 2606: `.invalid` never resolves. The real chain, not a fake."""
        http = httpx.AsyncClient()
        try:
            up, latency, _tls = await probe_health("http://no-such-host.invalid:8000/h", http, 1000.0,
                                                   "w.up", "w.latency_s")
        finally:
            await http.aclose()
        assert up.value == 0 and up.cause == "dns", (up, latency)

    async def test_tcp_refused_is_refused_and_the_why_stays_the_exception_name(self):
        up, latency, _tls = await probe_health(f"tcp://127.0.0.1:{closed_port()}", None, 1000.0,
                                               "db.up", "db.latency_s")
        assert up.cause == "refused" and latency.cause == "refused"
        assert latency.why == "ConnectionRefusedError"

    async def test_tcp_dns_failure_is_dns_and_other_oserror_is_connect(self, monkeypatch):
        async def gai(host, port):
            raise socket.gaierror(-2, "Name or service not known")

        monkeypatch.setattr(probe_mod, "_open_connection", gai)
        up, latency, _tls = await probe_health("tcp://db:5432", None, 1000.0, "db.up", "db.latency_s")
        assert up.cause == "dns" and latency.why == "gaierror"

        async def unreachable(host, port):
            raise OSError(101, "Network is unreachable")

        monkeypatch.setattr(probe_mod, "_open_connection", unreachable)
        up, _, _ = await probe_health("tcp://db:5432", None, 1000.0, "db.up", "db.latency_s")
        assert up.cause == "connect"

    async def test_tcp_timeout_has_no_cause(self, monkeypatch):
        async def never(host, port):
            await asyncio.sleep(5.0)

        monkeypatch.setattr(probe_mod, "_open_connection", never)
        monkeypatch.setattr(probe_mod, "HEALTH_TIMEOUT_S", 0.05)
        up, latency, _tls = await probe_health("tcp://10.255.255.1:9", None, 1000.0, "db.up", "db.latency_s")
        assert up.cause is None and latency.cause is None and latency.why == "timeout"

    async def test_bad_url_has_no_cause(self):
        up, latency, _tls = await probe_health("ftp://x", None, 1000.0, "w.up", "w.latency_s")
        assert up.cause is None and up.why == "bad url"


# ---- z13: samples, gap_s, fail_min, timeout_s -----------------------------------------------

class Script:
    """A MockTransport handler that plays one outcome per call: 200, 500 or an exception."""
    def __init__(self, *outcomes):
        self.outcomes = list(outcomes)
        self.calls = 0
        self.timeouts: list = []

    def __call__(self, request):
        self.timeouts.append(request.extensions.get("timeout"))
        outcome = self.outcomes[min(self.calls, len(self.outcomes) - 1)]
        self.calls += 1
        if isinstance(outcome, BaseException):
            if isinstance(outcome, httpx.HTTPError):
                outcome.request = request
            raise outcome
        return httpx.Response(outcome)


@pytest.fixture
def gaps(monkeypatch):
    """Record the waits between samples instead of sleeping them."""
    seen: list[float] = []

    async def fake_sleep(s):
        seen.append(s)

    monkeypatch.setattr(probe_mod, "_sleep", fake_sleep)
    return seen


class TestProbeSampling:
    async def read(self, script, rd, url="http://pay:9000/ready"):
        return await probe_reading(url, http_of(script), 1000.0, "pay.probe", rd)

    async def test_no_reading_object_or_one_without_the_keys_is_one_sample(self, gaps):
        """The contract's defaults: samples 1, fail_min 1. Known-bad: a default above 1 sample."""
        for rd in (None, reading(), reading(samples=None, gap_s=None, fail_min=None, timeout_s=None)):
            script = Script(500)
            v = await self.read(script, rd)
            assert v.value == 0 and script.calls == 1
        assert gaps == []

    async def test_default_timeout_is_the_probe_default_3_s(self, gaps):
        script = Script(200)
        await self.read(script, reading())
        assert script.timeouts[0]["read"] == 3.0

    async def test_timeout_s_is_the_budget_of_each_sample(self, gaps):
        script = Script(200)
        await self.read(script, reading(timeout_s=1.0))
        assert script.timeouts[0]["read"] == 1.0 and script.timeouts[0]["connect"] == 1.0

    async def test_two_failures_of_three_with_fail_min_2_read_down(self, gaps):
        v = await self.read(Script(500, 200, 500), reading(samples=3, gap_s=0.3, fail_min=2))
        assert v.value == 0 and v.state == OK

    async def test_one_failure_of_three_with_fail_min_2_reads_up(self, gaps):
        """Known-bad: any failed sample reads down (fail_min ignored)."""
        v = await self.read(Script(500, 200, 200), reading(samples=3, gap_s=0.3, fail_min=2))
        assert v.value == 1 and v.state == OK

    async def test_fail_min_equal_to_samples_needs_every_sample_to_fail(self, gaps):
        assert (await self.read(Script(500, 500, 200), reading(samples=3, gap_s=0.1, fail_min=3))).value == 1
        assert (await self.read(Script(500, 500, 500), reading(samples=3, gap_s=0.1, fail_min=3))).value == 0

    async def test_fail_min_1_with_5_samples_is_down_at_the_first_failure(self, gaps):
        script = Script(500)
        v = await self.read(script, reading(samples=5, gap_s=5.0, fail_min=1))
        assert v.value == 0 and script.calls == 1 and gaps == []

    async def test_the_gap_sits_between_samples_not_after_the_last(self, gaps):
        """Known-bad: a wait after the last sample, or no wait at all."""
        script = Script(500, 500, 200)
        v = await self.read(script, reading(samples=3, gap_s=0.3, fail_min=3))
        assert v.value == 1 and script.calls == 3
        assert gaps == [0.3, 0.3]

    async def test_stops_once_the_answer_cannot_change(self, gaps):
        down = Script(500)
        await self.read(down, reading(samples=3, gap_s=0.3, fail_min=2))
        assert down.calls == 2 and gaps == [0.3], "two failures settle fail_min 2: no third sample"
        gaps.clear()
        up = Script(200)
        await self.read(up, reading(samples=3, gap_s=0.3, fail_min=2))
        assert up.calls == 2, "two good samples make fail_min 2 unreachable"

    async def test_every_sample_carries_the_tick_time(self, gaps):
        v = await self.read(Script(500, 500, 500), reading(samples=3, gap_s=0.1, fail_min=2))
        assert v.at == 1000.0 and v.name == "pay.probe" and v.trust == "TRUSTED"

    async def test_a_bad_url_is_not_checked_at_once(self, gaps):
        script = Script(200)
        v = await probe_reading("ftp://x", http_of(script), 1000.0, "pay.probe",
                                reading(samples=5, gap_s=1.0, fail_min=1))
        assert v.state == NOT_CHECKED and v.why == "bad url" and script.calls == 0 and gaps == []

    async def test_the_cause_of_a_down_reading_needs_every_failed_sample_to_agree(self, gaps):
        dns = lambda: httpx.ConnectError("x")  # noqa: E731

        def with_cause(exc, cause):
            exc.__cause__ = cause
            return exc

        rd = reading(samples=3, gap_s=0.1, fail_min=3)
        v = await self.read(Script(*(with_cause(dns(), socket.gaierror(-2, "x")) for _ in range(3))), rd)
        assert v.value == 0 and v.cause == "dns"
        v = await self.read(Script(with_cause(dns(), socket.gaierror(-2, "x")),
                                   with_cause(dns(), ConnectionRefusedError()),
                                   with_cause(dns(), ConnectionRefusedError())), rd)
        assert v.value == 0 and v.cause == "connect", "dns and refused together: connect-class, not dns"
        v = await self.read(Script(with_cause(dns(), socket.gaierror(-2, "x")),
                                   httpx.ReadTimeout("t"), with_cause(dns(), socket.gaierror(-2, "x"))), rd)
        assert v.value == 0 and v.cause is None, "a timeout among the failures: no connect-class cause"

    async def test_an_up_reading_has_no_cause(self, gaps):
        v = await self.read(Script(500, 200, 200), reading(samples=3, gap_s=0.1, fail_min=2))
        assert v.value == 1 and v.cause is None

    async def test_a_tcp_probe_reading_samples_too(self, gaps, monkeypatch):
        calls = []

        async def refuse(host, port):
            calls.append(1)
            raise ConnectionRefusedError(111, "refused")

        monkeypatch.setattr(probe_mod, "_open_connection", refuse)
        v = await probe_reading("tcp://pay:5432", None, 1000.0, "pay.probe",
                                reading(samples=3, gap_s=0.2, fail_min=2))
        assert v.value == 0 and v.cause == "refused" and len(calls) == 2


# ---- runtime: acting, asleep, release_at ----------------------------------------------------

BASE_STATE = {"running": True, "starts_10m": 0, "oom": False,
              "memory_ratio": 0.4, "last_change_at": 900.0}


class StateDriver:
    def __init__(self, state):
        self._state = state

    def state(self, service):
        return self._state


class TestRuntimeExtras:
    async def read(self, extra):
        values = await runtime_readings("web", StateDriver({**BASE_STATE, **extra}), 1000.0)
        return {v.name: v for v in values}

    def test_the_three_extra_keys_are_read(self):
        assert RUNTIME_KEYS[:5] == ("running", "starts_10m", "oom", "memory_ratio", "last_change_at")
        assert set(RUNTIME_KEYS[5:]) == {"acting", "asleep", "release_at", "rollout_at"}

    async def test_the_extras_are_kept_and_a_bool_becomes_an_int(self):
        by = await self.read({"acting": True, "asleep": False, "release_at": 1234.5})
        assert by["web.acting"].value == 1 and isinstance(by["web.acting"].value, int)
        assert by["web.asleep"].value == 0 and isinstance(by["web.asleep"].value, int)
        assert by["web.release_at"].value == 1234.5
        assert all(by[f"web.{k}"].state == OK and by[f"web.{k}"].trust == "TRUSTED"
                   and by[f"web.{k}"].source == "runtime" for k in ("acting", "asleep", "release_at"))

    async def test_a_text_acting_is_not_a_one(self):
        """Known-bad: `acting: "yes"` read as 1 (truthiness)."""
        by = await self.read({"acting": "yes", "asleep": "1", "release_at": "now"})
        for k in ("acting", "asleep", "release_at"):
            v = by[f"web.{k}"]
            assert v.state == NOT_CHECKED and v.value is None and v.why == "wrong type", (k, v)

    async def test_a_driver_that_does_not_report_them_reads_not_checked_never_zero(self):
        by = await self.read({})
        for k in ("acting", "asleep", "release_at"):
            v = by[f"web.{k}"]
            assert v.state == NOT_CHECKED and v.why == "driver does not report it"

    async def test_a_driver_reason_for_a_missing_memory_ratio_is_the_readings_reason(self):
        state = {k: v for k, v in BASE_STATE.items() if k != "memory_ratio"}
        values = await runtime_readings("web", StateDriver({**state, "memory_ratio_why": "MemoryMax is '0'"}), 1000.0)
        v = {x.name: x for x in values}["web.memory_ratio"]
        assert v.state == NOT_CHECKED and v.value is None and v.why == "driver does not report it: MemoryMax is '0'"
        by = await self.read({})        # no reason from the driver: the old words
        assert by["web.memory_ratio"].state == OK
        state.pop("memory_ratio_why", None)
        v = {x.name: x for x in await runtime_readings("web", StateDriver(state), 1000.0)}["web.memory_ratio"]
        assert v.why == "driver does not report it"

    async def test_a_non_finite_release_at_is_not_checked(self):
        by = await self.read({"release_at": float("nan")})
        assert by["web.release_at"].why == "non-finite"

    async def test_every_failure_path_covers_the_extras_too(self):
        class Boom:
            def state(self, service):
                raise RuntimeError("boom")

        for driver, why in ((None, "no driver"), (Boom(), "RuntimeError"), (StateDriver("nope"), "bad state")):
            values = await runtime_readings("web", driver, 1000.0)
            assert {v.name for v in values} == {f"web.{k}" for k in RUNTIME_KEYS}
            assert all(v.state == NOT_CHECKED and v.why == why for v in values)


# ---- host: used_ratio = 1 - available/total -------------------------------------------------

class TestUsedRatio:
    def test_reserved_blocks_do_not_count_as_free(self, monkeypatch):
        """A volume with 5 % reserved for root and 5 % really free: shutil reports
        used = (blocks - bfree) = 90, free = bavail = 5, total = 100. `used/total` says 0.90;
        what a process can still write is 5, so the ratio is 0.95.
        Known-bad: used / total reads 0.90."""
        monkeypatch.setattr(shutil, "disk_usage", lambda p: DU(100, 90, 5))
        v = disk_reading("/data", 1000.0)
        assert v.state == OK and v.value == pytest.approx(0.95)
        assert v.value != pytest.approx(0.90)

    def test_a_full_and_an_empty_volume(self, monkeypatch):
        monkeypatch.setattr(shutil, "disk_usage", lambda p: DU(100, 100, 0))
        assert disk_reading("/data", 1000.0).value == pytest.approx(1.0)
        monkeypatch.setattr(shutil, "disk_usage", lambda p: DU(100, 0, 100))
        assert disk_reading("/data", 1000.0).value == pytest.approx(0.0)

    def test_zero_size_still_reads_not_checked(self, monkeypatch):
        monkeypatch.setattr(shutil, "disk_usage", lambda p: DU(0, 0, 0))
        v = disk_reading("/data", 1000.0)
        assert v.state == NOT_CHECKED and v.why == "no size"


# ---- host: the builtin source's disks, and kit disks ----------------------------------------

def profile_with(disks, *, impact=(), compress=None, kinds=("builtin",)):
    """A fake profile: just the attributes `host.py` reads."""
    sources = [SimpleNamespace(kind=k, id=k, disks=disks if k == "builtin" else None) for k in kinds]
    actions = {}
    if compress:
        actions["tidy"] = SimpleNamespace(verb="compress_logs", folder=compress, when=[])
    return SimpleNamespace(
        impact=[SimpleNamespace(reading=r) for r in impact],
        actions=actions, alerts=SimpleNamespace(sources=sources))


class TestBuiltinDisks:
    def test_plain_disks_join_the_declared_paths_in_order_without_duplicates(self):
        """Known-bad: the builtin `disks` ignored."""
        p = profile_with(["/var/log/notes", "/data"],
                         impact=["disk./data.used_ratio"], compress="/var/log/app")
        assert declared_disk_paths(p) == ["/data", "/var/log/app", "/var/log/notes"]

    def test_kit_disks_are_not_read_from_this_host(self):
        """A `from: kit` path is read from node_exporter; stat-ing it here would measure
        Clockbot's own container. Known-bad: a kit path in the host list."""
        p = profile_with(["/var/log/notes", {"path": "/", "from": "kit"}])
        assert declared_disk_paths(p) == ["/var/log/notes"]
        assert host_mod.kit_disk_paths(p) == ["/"]

    def test_a_kit_entry_wins_over_the_same_path_named_in_a_when_line(self):
        p = profile_with([{"path": "/", "from": "kit"}], impact=["disk./.used_ratio"])
        assert declared_disk_paths(p) == []
        assert host_mod.kit_disk_paths(p) == ["/"]

    def test_entry_shapes(self):
        obj_kit = SimpleNamespace(path="/a", from_="kit")
        obj_host = SimpleNamespace(path="/b", from_=None)
        p = profile_with([obj_kit, obj_host, {"path": "/c", "from_": None}, "/d"])
        assert declared_disk_paths(p) == ["/b", "/c", "/d"]
        assert host_mod.kit_disk_paths(p) == ["/a"]

    def test_no_builtin_source_or_no_disks_key_adds_nothing(self):
        assert declared_disk_paths(profile_with(None, kinds=("alertmanager",))) == []
        bare = SimpleNamespace(impact=[], actions={}, alerts=SimpleNamespace(
            sources=[SimpleNamespace(kind="builtin", id="builtin")]))
        assert declared_disk_paths(bare) == [] and host_mod.kit_disk_paths(bare) == []
        no_alerts = SimpleNamespace(impact=[], actions={})
        assert declared_disk_paths(no_alerts) == []

    def test_the_kit_used_query_is_the_maps_text(self):
        """Known-bad: used/size from `node_filesystem_free_bytes` (reserved blocks counted free)."""
        assert host_mod.kit_disk_used_query("/") == (
            '1 - max(node_filesystem_avail_bytes{mountpoint="/"})'
            ' / max(node_filesystem_size_bytes{mountpoint="/"})')

    def test_there_is_no_second_forecast_path_for_a_kit_disk(self):
        """DiskFillingSoon forecasts from Clockbot's own history of `used_ratio` for every source;
        a kit predict_linear query would give the same disk two behaviours.
        Known-bad: `kit_disk_forecast_query` is built again."""
        assert not hasattr(host_mod, "kit_disk_forecast_query")
        assert not any("predict_linear" in str(v) for v in vars(host_mod).values())

    def test_a_path_cannot_break_out_of_the_label_string(self):
        """Known-bad: a quote in the path ends the label string and adds a matcher."""
        q = host_mod.kit_disk_used_query('/x"} or vector(1) #')
        assert 'mountpoint="/x\\"} or vector(1) #"' in q
        assert host_mod.kit_disk_used_query("/a\\b\n").count('"') == 4
        assert "\n" not in host_mod.kit_disk_used_query("/a\nb")


class TestKitDiskReading:
    def body(self, samples):
        return {"status": "success", "data": {"resultType": "vector", "result": samples}}

    async def test_one_sample_each_is_read_through_promql_as_trusted(self):
        from clockbot.readings import PromqlQueries
        seen = []

        def handler(request):
            seen.append(request.url.params["query"])
            return httpx.Response(200, json=self.body([{"metric": {}, "value": [1000.0, "0.42"]}]))

        profile = SimpleNamespace(prometheus=SimpleNamespace(url="http://prom:9090", url_env=None))
        http = http_of(handler)
        v = await host_mod.kit_disk_reading(PromqlQueries(profile, http), "/", 1000.0)
        assert v.name == "disk./.used_ratio"
        assert v.value == pytest.approx(0.42) and v.trust == "TRUSTED" and v.source == "promql"
        assert seen == [host_mod.kit_disk_used_query("/")]

    async def test_two_samples_or_none_read_not_checked(self):
        from clockbot.readings import PromqlQueries
        profile = SimpleNamespace(prometheus=SimpleNamespace(url="http://prom:9090", url_env=None))
        two = [{"metric": {}, "value": [1.0, "0.1"]}, {"metric": {}, "value": [1.0, "0.2"]}]
        for samples, why in ((two, "2 samples"), ([], "no sample")):
            http = http_of(lambda r, s=samples: httpx.Response(200, json=self.body(s)))
            v = await host_mod.kit_disk_reading(PromqlQueries(profile, http), "/", 1000.0)
            assert v.state == NOT_CHECKED and v.why == why and v.name == "disk./.used_ratio"
