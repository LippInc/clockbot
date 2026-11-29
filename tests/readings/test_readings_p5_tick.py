"""P5-5a, the tick: fixed ticks, the whole-tick deadline, the blind rewrite, hooks, `count`,
`value_at`, `tick_times`, `refresh`, `set_probe_skip`, z13 sampling through the source, and the
p4 re-review's four ring/disk gaps (L2, L3, L4, L7).

Time-shaped tests run on a virtual-time event loop (`VirtualLoop`): a sleep costs no real time and
the loop's clock is the only clock, so a 9 s deadline, a 25 s hook and a 60 s kill drill all run
in milliseconds and exactly. Fakes only: httpx MockTransport, async fake drivers, a fake tail.

Each guard has a known-bad: either a variant class here that the same check must refuse
(`PollThenWait`, `Sequential...`, `Queueing...`), or a planted one-line fault in the product shown
red in the lane's return note.
"""
from __future__ import annotations

import asyncio
import logging
import shutil
import socket
import threading
import time
from collections import namedtuple
from types import SimpleNamespace

import httpx
import pytest

from clockbot.profile import load
from clockbot.readings import (
    BLIND_READING, CONTROL_TIMEOUT_S, HEALTH_TIMEOUT_S, MET, NOT_CHECKED, NOT_MET, OK, POLL_S,
    TICK_DEADLINE_S, ReadingsSource, Rings, not_checked, ok)
from clockbot.readings import host as host_mod
from clockbot.readings import probe as probe_mod
from clockbot.readings import source as source_mod
from clockbot.readings.runtime import RUNTIME_KEYS

BASE_T = 1_000_000.0  # the fake wall clock's origin; the virtual loop's time is added to it


# ---- the virtual-time loop ------------------------------------------------------------------

class VirtualLoop(asyncio.SelectorEventLoop):
    """An event loop whose time only moves when every task is waiting on a timer: the select call
    that would sleep for `timeout` advances the loop's clock by `timeout` instead. Nothing here
    does real I/O except the loop's own wake-up socket, so no source may use a thread."""

    def __init__(self):
        super().__init__()
        self._virtual = 0.0
        real_select = self._selector.select

        def select(timeout=None):
            events = real_select(0)
            if events:
                return events
            if timeout is None:
                return real_select(0.005)
            if timeout > 0:
                self._virtual += timeout
            return events

        self._selector.select = select

    def time(self) -> float:
        return self._virtual


def vrun(main):
    """Run `async main(loop)` to the end on a fresh virtual loop and return its result."""
    loop = VirtualLoop()
    try:
        return loop.run_until_complete(main(loop))
    finally:
        pending = [t for t in asyncio.all_tasks(loop) if not t.done()]
        for t in pending:
            t.cancel()
        if pending:
            loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
        loop.close()


# ---- fakes ----------------------------------------------------------------------------------

def yaml_of(services: dict[str, str | None], extra: str = "") -> str:
    """A setup file with `services`: id to its health URL (None = no health)."""
    out = ["version: 1", "app:", "  name: notes", "services:"]
    for sid, health in services.items():
        out.append(f"  {sid}:")
        out.append(f"    platform: {{kind: docker, project: notes, service: {sid}}}")
        if health:
            out.append(f'    health: "{health}"')
    return "\n".join(out) + "\n" + extra


def profile_of(tmp_path, text: str):
    path = tmp_path / "clockbot.yaml"
    path.write_text(text, encoding="utf-8")
    return load(path)


THREE = {"web": "http://web:8000/healthz", "api": "http://api:8000/healthz",
         "db": "http://db:8000/healthz"}

STATE = {"running": True, "starts_10m": 0, "oom": False, "memory_ratio": 0.4,
         "last_change_at": 900.0, "acting": False, "asleep": False, "release_at": 800.0}


class Driver:
    """An async driver: `state` takes `delay` seconds, then answers `state` (a dict)."""

    def __init__(self, delay: float = 0.0, state: dict | None = None):
        self.delay = delay
        self.dict = dict(STATE if state is None else state)
        self.calls = 0

    async def state(self, service):
        self.calls += 1
        if self.delay:
            await asyncio.sleep(self.delay)
        return dict(self.dict)


def http_of(handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def dns_error(request):
    exc = httpx.ConnectError("name resolution failed", request=request)
    exc.__cause__ = socket.gaierror(-2, "Name or service not known")
    raise exc


def refused_error(request):
    exc = httpx.ConnectError("connection refused", request=request)
    exc.__cause__ = ConnectionRefusedError(111, "refused")
    raise exc


def make_source(profile, handler, driver=None, loop=None, **kw) -> ReadingsSource:
    """A source on `handler` and `driver`; with a virtual `loop` the clock is that loop's time."""
    clock = (lambda: BASE_T + loop.time()) if loop is not None else (lambda: BASE_T)
    kw.setdefault("log_tail", NoTail())
    return ReadingsSource(profile, {"docker": driver if driver is not None else Driver()},
                          http_of(handler), clock=clock, **kw)


class NoTail:
    def lines(self, service, since):
        return []


def ok_handler(request):
    return httpx.Response(200)


async def run_ticks(src, loop, seconds: float):
    """`src.run` for `seconds` of virtual time; returns after it stops."""
    stop = asyncio.Event()
    task = asyncio.ensure_future(src.run(stop))
    await asyncio.sleep(seconds)
    stop.set()
    await asyncio.wait_for(task, 30)


def sample_at(src, name):
    top = src.rings.ring(name).newest()
    return None if top is None else top[1]


# ---- the numbers ----------------------------------------------------------------------------

def test_the_tick_numbers_are_the_maps():
    assert POLL_S == 10.0          # map 1.7: tick 10 s
    assert TICK_DEADLINE_S == 9.0  # map 1.7: poll deadline 9 s
    assert HEALTH_TIMEOUT_S == 8.0 and CONTROL_TIMEOUT_S == 3.0
    from clockbot.readings.runtime import STATE_TIMEOUT_S
    assert STATE_TIMEOUT_S == 5.0
    s = make_source(SimpleNamespace(services={}, readings={}, impact=[], actions={}, alerts=None),
                    ok_handler)
    assert s.poll_s == 10.0 and s.deadline_s == 9.0 and s.control is None


def test_a_bad_poll_period_deadline_or_control_is_refused_naming_the_limit(tmp_path):
    profile = profile_of(tmp_path, yaml_of({"web": THREE["web"]}))
    for kw, word in (({"poll_s": 0}, "poll_s"), ({"deadline_s": -1}, "deadline_s"),
                     ({"control": ("udp", "agent", 7100)}, "control"),
                     ({"control": ("tcp", "agent", 70000)}, "1 to 65535"),
                     ({"control": "agent:7100"}, "control")):
        with pytest.raises(ValueError, match=word):
            make_source(profile, ok_handler, **kw)


# ---- fixed ticks ----------------------------------------------------------------------------

class PollThenWait(ReadingsSource):
    """Known-bad: the old loop, poll and then wait a whole period, so the cadence drifts by the
    time each poll takes."""

    async def run(self, stop_event):
        while not stop_event.is_set():
            await self.tick(self.clock())
            try:
                await asyncio.wait_for(stop_event.wait(), self.poll_s)
            except (asyncio.TimeoutError, TimeoutError):
                pass


class QueueingRun(ReadingsSource):
    """Known-bad: an overrun tick is made up for at once, the missed ticks run back to back."""

    async def run(self, stop_event):
        loop = asyncio.get_running_loop()
        due = loop.time()
        while not stop_event.is_set():
            await self.tick(self.clock())
            due += self.poll_s
            while due <= loop.time():
                await self.tick(self.clock())  # catch up, one after another
                due += self.poll_s
            try:
                await asyncio.wait_for(stop_event.wait(), max(0.0, due - loop.time()))
            except (asyncio.TimeoutError, TimeoutError):
                pass


def start_times(cls, tmp_path, probe_s: float, seconds: float, hook_s=None, hook_first_only=True):
    """The virtual start time of every tick `cls.run` makes in `seconds` (and the stamps)."""
    profile = profile_of(tmp_path, yaml_of({"web": THREE["web"]}))

    async def main(loop):
        async def handler(request):
            await asyncio.sleep(probe_s)
            return httpx.Response(200)

        client = http_of(handler)
        src = cls(profile, {"docker": Driver()}, client, clock=lambda: BASE_T + loop.time(),
                  log_tail=NoTail())
        starts, stamps = [], []
        orig = src.tick

        async def tick(now):
            starts.append(loop.time())
            stamps.append(now)
            await orig(now)

        src.tick = tick

        if hook_s is not None:
            calls = {"n": 0}

            async def slow_hook(now):
                calls["n"] += 1
                if not hook_first_only or calls["n"] == 1:
                    await asyncio.sleep(hook_s)

            src.add_tick_hook(slow_hook)
        await run_ticks(src, loop, seconds)
        return starts, stamps, src

    return vrun(main)


def assert_fixed_grid(starts, period=10.0):
    """Every tick starts a whole number of periods after the first, never later and never early."""
    for s in starts:
        k = round((s - starts[0]) / period)
        assert abs(s - (starts[0] + k * period)) < 1e-6, f"tick at {s} is off the {period} s grid"


def test_ticks_fall_on_a_fixed_grid_and_every_sample_carries_the_tick_time(tmp_path):
    starts, stamps, src = start_times(ReadingsSource, tmp_path, probe_s=6.0, seconds=55.0)
    assert starts == [0.0, 10.0, 20.0, 30.0, 40.0, 50.0]
    assert stamps == [BASE_T + s for s in starts]
    assert_fixed_grid(starts)
    up = src.rings.ring("web.up").tick_samples()
    assert [at for at, _ in up] == stamps  # each tick's samples are stamped with its start...
    for name in ("web.up", "web.latency_s", "web.running", "clockbot.blind"):
        assert [v.at for _at, v in src.rings.ring(name).tick_samples()] == stamps


def test_known_bad_poll_then_wait_drifts_off_the_grid(tmp_path):
    starts, _stamps, _src = start_times(PollThenWait, tmp_path, probe_s=6.0, seconds=55.0)
    assert starts[:3] == [0.0, 16.0, 32.0]
    with pytest.raises(AssertionError, match="off the 10.0 s grid"):
        assert_fixed_grid(starts)


def test_an_overrun_tick_is_skipped_and_never_queued(tmp_path):
    # The first tick's hook runs 25 s: the ticks due at 10 and 20 passed. They are skipped; the
    # next tick is the one due at 30, then 40.
    starts, _stamps, src = start_times(ReadingsSource, tmp_path, probe_s=0.0, seconds=45.0,
                                       hook_s=25.0)
    assert starts == [0.0, 30.0, 40.0]
    assert_fixed_grid(starts)
    # ...and the skipped ones stay scheduled ticks: `ticks` counts them.
    assert src.tick_times(BASE_T - 1, BASE_T + 45) == [BASE_T + t for t in (0, 10, 20, 30, 40)]


def test_known_bad_a_queued_overrun_makes_up_the_missed_ticks(tmp_path):
    starts, _stamps, _src = start_times(QueueingRun, tmp_path, probe_s=0.0, seconds=45.0,
                                        hook_s=25.0)
    assert starts[:3] == [0.0, 25.0, 25.0] and starts != [0.0, 30.0, 40.0]


# ---- the 45 s kill drill --------------------------------------------------------------------

def kill_drill(cls, tmp_path, phases=20, jitter=0.0, seed=7, step=None, readthrough_s=None,
               refuse=False, state_s=0.0, starve_s=0.0, starve_ticks=()):
    """The map's 1.8 arithmetic in fake time: the app answers until `K`, then hangs. `K` is swept
    over a whole tick period. Returns (worst MET tick offset from K, worst tick-return offset),
    where MET is `held(up == 0, 20)` at a tick's own time. With `jitter`, every read of the wall
    clock is off by up to that many seconds either way (a real clock read at a tick's start is
    never exact), so a source that stamps ticks with `clock()` stamps them off the grid.
    `step=(at_s, d)` moves the wall clock forward `d` seconds at loop time `at_s` (a clock step).
    `readthrough_s` makes a `refresh(["web.up"], clock())` land that many seconds into every tick
    (the W1 read-through, stamped on the wall clock). `refuse` makes the dead app refuse at once
    instead of hanging; `state_s` is how long the driver's `state()` takes. `starve_s` blocks the
    loop that long just before each tick whose number is in `starve_ticks` (a starved loop: the
    tick starts late, the clock is fine)."""
    import random
    rnd = random.Random(seed)
    profile = profile_of(tmp_path, yaml_of({"web": THREE["web"]}))
    worst_met, worst_return = [], []
    for i in range(phases):
        kill = 5.0 + i * (POLL_S / phases)

        async def main(loop, kill=kill):
            offset = {"s": 0.0}

            async def handler(request):
                if loop.time() >= kill:
                    if refuse:
                        refused_error(request)
                    await asyncio.sleep(3600)  # hung: the 8 s health deadline gives `up 0`
                return httpx.Response(200)

            def clock():
                return BASE_T + loop.time() + offset["s"] + rnd.uniform(-jitter, jitter)

            src = cls(profile, {"docker": Driver(delay=state_s)}, http_of(handler),
                      clock=clock, log_tail=NoTail())
            found = {}
            orig = src.tick
            ticks_seen = {"n": 0}

            async def through():
                await asyncio.sleep(readthrough_s)
                await src.refresh(["web.up"], clock())

            async def tick(now):
                if readthrough_s is not None:
                    asyncio.ensure_future(through())
                ticks_seen["n"] += 1
                await orig(now)
                if "met" in found and "ret" not in found:
                    found["ret"] = loop.time() - kill

            async def hook(now):
                if "met" not in found and src.held("web.up", "==", 0, 20, now=now) == MET:
                    found["met"] = (now - BASE_T - offset["s"]) - kill  # the stamp, in loop time

            if step is not None:
                loop.call_at(step[0], lambda: offset.__setitem__("s", step[1]))
            for k in starve_ticks:  # block the loop just before tick k is due
                loop.call_at(POLL_S * k - 0.01, lambda: setattr(loop, "_virtual", loop._virtual + starve_s))

            src.tick = tick
            src.add_tick_hook(hook)
            await run_ticks(src, loop, kill + 70)
            return found

        found = vrun(main)
        assert "met" in found and "ret" in found, f"never MET for kill at {kill}"
        worst_met.append(found["met"])
        worst_return.append(found["ret"])
    return max(worst_met), max(worst_return)


def test_a_killed_app_reads_held_down_by_k_plus_30_and_the_tick_returns_by_k_plus_39(tmp_path):
    met, ret = kill_drill(ReadingsSource, tmp_path)
    assert met <= 30.0, f"held(up == 0, 20) first MET {met:.1f} s after the kill"
    assert ret <= 39.0, f"that tick returned {ret:.1f} s after the kill"


@pytest.mark.parametrize("jitter", [0.002, 0.01])
def test_a_jittered_clock_cannot_push_the_kill_alert_past_45_s(tmp_path, jitter):
    # A real clock read at a tick's start is off by milliseconds. Stamped from it, two ticks land
    # a few microseconds under 20 s apart in about one kill in three, `held(up == 0, 20)` then
    # falls back on the last good tick and the kill is seen a tick late (K+48). Grid stamps keep
    # every window exact: every one of 40 kill phases pages by K+30 and the tick returns by K+39.
    met, ret = kill_drill(ReadingsSource, tmp_path, phases=40, jitter=jitter)
    assert met <= 30.0, f"held(up == 0, 20) first MET {met:.2f} s after the kill"
    assert ret <= 39.0 and ret <= 45.0, f"that tick returned {ret:.2f} s after the kill"


class StampsFromTheClock(ReadingsSource):
    """Known-bad: each tick is stamped with `clock()` at its start, as the first build did."""

    async def run(self, stop_event):
        loop = asyncio.get_running_loop()
        due = loop.time()
        while not stop_event.is_set():
            await self.tick(self.clock())
            due += self.poll_s
            try:
                await asyncio.wait_for(stop_event.wait(), max(0.0, due - loop.time()))
            except (asyncio.TimeoutError, TimeoutError):
                pass


def test_known_bad_stamps_read_off_a_jittered_clock_alert_late(tmp_path):
    met, ret = kill_drill(StampsFromTheClock, tmp_path, phases=40, jitter=0.002)
    assert ret > 39.0, (met, ret)  # at least one phase needs a fourth down tick


def test_known_bad_poll_then_wait_alerts_later_than_45_s(tmp_path):
    met, ret = kill_drill(PollThenWait, tmp_path, phases=10)
    assert ret > 45.0 and met > 30.0, (met, ret)


# ---- one 9 s deadline for the whole tick ----------------------------------------------------

class SequentialInsideService(ReadingsSource):
    """Known-bad: inside one service the state is read after the probe, not beside it."""

    def _unit(self, key, now):
        unit = super()._unit(key, now)
        if key[0] == "state":
            probe = super()._unit(("probe", key[1]), now)
            inner = unit.run

            async def run():
                if probe.run is not None:
                    await probe.run()
                return await inner()

            unit.run = run
        return unit


def three_service_tick(cls, tmp_path, probe_s, state_s, handler=None):
    profile = profile_of(tmp_path, yaml_of(THREE))

    async def main(loop):
        async def slow(request):
            await asyncio.sleep(probe_s)
            return httpx.Response(200)

        src = cls(profile, {"docker": Driver(delay=state_s)}, http_of(handler or slow),
                  clock=lambda: BASE_T + loop.time(), log_tail=NoTail())
        began = loop.time()
        await src.tick(BASE_T)
        return loop.time() - began, src

    return vrun(main)


def every_value_present(src, now=BASE_T):
    for sid in THREE:
        for key in ("up", "latency_s", *RUNTIME_KEYS):
            v = sample_at(src, f"{sid}.{key}")
            assert v is not None and v.at == now, f"{sid}.{key} has no value in the tick"


def assert_side_by_side(took, src):
    assert took <= 9.0, f"the tick took {took:.1f} s"
    every_value_present(src)
    for sid in THREE:  # the probe answered at 7.5 s and the state at 4.5 s: both real answers
        assert sample_at(src, f"{sid}.up").state == OK and sample_at(src, f"{sid}.up").value == 1
        assert sample_at(src, f"{sid}.running").state == OK


def test_probe_and_state_run_side_by_side_inside_the_nine_second_deadline(tmp_path):
    took, src = three_service_tick(ReadingsSource, tmp_path, probe_s=7.5, state_s=4.5)
    assert_side_by_side(took, src)
    assert took == pytest.approx(7.5)


def test_known_bad_probe_then_state_in_sequence_takes_12_s_and_loses_the_state(tmp_path):
    took, src = three_service_tick(SequentialInsideService, tmp_path, probe_s=7.5, state_s=4.5)
    with pytest.raises(AssertionError):
        assert_side_by_side(took, src)
    assert sample_at(src, "web.running").why == "timeout"  # cut at 9 s, though it would answer


def test_three_services_with_an_8_s_probe_and_a_5_s_state_end_within_9_s_with_every_value(tmp_path):
    # The packet's literal case: the probe runs to its own 8 s limit, the state to its 5 s limit.
    took, src = three_service_tick(ReadingsSource, tmp_path, probe_s=100.0, state_s=100.0)
    assert took == pytest.approx(HEALTH_TIMEOUT_S) and took <= 9.0
    every_value_present(src)
    up = sample_at(src, "web.up")
    assert up.state == OK and up.value == 0 and sample_at(src, "web.latency_s").why == "timeout"
    assert sample_at(src, "web.running").state == NOT_CHECKED
    assert sample_at(src, "web.running").why == "timeout"


class SlowTail:
    """A log tail whose read takes `seconds`."""

    def __init__(self, seconds):
        self.seconds = seconds

    async def lines(self, service, since):
        await asyncio.sleep(self.seconds)
        return ["ERROR boom"]


def test_a_source_past_the_deadline_reads_not_checked_timeout_and_the_rest_are_kept(tmp_path):
    text = yaml_of({"web": THREE["web"]}, "\nreadings:\n  web.bad_lines:\n    log_count: \"ERROR\"\n")
    profile = profile_of(tmp_path, text)

    async def main(loop):
        src = ReadingsSource(profile, {"docker": Driver()}, http_of(ok_handler),
                             clock=lambda: BASE_T + loop.time(), log_tail=SlowTail(60.0))
        began = loop.time()
        await src.tick(BASE_T)
        return loop.time() - began, src

    took, src = vrun(main)
    assert took == pytest.approx(9.0, abs=0.01)
    late = sample_at(src, "web.bad_lines")
    assert late.state == NOT_CHECKED and late.why == "timeout" and late.value is None
    assert late.at == BASE_T and late.source == "log_count"
    assert sample_at(src, "web.up").value == 1 and sample_at(src, "web.running").state == OK


def test_a_source_that_ignores_its_cancellation_cannot_hold_the_tick_past_the_grace(tmp_path):
    text = yaml_of({"web": THREE["web"]}, "\nreadings:\n  web.bad_lines:\n    log_count: \"ERROR\"\n")
    profile = profile_of(tmp_path, text)

    class Stubborn:
        async def lines(self, service, since):
            try:
                await asyncio.sleep(1000)
            except asyncio.CancelledError:
                await asyncio.sleep(1000)  # swallows the first cancellation; the second ends it

    async def main(loop):
        src = ReadingsSource(profile, {"docker": Driver()}, http_of(ok_handler),
                             clock=lambda: BASE_T + loop.time(), log_tail=Stubborn())
        began = loop.time()
        await src.tick(BASE_T)
        return loop.time() - began, src

    took, src = vrun(main)
    assert took <= 9.0 + source_mod.CANCEL_GRACE_S + 1e-6
    assert sample_at(src, "web.bad_lines").why == "timeout"


# ---- the blind verdict ----------------------------------------------------------------------

def blind_run(tmp_path, handler, driver_state=None, services=None, skip=None, control=None,
              extra="", ticks=1, open_connection=None, monkeypatch=None):
    services = services or {"web": THREE["web"]}
    profile = profile_of(tmp_path, yaml_of(services, extra))
    if open_connection is not None:
        monkeypatch.setattr(source_mod, "_open_connection", open_connection)

    async def main(loop):
        src = ReadingsSource(profile, {"docker": Driver(state=driver_state)}, http_of(handler),
                             clock=lambda: BASE_T + loop.time(), log_tail=NoTail(), control=control)
        if skip:
            src.set_probe_skip(skip)
        for i in range(ticks):
            await src.tick(BASE_T + 10.0 * i)
        return src

    return vrun(main)


def assert_blind_stored(src, sid="web"):
    """The blind tick stored the service's `up` and `latency_s` as not_checked, why watcher_blind."""
    for key in ("up", "latency_s"):
        v = sample_at(src, f"{sid}.{key}")
        assert v.state == NOT_CHECKED and v.why == "watcher_blind" and v.value is None, \
            f"{sid}.{key} stored {v.state} {v.value}"
    assert sample_at(src, BLIND_READING).value == 1


class BlindNotApplied(ReadingsSource):
    """Known-bad: the verdict is computed but the samples are stored as they came."""

    def _rewrite_blind(self, values, probed):
        return values


def test_a_blind_tick_stores_up_not_checked_watcher_blind(tmp_path):
    # Every probe fails on a name that does not resolve, while the driver says "running": the
    # watcher lost its network, not the app.
    src = blind_run(tmp_path, dns_error)
    assert_blind_stored(src)
    assert sample_at(src, "web.running").value == 1 and sample_at(src, "web.running").state == OK
    assert src.read("web.up").why == "watcher_blind" and src.read(BLIND_READING).value == 1


def test_known_bad_a_blind_tick_that_stores_up_as_ok_0(tmp_path):
    profile = profile_of(tmp_path, yaml_of({"web": THREE["web"]}))

    async def main(loop):
        src = BlindNotApplied(profile, {"docker": Driver()}, http_of(dns_error),
                              clock=lambda: BASE_T + loop.time(), log_tail=NoTail())
        await src.tick(BASE_T)
        return src

    src = vrun(main)
    assert sample_at(src, "web.up").state == OK and sample_at(src, "web.up").value == 0
    with pytest.raises(AssertionError, match="web.up stored ok 0"):
        assert_blind_stored(src)


def test_a_stopped_service_is_not_blind(tmp_path):
    # The name fails to resolve and the driver says it is not running: the app is down.
    src = blind_run(tmp_path, dns_error, driver_state={**STATE, "running": False})
    assert sample_at(src, "web.up").state == OK and sample_at(src, "web.up").value == 0
    assert sample_at(src, BLIND_READING).value == 0


def test_a_timeout_and_a_refusal_are_not_blind_without_a_failing_control(tmp_path):
    async def hang(request):
        await asyncio.sleep(3600)

    src = blind_run(tmp_path, hang)
    assert sample_at(src, "web.up").value == 0 and sample_at(src, BLIND_READING).value == 0
    src = blind_run(tmp_path, refused_error)
    assert sample_at(src, "web.up").value == 0 and sample_at(src, BLIND_READING).value == 0


def test_one_service_that_answers_keeps_the_tick_sighted(tmp_path):
    def handler(request):
        return httpx.Response(200) if request.url.host == "api" else dns_error(request)

    src = blind_run(tmp_path, handler, services={"web": THREE["web"], "api": THREE["api"]})
    assert sample_at(src, "web.up").value == 0 and sample_at(src, "api.up").value == 1
    assert sample_at(src, BLIND_READING).value == 0


def test_the_agent_control_failing_makes_every_refusal_blind(tmp_path, monkeypatch):
    async def refuse(host, port):
        raise ConnectionRefusedError(111, "refused")

    src = blind_run(tmp_path, refused_error, control=("tcp", "agent", 7100),
                    open_connection=refuse, monkeypatch=monkeypatch)
    assert_blind_stored(src)


def test_a_control_that_connects_leaves_a_refusal_as_it_is(tmp_path, monkeypatch):
    class W:
        def close(self):
            pass

        async def wait_closed(self):
            pass

    async def connect(host, port):
        return object(), W()

    src = blind_run(tmp_path, refused_error, control=("tcp", "agent", 7100),
                    open_connection=connect, monkeypatch=monkeypatch)
    assert sample_at(src, "web.up").value == 0 and sample_at(src, BLIND_READING).value == 0


def test_a_control_that_never_connects_fails_after_3_s(tmp_path, monkeypatch):
    async def never(host, port):
        await asyncio.sleep(3600)

    profile = profile_of(tmp_path, yaml_of({"web": THREE["web"]}))
    monkeypatch.setattr(source_mod, "_open_connection", never)

    async def main(loop):
        src = ReadingsSource(profile, {"docker": Driver()}, http_of(refused_error),
                             clock=lambda: BASE_T + loop.time(), log_tail=NoTail(),
                             control=("tcp", "agent", 7100))
        began = loop.time()
        await src.tick(BASE_T)
        return loop.time() - began, src

    took, src = vrun(main)
    assert took == pytest.approx(CONTROL_TIMEOUT_S) and took <= 9.0
    assert_blind_stored(src)


def test_a_service_skipped_by_set_probe_skip_is_left_out_of_the_verdict(tmp_path):
    # `api` is not probed: if it were passed to the verdict (as a not_checked `up`) no tick could
    # ever read blind. `web` fails by dns while running, so the tick is blind; `api` keeps its
    # own why.
    src = blind_run(tmp_path, dns_error, services={"web": THREE["web"], "api": THREE["api"]},
                    skip={"api": "free_hours"})
    assert_blind_stored(src)
    api = sample_at(src, "api.up")
    assert api.state == NOT_CHECKED and api.why == "free_hours"


def test_a_service_with_no_health_is_not_a_probe_for_the_verdict(tmp_path):
    src = blind_run(tmp_path, dns_error, services={"web": THREE["web"], "job": None})
    assert_blind_stored(src)
    assert sample_at(src, "job.up").why == "no health url"


def test_a_declared_probe_that_failed_to_connect_is_rewritten_too(tmp_path):
    extra = '\nreadings:\n  edge.probe:\n    probe: "http://edge:9000/ready"\n'
    src = blind_run(tmp_path, dns_error, extra=extra)
    v = sample_at(src, "edge.probe")
    assert v.state == NOT_CHECKED and v.why == "watcher_blind"


def test_a_declared_probe_that_timed_out_is_not_rewritten(tmp_path):
    async def handler(request):
        if request.url.host == "edge":
            await asyncio.sleep(3600)
        dns_error(request)

    extra = '\nreadings:\n  edge.probe:\n    probe: "http://edge:9000/ready"\n'
    src = blind_run(tmp_path, handler, extra=extra)
    assert_blind_stored(src)
    v = sample_at(src, "edge.probe")
    assert v.state == OK and v.value == 0  # a timeout is not a connect failure


def test_refresh_after_a_blind_tick_gets_the_same_rewrite(tmp_path):
    profile = profile_of(tmp_path, yaml_of({"web": THREE["web"]}))

    async def main(loop):
        src = ReadingsSource(profile, {"docker": Driver()}, http_of(dns_error),
                             clock=lambda: BASE_T + loop.time(), log_tail=NoTail())
        await src.tick(BASE_T)
        got = await src.refresh(["web.up"], BASE_T + 3.0)
        return src, got

    src, got = vrun(main)
    assert got["web.up"].state == NOT_CHECKED and got["web.up"].why == "watcher_blind"
    assert got["web.up"].at == BASE_T + 3.0
    assert sample_at(src, "web.latency_s").why == "watcher_blind"


def test_known_bad_refresh_after_a_sighted_tick_keeps_the_probe_answer(tmp_path):
    # The same refresh, but the last tick was not blind: the answer stands (ok 0).
    profile = profile_of(tmp_path, yaml_of({"web": THREE["web"]}))
    state = {"fail": False}

    def handler(request):
        return dns_error(request) if state["fail"] else httpx.Response(200)

    async def main(loop):
        src = ReadingsSource(profile, {"docker": Driver()}, http_of(handler),
                             clock=lambda: BASE_T + loop.time(), log_tail=NoTail())
        await src.tick(BASE_T)  # sighted: web answers
        state["fail"] = True
        return await src.refresh(["web.up"], BASE_T + 3.0)

    got = vrun(main)
    assert got["web.up"].state == OK and got["web.up"].value == 0


def test_a_busy_source_reads_like_any_other_not_checked(tmp_path, monkeypatch):
    # The runtime reader may answer not_checked "busy" (a driver call still in flight): the tick
    # stores it as it is, and a source that is not proven running cannot make the tick blind.
    async def busy(service, driver, now, svc=None):
        return [not_checked(f"{service}.{k}", "runtime", "busy", now) for k in RUNTIME_KEYS]

    monkeypatch.setattr(source_mod, "runtime_readings", busy)
    src = blind_run(tmp_path, dns_error)
    v = sample_at(src, "web.running")
    assert v.state == NOT_CHECKED and v.why == "busy" and v.value is None
    assert sample_at(src, "web.up").value == 0 and sample_at(src, BLIND_READING).value == 0


# ---- hooks ----------------------------------------------------------------------------------

def test_hooks_run_after_the_samples_are_stored_with_the_tick_time_in_order(tmp_path):
    profile = profile_of(tmp_path, yaml_of({"web": THREE["web"]}))
    seen = []

    async def main(loop):
        src = make_source(profile, ok_handler, loop=loop)

        async def first(now):
            top = src.rings.ring("web.up").newest()
            seen.append(("first", now, top[0] if top else None, src.read("web.up").value))

        def second(now):  # a plain function works too
            seen.append(("second", now))

        src.add_tick_hook(first)
        src.add_tick_hook(second)
        await src.tick(BASE_T + 10.0)
        return src

    vrun(main)
    assert seen == [("first", BASE_T + 10.0, BASE_T + 10.0, 1), ("second", BASE_T + 10.0)]


def test_a_raising_hook_is_logged_by_its_class_name_and_run_goes_on(tmp_path, caplog):
    profile = profile_of(tmp_path, yaml_of({"web": THREE["web"]}))
    good = []

    class SecretBoom(RuntimeError):
        pass

    async def main(loop):
        src = make_source(profile, ok_handler, loop=loop)

        async def bad(now):
            raise SecretBoom("token=abc123")

        async def fine(now):
            good.append(now)

        src.add_tick_hook(bad)
        src.add_tick_hook(fine)
        await run_ticks(src, loop, 25.0)

    with caplog.at_level(logging.WARNING, logger="clockbot.readings.source"):
        vrun(main)
    assert good == [BASE_T, BASE_T + 10.0, BASE_T + 20.0]  # run() went on, and so did the next hook
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "SecretBoom" in text and "abc123" not in text


def test_add_tick_hook_refuses_a_non_callable(tmp_path):
    src = make_source(profile_of(tmp_path, yaml_of({"web": THREE["web"]})), ok_handler)
    with pytest.raises(TypeError, match="callable"):
        src.add_tick_hook("not a function")


# ---- count, value_at, tick_times, refresh ---------------------------------------------------

def ticked_source(tmp_path, downs=(), n=12, skipped=(), refresh_at=None):
    """A source ticked at BASE_T + 10*i for i in range(n): `web.up` reads 0 at the indexes in
    `downs`, 1 elsewhere; indexes in `skipped` have no tick (an overrun); one refresh at
    `refresh_at` (seconds after BASE_T) answers 0."""
    profile = profile_of(tmp_path, yaml_of({"web": THREE["web"]}))
    state = {"down": False}

    def handler(request):
        return httpx.Response(500 if state["down"] else 200)

    async def main(loop):
        src = make_source(profile, handler, loop=loop)
        for i in range(n):
            state["down"] = i in downs
            if i in skipped:
                src.ticks.add(BASE_T + 10.0 * i)  # scheduled, never ran
            else:
                await src.tick(BASE_T + 10.0 * i)
            if refresh_at is not None and 10.0 * i <= refresh_at < 10.0 * (i + 1):
                state["down"] = True  # the read-through answers 0, between ticks i and i + 1
                await src.refresh(["web.up"], BASE_T + refresh_at)
        return src

    return vrun(main)


def test_count_counts_the_hits_among_the_ticks_in_the_window(tmp_path):
    src = ticked_source(tmp_path, downs={6, 7, 8})
    # (start, end] = (BASE+0, BASE+110]: ticks 1..11 -> 11 ticks, 3 of them down
    assert src.count("web.up", "==", 0, BASE_T, BASE_T + 110.0) == (3, 11)
    assert src.count("web.up", "==", 1, BASE_T, BASE_T + 110.0) == (8, 11)
    # start excluded, end included
    assert src.count("web.up", "==", 0, BASE_T + 60.0, BASE_T + 80.0) == (2, 2)
    assert src.count("web.up", "==", 0, BASE_T + 59.0, BASE_T + 70.0) == (2, 2)


def test_count_ignores_a_refresh_sample_between_ticks_but_held_sees_it(tmp_path):
    # Known-bad: a read-through sample taken between ticks must not raise `hits`.
    src = ticked_source(tmp_path, downs=set(), refresh_at=115.0)
    assert src.count("web.up", "==", 0, BASE_T, BASE_T + 120.0) == (0, 11)
    assert src.rings.ring("web.up").newest()[1].value == 0  # the refresh sample is in the ring...
    assert src.held("web.up", "==", 1, 20.0, now=BASE_T + 120.0) == NOT_MET  # ...and held sees it


def test_a_not_checked_tick_sample_is_not_a_hit_and_a_skipped_tick_stays_in_ticks(tmp_path):
    src = ticked_source(tmp_path, downs=set(), skipped={4})
    assert src.count("web.up", "==", 1, BASE_T, BASE_T + 110.0) == (10, 11)  # tick 4 never ran
    # a not_checked sample is a hit for neither op, and its tick stays in `ticks`
    src.rings.append(ok("x.y", 1, "probe", BASE_T + 100.0), tick=True)
    src.rings.append(not_checked("x.y", "probe", "timeout", BASE_T + 110.0), tick=True)
    assert src.count("x.y", "==", 1, BASE_T + 90.0, BASE_T + 110.0) == (1, 2)
    assert src.count("x.y", "!=", 1, BASE_T + 90.0, BASE_T + 110.0) == (0, 2)


def test_count_of_a_text_reading_and_of_nothing_has_no_hits(tmp_path):
    src = ticked_source(tmp_path, n=3)
    assert src.count("web.nonexistent", "==", 0, BASE_T - 1, BASE_T + 100.0) == (0, 3)
    assert src.count("web.up", "==", 0, BASE_T + 500.0, BASE_T + 600.0) == (0, 0)


def test_count_refuses_an_unknown_operator(tmp_path):
    src = ticked_source(tmp_path, n=2)
    with pytest.raises(ValueError, match="op must be one of"):
        src.count("web.up", "~=", 0, BASE_T, BASE_T + 10.0)


def test_value_at_is_the_last_tick_sample_at_or_before_t_and_at_most_two_polls_old(tmp_path):
    src = ticked_source(tmp_path, downs={5}, refresh_at=64.0)
    v = src.value_at("web.up", BASE_T + 50.0)
    assert v is not None and v.value == 0 and v.at == BASE_T + 50.0  # at t exactly
    assert src.value_at("web.up", BASE_T + 59.9).value == 0          # 9.9 s old
    assert src.value_at("web.up", BASE_T + 70.0).value == 1          # the newer tick
    assert src.value_at("web.up", BASE_T + 64.0).value == 1          # not the refresh sample at 64
    assert src.value_at("web.up", BASE_T - 0.1) is None               # before the first tick
    # 2 x poll_s = 20 s: tick 11 is the newest (BASE + 110)
    assert src.value_at("web.up", BASE_T + 130.0).at == BASE_T + 110.0
    assert src.value_at("web.up", BASE_T + 130.1) is None
    assert src.value_at("web.nonexistent", BASE_T + 50.0) is None


def test_value_at_answers_a_not_checked_sample_as_it_is(tmp_path):
    src = ticked_source(tmp_path, n=2)
    src.rings.append(not_checked("web.up", "probe", "timeout", BASE_T + 20.0), tick=True)
    v = src.value_at("web.up", BASE_T + 25.0)
    assert v is not None and v.state == NOT_CHECKED and v.why == "timeout"


def test_tick_times_are_the_scheduled_ticks_in_start_end(tmp_path):
    src = ticked_source(tmp_path, n=6, skipped={2}, refresh_at=33.0)
    assert src.tick_times(BASE_T, BASE_T + 50.0) == [BASE_T + 10.0 * i for i in range(1, 6)]
    assert src.tick_times(BASE_T - 1, BASE_T) == [BASE_T]  # (start, end]: end included
    assert src.tick_times(BASE_T, BASE_T + 10.0) == [BASE_T + 10.0]
    assert src.tick_times(BASE_T + 10.0, BASE_T + 10.0) == []
    assert src.tick_times(BASE_T + 60.0, BASE_T + 90.0) == []  # no refresh time in there


def test_refresh_answers_each_name_and_refuses_what_is_no_reading(tmp_path):
    profile = profile_of(tmp_path, yaml_of({"web": THREE["web"]}))

    async def main(loop):
        src = make_source(profile, ok_handler, loop=loop)
        got = await src.refresh(["web.up", "web.running", "nope", BLIND_READING], BASE_T + 4.0)
        return src, got

    src, got = vrun(main)
    assert got["web.up"].value == 1 and got["web.up"].at == BASE_T + 4.0
    assert got["web.running"].value == 1
    assert got["nope"].state == NOT_CHECKED and got["nope"].why == "unknown reading"
    assert got[BLIND_READING].state == NOT_CHECKED  # only a tick sets it
    assert src.read("nope").why == "unknown reading"


def test_read_answers_the_hold_off_keys_and_the_blind_reading(tmp_path):
    profile = profile_of(tmp_path, yaml_of({"web": THREE["web"]}))

    async def main(loop):
        src = make_source(profile, ok_handler, loop=loop)
        await src.tick(BASE_T)
        return src

    src = vrun(main)
    for key in ("acting", "asleep", "release_at"):
        assert src.read(f"web.{key}").state == OK
    assert src.read("web.release_at").value == 800.0
    assert src.read(BLIND_READING).value == 0 and src.read(BLIND_READING).trust == "TRUSTED"


def test_a_refresh_taken_while_a_tick_polls_does_not_wipe_the_series(tmp_path):
    # The tick's samples are stamped with its start and stored when the poll ends; a read-through
    # sample taken meanwhile is newer. Storing the tick afterwards must keep both, in time order.
    profile = profile_of(tmp_path, yaml_of({"web": THREE["web"]}))

    async def main(loop):
        async def handler(request):
            await asyncio.sleep(delay["s"])
            return httpx.Response(200)

        delay = {"s": 0.0}
        src = make_source(profile, handler, loop=loop)
        await src.tick(BASE_T)  # the series so far
        delay["s"] = 6.0
        ticking = asyncio.ensure_future(src.tick(BASE_T + 10.0))  # polls 6 s, stored at the end
        await asyncio.sleep(1.0)
        delay["s"] = 0.0
        await src.refresh(["web.up"], BASE_T + 17.0)  # answers at once: stored before the tick
        await ticking
        return src

    src = vrun(main)
    ats = [at for at, _ in src.rings.ring("web.up")._samples]
    assert ats == [BASE_T, BASE_T + 10.0, BASE_T + 17.0]
    assert [at for at, _ in src.rings.ring("web.up").tick_samples()] == [BASE_T, BASE_T + 10.0]


# ---- set_probe_skip -------------------------------------------------------------------------

def test_set_probe_skip_makes_no_http_call_and_reads_free_hours(tmp_path):
    profile = profile_of(tmp_path, yaml_of({"web": THREE["web"], "api": THREE["api"]}))
    hosts = []

    def handler(request):
        hosts.append(request.url.host)
        return httpx.Response(200)

    async def main(loop):
        src = make_source(profile, handler, loop=loop)
        src.set_probe_skip({"web": "free_hours"})
        await src.tick(BASE_T)
        first = list(hosts)
        got = await src.refresh(["web.up", "web.latency_s"], BASE_T + 5.0)
        return src, first, got

    src, first, got = vrun(main)
    assert first == ["api"] and hosts == ["api"], f"web was probed: {hosts}"
    for key in ("up", "latency_s"):
        v = sample_at(src, f"web.{key}")
        assert v.state == NOT_CHECKED and v.why == "free_hours" and v.value is None
    assert got["web.up"].why == "free_hours"
    assert sample_at(src, "web.running").state == OK  # the driver is still read
    assert sample_at(src, "api.up").value == 1


def test_set_probe_skip_replaces_the_set_and_an_empty_one_probes_again(tmp_path):
    profile = profile_of(tmp_path, yaml_of({"web": THREE["web"], "api": THREE["api"]}))
    hosts = []

    def handler(request):
        hosts.append(request.url.host)
        return httpx.Response(200)

    async def main(loop):
        src = make_source(profile, handler, loop=loop)
        src.set_probe_skip({"web": "free_hours"})
        await src.tick(BASE_T)
        src.set_probe_skip({"api": "free_hours"})
        await src.tick(BASE_T + 10.0)
        src.set_probe_skip({})
        await src.tick(BASE_T + 20.0)
        return src

    src = vrun(main)
    assert hosts == ["api", "web", "web", "api"]
    assert sample_at(src, "web.up").value == 1 and sample_at(src, "api.up").value == 1


def test_set_probe_skip_refuses_an_unknown_service_and_an_empty_why(tmp_path):
    src = make_source(profile_of(tmp_path, yaml_of({"web": THREE["web"]})), ok_handler)
    with pytest.raises(ValueError, match="'nope' is not a declared service"):
        src.set_probe_skip({"nope": "free_hours"})
    with pytest.raises(ValueError, match="non-empty string"):
        src.set_probe_skip({"web": ""})
    with pytest.raises(TypeError, match="mapping"):
        src.set_probe_skip(["web"])
    assert src._probe_skip == {}  # a refused call changes nothing


def test_set_probe_skip_covers_declared_probe_and_http_body_on_skipped_host(tmp_path):
    extra = (
        "\nreadings:\n"
        "  web_ready:\n"
        '    probe: "https://Web.OnRender.com/ready"\n'
        "  web_body:\n"
        '    http_body: "https://web.onrender.com/status"\n'
        "  other_probe:\n"
        '    probe: "http://api:8000/ready"\n'
    )
    profile = profile_of(
        tmp_path,
        yaml_of({"web": "https://web.onrender.com/healthz", "api": THREE["api"]}, extra),
    )
    calls: list[str] = []

    def handler(request):
        calls.append(request.url.host)
        return httpx.Response(200, text="ok")

    async def main(loop):
        src = make_source(profile, handler, loop=loop)
        src.set_probe_skip({"web": "free_hours"})
        await src.tick(BASE_T)
        tick_calls = list(calls)
        got = await src.refresh(["web_ready", "web_body", "other_probe"], BASE_T + 5.0)
        return src, tick_calls, got

    src, tick_calls, got = vrun(main)
    assert "web.onrender.com" not in calls
    assert tick_calls == ["api", "api"]
    assert calls == ["api", "api", "api"]
    for rid in ("web_ready", "web_body"):
        v = sample_at(src, rid)
        assert v.state == NOT_CHECKED and v.why == "free_hours" and v.value is None
        assert got[rid].state == NOT_CHECKED and got[rid].why == "free_hours"
    assert sample_at(src, "other_probe").value == 1
    assert got["other_probe"].value == 1


def test_set_probe_skip_matches_trailing_dot_host_and_effective_port(tmp_path):
    extra = (
        "\nreadings:\n"
        "  dot_probe:\n"
        '    probe: "https://web.onrender.com./ready"\n'
        "  port_443:\n"
        '    http_body: "https://web.onrender.com:443/status"\n'
        "  other_port:\n"
        '    probe: "https://web.onrender.com:8443/ready"\n'
        "  http_port:\n"
        '    probe: "http://web.onrender.com/ready"\n'
    )
    profile = profile_of(
        tmp_path,
        yaml_of(
            {
                "web": "https://web.onrender.com/healthz",
                "web2": "https://web.onrender.com:8443/healthz",
            },
            extra,
        ),
    )
    calls: list[tuple[str, int | None, str]] = []

    def handler(request):
        calls.append((request.url.host, request.url.port, request.url.path))
        return httpx.Response(200, text="ok")

    async def main(loop):
        src = make_source(profile, handler, loop=loop)
        src.set_probe_skip({"web": "free_hours"})
        await src.tick(BASE_T)
        return src

    src = vrun(main)
    for rid in ("dot_probe", "port_443"):
        v = sample_at(src, rid)
        assert v.state == NOT_CHECKED and v.why == "free_hours" and v.value is None, (rid, v)
    assert sample_at(src, "other_port").value == 1
    assert sample_at(src, "http_port").value == 1
    assert sample_at(src, "web2.up").value == 1
    assert set(calls) == {
        ("web.onrender.com", 8443, "/healthz"),
        ("web.onrender.com", 8443, "/ready"),
        ("web.onrender.com", None, "/ready"),
    }


# ---- z13 through the source -----------------------------------------------------------------

def test_a_declared_probe_with_samples_3_fail_min_2_makes_three_requests(tmp_path, monkeypatch):
    extra = '\nreadings:\n  edge.probe:\n    probe: "http://edge:9000/ready"\n'
    profile = profile_of(tmp_path, yaml_of({"web": THREE["web"]}, extra))
    # The base loader does not know the z13 keys yet; the source reads them off the reading object.
    profile.readings["edge.probe"] = SimpleNamespace(
        kind="probe", probe="http://edge:9000/ready", samples=3, fail_min=2, gap_s=0.1,
        timeout_s=3.0)
    slept = []

    async def fake_sleep(s):
        slept.append(s)

    monkeypatch.setattr(probe_mod, "_sleep", fake_sleep)
    calls = []
    answers = iter([200, 500, 200])  # one failure in three: fail_min 2 is not reached -> up

    def handler(request):
        if request.url.host == "edge":
            calls.append(request.url.host)
            return httpx.Response(next(answers))
        return httpx.Response(200)

    async def main(loop):
        src = make_source(profile, handler, loop=loop)
        await src.tick(BASE_T)
        return src

    src = vrun(main)
    assert calls == ["edge"] * 3 and slept == [0.1, 0.1]
    assert sample_at(src, "edge.probe").value == 1


def test_refresh_of_a_declared_probe_samples_the_same_way(tmp_path, monkeypatch):
    extra = '\nreadings:\n  edge.probe:\n    probe: "http://edge:9000/ready"\n'
    profile = profile_of(tmp_path, yaml_of({"web": THREE["web"]}, extra))
    profile.readings["edge.probe"] = SimpleNamespace(
        kind="probe", probe="http://edge:9000/ready", samples=3, fail_min=2, gap_s=0.1,
        timeout_s=3.0)

    async def fake_sleep(s):
        pass

    monkeypatch.setattr(probe_mod, "_sleep", fake_sleep)
    calls = []

    def handler(request):
        calls.append(request.url.host)
        return httpx.Response(500)  # every sample fails: down once fail_min (2) are in

    async def main(loop):
        src = make_source(profile, handler, loop=loop)
        return await src.refresh(["edge.probe"], BASE_T)

    got = vrun(main)
    assert got["edge.probe"].value == 0
    assert calls == ["edge", "edge"]  # settled at the second failure: sampling stopped


# ---- kit disks ------------------------------------------------------------------------------

def test_a_kit_disk_is_read_from_the_kit_and_answers_under_the_one_disk_name(tmp_path):
    profile = SimpleNamespace(
        services={}, readings={}, impact=[], actions={},
        alerts=SimpleNamespace(sources=[SimpleNamespace(
            kind="builtin", disks=[{"path": "/data", "from": "kit"}])]),
        prometheus=SimpleNamespace(url="http://prom:9090", url_env=None))
    seen = []

    def handler(request):
        seen.append(request.url.params["query"])
        return httpx.Response(200, json={"status": "success", "data": {
            "resultType": "vector", "result": [{"metric": {}, "value": [1.0, "0.42"]}]}})

    async def main(loop):
        src = make_source(profile, handler, loop=loop)
        await src.tick(BASE_T)
        return src

    src = vrun(main)
    v = src.read("disk./data.used_ratio")
    assert v.state == OK and v.value == pytest.approx(0.42) and v.source == "promql"
    assert len(seen) == 1 and "node_filesystem_avail_bytes" in seen[0]  # one query, no forecast
    assert src.read("disk./other.used_ratio").why == "not declared"


# ---- p4 re-review: L2, L3, L4, L7 -----------------------------------------------------------

async def ticked_for_window(tmp_path, for_s):
    text = yaml_of({"web": THREE["web"]}, f"""
impact:
  - reading: "web.up"
    op: "=="
    value: 1
    for_s: {for_s}
""")
    profile = profile_of(tmp_path, text)
    src = make_source(profile, ok_handler)
    for i in range(190):  # 190 ticks, 10 s apart: 1890 s of samples
        await src.tick(BASE_T + 10.0 * i)
    return src, BASE_T + 10.0 * 189


async def test_l2_the_ring_keeps_the_longest_for_s_plus_two_poll_periods(tmp_path):
    # for_s 1805 is not a multiple of the tick: with no margin the oldest kept sample sits 1800 s
    # back, the window's start (1805 s back) has no sample at or before it, and `held` can never
    # read MET. The margin is two poll periods: 1805 + 20.
    src, last = await ticked_for_window(tmp_path, 1805)
    assert src.rings.keep_s == 1805 + 2 * POLL_S
    assert src.held("web.up", "==", 1, 1805, now=last) == MET
    assert src.held("web.up", "==", 1, 1805, now=last + 5.0) == MET  # 5 s after the last tick


async def test_l2_with_no_long_window_the_ring_keeps_15_minutes(tmp_path):
    src = make_source(profile_of(tmp_path, yaml_of({"web": THREE["web"]})), ok_handler)
    assert src.rings.keep_s == 900.0


def test_l3_a_sample_stamped_more_than_one_poll_ahead_reads_clock_moved():
    rings = Rings()
    rings.append(ok("n", 1, "probe", 1011.0))
    v = rings.latest("n", 1000.0, 30.0)
    assert v.state == NOT_CHECKED and v.why == "clock moved" and v.value is None  # 11 s ahead
    rings = Rings()
    rings.append(ok("n", 1, "probe", 1010.0))
    assert rings.latest("n", 1000.0, 30.0).value == 1  # exactly one poll ahead is still served


async def test_l3_read_through_the_source_pins_the_same_margin(tmp_path):
    clock = {"now": BASE_T}
    src = ReadingsSource(profile_of(tmp_path, yaml_of({"web": THREE["web"]})),
                         {"docker": Driver()}, http_of(ok_handler), clock=lambda: clock["now"],
                         log_tail=NoTail())
    await src.tick(BASE_T + 11.0)  # stamped 11 s ahead of the clock
    v = src.read("web.up")
    assert v.state == NOT_CHECKED and v.why == "clock moved"


async def test_l4_a_hung_disk_stat_reads_timeout_and_never_blocks_the_loop(tmp_path, monkeypatch):
    # The disk stat runs off the loop under its own deadline. A stat that blocks (a dead mount)
    # must neither freeze the loop nor hold the tick: the heartbeat keeps beating and the
    # reading reads not_checked, `timeout`.
    text = yaml_of({"web": THREE["web"]}, """
impact:
  - reading: "disk./var/log.used_ratio"
    op: ">"
    value: 0.9
    for_s: 0
""")
    profile = profile_of(tmp_path, text)
    release = threading.Event()
    DU = namedtuple("DU", ["total", "used", "free"])

    def hung(path):
        release.wait(5.0)  # a dead mount: blocks until released (bounded, so no stray thread)
        return DU(10.0, 4.0, 6.0)

    monkeypatch.setattr(shutil, "disk_usage", hung)
    monkeypatch.setattr(host_mod, "DISK_TIMEOUT_S", 0.3)
    src = make_source(profile, ok_handler)
    gaps, stop = [], asyncio.Event()

    async def heartbeat():
        last = time.monotonic()
        while not stop.is_set():
            await asyncio.sleep(0.02)
            now = time.monotonic()
            gaps.append(now - last)
            last = now

    beat = asyncio.ensure_future(heartbeat())
    began = time.monotonic()
    try:
        await src.tick(BASE_T)
    finally:
        took = time.monotonic() - began
        stop.set()
        await beat
        release.set()
    v = src.read("disk./var/log.used_ratio")
    assert v.state == NOT_CHECKED and v.why == "timeout" and v.value is None
    assert max(gaps) < 0.25, f"the loop stalled {max(gaps):.2f} s on the disk stat"
    assert 0.25 < took < 1.5, f"the tick took {took:.2f} s"


def test_l7_a_violation_in_the_sample_that_covers_the_window_start_reads_not_met():
    # `held` takes the sample at or before the window's start as the value at the start, so a
    # violation there is a proven violation: 970 is bad, the window is 975..1000.
    rings = Rings()
    for at, val in ((970.0, 0), (990.0, 1), (1000.0, 1)):
        rings.append(ok("n", val, "probe", at))
    assert rings.held("n", "==", 1, 25.0, 1000.0) == NOT_MET  # window start 975: covered by 970
    assert rings.held("n", "==", 1, 5.0, 1000.0) == MET       # window start 995: covered by 990


# ---- the shared executor: the tick's deadline cannot be starved ------------------------------
# Which pool each call of the tick runs on (the loop's default executor is the one the probes'
# name lookups use, `loop.getaddrinfo`, so nothing else of ours may hold its threads):
#   health and declared probes, kit disks, control connect   the loop (sockets); name lookups use
#                                                            the default executor, which only
#                                                            lookups use
#   disk stat, log file read                                 runtime.py's private pool via
#                                                            `disk_reading_async` / `alines`, one
#                                                            call in flight per source (`busy`)
#   sync driver `state()`                                    the same private pool (`run_sync`);
#                                                            async drivers need none

class OneSocketServer:
    """A real loopback HTTP server that answers 200 to everything."""

    async def __aenter__(self):
        async def handle(reader, writer):
            try:
                await reader.readuntil(b"\r\n\r\n")
                writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok")
                await writer.drain()
            except (OSError, asyncio.IncompleteReadError):
                pass
            finally:
                writer.close()

        # `localhost` may resolve to ::1 first: serve both families on one port, so a connection
        # never waits on a refusal.
        probe = socket.socket()
        probe.bind(("127.0.0.1", 0))
        self.port = probe.getsockname()[1]
        probe.close()
        try:
            self.server = await asyncio.start_server(handle, ["127.0.0.1", "::1"], self.port)
        except OSError:  # no IPv6 here: the name cannot resolve to it either
            self.server = await asyncio.start_server(handle, "127.0.0.1", self.port)
        return self

    async def __aexit__(self, *exc):
        self.server.close()
        await self.server.wait_closed()


async def small_default_pool(workers: int, stuck: int, release: threading.Event):
    """Make the running loop's default executor `workers` threads and park `stuck` of them, as
    `stuck` lookups that never answer would (a 2-vCPU host has 6 workers). Returns the pool."""
    from concurrent.futures import ThreadPoolExecutor
    pool = ThreadPoolExecutor(max_workers=workers)
    loop = asyncio.get_running_loop()
    loop.set_default_executor(pool)
    parked = [loop.run_in_executor(None, release.wait, 30.0) for _ in range(stuck)]
    await asyncio.sleep(0.05)  # let the threads start
    return pool, parked


async def healthy_service_source(tmp_path, port, driver, extra="", **kw):
    # `localhost` is a name: resolving it goes through the loop's default executor, as a real
    # service's name does.
    profile = profile_of(tmp_path, yaml_of({"web": f"http://localhost:{port}/healthz"}, extra))
    src = ReadingsSource(profile, {"docker": driver}, httpx.AsyncClient(),
                         clock=lambda: BASE_T, log_tail=NoTail(), deadline_s=1.5, **kw)
    return src


async def test_l8_four_stuck_lookups_and_a_hung_disk_stat_do_not_make_a_healthy_service_read_down(
        tmp_path, monkeypatch):
    release = threading.Event()
    DU = namedtuple("DU", ["total", "used", "free"])

    def hung_stat(path):
        release.wait(20.0)
        return DU(10.0, 4.0, 6.0)

    monkeypatch.setattr(shutil, "disk_usage", hung_stat)
    monkeypatch.setattr(host_mod, "DISK_TIMEOUT_S", 0.2)
    extra = """
impact:
  - reading: "disk./data.used_ratio"
    op: ">"
    value: 0.9
    for_s: 0
"""
    loop = asyncio.get_running_loop()
    old_default = getattr(loop, "_default_executor", None)
    pool, parked = await small_default_pool(6, 4, release)
    try:
        async with OneSocketServer() as server:
            src = await healthy_service_source(tmp_path, server.port, Driver(), extra)
            reads = []
            for i in range(4):  # a dead mount, tick after tick: each tick used to park one more thread
                await src.tick(BASE_T + 10.0 * i)
                reads.append(src.rings.ring("web.up").newest()[1])
            disk = [v for _at, v in src.rings.ring("disk./data.used_ratio")._samples]
        assert [v.value for v in reads] == [1, 1, 1, 1], [(v.state, v.value, v.why) for v in reads]
        assert [v.why for v in disk] == ["timeout", "busy", "busy", "busy"]  # one stat in flight
    finally:
        release.set()
        await asyncio.gather(*parked)
        pool.shutdown(wait=True)
        loop.set_default_executor(old_default) if old_default is not None else None


class HungSyncDriver:
    """A driver whose `state` blocks a thread until released."""

    def __init__(self, release):
        self.release = release

    def state(self, service):
        self.release.wait(20.0)
        return dict(STATE)


async def test_l8_four_stuck_lookups_and_a_hung_sync_driver_do_not_make_a_healthy_service_read_down(
        tmp_path):
    release = threading.Event()
    loop = asyncio.get_running_loop()
    old_default = getattr(loop, "_default_executor", None)
    pool, parked = await small_default_pool(6, 4, release)
    try:
        async with OneSocketServer() as server:
            src = await healthy_service_source(tmp_path, server.port, HungSyncDriver(release))
            reads = []
            for i in range(3):
                await src.tick(BASE_T + 10.0 * i)
                reads.append(src.rings.ring("web.up").newest()[1])
        assert [v.value for v in reads] == [1, 1, 1], [(v.state, v.value, v.why) for v in reads]
    finally:
        release.set()
        await asyncio.gather(*parked)
        pool.shutdown(wait=True)
        loop.set_default_executor(old_default) if old_default is not None else None


# ---- the log read and the disk stat are off the loop (P5-5b's helpers, live in the tick) ------

LOG_TEXT = """
readings:
  web.bad_lines:
    log_count: "ERROR"
"""


class AsyncTail:
    """A tail with both calls: `alines` is the one the tick must use. `lines` must never run on
    the loop (it would be a blocking file read)."""

    def __init__(self):
        self.async_calls = 0

    def lines(self, service, since):
        raise AssertionError("the tick called the blocking `lines` instead of `alines`")

    async def alines(self, service, since):
        self.async_calls += 1
        return ["ERROR a", "ERROR b"]


async def test_the_log_read_goes_through_alines_when_the_tail_has_it(tmp_path):
    profile = profile_of(tmp_path, yaml_of({"web": THREE["web"]}, LOG_TEXT))
    tail = AsyncTail()
    src = ReadingsSource(profile, {"docker": Driver()}, http_of(ok_handler), clock=lambda: BASE_T,
                         log_tail=tail)
    await src.tick(BASE_T)
    v = src.read("web.bad_lines")
    assert v.state == OK and v.value == 2, (v.state, v.value, v.why)
    assert tail.async_calls == 1


async def test_a_tail_with_only_lines_still_reads(tmp_path):
    class Plain:
        def lines(self, service, since):
            return ["ERROR a"]

    profile = profile_of(tmp_path, yaml_of({"web": THREE["web"]}, LOG_TEXT))
    src = ReadingsSource(profile, {"docker": Driver()}, http_of(ok_handler), clock=lambda: BASE_T,
                         log_tail=Plain())
    await src.tick(BASE_T)
    assert src.read("web.bad_lines").value == 1


async def test_a_hung_log_file_read_never_stalls_the_loop_and_then_reads_busy(tmp_path, monkeypatch):
    # A real `FileLogTail` whose read blocks (a dead mount): `alines` runs it on the pool under its
    # deadline, so the loop's heartbeat keeps beating; the next tick reads `busy`.
    from clockbot.readings import logs as logs_mod
    release = threading.Event()
    log_path = tmp_path / "web.log"
    log_path.write_text("", encoding="utf-8")

    def hung_lines(self, service, since):
        release.wait(20.0)
        return []

    monkeypatch.setattr(logs_mod.FileLogTail, "lines", hung_lines)
    monkeypatch.setattr(logs_mod, "LOG_READ_TIMEOUT_S", 0.3)
    text = yaml_of({"web": THREE["web"]}, LOG_TEXT).replace(
        f'    health: "{THREE["web"]}"' + chr(10), f'    health: "{THREE["web"]}"' + chr(10)
        + f'    logs: "file:{log_path.as_posix()}"' + chr(10))
    profile = profile_of(tmp_path, text)
    src = ReadingsSource(profile, {"docker": Driver()}, http_of(ok_handler), clock=lambda: BASE_T)
    gaps, stop = [], asyncio.Event()

    async def heartbeat():
        last = time.monotonic()
        while not stop.is_set():
            await asyncio.sleep(0.02)
            now = time.monotonic()
            gaps.append(now - last)
            last = now

    beat = asyncio.ensure_future(heartbeat())
    try:
        await src.tick(BASE_T)
        first = src.read("web.bad_lines")
        await src.tick(BASE_T + 10.0)
        second = src.read("web.bad_lines")
    finally:
        stop.set()
        await beat
        release.set()
    assert first.state == NOT_CHECKED and first.why == "timeout", (first.state, first.why)
    assert second.state == NOT_CHECKED and second.why == "busy", (second.state, second.why)
    assert max(gaps) < 0.25, f"the loop stalled {max(gaps):.2f} s on the log read"


async def test_two_readings_on_one_log_both_read_and_never_find_each_other_busy(tmp_path):
    # The pool admits one read per log (a second is `LogBusy`); two declared readings on the same
    # service's log must be read one after the other, not side by side.
    from clockbot.readings.logs import LogBusy

    class OneAtATime:
        def __init__(self):
            self.inside = 0

        async def alines(self, service, since):
            if self.inside:
                raise LogBusy(service)
            self.inside += 1
            try:
                await asyncio.sleep(0.02)
                return ["ERROR a"]
            finally:
                self.inside -= 1

    extra = LOG_TEXT + '  web.bad_text:' + chr(10) + '    log_text: "ERROR"' + chr(10)
    profile = profile_of(tmp_path, yaml_of({"web": THREE["web"]}, extra))
    src = ReadingsSource(profile, {"docker": Driver()}, http_of(ok_handler), clock=lambda: BASE_T,
                         log_tail=OneAtATime())
    await src.tick(BASE_T)
    assert src.read("web.bad_lines").value == 1 and src.read("web.bad_lines").state == OK
    assert src.read("web.bad_text").value == ["ERROR a"]


# ---- round 2 (the Opus review): LOW-2, LOW-3, LOW-4, the hook warning, the grid re-anchor ------

def test_a_control_cut_off_by_the_deadline_reads_unknown_not_failed(tmp_path, monkeypatch):
    # The control is not proven failed when the tick's deadline ends it first (here 2 s, under the
    # control's own 3 s): a false blind would hide a real outage. Every probe is refused, so a
    # failed control would make the tick blind.
    async def never(host, port):
        await asyncio.sleep(3600)

    profile = profile_of(tmp_path, yaml_of({"web": THREE["web"]}))
    monkeypatch.setattr(source_mod, "_open_connection", never)

    async def main(loop):
        src = ReadingsSource(profile, {"docker": Driver()}, http_of(refused_error),
                             clock=lambda: BASE_T + loop.time(), log_tail=NoTail(),
                             control=("tcp", "agent", 7100), deadline_s=2.0)
        began = loop.time()
        await src.tick(BASE_T)
        return loop.time() - began, src

    took, src = vrun(main)
    assert took == pytest.approx(2.0, abs=0.01)
    assert sample_at(src, "web.up").state == OK and sample_at(src, "web.up").value == 0
    assert sample_at(src, BLIND_READING).value == 0


def test_a_tick_that_raises_is_still_a_scheduled_tick(tmp_path, monkeypatch):
    profile = profile_of(tmp_path, yaml_of({"web": THREE["web"]}))
    calls = {"n": 0}
    real = source_mod.judge

    def flaky(probes, running, control_ok):
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("boom")
        return real(probes, running, control_ok)

    monkeypatch.setattr(source_mod, "judge", flaky)

    async def main(loop):
        src = make_source(profile, ok_handler, loop=loop)
        await run_ticks(src, loop, 35.0)
        return src

    src = vrun(main)
    assert src.tick_times(BASE_T - 1, BASE_T + 35) == [BASE_T + t for t in (0, 10, 20, 30)]
    # the raising tick stored nothing: it is no hit, and it stays in the denominator
    assert src.count("web.up", "==", 1, BASE_T - 1, BASE_T + 35) == (3, 4)


def test_a_clock_step_back_clears_the_tick_times_with_the_samples(tmp_path):
    profile = profile_of(tmp_path, yaml_of({"web": THREE["web"]}))

    async def main(loop):
        src = make_source(profile, ok_handler, loop=loop)
        for i in range(6):
            await src.tick(BASE_T + 10.0 * i)
        await src.tick(BASE_T - 5.0)  # the wall clock stepped back 55 s
        await src.tick(BASE_T + 5.0)
        return src

    src = vrun(main)
    assert src.tick_times(BASE_T - 100, BASE_T + 100) == [BASE_T - 5.0, BASE_T + 5.0]
    assert src.count("web.up", "==", 1, BASE_T - 100, BASE_T + 100) == (2, 2)
    assert len(src.rings.ring("web.up")) == 2  # the old era's samples are gone too


def test_a_step_under_the_tolerance_keeps_both_eras_in_time_order(tmp_path):
    profile = profile_of(tmp_path, yaml_of({"web": THREE["web"]}))

    async def main(loop):
        src = make_source(profile, ok_handler, loop=loop)
        await src.tick(BASE_T)
        await src.tick(BASE_T + 10.0)
        await src.tick(BASE_T + 4.0)  # 6 s back: inside the late-arrival tolerance
        return src

    src = vrun(main)
    assert src.tick_times(BASE_T - 1, BASE_T + 20) == [BASE_T, BASE_T + 4.0, BASE_T + 10.0]


def test_a_wall_clock_step_re_anchors_the_grid(tmp_path):
    # `run()` stamps at grid times; a step of the wall clock by more than the late-arrival
    # tolerance starts a new grid at the clock's time, so the stamps never drift away from `read()`.
    profile = profile_of(tmp_path, yaml_of({"web": THREE["web"]}))
    offset = {"s": 0.0}

    async def main(loop):
        src = ReadingsSource(profile, {"docker": Driver()}, http_of(ok_handler),
                             clock=lambda: BASE_T + loop.time() + offset["s"], log_tail=NoTail())
        stamps = []

        async def hook(now):
            stamps.append(now - BASE_T)

        src.add_tick_hook(hook)
        stop = asyncio.Event()
        task = asyncio.ensure_future(src.run(stop))
        await asyncio.sleep(25.0)   # ticks at 0, 10, 20
        offset["s"] = 500.0         # the wall clock jumps forward 500 s
        await asyncio.sleep(30.0)   # ticks due at 30, 40, 50
        stop.set()
        await task
        return stamps

    stamps = vrun(main)
    assert stamps[:3] == [0.0, 10.0, 20.0]
    assert stamps[3] == pytest.approx(530.0) and stamps[4] == pytest.approx(540.0)  # re-anchored


def test_a_jitter_under_the_tolerance_does_not_move_the_grid(tmp_path):
    profile = profile_of(tmp_path, yaml_of({"web": THREE["web"]}))
    import random
    rnd = random.Random(3)

    async def main(loop):
        src = ReadingsSource(profile, {"docker": Driver()}, http_of(ok_handler),
                             clock=lambda: BASE_T + loop.time() + rnd.uniform(-0.01, 0.01),
                             log_tail=NoTail())
        stamps = []

        async def hook(now):
            stamps.append(now)

        src.add_tick_hook(hook)
        await run_ticks(src, loop, 95.0)
        return stamps

    stamps = vrun(main)
    assert len(stamps) == 10
    assert all(b - a == 10.0 for a, b in zip(stamps, stamps[1:])), "stamps are exactly one period apart"


def test_a_hook_over_one_second_is_logged_and_a_quick_one_is_not(tmp_path, caplog):
    profile = profile_of(tmp_path, yaml_of({"web": THREE["web"]}))

    async def main(loop, hook_s):
        src = make_source(profile, ok_handler, loop=loop)

        async def hook(now):
            await asyncio.sleep(hook_s)

        src.add_tick_hook(hook)
        await src.tick(BASE_T)

    with caplog.at_level(logging.WARNING, logger="clockbot.readings.source"):
        vrun(lambda loop: main(loop, 0.9))
    assert not [r for r in caplog.records if "hooks took" in r.getMessage()]
    with caplog.at_level(logging.WARNING, logger="clockbot.readings.source"):
        vrun(lambda loop: main(loop, 1.5))
    slow = [r.getMessage() for r in caplog.records if "hooks took" in r.getMessage()]
    assert len(slow) == 1 and "1.5 s" in slow[0] and "1.0 s" in slow[0]


# ---- round 3 (R2-MED-1): a small forward step + a read-through, and a starved loop ---------------

@pytest.mark.parametrize("d", [1.5, 8.0, 9.0])
def test_a_forward_clock_step_and_a_read_through_mid_poll_still_page_by_k_plus_30(tmp_path, d):
    # After a forward step of the wall clock the grid trails it for good unless it is re-anchored,
    # and `refresh()` stamps with the wall clock: a read-through 2 s into a 5 s poll then arrives
    # d + 2 s ahead of that tick's own samples. Past the rings' late-arrival tolerance the ring
    # takes it for a step back and wipes the series, so `held(up == 0, 20)` never reads MET.
    met, ret = kill_drill(ReadingsSource, tmp_path, phases=20, step=(3.0, d), readthrough_s=2.0,
                          refuse=True, state_s=5.0)
    assert met <= 30.0, f"held(up == 0, 20) first MET {met:.2f} s after the kill (step {d})"
    assert ret <= 39.0, f"that tick returned {ret:.2f} s after the kill (step {d})"


def test_a_loop_that_starts_some_ticks_1_5_s_late_still_pages_by_k_plus_30(tmp_path):
    # Starvation is not a clock step: the loop's own clock moves with the wall clock, so the grid
    # is kept and the stamps stay exact. (A re-anchor on any 1 s of lateness would shift the stamps
    # of the late ticks by 1.5 s and re-open the window slip HIGH-1 closed.)
    met, ret = kill_drill(ReadingsSource, tmp_path, phases=20, starve_s=1.5,
                          starve_ticks=(1, 2, 4, 5, 7), refuse=True, state_s=5.0)
    assert met <= 30.0, f"held(up == 0, 20) first MET {met:.2f} s after the kill"
    assert ret <= 45.0, f"that tick returned {ret:.2f} s after the kill"


def test_a_starved_tick_keeps_its_grid_stamp(tmp_path):
    profile = profile_of(tmp_path, yaml_of({"web": THREE["web"]}))

    async def main(loop):
        src = make_source(profile, ok_handler, loop=loop)
        stamps = []

        async def hook(now):
            stamps.append(now - BASE_T)

        src.add_tick_hook(hook)
        loop.call_at(19.99, lambda: setattr(loop, "_virtual", loop._virtual + 1.5))
        await run_ticks(src, loop, 45.0)
        return stamps

    assert vrun(main) == [0.0, 10.0, 20.0, 30.0, 40.0]  # the tick due at 20 started at 21.5


# ---- round 4: the ring's extra second, the pools per kind, the late coroutine on cancel ------------

def test_the_rings_late_arrival_tolerance_includes_the_re_anchor_second(tmp_path):
    # A tick's samples are stamped with its start and stored when its poll ends (here 8.8 s on). A
    # read-through taken by a wall clock up to REANCHOR_S ahead of the grid is stamped up to
    # `deadline_s + REANCHOR_S` after them. At 9.5 s that is past the deadline and inside the extra
    # second: the late tick sample goes into its slot. With only `deadline_s` of tolerance the ring
    # reads it as a step back and wipes the series, including the read-through's own sample.
    extra = chr(10) + "readings:" + chr(10) + "  edge.probe:" + chr(10) + '    probe: "http://edge:9000/ready"' + chr(10)
    profile = profile_of(tmp_path, yaml_of({"web": THREE["web"]}, extra))
    profile.readings["edge.probe"] = SimpleNamespace(
        kind="probe", probe="http://edge:9000/ready", samples=5, fail_min=1, gap_s=2.2,
        timeout_s=3.0)  # 5 samples 2.2 s apart: a poll of 8.8 s when the target is healthy
    flag = {"fail": False}

    def handler(request):
        if request.url.host == "edge" and flag["fail"]:
            return httpx.Response(500)
        return httpx.Response(200)

    async def main(loop):
        src = make_source(profile, handler, loop=loop)
        await src.tick(BASE_T - 10.0)  # the series so far (its poll takes 8.8 s)
        ticking = asyncio.ensure_future(src.tick(BASE_T))
        await asyncio.sleep(8.5)
        flag["fail"] = True  # now a sample settles at once: the read-through is quick
        await src.refresh(["edge.probe"], BASE_T + 9.5)  # stamped 9.5 s after the tick
        await ticking
        return src

    src = vrun(main)
    ats = [at for at, _ in src.rings.ring("edge.probe")._samples]
    assert ats == [BASE_T - 10.0, BASE_T, BASE_T + 9.5], ats
    assert [at for at, _ in src.rings.ring("edge.probe").tick_samples()] == [BASE_T - 10.0, BASE_T]


class _PoolNames:
    """Records the name of the thread each blocking call ran on."""

    def __init__(self):
        self.seen = {}


async def test_each_blocking_call_runs_on_the_pool_of_its_own_kind(tmp_path, monkeypatch):
    # State, disk and log have a pool each, so dead drivers cannot starve the disk and log
    # readings (nor the other way round). Known-bad: a log read sent to the disk pool.
    from clockbot.readings import logs as logs_mod
    names = _PoolNames()
    DU = namedtuple("DU", ["total", "used", "free"])

    def stat(path):
        names.seen["disk"] = threading.current_thread().name
        return DU(10.0, 4.0, 6.0)

    def lines(self, service, since):
        names.seen["log"] = threading.current_thread().name
        return ["ERROR a"]

    class SyncDriver:
        def state(self, service):
            names.seen["state"] = threading.current_thread().name
            return dict(STATE)

    monkeypatch.setattr(shutil, "disk_usage", stat)
    monkeypatch.setattr(logs_mod.FileLogTail, "lines", lines)
    log_path = tmp_path / "web.log"
    log_path.write_text("", encoding="utf-8")
    nl = chr(10)
    extra = (nl + "impact:" + nl + '  - reading: "disk./data.used_ratio"' + nl + '    op: ">"' + nl
             + "    value: 0.9" + nl + "    for_s: 0" + nl + LOG_TEXT)
    text = yaml_of({"web": THREE["web"]}, extra).replace(
        f'    health: "{THREE["web"]}"' + nl, f'    health: "{THREE["web"]}"' + nl
        + f'    logs: "file:{log_path.as_posix()}"' + nl)
    profile = profile_of(tmp_path, text)
    src = ReadingsSource(profile, {"docker": SyncDriver()}, http_of(ok_handler), clock=lambda: BASE_T)
    await src.tick(BASE_T)
    assert names.seen["state"].startswith("readings-state"), names.seen
    assert names.seen["disk"].startswith("readings-disk"), names.seen
    assert names.seen["log"].startswith("readings-log"), names.seen


async def test_a_late_coroutine_is_closed_when_the_waiting_call_is_cancelled(recwarn):
    # A sync `state()` that answers with a coroutine after nobody waits for it any more: closed,
    # not dropped (a dropped one warns "coroutine ... was never awaited" and is garbage). The
    # timeout path closes it; so must a cancel (the tick's deadline cancels sources).
    import inspect
    from clockbot.readings import runtime as runtime_mod
    release = threading.Event()
    box = {}

    async def late():
        return 1

    def fn():
        release.wait(20.0)
        box["coro"] = late()
        return box["coro"]

    task = asyncio.ensure_future(runtime_mod.run_sync(("state", id(box), "cancel"), fn, timeout_s=30.0))
    await asyncio.sleep(0.1)  # the call is running on its thread
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    release.set()
    for _ in range(100):  # the thread answers, the done-callback runs
        if "coro" in box and inspect.getcoroutinestate(box["coro"]) == inspect.CORO_CLOSED:
            break
        await asyncio.sleep(0.02)
    assert inspect.getcoroutinestate(box["coro"]) == inspect.CORO_CLOSED


# ---- round 5: `rollout_at` (the k8s driver's newest ReplicaSet of any kind) ---------------------

async def test_rollout_at_is_read_from_the_driver_like_release_at(tmp_path):
    from clockbot.readings import runtime_readings
    values = await runtime_readings("web", Driver(state={**STATE, "rollout_at": 1234.5}), BASE_T)
    by = {v.name: v for v in values}
    v = by["web.rollout_at"]
    assert v.state == OK and v.value == 1234.5 and v.source == "runtime" and v.trust == "TRUSTED"
    assert RUNTIME_KEYS[-1] == "rollout_at" and "web.release_at" in by


async def test_a_driver_without_rollout_at_reads_not_checked_driver_does_not_report_it():
    # Docker and systemd have no rollouts: the same answer `release_at` gives, never a zero.
    from clockbot.readings import runtime_readings
    by = {v.name: v for v in await runtime_readings("web", Driver(), BASE_T)}
    v = by["web.rollout_at"]
    assert v.state == NOT_CHECKED and v.why == "driver does not report it" and v.value is None
    assert by["web.release_at"].state == OK  # only the missing key is not checked


async def test_a_text_or_non_finite_rollout_at_is_not_checked():
    from clockbot.readings import runtime_readings
    for raw, why in (("yesterday", "wrong type"), (float("nan"), "non-finite")):
        by = {v.name: v for v in await runtime_readings(
            "web", Driver(state={**STATE, "rollout_at": raw}), BASE_T)}
        assert by["web.rollout_at"].state == NOT_CHECKED and by["web.rollout_at"].why == why


async def test_a_real_source_answers_web_rollout_at_from_the_tick_and_the_read_through(tmp_path):
    profile = profile_of(tmp_path, yaml_of({"web": THREE["web"], "api": THREE["api"]}))

    class PerService(Driver):
        async def state(self, service):
            base = await super().state(service)
            return {**base, "rollout_at": 777.0} if service.platform.service == "web" else base

    src = ReadingsSource(profile, {"docker": PerService()}, http_of(ok_handler),
                         clock=lambda: BASE_T, log_tail=NoTail())
    await src.tick(BASE_T)
    web, api = src.read("web.rollout_at"), src.read("api.rollout_at")
    assert web.state == OK and web.value == 777.0 and web.trust == "TRUSTED"
    assert api.state == NOT_CHECKED and api.why == "driver does not report it"  # not "unknown reading"
    got = await src.refresh(["web.rollout_at"], BASE_T + 3.0)
    assert got["web.rollout_at"].value == 777.0 and got["web.rollout_at"].at == BASE_T + 3.0
    assert [v.value for _at, v in src.rings.ring("web.rollout_at").tick_samples()] == [777.0]
