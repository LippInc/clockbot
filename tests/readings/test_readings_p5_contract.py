"""Part 5 contract tests for `clockbot.readings`: the fixed tick, the deadline, the blind verdict.

Written blind: from the design map (section 1.2, 1.6, 1.8, 3.1, 4.1, 4.7), the lead's calls
(p5-common.md) and the contract (sections 5 and 9), never from the builder's code. Everything goes
through the section 4.7 public names; each test looks up the names it needs itself, so one missing
name fails that test and hides no other.

What the known-bads are here (each one is a test that goes red when the piece is wrong):
- H2: three services at probe 8 s plus state 5 s each end one tick inside 9 s with every value
  present (a probe-then-state sequence takes 13 s); a late source reads not_checked, why `timeout`;
  a "poll, then wait" cadence drifts off the fixed grid.
- The 45 s gate: at every kill phase `held(up == 0, 20)` is MET at a tick at most K + 30.
- M9: a stopped one-service app is not blind (the lead's DNS-of-the-first-host control would say
  blind); attachment lost (every probe dns, driver running) is blind; timeouts and HTTP statuses
  never are; a blind tick stores `up` not_checked, why `watcher_blind`, never ok 0.
- `count` counts tick samples only (a read-through sample must not raise `hits`), a missing tick
  stays in `ticks`, `refresh` still enters `held`.
- Disk `used_ratio` is `1 - available/total`.
Where 4.7 names no type or field, the tests say only what 4.7 says (questions are in the return note).
"""
from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import importlib
import inspect
import shutil
import socket
import time
from collections import namedtuple

import httpx
import pytest

from clockbot.profile import load
from clockbot.readings import MET, NOT_CHECKED, NOT_MET, OK, ReadingsSource, not_checked, ok

DU = namedtuple("DU", ["total", "used", "free"])


# ---- names, looked up per test ---------------------------------------------------------------

def need(obj, name, where):
    if not hasattr(obj, name):
        pytest.fail(f"{where}.{name} is missing (design map 4.7)")
    return getattr(obj, name)


async def maybe(x):
    return await x if inspect.isawaitable(x) else x


async def tick(src, now, clock=None):
    if clock is not None:
        clock.now = now
    await need(src, "tick", "ReadingsSource")(now)


# ---- fakes -----------------------------------------------------------------------------------

class FakeClock:
    def __init__(self, now=1000.0):
        self.now = now

    def __call__(self):
        return self.now


class FakeDriver:
    """`state(service)` answers a dict; `delay` makes it late; `fail` makes it raise."""

    def __init__(self, **state):
        self.state_dict = {"running": True, "starts_10m": 0, "oom": False, "memory_ratio": 0.4,
                           "last_change_at": 500.0, **state}
        self.delay = 0.0
        self.fail = None
        self.calls = 0

    async def state(self, service):
        self.calls += 1
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.fail:
            raise self.fail
        return dict(self.state_dict)


class Web:
    """One HTTP handler for every health host. `mode` per host name; `calls` per host."""

    def __init__(self):
        self.mode: dict[str, str] = {}
        self.delay: dict[str, float] = {}
        self.calls: dict[str, int] = {}
        self.timeouts: dict[str, dict] = {}
        self.queries: list[str] = []
        self.prom_value = 0.37

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        host = request.url.host
        self.calls[host] = self.calls.get(host, 0) + 1
        self.timeouts[host] = dict(request.extensions.get("timeout") or {})
        if host == "prom":
            self.queries.append(request.url.params.get("query", ""))
            return httpx.Response(200, json={"status": "success", "data": {
                "resultType": "vector",
                "result": [{"metric": {}, "value": [1000.0, str(self.prom_value)]}]}})
        if self.delay.get(host):
            await asyncio.sleep(self.delay[host])
        mode = self.mode.get(host, "up")
        if mode == "refused":
            raise httpx.ConnectError("refused", request=request) from ConnectionRefusedError(111, "refused")
        if mode == "dns":
            raise httpx.ConnectError("name", request=request) from socket.gaierror(-2, "no such name")
        if mode == "connect":
            raise httpx.ConnectError("unreachable", request=request)
        if mode == "timeout":
            raise httpx.ReadTimeout("slow", request=request)
        if mode == "500":
            return httpx.Response(500)
        return httpx.Response(200, text="ok")


BASE = """version: 1
app: {name: notes}
services:
  web:
    platform: {kind: docker, project: notes, service: web}
    health: "http://web:8000/healthz"
"""
TWO = BASE + """  db:
    platform: {kind: docker, project: notes, service: db}
    health: "http://db:8000/healthz"
"""
THREE = TWO + """  api:
    platform: {kind: docker, project: notes, service: api}
    health: "http://api:8000/healthz"
"""
WORKER_ONLY = """version: 1
app: {name: notes}
services:
  worker:
    platform: {kind: docker, project: notes, service: worker}
"""


def make(tmp_path, text=BASE, web=None, driver=None, clock=None, **kw):
    web = web or Web()
    driver = driver or FakeDriver()
    clock = clock or FakeClock(1000.0)
    path = tmp_path / "clockbot.yaml"
    path.write_text(text, encoding="utf-8")
    profile = load(path)
    http = httpx.AsyncClient(transport=httpx.MockTransport(web))
    src = ReadingsSource(profile, {"docker": driver}, http, clock=clock, **kw)
    return src, web, driver, clock


def closed_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


@contextlib.asynccontextmanager
async def listening():
    server = await asyncio.start_server(lambda r, w: w.close(), "127.0.0.1", 0)
    try:
        yield server.sockets[0].getsockname()[1]
    finally:
        server.close()
        await server.wait_closed()


# ---- constants and names ---------------------------------------------------------------------

def test_health_timeout_is_8_seconds():
    import clockbot.readings as pkg
    value = getattr(pkg, "HEALTH_TIMEOUT_S", None)
    if value is None:
        probe = importlib.import_module("clockbot.readings.probe")
        value = need(probe, "HEALTH_TIMEOUT_S", "clockbot.readings.probe")
    assert value == 8.0


async def test_health_probes_get_8_s_and_declared_probes_keep_their_own_limit(tmp_path):
    text = BASE + ('readings:\n  edge.probe:\n    probe: "http://edge:9000/ready"\n')
    src, web, _d, clock = make(tmp_path, text)
    await tick(src, 1000.0, clock)
    assert web.timeouts["web"].get("read") == 8.0, web.timeouts["web"]
    assert web.timeouts["web"].get("connect", 8.0) <= 8.0
    from clockbot.readings import PROBE_TIMEOUT_S
    assert web.timeouts["edge"].get("read") == PROBE_TIMEOUT_S, web.timeouts["edge"]


async def test_a_page_slower_than_8_s_reads_down_and_a_6_s_page_reads_up(tmp_path):
    """Real loopback servers (the MockTransport cannot elapse an httpx timeout). 6 s answers 200
    after about 6 s; 8.5 s never answers inside the limit."""
    async def slow(delay):
        async def handle(reader, writer):
            try:
                await reader.read(65536)
                await asyncio.sleep(delay)
                writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok")
                await writer.drain()
            except OSError:
                pass
            finally:
                writer.close()
        server = await asyncio.start_server(handle, "127.0.0.1", 0)
        return server, server.sockets[0].getsockname()[1]

    s6, p6 = await slow(6.0)
    s85, p85 = await slow(8.5)
    text = f"""version: 1
app: {{name: notes}}
services:
  fast:
    platform: {{kind: docker, project: notes, service: fast}}
    health: "http://127.0.0.1:{p6}/h"
  slow:
    platform: {{kind: docker, project: notes, service: slow}}
    health: "http://127.0.0.1:{p85}/h"
"""
    path = tmp_path / "c.yaml"
    path.write_text(text, encoding="utf-8")
    clock = FakeClock(1000.0)
    src = ReadingsSource(load(path), {"docker": FakeDriver()}, httpx.AsyncClient(), clock=clock)
    try:
        await tick(src, 1000.0, clock)
    finally:
        for s in (s6, s85):
            s.close()
    up, lat = src.read("fast.up"), src.read("fast.latency_s")
    assert up.state == OK and up.value == 1
    assert lat.state == OK and 5.5 <= lat.value <= 7.5, lat
    down = src.read("slow.up")
    assert down.state == OK and down.value == 0, down
    assert src.read("slow.latency_s").why == "timeout"


# ---- the cause of a failed probe (P5-5b) -----------------------------------------------------

@pytest.mark.parametrize("mode,cause", [("dns", "dns"), ("refused", "refused"), ("connect", "connect")])
async def test_value_cause_names_the_connect_failure(tmp_path, mode, cause):
    src, web, _d, clock = make(tmp_path)
    _d.state_dict["running"] = False        # map 1.6 (b2): all-dns with the service running is a lost attachment, blind
    web.mode["web"] = mode
    await tick(src, 1000.0, clock)
    up = src.read("web.up")
    assert up.state == OK and up.value == 0
    assert need(up, "cause", "Value") == cause


@pytest.mark.parametrize("mode", ["timeout", "500"])
async def test_timeouts_and_statuses_are_never_a_connect_cause(tmp_path, mode):
    src, web, _d, clock = make(tmp_path)
    web.mode["web"] = mode
    await tick(src, 1000.0, clock)
    up = src.read("web.up")
    assert up.state == OK and up.value == 0
    assert need(up, "cause", "Value") not in ("dns", "refused", "connect")


async def test_the_why_strings_stay_as_they_are(tmp_path):
    # The unit tests pin these: a connect failure's latency why is the exception name.
    src, web, _d, clock = make(tmp_path)
    web.mode["web"] = "refused"
    await tick(src, 1000.0, clock)
    assert src.read("web.latency_s").why == "ConnectError"
    web.mode["web"] = "timeout"
    await tick(src, 1010.0, clock)
    assert src.read("web.latency_s").why == "timeout"
    web.mode["web"] = "500"
    await tick(src, 1020.0, clock)
    assert src.read("web.latency_s").why == "http 500"


# ---- fixed ticks: tick time, tick_times, count, value_at -------------------------------------

async def test_every_sample_of_a_tick_carries_the_tick_time(tmp_path):
    src, _w, _d, clock = make(tmp_path)
    await tick(src, 1000.0, clock)
    await tick(src, 1010.0, clock)
    for name in ("web.up", "web.latency_s", "web.running", "web.memory_ratio"):
        assert src.read(name).at == 1010.0, name


def test_ticks_are_a_method_not_a_poll_once_alias():
    assert hasattr(ReadingsSource, "tick") and inspect.iscoroutinefunction(ReadingsSource.tick)
    assert hasattr(ReadingsSource, "run") and inspect.iscoroutinefunction(ReadingsSource.run)


async def test_tick_times_are_the_grid_in_the_half_open_window(tmp_path):
    src, _w, _d, clock = make(tmp_path)
    for t in (1000.0, 1010.0, 1020.0):
        await tick(src, t, clock)
    got = list(need(src, "tick_times", "ReadingsSource")(1000.0, 1020.0))
    assert got == [1010.0, 1020.0]  # (start, end]: start excluded, end included
    assert list(src.tick_times(1000.0, 1000.0)) == []


async def test_count_counts_tick_samples_and_keeps_a_missing_tick_in_the_denominator(tmp_path):
    src, web, _d, clock = make(tmp_path)
    for t, mode in ((1000.0, "up"), (1010.0, "refused"), (1020.0, "refused")):
        web.mode["web"] = mode
        await tick(src, t, clock)
    # 1030 is never ticked: a missed tick. The source learns of one from run(), which stamps the
    # grid time an overrun passed; this test has no loop, so it stamps it the same way.
    src.ticks.add(1030.0)
    web.mode["web"] = "refused"
    await tick(src, 1040.0, clock)
    src.set_probe_skip({"web": "free_hours"})
    await tick(src, 1050.0, clock)          # 1050 reads not_checked: never a hit
    src.set_probe_skip({})
    web.mode["web"] = "up"
    await tick(src, 1060.0, clock)
    hits, ticks = need(src, "count", "ReadingsSource")("web.up", "==", 0, 1000.0, 1060.0)
    assert (hits, ticks) == (3, 6)          # ticks 1010..1060 are scheduled; 1030 and 1050 are not hits


async def test_a_read_through_sample_never_raises_hits_but_still_enters_held(tmp_path):
    src, web, _d, clock = make(tmp_path)
    for t in (1000.0, 1010.0, 1020.0):
        await tick(src, t, clock)
    before = src.count("web.up", "==", 0, 1000.0, 1020.0)
    web.mode["web"] = "refused"
    clock.now = 1025.0
    await maybe(need(src, "refresh", "ReadingsSource")(["web.up"], 1025.0))
    after = src.count("web.up", "==", 0, 1000.0, 1020.0)
    assert before == after == (0, 2)        # known-bad: a refresh() sample between ticks raises hits
    assert src.count("web.up", "==", 0, 1000.0, 1025.0) == (0, 2)  # and 1025 is no scheduled tick
    # ... while held() proves from every sample, so a proven violation between ticks wins
    assert src.held("web.up", "==", 1, 5.0, 1025.0) == NOT_MET


async def test_value_at_is_the_last_tick_sample_at_most_two_polls_old(tmp_path):
    src, _w, _d, clock = make(tmp_path)
    await tick(src, 1000.0, clock)
    await tick(src, 1010.0, clock)
    value_at = need(src, "value_at", "ReadingsSource")
    assert value_at("web.up", 1015.0).at == 1010.0
    assert value_at("web.up", 1030.0).at == 1010.0          # exactly 2 x poll_s old: still answered
    assert value_at("web.up", 1030.5) is None               # older than 2 x poll_s
    assert value_at("web.up", 999.0) is None                # before the first sample
    clock.now = 1011.0
    await maybe(src.refresh(["web.up"], 1011.0))
    assert value_at("web.up", 1011.5).at == 1010.0          # the read-through sample is not a tick sample


# ---- hooks and run() -------------------------------------------------------------------------

async def test_hooks_run_after_the_samples_are_stored_with_the_tick_time(tmp_path):
    src, _w, _d, clock = make(tmp_path)
    seen = []

    async def hook(now):
        seen.append((now, src.read("web.up").at, src.read("web.up").state))

    need(src, "add_tick_hook", "ReadingsSource")(hook)
    await tick(src, 1000.0, clock)
    await tick(src, 1010.0, clock)
    assert seen == [(1000.0, 1000.0, OK), (1010.0, 1010.0, OK)]


async def _run_collecting(src, hits_wanted, limit_s=12.0, hook_delay=0.0, raise_first=False):
    ticks: list[float] = []
    calls = {"n": 0}

    async def hook(now):
        calls["n"] += 1
        if raise_first and calls["n"] == 1:
            raise RuntimeError("boom")
        ticks.append(now)

    src.add_tick_hook(hook)
    stop = asyncio.Event()
    task = asyncio.create_task(src.run(stop))
    deadline = time.monotonic() + limit_s
    while calls["n"] < hits_wanted and time.monotonic() < deadline and not task.done():
        await asyncio.sleep(0.02)
    died = task.done()
    stop.set()
    try:
        await asyncio.wait_for(task, 5.0)
    except Exception:
        pass
    return ticks, calls["n"], died


async def test_run_keeps_fixed_ticks_even_when_each_poll_takes_half_a_period(tmp_path):
    """Known-bad: "poll, then wait" drifts to poll + wait per period and leaves the grid."""
    src, web, _d, _c = make(tmp_path, clock=time.time, poll_s=0.2, deadline_s=0.18)
    web.delay["web"] = 0.1
    ticks, n, died = await _run_collecting(src, 7)
    assert not died and n >= 6, f"run() made {n} ticks"
    t0 = ticks[0]
    for i, t in enumerate(ticks[:6]):
        steps = (t - t0) / 0.2
        assert round(steps) == i and abs(steps - round(steps)) < 0.25, (i, steps, ticks)


async def test_an_overrun_tick_is_skipped_never_stacked(tmp_path):
    src, web, _d, _c = make(tmp_path, clock=time.time, poll_s=0.2, deadline_s=0.8)
    web.delay["web"] = 0.45        # every poll overruns the next grid point
    ticks, n, died = await _run_collecting(src, 4, limit_s=15.0)
    assert not died and n >= 3, f"run() made {n} ticks"
    t0 = ticks[0]
    for t in ticks[1:]:
        steps = (t - t0) / 0.2
        assert abs(steps - round(steps)) < 0.25, ("off the grid", ticks)
    gaps = [b - a for a, b in zip(ticks, ticks[1:])]
    assert min(gaps) >= 0.4 - 0.05, ("a skipped tick must be left out, not caught up", gaps)


async def test_a_raising_hook_does_not_end_run(tmp_path):
    src, _w, _d, _c = make(tmp_path, clock=time.time, poll_s=0.2, deadline_s=0.18)
    ticks, n, died = await _run_collecting(src, 4, raise_first=True)
    assert not died, "run() ended on a raising hook"
    assert n >= 4, f"only {n} hook calls: the clock must go on after a raising hook"


# ---- H2: one 9 s deadline for the whole tick -------------------------------------------------

async def test_three_slow_services_end_one_tick_inside_9_s_with_every_value_present(tmp_path):
    """Probe 8 s plus state 5 s per service. Inside a service the probe and the driver state run at
    once, so the tick takes 8 s, not 13 (known-bad: probe then state in sequence)."""
    src, web, driver, clock = make(tmp_path, THREE)
    for host in ("web", "db", "api"):
        web.delay[host] = 7.8       # a page at exactly 8.0 s ties with the 8 s limit; 7.8 s is "probe 8 s" with margin
    driver.delay = 4.8          # the driver state has its own 5 s limit; 5.0 s would tie with it
    started = time.monotonic()
    await tick(src, 1000.0, clock)
    took = time.monotonic() - started
    assert took < 9.5, f"the tick took {took:.1f} s: the probe and the state ran one after the other"
    assert took > 7.5, "the fake probes did not run"
    for sid in ("web", "db", "api"):
        assert src.read(f"{sid}.up").state == OK and src.read(f"{sid}.up").value == 1, sid
        assert src.read(f"{sid}.latency_s").state == OK, sid
        assert src.read(f"{sid}.running").state == OK and src.read(f"{sid}.running").value == 1, sid


async def test_a_source_past_the_deadline_reads_not_checked_with_why_timeout(tmp_path):
    src, web, driver, clock = make(tmp_path, TWO)
    driver.delay = 40.0                     # the state never answers inside the tick
    web.delay["db"] = 40.0                  # nor does db's health page
    started = time.monotonic()
    await tick(src, 1000.0, clock)
    took = time.monotonic() - started
    assert took < 10.5, f"the tick took {took:.1f} s: the deadline is 9 s for the whole tick"
    running = src.read("web.running")
    assert running.state == NOT_CHECKED and running.why == "timeout", running
    late_probe = src.read("db.up")      # map 1.7/286: a page slower than 8 s reads up 0 (its own limit is inside the 9 s)
    assert late_probe.state == OK and late_probe.value == 0, late_probe
    late_state = src.read("db.running")
    assert late_state.state == NOT_CHECKED and late_state.why == "timeout", late_state
    assert src.read("web.up").state == OK and src.read("web.up").value == 1  # the fast one is kept


async def test_deadline_is_a_constructor_argument(tmp_path):
    src, web, _d, clock = make(tmp_path, clock=FakeClock(1000.0), poll_s=1.0, deadline_s=0.3)
    web.delay["web"] = 5.0
    started = time.monotonic()
    await tick(src, 1000.0, clock)
    assert time.monotonic() - started < 1.5
    assert src.read("web.up").state == NOT_CHECKED


# ---- the 45 s gate, in fake time --------------------------------------------------------------

@pytest.mark.parametrize("phase", [0.5, 1.5, 2.5, 3.5, 4.5, 5.5, 6.5, 7.5, 8.5, 9.5])
async def test_a_kill_is_proven_down_by_a_tick_at_most_30_s_after_it(tmp_path, phase):
    """Ticks on the fixed grid; the app dies `phase` seconds after a tick's probe answered. The
    first tick where held(up == 0, 20) reads MET must be at most K + 30 (the tick then returns by
    K + 39, inside the 45 s gate)."""
    src, web, _d, clock = make(tmp_path)
    t = 1000.0
    for _ in range(7):                        # 1000..1060, all healthy
        await tick(src, t, clock)
        t += 10.0
    kill = 1060.0 + phase
    web.mode["web"] = "refused"
    first_met = None
    while t <= kill + 60.0:
        await tick(src, t, clock)
        if first_met is None and src.held("web.up", "==", 0, 20.0, t) == MET:
            first_met = t
        t += 10.0
    assert first_met is not None, "never proven down"
    assert first_met - kill > 20.0, "proof earlier than 20 s of down samples: the check proves nothing"
    assert first_met - kill <= 30.0, f"proof at K+{first_met - kill:.1f}: a drifting cadence misses 45 s"


# ---- M9: the blind verdict, through the readings ---------------------------------------------

async def blind_value(src):
    return src.read("clockbot.blind")


async def test_a_stopped_one_service_app_is_not_blind(tmp_path):
    """Every probe fails with dns and the agent is reachable, but the driver says the service is
    not running: that is a real outage. Known-bad: the lead's DNS-of-the-first-host control, which
    fails the same way and makes the tick blind."""
    async with listening() as port:
        driver = FakeDriver(running=False)
        src, web, _d, clock = make(tmp_path, driver=driver, control=("tcp", "127.0.0.1", port))
        web.mode["web"] = "dns"
        await tick(src, 1000.0, clock)
        up = src.read("web.up")
        assert up.state == OK and up.value == 0, "a stopped app must read down, not blind"
        assert (await blind_value(src)).value == 0


@pytest.mark.parametrize("with_control", ["no control", "control reachable"])
async def test_attachment_lost_is_blind(tmp_path, with_control):
    """Every probe fails with dns while the driver says the container is running: Clockbot lost its
    network. (b2) needs no control probe, and a reachable agent does not undo it."""
    async with listening() as port:
        control = ("tcp", "127.0.0.1", port) if with_control == "control reachable" else None
        src, web, _d, clock = make(tmp_path, driver=FakeDriver(running=True), control=control)
        web.mode["web"] = "dns"
        await tick(src, 1000.0, clock)
        up = src.read("web.up")
        assert up.state == NOT_CHECKED and up.why == "watcher_blind", up    # known-bad: ok 0
        assert src.read("web.latency_s").state == NOT_CHECKED
        assert src.read("web.latency_s").why == "watcher_blind"
        assert (await blind_value(src)).value == 1


async def test_every_probe_refused_and_the_agent_unreachable_is_blind(tmp_path):
    src, web, _d, clock = make(tmp_path, TWO, control=("tcp", "127.0.0.1", closed_port()))
    web.mode["web"] = web.mode["db"] = "refused"
    await tick(src, 1000.0, clock)
    for sid in ("web", "db"):
        assert src.read(f"{sid}.up").state == NOT_CHECKED
        assert src.read(f"{sid}.up").why == "watcher_blind"
    assert (await blind_value(src)).value == 1


async def test_refused_with_a_reachable_agent_is_a_plain_outage(tmp_path):
    async with listening() as port:
        src, web, _d, clock = make(tmp_path, control=("tcp", "127.0.0.1", port))
        web.mode["web"] = "refused"
        await tick(src, 1000.0, clock)
        assert src.read("web.up").state == OK and src.read("web.up").value == 0
        assert (await blind_value(src)).value == 0


@pytest.mark.parametrize("mode", ["timeout", "500"])
async def test_timeouts_and_statuses_are_never_blind_even_with_the_agent_unreachable(tmp_path, mode):
    src, web, _d, clock = make(tmp_path, control=("tcp", "127.0.0.1", closed_port()))
    web.mode["web"] = mode
    await tick(src, 1000.0, clock)
    assert src.read("web.up").state == OK and src.read("web.up").value == 0
    assert (await blind_value(src)).value == 0


async def test_one_service_that_answers_means_not_blind(tmp_path):
    src, web, _d, clock = make(tmp_path, TWO, control=("tcp", "127.0.0.1", closed_port()))
    web.mode["web"] = "refused"             # db still answers
    await tick(src, 1000.0, clock)
    assert src.read("web.up").state == OK and src.read("web.up").value == 0
    assert src.read("db.up").value == 1
    assert (await blind_value(src)).value == 0


async def test_an_app_with_no_health_service_is_never_blind(tmp_path):
    src, _w, _d, clock = make(tmp_path, WORKER_ONLY, control=("tcp", "127.0.0.1", closed_port()))
    await tick(src, 1000.0, clock)
    assert (await blind_value(src)).value == 0


async def test_with_no_control_only_the_dns_rule_can_make_a_tick_blind(tmp_path):
    src, web, _d, clock = make(tmp_path, control=None, driver=FakeDriver(running=True))
    web.mode["web"] = "refused"
    await tick(src, 1000.0, clock)
    assert src.read("web.up").state == OK and src.read("web.up").value == 0
    assert (await blind_value(src)).value == 0


async def test_a_declared_probe_that_fails_to_connect_is_also_rewritten(tmp_path):
    text = BASE + ('readings:\n  edge.probe:\n    probe: "http://edge:9000/ready"\n')
    src, web, _d, clock = make(tmp_path, text, control=("tcp", "127.0.0.1", closed_port()))
    web.mode["web"] = web.mode["edge"] = "refused"
    await tick(src, 1000.0, clock)
    edge = src.read("edge.probe")
    assert edge.state == NOT_CHECKED and edge.why == "watcher_blind", edge


async def test_blind_clears_the_moment_the_probes_answer_again(tmp_path):
    src, web, _d, clock = make(tmp_path, control=("tcp", "127.0.0.1", closed_port()))
    web.mode["web"] = "refused"
    await tick(src, 1000.0, clock)
    assert src.read("web.up").why == "watcher_blind"
    web.mode["web"] = "up"
    await tick(src, 1010.0, clock)
    assert src.read("web.up").state == OK and src.read("web.up").value == 1
    assert (await blind_value(src)).value == 0


async def test_a_blind_tick_is_not_a_down_sample_and_not_a_hit(tmp_path):
    src, web, _d, clock = make(tmp_path, control=("tcp", "127.0.0.1", closed_port()))
    web.mode["web"] = "refused"
    for t in (1000.0, 1010.0, 1020.0, 1030.0):
        await tick(src, t, clock)
    assert src.held("web.up", "==", 0, 20.0, 1030.0) != MET   # blind ticks prove nothing
    assert src.count("web.up", "==", 0, 1000.0, 1030.0) == (0, 3)   # blind ticks: not hits, still ticks


async def test_a_read_through_probe_during_a_blind_tick_gets_the_same_rewrite(tmp_path):
    src, web, _d, clock = make(tmp_path, control=("tcp", "127.0.0.1", closed_port()))
    web.mode["web"] = "refused"
    await tick(src, 1000.0, clock)
    clock.now = 1004.0
    await maybe(need(src, "refresh", "ReadingsSource")(["web.up"], 1004.0))
    v = src.read("web.up")
    assert v.state == NOT_CHECKED and v.why == "watcher_blind", v


def test_judge_exists_with_the_stated_signature():
    blind = importlib.import_module("clockbot.readings.blind")
    judge = need(blind, "judge", "clockbot.readings.blind")
    assert list(inspect.signature(judge).parameters)[:3] == ["probes", "running", "control_ok"]


def _judge():
    blind = importlib.import_module("clockbot.readings.blind")
    return need(blind, "judge", "clockbot.readings.blind")


def _up(sid, value, cause):
    v = ok(f"{sid}.up", value, "probe", 1000.0)
    try:
        return dataclasses.replace(v, cause=cause)
    except TypeError:
        pytest.fail("Value has no `cause` field (design map 4.7, P5-5b)")


def _run(sid, value):
    return None if value is None else ok(f"{sid}.running", value, "runtime", 1000.0)


# judge(probes, running, control_ok): probes = service id -> its `up` Value (health services only);
# running = service id -> its `running` Value or None; control_ok True / False / None (lead's answer Q2).
@pytest.mark.parametrize("probes,running,control,blind,label", [
    ({"web": ("dns", 0)}, {"web": 0}, True, False, "a stopped one-service app, agent reachable"),
    ({"web": ("dns", 0)}, {"web": 1}, True, True, "attachment lost, agent reachable"),
    ({"web": ("dns", 0)}, {"web": 1}, None, True, "attachment lost, no control probe"),
    ({"web": ("dns", 0)}, {"web": 1}, False, True, "attachment lost, agent unreachable"),
    ({"web": ("dns", 0)}, {"web": None}, None, False, "dns but the driver could not say running"),
    ({"web": ("refused", 0), "db": ("refused", 0)}, {"web": 1, "db": 1}, False, True, "all refused, agent unreachable"),
    ({"web": ("refused", 0)}, {"web": 1}, True, False, "refused, agent reachable"),
    ({"web": ("refused", 0)}, {"web": 1}, None, False, "refused, no control probe"),
    ({"web": ("connect", 0)}, {"web": 1}, False, True, "any connect-class cause counts"),
    ({"web": (None, 0)}, {"web": 1}, False, False, "timeouts never"),
    ({"web": (None, 0), "db": ("refused", 0)}, {"web": 1, "db": 1}, False, False, "a timeout among refusals"),
    ({"web": ("refused", 0), "db": (None, 1)}, {"web": 1, "db": 1}, False, False, "one service answers"),
    ({}, {}, False, False, "no service has health"),
])
def test_judge_truth_table(probes, running, control, blind, label):
    judge = _judge()
    p = {sid: _up(sid, val, cause) for sid, (cause, val) in probes.items()}
    r = {sid: _run(sid, val) for sid, val in running.items()}
    assert judge(p, r, control) is blind, label


def test_judge_known_bad_the_dns_of_the_first_host_control_would_call_a_stopped_app_blind():
    # With the lead's first plan (a DNS lookup as the second control) the stopped one-service app
    # reads blind: its own name no longer resolves. judge must say not blind.
    assert _judge()({"web": _up("web", 0, "dns")}, {"web": _run("web", 0)}, True) is False


# ---- set_probe_skip (M5's hook into the readings) --------------------------------------------

async def test_a_skipped_probe_makes_no_http_call_and_reads_why_free_hours(tmp_path):
    src, web, _d, clock = make(tmp_path, TWO)
    need(src, "set_probe_skip", "ReadingsSource")({"web": "free_hours"})
    await tick(src, 1000.0, clock)
    assert web.calls.get("web", 0) == 0, "a skipped service was probed"   # known-bad: a call is made
    assert web.calls.get("db", 0) == 1
    for name in ("web.up", "web.latency_s"):
        v = src.read(name)
        assert v.state == NOT_CHECKED and v.why == "free_hours", (name, v)
    assert src.read("db.up").value == 1


async def test_clearing_the_skip_probes_again(tmp_path):
    src, web, _d, clock = make(tmp_path)
    src.set_probe_skip({"web": "free_hours"})
    await tick(src, 1000.0, clock)
    src.set_probe_skip({})
    await tick(src, 1010.0, clock)
    assert web.calls.get("web", 0) == 1
    assert src.read("web.up").state == OK


# ---- the runtime readings that 4.7 adds ------------------------------------------------------

async def test_read_answers_acting_asleep_and_release_at(tmp_path):
    driver = FakeDriver(acting=True, asleep=False, release_at=1234.0)
    src, _w, _d, clock = make(tmp_path, driver=driver)
    await tick(src, 1000.0, clock)
    acting, asleep, rel = src.read("web.acting"), src.read("web.asleep"), src.read("web.release_at")
    assert acting.state == OK and acting.value == 1 and acting.trust == "TRUSTED"   # bool -> int
    assert asleep.state == OK and asleep.value == 0
    assert rel.state == OK and rel.value == 1234.0


async def test_acting_that_is_not_a_bool_or_number_is_never_read_as_1(tmp_path):
    driver = FakeDriver(acting="yes")
    src, _w, _d, clock = make(tmp_path, driver=driver)
    await tick(src, 1000.0, clock)
    v = src.read("web.acting")
    assert not (v.state == OK and v.value == 1), v     # known-bad: "yes" read as 1


async def test_a_reading_the_driver_leaves_out_is_not_checked(tmp_path):
    src, _w, _d, clock = make(tmp_path)    # the default state has no acting, asleep or release_at
    await tick(src, 1000.0, clock)
    for name in ("web.acting", "web.asleep", "web.release_at"):
        assert src.read(name).state == NOT_CHECKED, name


async def test_the_added_readings_cannot_be_named_in_a_file(tmp_path):
    from clockbot.profile import ProfileError
    for name in ("web.acting", "web.asleep", "web.release_at", "clockbot.blind"):
        path = tmp_path / "c.yaml"
        path.write_text(BASE + f'impact:\n  - {{reading: "{name}", op: "==", value: 0}}\n',
                        encoding="utf-8")
        with pytest.raises(ProfileError):
            load(path)


# ---- disks (P5-5b) ---------------------------------------------------------------------------

DISK_TEXT = BASE + ('impact:\n  - {reading: "disk./var/log/notes.used_ratio", op: "<", value: 0.9}\n')


async def test_disk_used_ratio_is_one_minus_available_over_total(tmp_path, monkeypatch):
    """A disk with 5 % reserved for root: 100 total, 90 used (total - free-for-root), 5 available
    to us. used/total reads 0.90; the contract reads 0.95 (departure 14)."""
    monkeypatch.setattr(shutil, "disk_usage", lambda p: DU(100.0, 90.0, 5.0))
    src, _w, _d, clock = make(tmp_path, DISK_TEXT)
    await tick(src, 1000.0, clock)
    v = src.read("disk./var/log/notes.used_ratio")
    assert v.state == OK and v.value == pytest.approx(0.95), v   # known-bad: 0.90


async def test_builtin_disks_are_declared_disk_paths(tmp_path, monkeypatch):
    monkeypatch.setattr(shutil, "disk_usage", lambda p: DU(10.0, 4.2, 5.8))
    text = BASE + ("alerts:\n  sources:\n    - id: builtin\n      kind: builtin\n      rules: on\n"
                   '      disks: ["/srv/data"]\n')
    src, _w, _d, clock = make(tmp_path, text)
    await tick(src, 1000.0, clock)
    v = src.read("disk./srv/data.used_ratio")
    assert v.state == OK and v.value == pytest.approx(0.42), v


async def test_a_kit_disk_is_asked_of_prometheus_in_one_query_and_never_read_locally(tmp_path, monkeypatch):
    def local(path):
        raise AssertionError(f"a kit disk was read from the local disk: {path}")

    monkeypatch.setattr(shutil, "disk_usage", local)
    text = BASE + ("prometheus: {url: \"http://prom:9090\"}\n"
                   "alerts:\n  sources:\n    - id: builtin\n      kind: builtin\n      rules: on\n"
                   '      disks: [{path: "/", from: kit}]\n')
    src, web, _d, clock = make(tmp_path, text)
    web.prom_value = 0.37
    await tick(src, 1000.0, clock)
    v = src.read("disk./.used_ratio")
    assert v.state == OK and v.value == pytest.approx(0.37) and v.trust == "TRUSTED", v
    squeezed = [q.replace(" ", "") for q in web.queries]
    want = ('1-max(node_filesystem_avail_bytes{mountpoint="/"})/'
            'max(node_filesystem_size_bytes{mountpoint="/"})')
    assert want in squeezed, web.queries
