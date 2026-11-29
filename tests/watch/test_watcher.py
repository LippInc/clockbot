"""P5-6: the watcher, the join of the built-in rules (`clockbot.watch.watcher`).

Every scenario runs the real pieces end to end on a virtual-time event loop: a real `ReadingsSource` (its
fixed ticks, its 9 s deadline, its blind rewrite) on an httpx MockTransport and a scripted fake driver, the
real `ServiceTrack`, `Tracker`, `triggers`, `slow_mixed` and `Forecast`, and a fake intake that records every
call. Time costs nothing: a sleep only moves the loop's clock, so a 75 s boot or a 20 minute OOM window runs in
milliseconds and exactly.

The fake intake is written from the calls the brief and map 4.2 name, all sync: `sweep(now)`, `accept(alerts,
now)` (a list), `restore(alerts, now)`, `reforward(alert, now)`, `withdraw(key, why, now)`. It keeps a tiny book
(key -> status) so each accept says whether it was a change. Calls the brief did not name and the fake needed:
`sweep`, `restore`, and the `now` and `why` arguments.

Every check has a known-bad: a run with the piece removed (a patched module, a planted subclass) that the same
check must refuse. A check never reads the answer from the code under test: the expected times are worked out
by hand in the comments.
"""
from __future__ import annotations

import asyncio
import dataclasses
import re
import socket
from collections import namedtuple
from types import SimpleNamespace

import httpx
import pytest

from clockbot.profile import load
from clockbot.readings import MET, NOT_MET, ReadingsSource, ok
from clockbot.readings.value import not_checked
from clockbot.readings import probe as probe_mod
from clockbot.readings import source as source_mod
from clockbot.watch import forecast as forecast_mod
from clockbot.watch import state as state_mod
from clockbot.watch import track as track_mod
from clockbot.watch import watcher as watcher_mod
from clockbot.watch.forecast import Forecast
from clockbot.watch.watcher import JobLedger, Watcher, forecast_phrase

BASE_T = 1_000_000.0  # the fake wall clock's origin; the virtual loop's time is added to it


# ======================================================================================================
# The virtual-time loop (the readings tick tests' own device, copied so this file stands alone)
# ======================================================================================================
class VirtualLoop(asyncio.SelectorEventLoop):
    """An event loop whose time only moves when every task waits on a timer: the select call that would sleep for
    `timeout` advances the loop's clock by `timeout` instead."""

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


CURRENT: dict = {}


def vrun(main):
    loop = VirtualLoop()
    CURRENT["loop"] = loop
    try:
        return loop.run_until_complete(main(loop))
    finally:
        pending = [t for t in asyncio.all_tasks(loop) if not t.done()]
        for t in pending:
            t.cancel()
        if pending:
            loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
        loop.close()
        CURRENT.clear()


# ======================================================================================================
# The fake intake
# ======================================================================================================
Call = namedtuple("Call", "t kind payload now change")


class FakeIntake:
    """Records every call with the loop time it arrived at and the `now` it was given."""

    def __init__(self, loop):
        self.loop = loop
        self.calls: list[Call] = []
        self.book: dict[str, str] = {}

    def _add(self, kind, payload, now, change=False):
        self.calls.append(Call(self.loop.time(), kind, payload, now, change))

    def sweep(self, now):
        self._add("sweep", None, now)

    def accept(self, alerts, now):
        assert isinstance(alerts, list), "accept takes a list of alerts"
        for a in alerts:
            change = self.book.get(a.key) != a.status
            self.book[a.key] = a.status
            self._add("accept", a, now, change)

    def restore(self, alerts, now):
        for a in alerts:
            self.book[a.key] = a.status
        self._add("restore", list(alerts), now)

    def reforward(self, alert, now):
        self._add("reforward", alert, now)

    def withdraw(self, key, why, now):
        self.book.pop(key, None)  # a key the book never held is a no-op
        self._add("withdraw", (key, why), now)

    # ---- views
    def changes(self):
        """(rule, status) of every accept that changed the book, in order."""
        return [(c.payload.name, c.payload.status) for c in self.calls if c.kind == "accept" and c.change]

    def change_calls(self, name=None, status=None):
        return [c for c in self.calls if c.kind == "accept" and c.change
                and (name is None or c.payload.name == name) and (status is None or c.payload.status == status)]

    def kinds(self, *kinds):
        return [c for c in self.calls if c.kind in kinds]

    def quiet(self):
        """No call other than the per-tick sweep."""
        return [c for c in self.calls if c.kind != "sweep"] == []


# ======================================================================================================
# The scripted world
# ======================================================================================================
def doc(services=("web",), rules="on", impact="", disks=(), svc_rules=None, start_s=None, actions="", source_id="builtin"):
    """A setup file: docker services each with a health URL, one builtin alert source."""
    svc_rules = svc_rules or {}
    start_s = start_s or {}
    out = ["version: 1", "app: {name: notes}", "services:"]
    for sid in services:
        out.append(f"  {sid}:")
        out.append(f"    platform: {{kind: docker, project: notes, service: {sid}}}")
        out.append(f'    health: "http://{sid}:8000/healthz"')
        if sid in svc_rules:
            out.append(f"    rules: {svc_rules[sid]}")
        if sid in start_s:
            out.append(f"    start_s: {start_s[sid]}")
    if impact:
        out.append("impact:")
        out += [f"  - {line}" for line in impact.splitlines()]
    if actions:
        out.append("actions:")
        out += [f"  {line}" for line in actions.splitlines()]
    disk_text = f", disks: [{', '.join(disks)}]" if disks else ""
    out += ["alerts:", "  sources:", f"    - {{id: {source_id}, kind: builtin, rules: {rules}{disk_text}}}"]
    return "\n".join(out) + "\n"


def write(tmp_path, text, name="clockbot.yaml"):
    p = tmp_path / name
    p.write_text(text, encoding="utf-8")
    return load(p)


def good_state(sid, t, **over):
    """A healthy running service. `starts_10m` None = the driver does not report it."""
    d = {"running": True, "starts_10m": 0, "oom": False, "memory_ratio": 0.4,
         "last_change_at": BASE_T - 3600.0, "acting": False, "asleep": False}
    d.update(over)
    return d


class ScriptDriver:
    """An async driver answering `fn(service id, loop time)`; the id is the docker `service`."""

    def __init__(self, fn, loop):
        self.fn, self.loop = fn, loop

    async def state(self, svc):
        return self.fn(svc.platform.service, self.loop.time())


def ok_health(sid, t):
    return "ok"


def dns_error(request):
    exc = httpx.ConnectError("name resolution failed", request=request)
    exc.__cause__ = socket.gaierror(-2, "Name or service not known")
    raise exc


def refused_error(request):
    exc = httpx.ConnectError("connection refused", request=request)
    exc.__cause__ = ConnectionRefusedError(111, "refused")
    raise exc


class NoTail:
    def lines(self, service, since):
        return []


class Rig(SimpleNamespace):
    pass


def play(tmp_path, monkeypatch, text, *, health=ok_health, state=good_state, duration=300.0, events=(),
         watcher_cls=Watcher, source_cls=ReadingsSource, jobs=None, skip=None, disk=None, restore=None,
         offset=None, poll_s=10.0, control=None, profile=None, attach=True):
    """Run `text` for `duration` virtual seconds and return the rig.

    `health(sid, t)` answers a mode per service and loop time: "ok", "slow:<s>", "down" (refused), "dns", "hang".
    `state(sid, t)` is the driver's dict. `disk(path, t)` is a used ratio. `events` is a list of `(t, fn(rig))`
    run at that loop time. `offset(t)` is added to the wall clock (a clock step). `restore` is a list of job-log
    entries handed to `restore` before the first tick."""
    profile = profile or write(tmp_path, text)
    monkeypatch.setattr(probe_mod, "time", SimpleNamespace(monotonic=lambda: CURRENT["loop"].time()))

    async def main(loop):
        rig = Rig(loop=loop, profile=profile, http_calls=[], runners=[])
        rig.clock = lambda: BASE_T + loop.time() + (offset(loop.time()) if offset else 0.0)

        async def handler(request):
            sid = request.url.host
            rig.http_calls.append((loop.time(), sid))
            mode = health(sid, loop.time())
            if mode == "ok":
                return httpx.Response(200)
            if mode.startswith("slow:"):
                await asyncio.sleep(float(mode[5:]))
                return httpx.Response(200)
            if mode == "down":
                refused_error(request)
            if mode == "dns":
                dns_error(request)
            if mode == "hang":
                await asyncio.sleep(3600)
            raise AssertionError(f"unknown health mode {mode!r}")

        if disk is not None:
            async def fake_disk(path, now, timeout_s=None):
                used = disk(path, loop.time())
                if used is None:  # the reading went away
                    return not_checked(f"disk.{path}.used_ratio", "host", "gone", now)
                return ok(f"disk.{path}.used_ratio", used, "host", now)
            monkeypatch.setattr(source_mod, "disk_reading_async", fake_disk)

        http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        extra = {} if control is None else {"control": control}
        rig.src = source_cls(profile, {"docker": ScriptDriver(state, loop)}, http, clock=rig.clock,
                             poll_s=poll_s, log_tail=NoTail(), **extra)
        rig.intake = FakeIntake(loop)
        rig.jobs = jobs(rig.clock) if callable(jobs) else jobs
        rig.watcher = watcher_cls(profile, rig.src, rig.intake, rig.jobs, rig.clock)
        if skip:
            rig.watcher.set_probe_skip(skip)
        if attach:
            rig.attached = rig.watcher.attach()
        if restore is not None:
            rig.restored = rig.watcher.restore(restore, rig.clock())

        def start(src):
            stop = asyncio.Event()
            rig.runners.append((stop, asyncio.ensure_future(src.run(stop))))

        rig.start = start
        rig.stop_first = lambda: rig.runners[0][0].set()
        for at, fn in events:
            loop.call_at(at, fn, rig)
        rig.start(rig.src)
        await asyncio.sleep(duration)
        for stop, _task in rig.runners:
            stop.set()
        await asyncio.wait_for(asyncio.gather(*(task for _s, task in rig.runners)), 30)
        return rig

    return vrun(main)


def tick_of(call: Call) -> float:
    """The tick time a call was made for, as seconds after the run's start."""
    return call.now - BASE_T


# ======================================================================================================
# 1. Kill, worst phase: the alert is in the intake by K + 39 s (map 1.8)
# ======================================================================================================
class PollThenWait(ReadingsSource):
    """Known-bad: the old loop, poll and then wait a whole period, so the cadence drifts."""

    async def run(self, stop_event):
        while not stop_event.is_set():
            await self.tick(self.clock())
            try:
                await asyncio.wait_for(stop_event.wait(), self.poll_s)
            except (asyncio.TimeoutError, TimeoutError):
                pass


def kill_latencies(tmp_path, monkeypatch, source_cls, phases=10):
    """For kills spread over one tick period, the seconds from the kill to the ServiceDown firing reaching the
    intake; also asserts the intake's changes are exactly that one firing."""
    worst, seen = 0.0, []
    for i in range(phases):
        kill = 35.0 + i * (10.0 / phases)
        rig = play(tmp_path, monkeypatch, doc(), health=lambda sid, t, k=kill: "hang" if t >= k else "ok",
                   duration=kill + 90, source_cls=source_cls)
        seen.append(rig.intake.changes())
        calls = rig.intake.change_calls("ServiceDown", "firing")
        assert calls, f"no ServiceDown for a kill at {kill}"
        worst = max(worst, calls[0].t - kill)
    return worst, seen


def test_a_killed_app_is_in_the_intake_by_k_plus_39_s_with_one_firing(tmp_path, monkeypatch):
    worst, seen = kill_latencies(tmp_path, monkeypatch, ReadingsSource)
    assert worst <= 39.0, f"the alert reached the intake {worst:.1f} s after the kill"
    assert all(changes == [("ServiceDown", "firing")] for changes in seen), seen


def test_known_bad_poll_then_wait_reaches_the_intake_later_than_45_s(tmp_path, monkeypatch):
    worst, _seen = kill_latencies(tmp_path, monkeypatch, PollThenWait, phases=4)
    assert worst > 45.0, worst


# ======================================================================================================
# 2. Slow gives SlowResponses only
# ======================================================================================================
def test_a_slow_page_gives_slow_responses_and_nothing_else(tmp_path, monkeypatch):
    # Every probe answers up 1 with latency 4 s from S = 30: ServiceDown can never be MET. A: latency > 2 held 60
    # is first MET at the tick 90 (samples at 30..90), so the alert reaches the intake by S + 79 = 109.
    rig = play(tmp_path, monkeypatch, doc(), health=lambda sid, t: "slow:4" if t >= 30 else "ok", duration=200)
    assert rig.intake.changes() == [("SlowResponses", "firing")]
    (call,) = rig.intake.change_calls("SlowResponses")
    assert call.t - 30 <= 79, call.t
    assert call.payload.service == "web" and call.payload.severity == "warning"


def test_known_bad_slow_responses_off_goes_red(tmp_path, monkeypatch):
    rig = play(tmp_path, monkeypatch, doc(rules="{SlowResponses: off}"),
               health=lambda sid, t: "slow:4" if t >= 30 else "ok", duration=200)
    assert rig.intake.changes() != [("SlowResponses", "firing")]


# ======================================================================================================
# 3. Resolved is sent once
# ======================================================================================================
def down_then_up(sid, t):
    return "down" if 40 <= t < 100 else "ok"


class ResendsResolved(Watcher):
    """Known-bad: level-triggered resolve, the resolved record is sent again at every tick the clear test holds."""

    def _tick_target(self, t, view, now):
        before = len(self.intake.calls)
        super()._tick_target(t, view, now)
        for c in self.intake.calls[before:]:
            if c.kind == "accept" and c.payload.status == "resolved":
                self._last_resolved = c.payload
        if getattr(self, "_last_resolved", None) is not None and t.fingerprint == self._last_resolved.fingerprint:
            self.intake.accept([self._last_resolved], now)


def test_resolved_is_sent_once(tmp_path, monkeypatch):
    # Down at the ticks 40..90; fire MET at 60 (down held 20), the firing is sent at 60. Up from 100: up held 60 is
    # first MET at the tick 160, so exactly one resolved, at 160 (and by R + 79 = 179).
    rig = play(tmp_path, monkeypatch, doc(), health=down_then_up, duration=400)
    assert rig.intake.changes() == [("ServiceDown", "firing"), ("ServiceDown", "resolved")]
    firing, resolved = rig.intake.change_calls("ServiceDown")
    assert firing.payload.id == resolved.payload.id and firing.payload.starts_at < resolved.payload.ends_at
    assert resolved.t - 100 <= 79
    accepts = [c for c in rig.intake.calls if c.kind == "accept"]
    assert sum(1 for c in accepts if c.payload.status == "resolved") == 1
    after = [c for c in accepts if c.t > resolved.t]
    assert after == [], "nothing is sent after the resolved"


def test_known_bad_a_level_triggered_resolve_is_sent_every_tick(tmp_path, monkeypatch):
    rig = play(tmp_path, monkeypatch, doc(), health=down_then_up, duration=400, watcher_cls=ResendsResolved)
    accepts = [c for c in rig.intake.calls if c.kind == "accept"]
    assert sum(1 for c in accepts if c.payload.status == "resolved") > 1


# ======================================================================================================
# 4. A 75 s boot and a 70 s wake stay quiet (H1)
# ======================================================================================================
def boot_state(sid, t):
    # the replacement process starts at 65: `last_change_at` moves, the driver says running
    return good_state(sid, t, last_change_at=BASE_T + 65 if t >= 65 else BASE_T - 3600.0)


def boot_health(sid, t):
    return "down" if 60 <= t < 135 else "ok"  # 75 s: the kill at 60, the first good probe at the tick 140


def wake_health(sid, t):
    return "down" if t < 70 else "ok"  # Clockbot starts while the app sleeps; it answers from the tick 70


def no_tracks(monkeypatch):
    monkeypatch.setattr(track_mod.ServiceTrack, "observe", lambda self, now, view, jobs: None)


def test_a_75_s_boot_stays_quiet(tmp_path, monkeypatch):
    # Down ticks 60..130. The start is seen at 70 (last_change_at 65, the tick before read down) and arms the
    # ServiceDown hold-off, which ends at the first good probe (140). ServiceDown A would be MET from 80 and B
    # from 110; B's window starts after the hold-off ends. Nothing is sent.
    rig = play(tmp_path, monkeypatch, doc(), health=boot_health, state=boot_state, duration=300)
    assert rig.intake.quiet(), rig.intake.changes()


def test_a_70_s_wake_stays_quiet(tmp_path, monkeypatch):
    # Down ticks 0..60; the first tick arms watch-start, which ends at the first good probe (70).
    rig = play(tmp_path, monkeypatch, doc(), health=wake_health, duration=300)
    assert rig.intake.quiet(), rig.intake.changes()


def test_known_bad_without_the_service_track_a_boot_and_a_wake_page(tmp_path, monkeypatch):
    no_tracks(monkeypatch)
    boot = play(tmp_path, monkeypatch, doc(), health=boot_health, state=boot_state, duration=300)
    wake = play(tmp_path, monkeypatch, doc(), health=wake_health, duration=300)
    assert not boot.intake.quiet() and not wake.intake.quiet()


# ======================================================================================================
# 5. A crash loop while Docker's count is None gives CrashLooping (H5)
# ======================================================================================================
RESTARTS = (55, 95, 135)


def loop_state(sid, t, ledger=None):
    seen = [r for r in RESTARTS if r <= t]
    return good_state(sid, t, starts_10m=None,
                      last_change_at=BASE_T + seen[-1] if seen else BASE_T - 3600.0)


def loop_health(sid, t):
    return "down" if t >= 50 else "ok"


def test_a_crash_loop_with_no_driver_count_gives_crash_looping(tmp_path, monkeypatch):
    # Down from the tick 50; starts seen at the ticks 60, 100, 140, each with a down tick before it: the tracker
    # counts 3 at 140 and CrashLooping fires there with the driver's count None. The first start armed the one
    # ServiceDown hold-off at 60 (the later two do not, H5) and it ends 120 s on, so ServiceDown fires at 180.
    rig = play(tmp_path, monkeypatch, doc(), health=loop_health, state=loop_state, duration=200)
    assert rig.intake.changes() == [("CrashLooping", "firing"), ("ServiceDown", "firing")]
    crash, down = rig.intake.change_calls()
    assert 140 <= tick_of(crash) < 150 and tick_of(down) == 180.0
    assert crash.payload.service == "web" and crash.payload.severity == "critical"


def test_known_bad_without_the_service_track_there_is_no_crash_looping(tmp_path, monkeypatch):
    no_tracks(monkeypatch)
    rig = play(tmp_path, monkeypatch, doc(), health=loop_health, state=loop_state, duration=200)
    assert ("CrashLooping", "firing") not in rig.intake.changes()


# ======================================================================================================
# 6. An OOM with a fast restart gives OutOfMemory (H4)
# ======================================================================================================
def oom_state(sid, t):
    # the driver latches oom for 600 s from the OOM kill and the fast restart at 50 (the app never reads down)
    return good_state(sid, t, oom=50 <= t < 650, last_change_at=BASE_T + 50 if t >= 50 else BASE_T - 3600.0)


def test_an_oom_with_a_fast_restart_gives_out_of_memory_and_nothing_else(tmp_path, monkeypatch):
    # oom 1 at the ticks 50..640: fires at 50, re-asserts, and clears when oom 0 has held 600 s (650 -> 1250).
    rig = play(tmp_path, monkeypatch, doc(), state=oom_state, duration=1300)
    assert rig.intake.changes() == [("OutOfMemory", "firing"), ("OutOfMemory", "resolved")]
    firing, resolved = rig.intake.change_calls()
    assert tick_of(firing) == 50.0 and tick_of(resolved) == 1250.0


def test_known_bad_out_of_memory_off_gives_nothing(tmp_path, monkeypatch):
    rig = play(tmp_path, monkeypatch, doc(rules="{OutOfMemory: off}"), state=oom_state, duration=300)
    assert rig.intake.changes() == []


# ======================================================================================================
# 7. Blind gives one WatcherBlind and no ServiceDown (M9)
# ======================================================================================================
def blind_health(sid, t):
    return "dns" if 60 <= t < 150 else "ok"


def test_a_blind_stretch_gives_one_watcher_blind_and_no_service_down(tmp_path, monkeypatch):
    # The name stops resolving at 60 while the driver says running: blind ticks 60..140. Held blind 20 s is MET
    # at 80, the firing is sent then; up is not_checked (watcher_blind) so ServiceDown has nothing to fire on.
    # Not blind from 150: held 60 s is MET at 210, the resolved is sent once.
    rig = play(tmp_path, monkeypatch, doc(), health=blind_health, duration=300)
    assert rig.intake.changes() == [("WatcherBlind", "firing"), ("WatcherBlind", "resolved")]
    firing, resolved = rig.intake.change_calls()
    assert tick_of(firing) == 80.0 and tick_of(resolved) == 210.0
    assert firing.payload.service is None and firing.payload.severity == "critical"
    assert firing.payload.starts_at == BASE_T + 60


def test_known_bad_without_the_blind_verdict_service_down_pages_instead(tmp_path, monkeypatch):
    monkeypatch.setattr(source_mod, "judge", lambda probes, running, control_ok: False)
    rig = play(tmp_path, monkeypatch, doc(), health=blind_health, duration=300)
    assert ("WatcherBlind", "firing") not in rig.intake.changes()
    assert ("ServiceDown", "firing") in rig.intake.changes()


def test_a_blind_start_waits_for_a_clear_tick_for_at_most_120_s(tmp_path, monkeypatch):
    # Blind from the first tick and never clear: held blind 20 s is MET from 20, but WatcherBlind's own hold-off
    # (until a tick has read not blind, at most 120 s from the first tick) lets the page out at the tick 120.
    rig = play(tmp_path, monkeypatch, doc(), health=lambda sid, t: "dns", duration=200)
    (firing,) = rig.intake.change_calls("WatcherBlind", "firing")
    assert tick_of(firing) == 120.0
    assert not rig.intake.change_calls("ServiceDown")


def test_a_blind_start_that_clears_before_going_blind_has_no_hold_off(tmp_path, monkeypatch):
    rig = play(tmp_path, monkeypatch, doc(), health=lambda sid, t: "dns" if t >= 30 else "ok", duration=200)
    (firing,) = rig.intake.change_calls("WatcherBlind", "firing")
    assert tick_of(firing) == 50.0  # blind ticks 30, 40, 50 (held 20 s)


class NoBlindHoldOff(Watcher):
    """Known-bad: WatcherBlind is never held off at start."""

    def _blocked(self, t, now):
        return False


def test_known_bad_a_blind_start_without_its_hold_off_pages_at_once(tmp_path, monkeypatch):
    rig = play(tmp_path, monkeypatch, doc(), health=lambda sid, t: "dns", duration=200, watcher_cls=NoBlindHoldOff)
    (firing,) = rig.intake.change_calls("WatcherBlind", "firing")
    assert tick_of(firing) < 120.0


# ======================================================================================================
# 8. `rules: off`: the poll runs, on_tick never does
# ======================================================================================================
class CountingWatcher(Watcher):
    ticks = 0

    async def on_tick(self, now):
        type(self).ticks += 1
        await super().on_tick(now)


class AlwaysAttached(CountingWatcher):
    """Known-bad: registers its hook whatever `rules` says."""

    def attach(self):
        self.readings.add_tick_hook(self.on_tick)
        return True


def rules_off_run(tmp_path, monkeypatch, cls):
    cls.ticks = 0
    rig = play(tmp_path, monkeypatch, doc(rules="off"), health=lambda sid, t: "dns", duration=100, watcher_cls=cls)
    return rig, cls.ticks


def test_rules_off_never_calls_on_tick_and_the_poll_still_runs(tmp_path, monkeypatch):
    rig, calls = rules_off_run(tmp_path, monkeypatch, CountingWatcher)
    assert calls == 0 and rig.attached is False
    assert rig.intake.calls == [], "not even a sweep"
    # the poll ran: the stored samples exist and the blind rewrite still applied (z23, 4.1)
    assert rig.src.read("clockbot.blind").value == 1
    assert rig.src.read("web.up").state == "not_checked" and rig.src.read("web.up").why == "watcher_blind"
    assert len(rig.http_calls) >= 9


def test_known_bad_a_hook_registered_under_rules_off_is_called(tmp_path, monkeypatch):
    _rig, calls = rules_off_run(tmp_path, monkeypatch, AlwaysAttached)
    assert calls > 0


def test_rules_off_still_withdraws_a_restored_alert_and_a_reload_back_on_attaches(tmp_path, monkeypatch):
    # An old firing line with the rules off now: nothing is judged, and the key is withdrawn, never kept.
    entries = [{"kind": "alert", "source": "builtin", "id": "builtin:builtin/ServiceDown/web@1.000",
                "fingerprint": "builtin/ServiceDown/web", "status": "firing", "starts_at": 1.0}]
    on = write(tmp_path, doc(rules="on"), "on.yaml")

    def turn_on(rig):
        rig.reload_result = rig.watcher.reload(on)

    rig = play(tmp_path, monkeypatch, doc(rules="off"), health=lambda sid, t: "down", duration=250,
               restore=entries, events=[(50, turn_on)])
    assert [c.payload for c in rig.intake.kinds("withdraw")] == [("builtin:builtin/ServiceDown/web", "target_gone")]
    assert rig.reload_result is rig.src  # no disk changed: the same source
    # the rules came on at 50: the reload registered the hook, the first judged tick is 50 (its first tick for the
    # track: watch-start arms, and with no good probe it ends at start_s = 120 s later), and the dead app pages at 170
    assert min(c.now for c in rig.intake.kinds("sweep")) == BASE_T + 50
    assert rig.intake.changes() == [("ServiceDown", "firing")]
    assert tick_of(rig.intake.change_calls()[0]) == 170.0


# ======================================================================================================
# 9. The file's ServiceDown for_s reaches slow_b
# ======================================================================================================
def mixed_health(sid, t):
    # SlowResponses for_s 120: a window of 12 ticks that needs 6 bad ones (slow or down). Ticks 120, 130, 140 are
    # slow (4 s), 150..170 fast, ticks 180, 190, 200 down. At the tick 200 the window holds 3 slow + 3 down = 6, and
    # three consecutive down ticks make ServiceDown's A (held 20 s) MET; at 190 it holds only 5. The ring must cover
    # a ServiceDown for_s of 100, or A reads not_checked and B with it: hence nothing happens before 120.
    k = round(t / 10)
    if 12 <= k <= 14:
        return "slow:4"
    if 18 <= k <= 20:
        return "down"
    return "ok"


def slow_b_run(tmp_path, monkeypatch, rules, **kw):
    text = doc(rules=rules, **kw)
    rig = play(tmp_path, monkeypatch, text, health=mixed_health, duration=300)
    return rig, [tick_of(c) for c in rig.intake.change_calls("SlowResponses", "firing")]


SLOW_120 = "SlowResponses: {for_s: 120}"


def test_the_files_service_down_for_s_reaches_slow_b(tmp_path, monkeypatch):
    # ServiceDown for_s 100 in the file (the builtin source's map): at the tick 200 ServiceDown A is not MET, so B
    # reads MET there and SlowResponses fires at 200. With the table's 20 s B would stand down at 200 (A is MET
    # for 20 s) and fire at 210.
    rig, fired = slow_b_run(tmp_path, monkeypatch, "{ServiceDown: {for_s: 100}, " + SLOW_120 + "}")
    assert fired == [200.0]
    assert ("ServiceDown", "firing") not in rig.intake.changes()


def test_slow_b_reads_the_service_down_for_s_also_when_service_down_is_off_for_it(tmp_path, monkeypatch):
    # web switches ServiceDown off; the builtin source's map still says 100 s: B reads that.
    rig, fired = slow_b_run(tmp_path, monkeypatch, "{ServiceDown: {for_s: 100}, " + SLOW_120 + "}",
                            svc_rules={"web": "{ServiceDown: off}"})
    assert fired == [200.0]
    assert not rig.intake.change_calls("ServiceDown")


def test_the_service_own_service_down_for_s_wins_over_the_apps(tmp_path, monkeypatch):
    rig, fired = slow_b_run(tmp_path, monkeypatch, "{ServiceDown: {for_s: 10}, " + SLOW_120 + "}",
                            svc_rules={"web": "{ServiceDown: {for_s: 100}}"})
    assert fired == [200.0]


def test_with_no_service_down_setting_slow_b_reads_the_tables_20_s_and_stands_down_on_a_down_page(tmp_path, monkeypatch):
    # ServiceDown off for web and no number anywhere: the table's 20 s. At 200 a down page stands B down (nobody
    # is paged for it, B still yields to it); B fires at 210. No ServiceDown alert exists.
    rig, fired = slow_b_run(tmp_path, monkeypatch, "{" + SLOW_120 + "}", svc_rules={"web": "{ServiceDown: off}"})
    assert fired == [210.0]
    assert not rig.intake.change_calls("ServiceDown")


def test_known_bad_slow_b_called_without_the_service_down_for_s_reads_20(tmp_path, monkeypatch):
    real = watcher_mod.slow_mixed.slow_b
    monkeypatch.setattr(watcher_mod.slow_mixed, "slow_b",
                        lambda target, view, ctx, now, down_for_s=None: real(target, view, ctx, now))
    _rig, fired = slow_b_run(tmp_path, monkeypatch, "{ServiceDown: {for_s: 100}, " + SLOW_120 + "}")
    assert fired == [210.0] != [200.0]


# ======================================================================================================
# 10. A reload withdraws: rule_off or target_gone, never a resolve
# ======================================================================================================
def web_down_from_40(sid, t):
    return "down" if sid == "web" and t >= 40 else "ok"


TWO = ("web", "worker")
KEY = "builtin:builtin/ServiceDown/web"


def reload_run(tmp_path, monkeypatch, new_text, duration=200):
    new = write(tmp_path, new_text, "new.yaml")

    def do(rig):
        rig.reloaded = rig.watcher.reload(new, rig.clock())

    return play(tmp_path, monkeypatch, doc(TWO), health=web_down_from_40, duration=duration, events=[(120, do)])


def test_a_reload_that_switches_a_rule_off_withdraws_with_rule_off_and_sends_no_resolve(tmp_path, monkeypatch):
    rig = reload_run(tmp_path, monkeypatch, doc(TWO, rules="{ServiceDown: off}"))
    assert rig.intake.changes() == [("ServiceDown", "firing")]          # fired at 60, never resolved
    (w,) = rig.intake.kinds("withdraw")
    assert w.payload == (KEY, "rule_off") and w.now == BASE_T + 120  # at the reload, with its time
    assert rig.reloaded is rig.src
    assert [c for c in rig.intake.kinds("accept") if c.t > w.t] == [], "a withdrawn target keeps re-asserting"


def test_a_reload_that_removes_the_target_withdraws_with_target_gone(tmp_path, monkeypatch):
    rig = reload_run(tmp_path, monkeypatch, doc(("worker",)))
    assert rig.intake.changes() == [("ServiceDown", "firing")]
    (w,) = rig.intake.kinds("withdraw")
    assert w.payload == (KEY, "target_gone")
    assert [c for c in rig.intake.kinds("accept") if c.t > w.t] == []


def test_known_bad_a_reload_that_does_not_say_which_files_are_declared_withdraws_everything_as_target_gone(
        tmp_path, monkeypatch):
    monkeypatch.setattr(watcher_mod, "switched_off", lambda profile: [])
    rig = reload_run(tmp_path, monkeypatch, doc(TWO, rules="{ServiceDown: off}"))
    (w,) = rig.intake.kinds("withdraw")
    assert w.payload != (KEY, "rule_off")


def test_known_bad_a_reload_that_calls_everything_declared_says_rule_off_for_a_removed_target(tmp_path, monkeypatch):
    monkeypatch.setattr(watcher_mod, "switched_off", lambda profile: ["builtin/ServiceDown/web"])
    rig = reload_run(tmp_path, monkeypatch, doc(("worker",)))
    (w,) = rig.intake.kinds("withdraw")
    assert w.payload != (KEY, "target_gone")


# ======================================================================================================
# 11. A DiskFillingSoon sentence never says inf
# ======================================================================================================
def climbing(path, t):
    return 0.81 + 0.06 * t / 3600.0  # 6 % an hour from 0.81 (p5-common, P5-blind Q4)


DISK_DOC = dict(disks=("/data",), rules="{DiskFillingSoon: {for_s: 600}}")
PHRASE = re.compile(r"; \d+% used, full in about \d+(\.\d)? h$")


def test_the_disk_filling_soon_sentence_names_a_finite_forecast_on_every_record(tmp_path, monkeypatch):
    # 60 min of warm-up, then 600 s held: the first fire is at the minute sample after 4200 s.
    rig = play(tmp_path, monkeypatch, doc(**DISK_DOC), disk=climbing, duration=4500)
    assert rig.intake.changes() == [("DiskFillingSoon", "firing")]
    (first,) = rig.intake.change_calls()
    assert 4200 <= tick_of(first) < 4300
    records = [c.payload for c in rig.intake.kinds("accept")]
    assert len(records) > 20
    for a in records:
        text = a.annotations["summary"]
        assert PHRASE.search(text), text
        assert "inf" not in text and "nan" not in text
    assert a.annotations["summary"].startswith("DiskFillingSoon on disk:/data: fire test held 600 s; ")


class InfForecast(Forecast):
    """A forecast whose newest sample says the disk never fills."""

    def latest(self, target):
        real = super().latest(target)
        return None if real is None else (float("inf"), real[1], real[2])


def test_an_infinite_forecast_is_left_out_of_the_sentence(tmp_path, monkeypatch):
    def with_inf(profile_cls):
        def build(*a, **k):
            w = Watcher(*a, **k)
            w.forecast = InfForecast()
            return w
        return build

    rig = play(tmp_path, monkeypatch, doc(**DISK_DOC), disk=climbing, duration=4500, watcher_cls=with_inf(Watcher))
    records = [c.payload for c in rig.intake.kinds("accept")]
    assert records
    for a in records:
        assert a.annotations["summary"] == "DiskFillingSoon on disk:/data: fire test held 600 s"


def test_known_bad_a_sentence_built_without_the_finite_check_says_inf(tmp_path, monkeypatch):
    monkeypatch.setattr(watcher_mod, "forecast_phrase", lambda latest, now, live: f"full in about {latest[0]:.1f} h")

    def build(*a, **k):
        w = Watcher(*a, **k)
        w.forecast = InfForecast()
        return w

    rig = play(tmp_path, monkeypatch, doc(**DISK_DOC), disk=climbing, duration=4500, watcher_cls=build)
    assert any("inf" in c.payload.annotations["summary"] for c in rig.intake.kinds("accept"))


def test_forecast_phrase_rules():
    now = 1000.0
    assert forecast_phrase((3.2, 0.81, now), now, True) == "81% used, full in about 3.2 h"
    assert forecast_phrase((12.4, 0.5, now - 50), now, True) == "50% used, full in about 12 h"
    assert forecast_phrase((0.06, 0.99, now), now, True) == "99% used, full in about 0.1 h"
    # LOW-2: a disk that is full now (hours at or under 0.05) is not "full in about 0.1 h"
    for hours in (0.05, 0.01, 0.0, -0.5):
        assert forecast_phrase((hours, 1.0, now), now, True) == "100% used, full now", hours
    for bad in (None, (float("inf"), 0.9, now), (float("nan"), 0.9, now), (3.0, float("nan"), now),
                (3.0, 0.9, now - 60), (3.0, 0.9, now + 5), (True, 0.9, now), ("3", 0.9, now)):
        assert forecast_phrase(bad, now, True) is None, bad
    assert forecast_phrase((3.2, 0.81, now), now, False) is None  # the disk reading went away: a stale forecast


def test_a_flat_disk_forecast_is_none_not_inf(tmp_path, monkeypatch):
    # the real Forecast on a flat disk: latest() is inf, the phrase leaves it out
    f = Forecast()
    t = SimpleNamespace(rule="DiskFillingSoon", target="disk:/data", settings={})

    class View:
        def __init__(self):
            self.now = 0.0

        def value_at(self, name, at):
            return ok(name, 0.9, "host", self.now)

    v = View()
    for k in range(80):
        v.now = k * 60.0
        f.observe(t, v, v.now)
    hours, _used, at = f.latest(t)
    assert hours == float("inf")
    assert forecast_phrase(f.latest(t), at, True) is None


# ======================================================================================================
# 12. A clock step back of 30 s on one tick neither fires nor resolves anything
# ======================================================================================================
def glitch_at(tick):
    return lambda t: -30.0 if tick - 0.5 <= t < tick + 0.5 else 0.0


class FiresOnStepBack(Watcher):
    """Known-bad: a watcher that treats a tick stamped before the one it saw as proof of a fire."""
    last = None

    def _note(self, view, now):
        self.back = self.last is not None and now < self.last - 1
        self.last = now if self.last is None else max(self.last, now)
        super()._note(view, now)

    def _verdicts(self, t, view, ctx, now):
        fire, clear = super()._verdicts(t, view, ctx, now)
        return (MET, NOT_MET) if self.back else (fire, clear)


class ResolvesOnStepBack(FiresOnStepBack):
    """Known-bad: ... or of a clear."""

    def _verdicts(self, t, view, ctx, now):
        fire, clear = Watcher._verdicts(self, t, view, ctx, now)
        return (NOT_MET, MET) if self.back else (fire, clear)


def stepped_back(rig) -> bool:
    """Did a tick reach the intake stamped earlier than the tick before it? (The glitch is 30 s behind where the
    tick would have been, so 20 s behind the previous stamp.)"""
    nows = [c.now for c in rig.intake.kinds("sweep")]
    return sum(1 for a, b in zip(nows, nows[1:]) if b < a) == 1


def test_a_clock_step_back_on_a_healthy_app_sends_nothing(tmp_path, monkeypatch):
    rig = play(tmp_path, monkeypatch, doc(), duration=300, offset=glitch_at(150))
    assert stepped_back(rig), "the glitch tick was stamped 30 s back"
    assert rig.intake.quiet()


def test_a_clock_step_back_does_not_fire_a_new_alert_or_resolve_a_firing_one(tmp_path, monkeypatch):
    # Down from 50: the firing is sent at 70 (before the step). The step lands at the tick 120 (stamped 90): no
    # second firing and no resolved, whatever the windows read, and the alert is neither lost nor re-sent.
    rig = play(tmp_path, monkeypatch, doc(), health=lambda sid, t: "down" if t >= 50 else "ok", duration=300,
               offset=glitch_at(120))
    assert stepped_back(rig)
    assert rig.intake.changes() == [("ServiceDown", "firing")]
    assert tick_of(rig.intake.change_calls()[0]) == 70.0


def test_a_clock_step_back_on_the_tick_that_would_resolve_resolves_only_after_fresh_samples(tmp_path, monkeypatch):
    # Down 50..90, up from 100: ServiceDown fires at 70 and up held 60 would be MET at the tick 160 - the tick the
    # step lands on (stamped 130). The old samples are gone with the old clock: no resolved at 160. The next tick
    # (170) is stamped 170 and the first window of fresh samples that covers 60 s ends at 230: one resolved, there.
    rig = play(tmp_path, monkeypatch, doc(), health=lambda sid, t: "down" if 50 <= t < 100 else "ok", duration=300,
               offset=glitch_at(160))
    assert stepped_back(rig)
    assert rig.intake.changes() == [("ServiceDown", "firing"), ("ServiceDown", "resolved")]
    resolved = rig.intake.change_calls("ServiceDown", "resolved")[0]
    assert tick_of(resolved) == 230.0


@pytest.mark.parametrize("cls,tick,health", [
    (FiresOnStepBack, 150, ok_health),
    (ResolvesOnStepBack, 160, lambda sid, t: "down" if 50 <= t < 100 else "ok"),
])
def test_known_bad_a_watcher_that_acts_on_a_step_back_is_caught(tmp_path, monkeypatch, cls, tick, health):
    rig = play(tmp_path, monkeypatch, doc(), health=health, duration=300, offset=glitch_at(tick), watcher_cls=cls)
    if cls is FiresOnStepBack:
        assert not rig.intake.quiet()
    else:
        resolved = rig.intake.change_calls("ServiceDown", "resolved")
        assert resolved and tick_of(resolved[0]) < 230.0


# ======================================================================================================
# 13. A restart: reload first, restore second; one forward at the first fresh MET
# ======================================================================================================
def line(fp, status="firing", starts_at=BASE_T - 100, source="builtin"):
    sid = f"{source}:{fp}@{starts_at:.3f}"
    return {"kind": "alert", "source": source, "id": sid, "fingerprint": fp, "status": status, "starts_at": starts_at,
            "seq": 1}


RESTORE_LOG = [line("builtin/ServiceDown/web"), line("builtin/ServiceDown/old")]
RESTORED_ID = f"builtin:builtin/ServiceDown/web@{BASE_T - 100:.3f}"


def test_restore_puts_the_alert_back_with_no_forward_and_forwards_it_once_at_the_first_fresh_met(tmp_path, monkeypatch):
    rig = play(tmp_path, monkeypatch, doc(), health=lambda sid, t: "down", duration=100, restore=RESTORE_LOG)
    restore_calls = rig.intake.kinds("restore")
    assert len(restore_calls) == 1 and [a.id for a in restore_calls[0].payload] == [RESTORED_ID]
    assert [c.payload for c in rig.intake.kinds("withdraw")] == [("builtin:builtin/ServiceDown/old", "target_gone")]
    # at restore: no accept, no forward; the order is restore/withdraw first
    first_tick = min(c.t for c in rig.intake.kinds("sweep"))
    assert all(c.t <= first_tick for c in rig.intake.kinds("restore", "withdraw"))
    # the app is down from the first tick: fire MET at 20 (down held 20): one forward, then only re-asserts
    forwards = rig.intake.kinds("reforward")
    assert len(forwards) == 1 and forwards[0].payload.id == RESTORED_ID and tick_of(forwards[0]) == 20.0
    assert rig.intake.changes() == [], "the same id re-asserted: the book sees no change"
    assert all(c.payload.id == RESTORED_ID for c in rig.intake.kinds("accept"))


def test_known_bad_a_restore_before_the_reload_withdraws_every_alert_as_target_gone(tmp_path, monkeypatch):
    def build(profile, readings, intake, jobs, clock):
        w = Watcher(profile, readings, intake, jobs, clock)
        w.tracker = state_mod.Tracker("builtin", w._tracks, poll_s=readings.poll_s)  # a tracker no file was loaded into
        return w

    rig = play(tmp_path, monkeypatch, doc(), health=lambda sid, t: "down", duration=100, restore=RESTORE_LOG,
               watcher_cls=build)
    assert (KEY, "target_gone") in [c.payload for c in rig.intake.kinds("withdraw")]
    assert not rig.intake.kinds("restore")


# ======================================================================================================
# 14. The sweep comes first, with the tick time
# ======================================================================================================
class LateSweep(Watcher):
    """Known-bad: the alert book is swept after the rules ran."""

    async def on_tick(self, now):
        sweep, self.intake.sweep = self.intake.sweep, lambda n: None
        try:
            await super().on_tick(now)
        finally:
            self.intake.sweep = sweep
        self.intake.sweep(now)


def sweep_before_every_accept(intake) -> bool:
    last = None
    for c in intake.calls:
        if c.kind == "sweep":
            last = c.now
        elif last != c.now:
            return False
    return True


def test_each_tick_sweeps_before_it_accepts_with_the_tick_time(tmp_path, monkeypatch):
    rig = play(tmp_path, monkeypatch, doc(), health=down_then_up, duration=300)
    assert rig.intake.kinds("accept") and sweep_before_every_accept(rig.intake)
    sweeps = [c.now for c in rig.intake.kinds("sweep")]
    assert sweeps == [BASE_T + 10 * k for k in range(len(sweeps))]  # one per tick, on the grid


def test_known_bad_a_sweep_after_the_rules_is_caught(tmp_path, monkeypatch):
    rig = play(tmp_path, monkeypatch, doc(), health=down_then_up, duration=300, watcher_cls=LateSweep)
    assert not sweep_before_every_accept(rig.intake)


# ======================================================================================================
# 15. A skipped probe: ServiceDown reads running
# ======================================================================================================
def running_stops(sid, t):
    return good_state(sid, t, running=t < 50)


class SkipOnlyInTheSource(Watcher):
    """Known-bad: the skip reaches the readings but not the rules."""

    def set_probe_skip(self, skip):
        self.readings.set_probe_skip(dict(skip))


def test_a_service_whose_probe_is_skipped_pages_on_running(tmp_path, monkeypatch):
    # No probe is ever made; running reads 0 from the tick 50: held 20 s is MET at 70.
    rig = play(tmp_path, monkeypatch, doc(), state=running_stops, duration=150, skip={"web": "free_hours"})
    assert rig.http_calls == []
    assert rig.intake.changes() == [("ServiceDown", "firing")]
    assert tick_of(rig.intake.change_calls()[0]) == 70.0
    assert rig.src.read("web.up").why == "free_hours"


def test_known_bad_a_skipped_probe_read_as_up_can_never_page(tmp_path, monkeypatch):
    rig = play(tmp_path, monkeypatch, doc(), state=running_stops, duration=150, skip={"web": "free_hours"},
               watcher_cls=SkipOnlyInTheSource)
    assert rig.intake.changes() == []


# ======================================================================================================
# 16. The release signal reaches the track through the readings source (k8s rollout_at)
# ======================================================================================================
def rollout_state(sid, t):
    return good_state(sid, t, rollout_at=BASE_T + 65 if t >= 65 else BASE_T - 100.0)


def test_rollout_at_from_the_readings_arms_the_release_hold_off(tmp_path, monkeypatch):
    # A rolling replacement: the new ReplicaSet at 65, the pods down 60..130. The release hold-off ends at the
    # first good probe (140): ServiceDown is held off and nothing is sent.
    rig = play(tmp_path, monkeypatch, doc(), health=boot_health, state=rollout_state, duration=300)
    assert rig.intake.quiet(), rig.intake.changes()


def test_known_bad_a_driver_that_reports_no_rollout_pages(tmp_path, monkeypatch):
    rig = play(tmp_path, monkeypatch, doc(), health=boot_health, state=good_state, duration=300)
    assert ("ServiceDown", "firing") in rig.intake.changes()


# ======================================================================================================
# 17. Jobs: what the track reads
# ======================================================================================================
def covered_starts(rig):
    for k, r in enumerate(RESTARTS):
        rig.jobs.begin("web", BASE_T + r - 3)
        rig.jobs.end(rig.jobs._records[-1], BASE_T + r + 3)


def test_starts_inside_a_clockbot_job_are_not_counted_and_always_arm(tmp_path, monkeypatch):
    # The same crash loop as above, but every restart is inside a Clockbot job (with its ended_at): the tracker
    # counts none of them, CrashLooping stays quiet, and each start arms its hold-off (the last at 140 holds until
    # 260), so ServiceDown stays quiet too.
    rig = play(tmp_path, monkeypatch, doc(), health=loop_health, state=loop_state, duration=200,
               jobs=lambda clock: JobLedger(clock), events=[(1, covered_starts)])
    assert rig.intake.quiet(), rig.intake.changes()
    assert rig.watcher._tracks["web"].starts_10m(BASE_T + 190) == 0


def test_known_bad_without_the_job_store_the_same_loop_pages_crash_looping(tmp_path, monkeypatch):
    rig = play(tmp_path, monkeypatch, doc(), health=loop_health, state=loop_state, duration=200, jobs=None)
    assert ("CrashLooping", "firing") in rig.intake.changes()


async def _fail(ledger):
    with ledger.running("web"):
        raise RuntimeError("the step failed")


async def _hang(ledger):
    with ledger.running("web"):
        await asyncio.sleep(3600)


def test_a_job_always_gets_an_end_whatever_ended_it():
    # A moving clock: a job's end is the time it ended, not the time it began (LOW-4).
    now = {"t": 500.0}
    ledger = JobLedger(clock=lambda: now["t"])
    with ledger.running("web"):
        now["t"] = 510.0  # a job that ran 10 s and succeeded

    async def failing():
        with ledger.running("web"):
            now["t"] = 530.0
            raise RuntimeError("the step failed")  # ran 20 s, then failed

    now["t"] = 520.0
    with pytest.raises(RuntimeError):
        asyncio.run(failing())

    async def killed():
        now["t"] = 540.0
        task = asyncio.ensure_future(_hang(ledger))
        await asyncio.sleep(0)
        now["t"] = 590.0  # the kill comes 50 s into the job
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(killed())
    records = ledger.for_service("web", 600.0)
    assert [(r.started_at, r.ended_at) for r in records] == [(500.0, 510.0), (520.0, 530.0), (540.0, 590.0)]
    assert ledger.for_service("worker", 600.0) == []


class LeakyLedger(JobLedger):
    """Known-bad: the end is written only when the job succeeds."""

    def running(self, service):
        from contextlib import contextmanager

        @contextmanager
        def cm():
            rec = self.begin(service)
            yield rec
            self.end(rec)
        return cm()


def test_known_bad_a_ledger_that_ends_a_job_only_on_success_leaves_an_open_record():
    ledger = LeakyLedger(clock=lambda: 500.0)
    with pytest.raises(RuntimeError):
        asyncio.run(_fail(ledger))
    assert [r.ended_at for r in ledger.for_service("web", 600.0)] == [None]


def test_the_ledger_forgets_a_record_an_hour_after_its_end_and_never_one_still_running():
    ledger = JobLedger(clock=lambda: 0.0)
    done = ledger.begin("web", 0.0)
    ledger.end(done, 10.0)
    running = ledger.begin("web", 20.0)
    assert len(ledger.for_service("web", 3000.0)) == 2
    assert ledger.for_service("web", 10.0 + watcher_mod.JOB_KEEP_S + 1) == [running]
    ledger.end(running, 30.0)
    ledger.end(running, 99.0)  # a second end never moves the first
    assert running.ended_at == 30.0


# ======================================================================================================
# 18. The poll period reaches the track and the tracker
# ======================================================================================================
def test_the_readings_poll_period_reaches_the_service_track_and_the_tracker(tmp_path, monkeypatch):
    profile = write(tmp_path, doc())
    src = ReadingsSource(profile, {}, httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200))),
                         poll_s=5.0, log_tail=NoTail())
    w = Watcher(profile, src, SimpleNamespace(), None, lambda: 0.0)
    assert w._tracks["web"].poll_s == 5.0
    assert w.tracker._gap_s == 1.5 * 5.0


def test_known_bad_a_track_built_without_the_poll_period_keeps_the_default(tmp_path, monkeypatch):
    real = track_mod.ServiceTrack
    monkeypatch.setattr(watcher_mod, "ServiceTrack",
                        lambda sid, has_health, **kw: real(sid, has_health, **{k: v for k, v in kw.items() if k != "poll_s"}))
    profile = write(tmp_path, doc())
    src = ReadingsSource(profile, {}, httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200))),
                         poll_s=5.0, log_tail=NoTail())
    w = Watcher(profile, src, SimpleNamespace(), None, lambda: 0.0)
    assert w._tracks["web"].poll_s != 5.0


# ======================================================================================================
# 19. A reload that changes a disk builds a new readings source
# ======================================================================================================
def flat_disk(path, t):
    return 0.5


def reload_disks_run(tmp_path, monkeypatch, new_text):
    new = write(tmp_path, new_text, "new.yaml")

    def do(rig):
        rig.old = rig.src
        rig.stop_first()
        rig.new = rig.watcher.reload(new, rig.clock())
        rig.start(rig.new)

    return play(tmp_path, monkeypatch, doc(), disk=flat_disk, duration=200, skip={"web": "free_hours"},
                events=[(65, do)])


def test_a_reload_that_adds_a_disk_builds_a_new_source_that_keeps_the_hook_and_the_skips(tmp_path, monkeypatch):
    rig = reload_disks_run(tmp_path, monkeypatch, doc(disks=("/data",)))
    assert rig.new is not rig.old and rig.watcher.readings is rig.new
    assert rig.new.disk_paths == ["/data"] and rig.old.disk_paths == []
    value = rig.new.read("disk./data.used_ratio")
    assert value.state == "ok" and value.value == 0.5
    # the rules went on running from the new source's ticks (the hook was re-registered)...
    after = [c.now for c in rig.intake.kinds("sweep") if c.now >= BASE_T + 65]
    assert len(after) >= 10
    # ...and the skip was carried: web's probe was never made
    assert rig.http_calls == []
    # the rings were carried (same ring length): the new disk's own ring starts at the reload
    assert min(at for at, _ in rig.new.rings.ring("disk./data.used_ratio").tick_samples()) >= BASE_T + 65


def test_known_bad_a_reload_that_keeps_the_old_source_has_no_new_disk(tmp_path, monkeypatch):
    monkeypatch.setattr(watcher_mod, "_same_inputs", lambda old, new: True)
    rig = reload_disks_run(tmp_path, monkeypatch, doc(disks=("/data",)))
    assert rig.new is rig.old and rig.new.disk_paths == []


def test_a_reload_that_changes_only_a_rule_keeps_the_source_and_its_rings(tmp_path, monkeypatch):
    new = write(tmp_path, doc(rules="{MemoryHigh: {above: 0.8}}"), "new.yaml")

    def do(rig):
        rig.before = rig.src.read("web.up")
        rig.same = rig.watcher.reload(new, rig.clock())

    rig = play(tmp_path, monkeypatch, doc(), duration=100, events=[(65, do)])
    assert rig.same is rig.src and rig.src.profile is new and rig.before.state == "ok"
    assert rig.watcher.profile is new


def test_known_bad_a_reload_that_always_rebuilds_replaces_the_source_for_a_rule_change(tmp_path, monkeypatch):
    monkeypatch.setattr(watcher_mod, "_same_inputs", lambda old, new: False)
    new = write(tmp_path, doc(rules="{MemoryHigh: {above: 0.8}}"), "new.yaml")

    def do(rig):
        rig.same = rig.watcher.reload(new, rig.clock())

    rig = play(tmp_path, monkeypatch, doc(), duration=100, events=[(65, do)])
    assert rig.same is not rig.src


# ======================================================================================================
# 20. CustomerCheckFailing for the app-wide group: only Clockbot's own start window applies
# ======================================================================================================
APP_IMPACT = '{reading: "disk./data.used_ratio", op: "<", value: 0.9}'
APP_RULES = "{DiskFilling: off, DiskFillingSoon: off}"


def app_doc():
    return doc(TWO, rules=APP_RULES, impact=APP_IMPACT)


def full_from_start(path, t):
    return 0.95


def test_the_app_group_waits_for_clockbots_start_window_and_no_longer(tmp_path, monkeypatch):
    # Both services are down at the first tick and answer from 70. The disk impact line is violated from the
    # start: for_s 60 would be MET at 60, but the group is inside Clockbot's own start window until every
    # service has read good once (70). It fires at 70, not 60.
    rig = play(tmp_path, monkeypatch, app_doc(), health=lambda sid, t: "down" if t < 70 else "ok",
               disk=full_from_start, duration=200)
    assert rig.intake.changes() == [("CustomerCheckFailing", "firing")]
    (c,) = rig.intake.change_calls()
    assert tick_of(c) == 70.0 and c.payload.service is None and c.payload.labels["target"] == "app"


def test_known_bad_an_app_group_with_no_start_window_pages_at_60(tmp_path, monkeypatch):
    class NoWindow(Watcher):
        def _blocked(self, t, now):
            return False

    rig = play(tmp_path, monkeypatch, app_doc(), health=lambda sid, t: "down" if t < 70 else "ok",
               disk=full_from_start, duration=200, watcher_cls=NoWindow)
    (c,) = rig.intake.change_calls("CustomerCheckFailing", "firing")
    assert tick_of(c) == 60.0


def web_boots(sid, t):
    return "down" if sid == "web" and 190 <= t < 265 else "ok"


def web_restart_state(sid, t):
    return good_state(sid, t, last_change_at=BASE_T + 195 if sid == "web" and t >= 195 else BASE_T - 3600.0)


def violated_from_200(path, t):
    return 0.95 if t >= 200 else 0.5


def test_a_service_hold_off_does_not_hold_the_app_group(tmp_path, monkeypatch):
    # web restarts at 195 (its Slow/Customer hold-off would run to 315); the disk line is violated from 200 and
    # held 60 s at 260: the app-wide group is not held off by a service's boot.
    rig = play(tmp_path, monkeypatch, app_doc(), health=web_boots, state=web_restart_state, disk=violated_from_200,
               duration=330)
    assert rig.intake.changes() == [("CustomerCheckFailing", "firing")]
    assert tick_of(rig.intake.change_calls()[0]) == 260.0


class HoldsTheAppGroup(Watcher):
    """Known-bad: the app group is held by any service's hold-off."""

    def _blocked(self, t, now):
        if t.rule == "CustomerCheckFailing" and t.service is None:
            return any(tr.blocks("CustomerCheckFailing", now) for tr in self._tracks.values())
        return super()._blocked(t, now)


def test_known_bad_an_app_group_held_by_a_service_boot_pages_late(tmp_path, monkeypatch):
    rig = play(tmp_path, monkeypatch, app_doc(), health=web_boots, state=web_restart_state, disk=violated_from_200,
               duration=330, watcher_cls=HoldsTheAppGroup)
    (c,) = rig.intake.change_calls("CustomerCheckFailing", "firing")
    assert tick_of(c) > 260.0


# ======================================================================================================
# 21. The watcher's own surface
# ======================================================================================================
def test_the_numbers_the_watcher_reads_are_the_tables(tmp_path):
    rules = watcher_mod.RULES
    assert watcher_mod.BLIND_STARTUP_HOLDOFF_MAX_S == 120.0 == rules["WatcherBlind"]["fixed"]["startup_holdoff_max_s"]
    assert watcher_mod.RELEASE_HOLDOFF_MAX_S == 600.0
    assert watcher_mod.SAMPLE_EVERY_S == 60.0 == forecast_mod.FIXED["sample_every_s"]
    assert watcher_mod.SERVICE_DOWN_FOR_S == 20


def test_one_raising_target_does_not_stop_the_others_and_is_named_in_the_log(tmp_path, monkeypatch, caplog):
    real = watcher_mod.triggers.fire

    def fire(target, view, ctx, now):
        if target.rule == "OutOfMemory":
            raise ValueError("planted")
        return real(target, view, ctx, now)

    monkeypatch.setattr(watcher_mod.triggers, "fire", fire)
    with caplog.at_level("WARNING", logger="clockbot.watch.watcher"):
        rig = play(tmp_path, monkeypatch, doc(), health=lambda sid, t: "down" if t >= 40 else "ok", duration=150)
    assert ("ServiceDown", "firing") in rig.intake.changes()
    assert any("OutOfMemory" in r.getMessage() and "ValueError" in r.getMessage() for r in caplog.records)
    assert not any("planted" in r.getMessage() for r in caplog.records), "the message text is never logged"


def test_a_good_run_logs_no_warning(tmp_path, monkeypatch, caplog):
    with caplog.at_level("WARNING"):
        play(tmp_path, monkeypatch, doc(), health=down_then_up, duration=300)
    assert [r for r in caplog.records if r.name.startswith("clockbot.watch")] == []


def test_reset_clears_the_episodes_and_the_forecast(tmp_path, monkeypatch):
    def do(rig):
        rig.watcher.reset()

    rig = play(tmp_path, monkeypatch, doc(), health=lambda sid, t: "down" if t >= 40 else "ok", duration=150,
               events=[(100, do)])
    first = rig.intake.change_calls("ServiceDown", "firing")[0].payload
    (again,) = rig.watcher.tracker.firing()
    # the second episode fired at the tick 100 (down since 40, held 20 s: starts_at 80), a new id
    assert first.starts_at == BASE_T + 40 and again.id != first.id and again.starts_at == BASE_T + 80


def test_reset_forgets_the_forecast_history(tmp_path, monkeypatch):
    def do(rig):
        rig.before = len(rig.watcher.forecast.samples(rig.target))
        rig.watcher.reset()

    def find(rig):
        rig.target = next(t for t in rig.watcher._targets if t.rule == "DiskFillingSoon")

    rig = play(tmp_path, monkeypatch, doc(**DISK_DOC), disk=climbing, duration=700, events=[(1, find), (605, do)])
    assert rig.before >= 10
    assert len(rig.watcher.forecast.samples(rig.target)) <= 2  # the minute samples since the reset


# ======================================================================================================
# 22. More of the same surface
# ======================================================================================================
def test_on_tick_does_nothing_if_it_is_called_under_rules_off(tmp_path, monkeypatch):
    # The hook is never registered (above); a stray caller that registers it anyway still gets no evaluation, not
    # even a sweep.
    AlwaysAttached.ticks = 0
    rig = play(tmp_path, monkeypatch, doc(rules="off"), health=lambda sid, t: "down", duration=100,
               watcher_cls=AlwaysAttached)
    assert AlwaysAttached.ticks > 0 and rig.intake.calls == []


def test_attach_registers_the_hook_once_per_source(tmp_path, monkeypatch):
    CountingWatcher.ticks = 0

    def twice(rig):
        assert rig.watcher.attach() is True

    rig = play(tmp_path, monkeypatch, doc(), duration=100, watcher_cls=CountingWatcher, events=[(5, twice)])
    assert CountingWatcher.ticks == len(rig.intake.kinds("sweep"))  # one on_tick per tick, not two


def test_a_reload_that_drops_a_disk_target_forgets_its_forecast_history(tmp_path, monkeypatch):
    new = write(tmp_path, doc(disks=("/data",), rules="{DiskFillingSoon: {for_s: 600}}"), "new.yaml")

    def paths(rig):
        return {t.target for t in rig.watcher._targets if t.rule == "DiskFillingSoon"}

    def note(rig):
        rig.before = {p: len(rig.watcher.forecast._history.get(p[5:], ())) for p in paths(rig)}

    def do(rig):
        rig.reloaded = rig.watcher.reload(new, rig.clock())

    both = doc(disks=("/data", "/logs"), rules="{DiskFillingSoon: {for_s: 600}}")
    rig = play(tmp_path, monkeypatch, both, disk=climbing, duration=420, events=[(400, note), (405, do)])
    assert rig.before == {"disk:/data": 7, "disk:/logs": 7}  # one sample a minute: 0, 60 ... 360
    assert set(rig.watcher.forecast._history) == {"/data"}   # /logs left the file: its history went with it
    assert rig.reloaded is not rig.src                       # and the disk change built a new source


def test_a_new_source_id_withdraws_the_old_alerts_and_alerts_under_the_new_id(tmp_path, monkeypatch):
    new = write(tmp_path, doc(source_id="watch"), "new.yaml")

    def do(rig):
        rig.watcher.reload(new, rig.clock())

    rig = play(tmp_path, monkeypatch, doc(), health=lambda sid, t: "down" if t >= 40 else "ok", duration=200,
               events=[(120, do)])
    assert [c.payload for c in rig.intake.kinds("withdraw")] == [("builtin:builtin/ServiceDown/web", "target_gone")]
    again = rig.intake.change_calls("ServiceDown", "firing")
    assert [c.payload.source for c in again] == ["builtin", "watch"]
    assert again[1].payload.key == "watch:watch/ServiceDown/web"


def test_a_profile_with_no_builtin_source_watches_nothing_and_withdraws_what_it_restores(tmp_path, monkeypatch):
    # The loader always supplies a builtin source (a file with others but none is refused), so this is a profile
    # built by hand: nothing is watched, and a restored line has no target to go back to.
    full = write(tmp_path, doc())
    bare = full.model_copy(update={"alerts": full.alerts.model_copy(update={"sources": ()})})
    rig = play(tmp_path, monkeypatch, "", health=lambda sid, t: "down", duration=60, restore=[line("builtin/ServiceDown/web")],
               profile=bare)
    assert rig.attached is False
    assert [c.payload for c in rig.intake.calls] == [(KEY, "target_gone")]


def test_a_reload_that_turns_every_rule_off_withdraws_each_open_alert_as_rule_off(tmp_path, monkeypatch):
    new = write(tmp_path, doc(TWO, rules="off"), "new.yaml")

    def do(rig):
        rig.reloaded = rig.watcher.reload(new, rig.clock())

    rig = play(tmp_path, monkeypatch, doc(TWO), health=web_down_from_40, duration=200, events=[(120, do)])
    assert [c.payload for c in rig.intake.kinds("withdraw")] == [(KEY, "rule_off")]
    assert rig.intake.changes() == [("ServiceDown", "firing")]
    # the hook stays on the source but judges nothing: no sweep after the reload
    assert [c for c in rig.intake.kinds("sweep") if c.now > BASE_T + 125] == []


def test_a_reload_drops_the_skip_of_a_service_that_left_the_file(tmp_path, monkeypatch):
    new = write(tmp_path, doc(("worker",)), "new.yaml")

    def do(rig):
        rig.watcher.reload(new, rig.clock())
        rig.skip_after = dict(rig.watcher._skip)

    rig = play(tmp_path, monkeypatch, doc(TWO), duration=100, skip={"web": "free_hours"}, events=[(55, do)])
    assert rig.skip_after == {} and rig.src._probe_skip == {}


# ======================================================================================================
# Fix run 1 (the Opus review of 3dbc460). Each test below was written red first: it failed on 3dbc460.
# ======================================================================================================
# ---- MED-1: a reload that changes only the source's expiry keeps the tracker ---------------------------------------
def test_a_reload_that_changes_only_resolve_after_s_keeps_the_open_alert_and_its_id(tmp_path, monkeypatch):
    # web is down from 40 (firing at 60, id from starts_at 40). At 120 a reload changes only the builtin source's
    # `resolve_after_s` (900 -> 1800). One outage, one page: no withdraw, no second firing, the same id; the expiry
    # moves in place in the same tracker.
    base = doc(TWO)
    new = write(tmp_path, base.replace("kind: builtin, rules: on", "kind: builtin, resolve_after_s: 1800, rules: on"),
                "new.yaml")
    assert new.alerts.sources[0].resolve_after_s == 1800

    def do(rig):
        rig.tracker_before = rig.watcher.tracker
        rig.watcher.reload(new, rig.clock())

    rig = play(tmp_path, monkeypatch, base, health=web_down_from_40, duration=250, events=[(120, do)])
    assert rig.intake.kinds("withdraw") == []
    assert rig.intake.changes() == [("ServiceDown", "firing")]
    assert rig.watcher.tracker is rig.tracker_before
    assert len({c.payload.id for c in rig.intake.kinds("accept")}) == 1
    # (That the new expiry is the one the tracker uses is the next test: a read-back of a field proves nothing.)


def test_the_new_expiry_of_an_expiry_only_reload_is_the_one_the_tracker_uses(tmp_path, monkeypatch):
    # L-2. web is down 40-100 (ServiceDown fires at 60), then every probe answers dns: the app is blind, so the fire
    # test reads not_checked, nothing re-asserts the alert and nothing clears it. The episode then ends silently
    # `resolve_after_s` after its last assert (about 100): near 1000 with 900. Without a reload ServiceDown is gone at
    # 1300 (the control). A reload at 120 moves the expiry 900 -> 1800 in place: it is still held at 1300.
    base = doc(TWO)
    new = write(tmp_path, base.replace("kind: builtin, rules: on", "kind: builtin, resolve_after_s: 1800, rules: on"),
                "new.yaml")
    health = lambda sid, t: "dns" if t >= 100 else ("down" if sid == "web" and t >= 40 else "ok")

    def run(reload_at):
        seen = {}

        def reload(rig):
            rig.watcher.reload(new, rig.clock())

        def look(rig):
            seen["firing"] = [a.name for a in rig.watcher.tracker.firing()]

        play(tmp_path, monkeypatch, base, health=health, duration=1400,
             events=([(reload_at, reload)] if reload_at else []) + [(1300, look)])
        return seen["firing"]

    assert "ServiceDown" not in run(None)  # the control: with 900 the episode has ended silently by 1300
    assert "ServiceDown" in run(120)


# ---- MED-3: the app-wide group is held while a Clockbot job's hold-off is active -----------------------------------
def job_restart_state(sid, t):
    return good_state(sid, t, last_change_at=BASE_T + 205 if sid == "web" and t >= 205 else BASE_T - 3600.0)


def web_boots_200_to_290(sid, t):
    return "down" if sid == "web" and 200 <= t < 290 else "ok"


def one_job(rig):
    r = rig.jobs.begin("web", BASE_T + 199)  # Clockbot restarts web: 199-206, the container starts at 205
    rig.jobs.end(r, BASE_T + 206)


def failing_200_to_290(path, t):
    return 0.95 if 200 <= t < 290 else 0.5


def test_the_app_group_does_not_page_during_a_clockbot_restart_job_with_a_90_s_boot(tmp_path, monkeypatch):
    # R4. The job (199-206) restarts web; the container starts at 205; the tick at 210 sees it and arms web's hold-off
    # until 330. The disk impact line fails 200-290: for_s 60 would page at 260. Our own fix is not paged: nothing.
    rig = play(tmp_path, monkeypatch, app_doc(), health=web_boots_200_to_290, state=job_restart_state,
               disk=failing_200_to_290, duration=420, jobs=lambda clock: JobLedger(clock), events=[(150, one_job)])
    assert rig.intake.quiet(), rig.intake.changes()


def test_known_bad_an_app_group_with_no_job_hold_pages_during_the_restart_job(tmp_path, monkeypatch):
    class NoJobHold(Watcher):
        def _job_hold(self, now):
            return False

    rig = play(tmp_path, monkeypatch, app_doc(), health=web_boots_200_to_290, state=job_restart_state,
               disk=failing_200_to_290, duration=420, jobs=lambda clock: JobLedger(clock), events=[(150, one_job)],
               watcher_cls=NoJobHold)
    (c,) = rig.intake.change_calls("CustomerCheckFailing", "firing")
    assert tick_of(c) == 260.0  # the page the review found


def test_a_check_still_failing_when_the_job_hold_ends_pages_as_normal(tmp_path, monkeypatch):
    # The same job and boot, but the disk line keeps failing past the hold-off (330): it pages at the first tick that
    # the hold-off no longer covers, 330, with its for_s long since served.
    rig = play(tmp_path, monkeypatch, app_doc(), health=web_boots_200_to_290, state=job_restart_state,
               disk=violated_from_200, duration=420, jobs=lambda clock: JobLedger(clock), events=[(150, one_job)])
    assert rig.intake.changes() == [("CustomerCheckFailing", "firing")]
    assert tick_of(rig.intake.change_calls()[0]) == 330.0


def restarts_every_100_s(rig):
    for k in range(9):  # a job restarts web at 205, 305, ... 1005 (a restart loop): the hold-off never lapses
        r = rig.jobs.begin("web", BASE_T + 199 + 100 * k)
        rig.jobs.end(r, BASE_T + 206 + 100 * k)


def loop_restart_state(sid, t):
    if sid != "web" or t < 205:
        return good_state(sid, t, last_change_at=BASE_T - 3600.0)
    return good_state(sid, t, last_change_at=BASE_T + 205 + 100 * int((t - 205) // 100))


def test_the_job_hold_is_capped_at_release_holdoff_max_s(tmp_path, monkeypatch):
    # A job restarts web every 100 s from 205: each start arms a 120 s hold-off, so web is held without a gap. The
    # app group is held from the tick that sees the first start (210) for at most 600 s: a line that fails the
    # whole time pages at 810.
    rig = play(tmp_path, monkeypatch, app_doc(), state=loop_restart_state, disk=violated_from_200, duration=900,
               jobs=lambda clock: JobLedger(clock), events=[(150, restarts_every_100_s)])
    assert rig.intake.changes() == [("CustomerCheckFailing", "firing")]
    assert tick_of(rig.intake.change_calls()[0]) == 810.0


def test_known_bad_a_job_hold_with_no_cap_never_pages_the_restart_loop(tmp_path, monkeypatch):
    class NoCap(Watcher):
        def _job_hold(self, now):
            return any(self._job_holds(sid, now) for sid in self.profile.services)

    rig = play(tmp_path, monkeypatch, app_doc(), state=loop_restart_state, disk=violated_from_200, duration=900,
               jobs=lambda clock: JobLedger(clock), events=[(150, restarts_every_100_s)], watcher_cls=NoCap)
    assert rig.intake.changes() == []


def test_a_restart_with_no_clockbot_job_still_does_not_hold_the_app_group(tmp_path, monkeypatch):
    # The same restart seen by a ledger that never heard of a job (an outside restart): the old answer stands.
    rig = play(tmp_path, monkeypatch, app_doc(), health=web_boots_200_to_290, state=job_restart_state,
               disk=failing_200_to_290, duration=420, jobs=lambda clock: JobLedger(clock))
    assert rig.intake.changes() == [("CustomerCheckFailing", "firing"), ("CustomerCheckFailing", "resolved")]
    assert tick_of(rig.intake.change_calls()[0]) == 260.0


def test_a_job_hold_that_raises_is_logged_by_name_and_the_app_group_pages_as_normal(tmp_path, monkeypatch, caplog):
    class Raises(Watcher):
        def _job_hold(self, now):
            raise RuntimeError("secret text of the error")

    rig = play(tmp_path, monkeypatch, app_doc(), disk=violated_from_200, duration=300, watcher_cls=Raises,
               jobs=lambda clock: JobLedger(clock))
    assert rig.intake.changes() == [("CustomerCheckFailing", "firing")]
    assert "the job hold-off raised RuntimeError" in caplog.text and "secret text" not in caplog.text


def test_the_job_hold_cap_counts_from_the_start_of_each_chain_and_a_step_back_restarts_it():
    w = Watcher.__new__(Watcher)  # only the chain is under test: the per-service answer is stubbed
    w._job_hold_since = None
    w.profile = SimpleNamespace(services={"web": None})
    w.jobs = object()
    state = {"on": True}
    w._job_holds = lambda sid, now: state["on"]
    assert w._job_hold(100.0) and w._job_hold(699.0) and not w._job_hold(700.0) and not w._job_hold(900.0)
    state["on"] = False
    assert not w._job_hold(1000.0) and w._job_hold_since is None
    state["on"] = True
    assert w._job_hold(2000.0) and w._job_hold(2599.0) and not w._job_hold(2600.0)
    assert w._job_hold(100.0)  # the clock stepped back: a new chain from here, not 2000 s of hold-off in the future
    assert w._job_hold_since == 100.0
    w.jobs = None
    assert not w._job_hold(101.0)


# ---- LOW-1: a step back restarts the watcher's own start clock ------------------------------------------------------
def test_a_step_back_at_the_start_does_not_stretch_the_watcher_blind_hold_off(tmp_path, monkeypatch):
    # R8. Blind from the first tick, the wall clock steps back an hour at 15: the 120 s hold-off counts from the step
    # tick (20), so WatcherBlind pages at 140 (loop time), not an hour later.
    rig = play(tmp_path, monkeypatch, doc(), health=lambda sid, t: "dns", duration=400,
               offset=lambda t: -3600.0 if t >= 15 else 0.0)
    (firing,) = rig.intake.change_calls("WatcherBlind", "firing")
    assert firing.t == 140.0


def test_known_bad_a_first_tick_that_survives_the_step_holds_blind_for_the_step(tmp_path, monkeypatch):
    class KeepsFirstTick(Watcher):
        def _note(self, view, now):
            keep = self._first_tick
            super()._note(view, now)
            if keep is not None:
                self._first_tick = keep

    rig = play(tmp_path, monkeypatch, doc(), health=lambda sid, t: "dns", duration=400,
               offset=lambda t: -3600.0 if t >= 15 else 0.0, watcher_cls=KeepsFirstTick)
    assert rig.intake.change_calls("WatcherBlind", "firing") == []


# ---- LOW-3: the two plants that survived -----------------------------------------------------------------------------
def climbing_then_gone(path, t):
    """The 6 %-an-hour disk until 4775 s, then the reading is not_checked."""
    return climbing(path, t) if t < 4775 else None


def test_a_disk_reading_that_goes_away_leaves_the_forecast_out_of_the_open_alerts_sentence(tmp_path, monkeypatch):
    # F7. DiskFillingSoon fires at 4200. The disk reading goes not_checked from 4775 (the newest forecast sample is the
    # 4740 one); the fire test stays MET on the history for up to 5 minutes, so the alert is re-asserted every tick with
    # a forecast sample under a minute old but a reading that is gone: the sentence must not name that forecast.
    rig = play(tmp_path, monkeypatch, doc(**DISK_DOC), disk=climbing_then_gone, duration=4900)
    after = [c for c in rig.intake.kinds("accept") if 4775 <= tick_of(c) < 4800]
    live = [c for c in rig.intake.kinds("accept") if tick_of(c) < 4770]
    assert len(after) >= 2 and len(live) > 10
    assert all(PHRASE.search(c.payload.annotations["summary"]) for c in live)
    for c in after:
        assert c.payload.annotations["summary"] == "DiskFillingSoon on disk:/data: fire test held 600 s", tick_of(c)


class OldSampleSource(ReadingsSource):
    """A readings source whose `clockbot.blind` has no sample stamped at the tick: it answers the previous tick's."""

    def value_at(self, name, t):
        if name == "clockbot.blind":
            return ok(name, 0, "readings", t - self.poll_s)
        return super().value_at(name, t)


def test_a_sample_that_is_not_this_ticks_is_not_a_clear_tick(tmp_path, monkeypatch):
    # F9. A view that answers `clockbot.blind` 0 stamped one tick earlier is not "a tick read not blind": the app is
    # blind from the first tick, so WatcherBlind's 120 s hold-off stands and the page comes at 120.
    rig = play(tmp_path, monkeypatch, doc(), health=lambda sid, t: "dns", duration=200, source_cls=OldSampleSource)
    (firing,) = rig.intake.change_calls("WatcherBlind", "firing")
    assert tick_of(firing) == 120.0


# ---- LOW-6: the no-builtin expiry is the book's default --------------------------------------------------------------
def test_a_profile_with_no_builtin_source_takes_the_books_default_expiry(tmp_path, monkeypatch):
    monkeypatch.setattr(watcher_mod, "DEFAULT_RESOLVE_AFTER_S", 123.0)
    full = write(tmp_path, doc())
    bare = full.model_copy(update={"alerts": full.alerts.model_copy(update={"sources": ()})})
    src = ReadingsSource(full, {}, httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200))),
                         log_tail=NoTail())
    assert Watcher(bare, src, SimpleNamespace(), None, lambda: 0.0).tracker._resolve_after_s == 123.0


def test_the_watcher_takes_its_default_expiry_from_the_alert_book():
    from clockbot.alerts import book
    assert watcher_mod.DEFAULT_RESOLVE_AFTER_S is book.DEFAULT_RESOLVE_AFTER_S


# ---- LOW-7: a rebuilt source keeps the rings when the ring length is the same --------------------------------------
def test_a_rebuilt_source_keeps_the_rings_of_the_readings_both_files_have(tmp_path, monkeypatch):
    rig = reload_disks_run(tmp_path, monkeypatch, doc(disks=("/data",)))
    assert rig.new is not rig.old and rig.new.rings.keep_s == rig.old.rings.keep_s
    # web's samples from before the reload (the first tick is 0) are still there and the series is unbroken
    web = [at for at, _ in rig.new.rings.ring("web.running").tick_samples()]
    assert min(web) <= BASE_T + 5 and len(web) >= 6
    assert rig.new.rings is rig.old.rings and rig.new.ticks is rig.old.ticks
    # the new disk starts empty: its first sample is the reload's own tick or later
    disk = [at for at, _ in rig.new.rings.ring("disk./data.used_ratio").tick_samples()]
    assert disk and min(disk) >= BASE_T + 65
    # a window over the carried reading is provable at once (not not_checked for its whole length)
    assert rig.new.held("web.running", ">=", 0, 50, now=BASE_T + 100) == MET


def test_known_bad_a_rebuilt_source_that_carries_nothing_reads_not_checked(tmp_path, monkeypatch):
    monkeypatch.setattr(watcher_mod, "_carry_history", lambda old, new: None)
    rig = reload_disks_run(tmp_path, monkeypatch, doc(disks=("/data",)))
    web = [at for at, _ in rig.new.rings.ring("web.running").tick_samples()]
    assert min(web) >= BASE_T + 65


def test_a_rebuilt_source_with_a_different_ring_length_starts_empty(tmp_path, monkeypatch):
    # A new impact line with a for_s of 1800 s lengthens the rings: the old ones cannot be carried into it.
    new_text = doc(disks=("/data",), impact='{reading: "disk./data.used_ratio", op: "<", value: 0.9, for_s: 1800}')
    rig = reload_disks_run(tmp_path, monkeypatch, new_text)
    assert rig.new.rings.keep_s != rig.old.rings.keep_s
    web = [at for at, _ in rig.new.rings.ring("web.running").tick_samples()]
    assert min(web) >= BASE_T + 65


# ======================================================================================================
# Follow-up to the fix run (the Opus re-review, L-1 and L-2). Each test below was written red first: it failed on
# 558c5b0.
# ======================================================================================================
# ---- L-1: the app group is held only for a start a Clockbot job explains -------------------------------------------
class OldReach(Watcher):
    """Known-bad: the job hold of 558c5b0. Any Slow/Customer hold-off on a service with a job record in reach."""

    def _job_holds(self, sid, now):
        track = self._tracks.get(sid)
        if track is None or not track.blocks("CustomerCheckFailing", now):
            return False
        reach = track.start_s + track_mod.JOB_TAIL_S + self.readings.poll_s
        return any(rec.started_at <= now + 1e-6 and (rec.ended_at is None or now - rec.ended_at <= reach)
                   for rec in self.jobs.for_service(sid, now))


def web_asleep_from_100(sid, t):
    return good_state(sid, t, asleep=(sid == "web" and t >= 100))


def open_job_from_150(rig):
    rig.jobs.begin("web", BASE_T + 150)  # a job on web that never ends (a record left open)


def failing_200_to_500(path, t):
    return 0.95 if 200 <= t < 500 else 0.5


def app_pages(rig):
    """(status, tick) of every change of the app-wide group."""
    return [(c.payload.status, tick_of(c)) for c in rig.intake.change_calls("CustomerCheckFailing")]


def test_l1_web_asleep_and_a_job_that_never_ends_do_not_hold_a_failure_we_did_not_cause(tmp_path, monkeypatch):
    # The reviewer's probe. web is asleep from 100 (no cap of its own) and a job begun on web at 150 is never ended.
    # The disk impact line fails 200-500: nothing Clockbot did. web's last start is an hour old: no job explains it,
    # so the app group is not held, and for_s 60 is served at 260.
    rig = play(tmp_path, monkeypatch, app_doc(), state=web_asleep_from_100, disk=failing_200_to_500, duration=700,
               jobs=lambda clock: JobLedger(clock), events=[(140, open_job_from_150)])
    assert app_pages(rig)[0] == ("firing", 260.0)


def test_known_bad_the_old_reach_never_pages_the_asleep_and_open_job_probe(tmp_path, monkeypatch):
    rig = play(tmp_path, monkeypatch, app_doc(), state=web_asleep_from_100, disk=failing_200_to_500, duration=700,
               jobs=lambda clock: JobLedger(clock), events=[(140, open_job_from_150)], watcher_cls=OldReach)
    assert app_pages(rig) == []  # the review's finding: the group never pages


def compress_job_150_to_250(rig):  # a log-compress job on web: no restart
    r = rig.jobs.begin("web", BASE_T + 150)
    rig.jobs.end(r, BASE_T + 250)


def outside_restart_at_300(sid, t):
    return good_state(sid, t, last_change_at=BASE_T + 300 if sid == "web" and t >= 300 else BASE_T - 3600.0)


def violated_from_280(path, t):
    return 0.95 if t >= 280 else 0.5


def test_l1_a_start_after_the_jobs_window_is_not_ours_and_does_not_hold_the_group(tmp_path, monkeypatch):
    # The job runs 150-250: it explains a start from 149 to 260. Someone else restarts web at 300 (the tick at 300 sees
    # it and arms web's hold-off to 420). The line fails from 280: for_s 60 is served at 340, and nothing of ours holds
    # the group, so it pages at 340.
    rig = play(tmp_path, monkeypatch, app_doc(), state=outside_restart_at_300, disk=violated_from_280, duration=500,
               jobs=lambda clock: JobLedger(clock), events=[(140, compress_job_150_to_250)])
    assert app_pages(rig) == [("firing", 340.0)]


def test_known_bad_the_old_reach_holds_the_group_for_a_start_the_job_did_not_make(tmp_path, monkeypatch):
    # The old rule: the job ended at 250 and its reach (start_s 120 + 10 + poll 10) runs to 390: held to 390, page at 400.
    rig = play(tmp_path, monkeypatch, app_doc(), state=outside_restart_at_300, disk=violated_from_280, duration=500,
               jobs=lambda clock: JobLedger(clock), events=[(140, compress_job_150_to_250)], watcher_cls=OldReach)
    assert app_pages(rig) == [("firing", 400.0)]


def release_at_205(sid, t):
    return good_state(sid, t, release_at=BASE_T + 205 if sid == "web" and t >= 205 else BASE_T - 100.0)


def test_l1_a_release_by_someone_else_does_not_hold_the_group_under_an_open_job(tmp_path, monkeypatch):
    # A release of web (release_at moves at 205; the tick at 210 arms the release hold-off to 330) while a job record
    # sits open on web. No start of web is ours: the line failing from 200 pages at 260.
    rig = play(tmp_path, monkeypatch, app_doc(), state=release_at_205, disk=violated_from_200, duration=400,
               jobs=lambda clock: JobLedger(clock), events=[(140, open_job_from_150)])
    assert app_pages(rig) == [("firing", 260.0)]


def test_known_bad_the_old_reach_holds_the_group_for_a_release_under_an_open_job(tmp_path, monkeypatch):
    rig = play(tmp_path, monkeypatch, app_doc(), state=release_at_205, disk=violated_from_200, duration=400,
               jobs=lambda clock: JobLedger(clock), events=[(140, open_job_from_150)], watcher_cls=OldReach)
    assert app_pages(rig) == [("firing", 330.0)]  # held while the release hold-off was up (210-320)


def restart_then_asleep(sid, t):
    # our job restarts web at 205 (the tick at 210 sees it); web is put to sleep at 300
    return good_state(sid, t, last_change_at=BASE_T + 205 if sid == "web" and t >= 205 else BASE_T - 3600.0,
                      asleep=(sid == "web" and t >= 300))


def open_restart_job(rig):
    rig.jobs.begin("web", BASE_T + 199)  # the restart job's record is never ended


def test_l1_the_hold_ends_when_the_start_is_no_longer_young_though_web_is_still_held_by_asleep(tmp_path, monkeypatch):
    # The start at 205 is ours (job from 199, open). It holds the group while it is younger than start_s (120): ticks
    # 210-320. From 330 it is 125 s old: web is still held (asleep has no end) but not by a start of ours, so the line
    # failing since 200 pages at 330.
    rig = play(tmp_path, monkeypatch, app_doc(), state=restart_then_asleep, disk=violated_from_200, duration=420,
               jobs=lambda clock: JobLedger(clock), events=[(150, open_restart_job)])
    assert app_pages(rig) == [("firing", 330.0)]


def test_known_bad_the_old_reach_holds_an_old_start_under_asleep_to_the_cap(tmp_path, monkeypatch):
    # Held from 210; the cap is 600 s from there: 810.
    rig = play(tmp_path, monkeypatch, app_doc(), state=restart_then_asleep, disk=violated_from_200, duration=900,
               jobs=lambda clock: JobLedger(clock), events=[(150, open_restart_job)], watcher_cls=OldReach)
    assert app_pages(rig) == [("firing", 810.0)]


def job_199_to_206(rig):
    r = rig.jobs.begin("web", BASE_T + 199)
    rig.jobs.end(r, BASE_T + 206)


def start_at(change_at):
    def state(sid, t):
        return good_state(sid, t, last_change_at=BASE_T + change_at if sid == "web" and t >= change_at
                          else BASE_T - 3600.0)
    return state


@pytest.mark.parametrize("change_at", [198, 216])
def test_l1_the_job_window_takes_the_one_second_head_and_the_ten_second_tail(tmp_path, monkeypatch, change_at):
    # The job runs 199-206. The platform stamps whole seconds, so a start may read 1 s before the job (198), and the
    # window runs to the job's end + 10 s (216). Both are still our start: the line failing 200-290 is not paged.
    rig = play(tmp_path, monkeypatch, app_doc(), state=start_at(change_at), disk=failing_200_to_290, duration=420,
               jobs=lambda clock: JobLedger(clock), events=[(150, job_199_to_206)])
    assert rig.intake.quiet(), rig.intake.changes()


@pytest.mark.parametrize("change_at", [197, 217])
def test_l1_a_start_outside_the_window_is_not_ours(tmp_path, monkeypatch, change_at):
    # One second past each edge: 197 is 2 s before the job, 217 is 11 s after its end. Not ours: paged at 260.
    rig = play(tmp_path, monkeypatch, app_doc(), state=start_at(change_at), disk=failing_200_to_290, duration=420,
               jobs=lambda clock: JobLedger(clock), events=[(150, job_199_to_206)])
    assert app_pages(rig)[0] == ("firing", 260.0)


def outside_restart_at_800(sid, t):
    return good_state(sid, t, last_change_at=BASE_T + 800 if sid == "web" and t >= 800 else BASE_T - 3600.0)


def violated_from_780(path, t):
    return 0.95 if t >= 780 else 0.5


def test_l1_an_open_job_record_explains_starts_for_600_s_only(tmp_path, monkeypatch):
    # A record begun at 150 and never ended covers a start up to 150 + 600 + 10 = 760 (the track's own cap). Someone
    # else restarts web at 800 (the tick at 800 arms its hold-off to 920): not ours. The line fails from 780 and
    # pages at 840.
    rig = play(tmp_path, monkeypatch, app_doc(), state=outside_restart_at_800, disk=violated_from_780, duration=1000,
               jobs=lambda clock: JobLedger(clock), events=[(140, open_job_from_150)])
    assert app_pages(rig) == [("firing", 840.0)]


def test_known_bad_the_old_reach_holds_for_an_open_record_whatever_its_age(tmp_path, monkeypatch):
    rig = play(tmp_path, monkeypatch, app_doc(), state=outside_restart_at_800, disk=violated_from_780, duration=1000,
               jobs=lambda clock: JobLedger(clock), events=[(140, open_job_from_150)], watcher_cls=OldReach)
    assert app_pages(rig) == [("firing", 920.0)]


class UntrustedChange(ReadingsSource):
    """A source whose `web.last_change_at` reads UNTRUSTED (no real source does; the track ignores such a read)."""

    def read(self, name):
        v = super().read(name)
        return dataclasses.replace(v, trust="UNTRUSTED") if name == "web.last_change_at" else v


def test_l1_a_start_read_that_is_not_proven_does_not_hold_the_group(tmp_path, monkeypatch):
    # The R4 job and restart, but web's last_change_at reads UNTRUSTED: the track ignores it (no hold-off arms) and
    # so does the watcher. The line failing 200-290 pages at 260.
    rig = play(tmp_path, monkeypatch, app_doc(), state=job_restart_state, disk=failing_200_to_290, duration=420,
               jobs=lambda clock: JobLedger(clock), events=[(150, one_job)], source_cls=UntrustedChange)
    assert app_pages(rig)[0] == ("firing", 260.0)


# ---- fix run 2 (the Opus review of 09c2236): M-1 and L-1 --------------------------------------------------------------
def flaky_driver(at, until):
    """job_restart_state, except web's driver raises (a DriverError's worth of nothing) for loop times in [at, until)."""
    def state(sid, t):
        if sid == "web" and at <= t < until:
            raise RuntimeError("driver hiccup")
        return job_restart_state(sid, t)
    return state


def test_m1_one_failed_driver_read_during_our_own_restart_job_does_not_release_the_group(tmp_path, monkeypatch):
    # R4 (our restart job 199-206, web boots 200-290, the disk line fails 200-290: quiet), plus web's driver failing on
    # the one tick at 280: last_change_at reads not_checked there. The start at 205 is still ours and still young (75 s),
    # so the group stays held and the page the review found at 280 does not come.
    rig = play(tmp_path, monkeypatch, app_doc(), health=web_boots_200_to_290, state=flaky_driver(280, 285),
               disk=failing_200_to_290, duration=420, jobs=lambda clock: JobLedger(clock), events=[(150, one_job)])
    assert app_pages(rig) == [], app_pages(rig)


def test_m1_the_kept_start_does_not_outlive_start_s(tmp_path, monkeypatch):
    # The same failed read, but it lasts from 280 to the end of the run: the kept start (205) is 125 s old at 330, so
    # the hold ends there and the line failing since 200 pages at 330, not never.
    rig = play(tmp_path, monkeypatch, app_doc(), state=flaky_driver(280, 10_000), disk=violated_from_200, duration=420,
               jobs=lambda clock: JobLedger(clock), events=[(150, one_job)])
    assert app_pages(rig) == [("firing", 330.0)]


def test_l1_a_clock_step_back_after_our_restart_does_not_hold_the_group_past_the_cap(tmp_path, monkeypatch):
    # R4's job and restart, the disk line failing from 200 to the end, and the wall clock stepping back 700 s at loop
    # 300. The track restarts and holds nothing the old era's start (205, "young" against the stepped clock) could
    # hold: the group is not held for it and pages as the restarted track allows, at loop 360 (review: 900 without
    # the track's hold-off in the condition).
    rig = play(tmp_path, monkeypatch, app_doc(), health=web_boots_200_to_290, state=job_restart_state,
               disk=lambda p, t: 0.95 if t >= 200 else 0.5, duration=1200, jobs=lambda clock: JobLedger(clock),
               events=[(150, one_job)], offset=lambda t: -700.0 if t >= 300 else 0.0)
    first = rig.intake.change_calls("CustomerCheckFailing", "firing")[0]
    assert first.t == 360.0, first.t


# ---- fix run 3: a read of last_change_at that raises must not end the tick ---------------------------------------------
class RaisingChangeRead(ReadingsSource):
    """web.last_change_at raises from loop time 280 on (every other reading answers)."""

    def read(self, name):
        if name == "web.last_change_at" and self.clock() >= BASE_T + 280:
            raise RuntimeError("secret text of the read error")
        return super().read(name)


def worker_down_from_300(sid, t):
    return "down" if sid == "worker" and t >= 300 else web_boots_200_to_290(sid, t)


def test_a_last_change_read_that_raises_does_not_end_the_tick_and_keeps_the_kept_start(tmp_path, monkeypatch, caplog):
    # web's last_change_at read raises from 280 on. The tick still observes worker's track after web's, still evaluates
    # every target (worker's ServiceDown fires), the group is still held by the start kept from 210 (205, 75 s old at
    # 280) until it is 120 s old, and pages at 330; the log names the error's class, never its text.
    observed = []
    real = track_mod.ServiceTrack.observe

    def observe(self, now, view, jobs):
        observed.append((self.service, now - BASE_T))
        return real(self, now, view, jobs)

    monkeypatch.setattr(track_mod.ServiceTrack, "observe", observe)
    with caplog.at_level("WARNING", logger="clockbot.watch.watcher"):
        rig = play(tmp_path, monkeypatch, app_doc(), health=worker_down_from_300, state=job_restart_state,
                   disk=violated_from_200, duration=420, jobs=lambda clock: JobLedger(clock),
                   events=[(150, one_job)], source_cls=RaisingChangeRead)
    assert ("worker", 400.0) in observed and ("worker", 330.0) in observed  # the track after web's still runs
    assert ("ServiceDown", "firing") in rig.intake.changes()  # a target rule still runs on a tick where the read raised
    assert app_pages(rig) == [("firing", 330.0)]
    assert any("last_change_at of web raised RuntimeError" in r.getMessage() for r in caplog.records)
    assert not any("secret text" in r.getMessage() for r in caplog.records)
