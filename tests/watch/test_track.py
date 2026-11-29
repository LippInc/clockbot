"""Tests for the per-service track: hold-offs (map 1.4) and the tracker's start count (map 1.5).

The eight packet checks, each with its known-bad:
  1. the hold-off ends at the first good probe (L2: a no-health service held the whole
     `start_s` while `running` is 1) - `test_no_health_holdoff_ends_when_running_reads_1`;
  2. the arm limit (H5; a crash loop that re-arms every start) - `test_crash_loop_arms_once_per_600s`;
  3. a Clockbot-job start and a release always arm, and watch-start arms after a Clockbot
     restart (D3; a restart 5 min after a deploy gets no hold-off) - `test_watch_start_arms_...`;
  4. a release hold-off on ServiceDown ends `start_s` after it armed (M2; a Recreate deploy
     silent for 600 s) - `test_release_holdoff_ends_start_s_after_armed`;
  5. `acting` never arms ServiceDown (D4; a k8s pod failure with `acting 1` holds ServiceDown)
     - `test_acting_alone_never_arms_servicedown`;
  6. asleep blocks R1 and R3 - `test_asleep_blocks_r1_and_r3`;
  7. the tracker count (an operator restart of a healthy app is counted)
     - `test_operator_restart_of_healthy_app_is_not_counted`;
  8. `window_start` for B - `test_window_start_is_the_latest_holdoff_end`.

The fakes follow `build/returns/p5-3.md`'s attribute list: the view answers `read(name)`,
the context methods under test are `blocks(rule, now)`, `window_start(rule)`, `starts_10m(t)`.
Values come from the real `clockbot.readings.value` factories, so trust is the product's own.
"""
import json
import subprocess
import time
from pathlib import Path

import pytest

from clockbot.readings.value import Value, not_checked, ok
from clockbot.watch import track as track_module
from clockbot.watch.track import (
    ARM_LIMIT_S,
    COUNT_WINDOW_S,
    DEFAULT_RELEASE_HOLDOFF_MAX_S,
    DEFAULT_START_S,
    JOB_TAIL_S,
    ServiceTrack,
)

T0 = 1000.0  # an arbitrary wall-clock second
BLIND = "blind"  # sentinel: this reading read not_checked this tick


class FakeView:
    """The 4.7 view, narrowed to what `observe` reads: `read(name)`."""

    def __init__(self):
        self.values = {}

    def read(self, name):
        v = self.values.get(name)
        return v if v is not None else not_checked(name, "runtime", "no samples", 0.0)


class FakeJob:
    """The proposed job-store record: `.started_at`, `.ended_at` (None = still running)."""

    def __init__(self, started_at, ended_at=None):
        self.started_at = started_at
        self.ended_at = ended_at


class FakeJobs:
    """The proposed read interface on the ops API's job store: `for_service(service, now)`."""

    def __init__(self, jobs=()):
        self._jobs = list(jobs)

    def for_service(self, service, now):
        return list(self._jobs)


class Feed:
    """Ticks a track the way the poll does: readings carry forward, each tick re-stamps them."""

    def __init__(self, service="web", has_health=True, started_at=None, **kw):
        self.service = service
        self.view = FakeView()
        self.jobs = None
        self.t = ServiceTrack(service, has_health, started_at=started_at, **kw)
        self.current = {}
        self.now = None

    def tick(self, now, **readings):
        for key, val in readings.items():
            name = f"{self.service}.{key}"
            if isinstance(val, Value):
                self.current[name] = val
            elif val == BLIND:
                self.current[name] = not_checked(name, "runtime", "timeout", now)
            else:
                src = "probe" if key == "up" else "runtime"
                self.current[name] = ok(name, val, src, now)
        self.view.values = dict(self.current)
        self.now = now
        self.t.observe(now, self.view, self.jobs)
        return self.t

    def set_jobs(self, jobs):
        self.jobs = jobs

    def blocks(self, rule):
        return self.t.blocks(rule, self.now)

    def starts(self, t=None):
        return self.t.starts_10m(self.now if t is None else t)


def steady(feed, t):
    """A healthy tick at rest: watch-start's hold-offs end at once on the good probe."""
    feed.tick(t, up=1, running=1, acting=0, asleep=0,
              last_change_at=t - 600.0, release_at=t - 600.0)


def crash(feed, t, change_at):
    """One crash tick: the service reads down and `last_change_at` moved."""
    feed.tick(t, up=0, running=0, last_change_at=change_at)


# The pinned interface (map 4.7).
def test_service_track_has_the_pinned_methods():
    for name in ("observe", "blocks", "window_start", "starts_10m"):
        assert callable(getattr(ServiceTrack, name))


def test_observe_accepts_no_job_store():
    t = ServiceTrack("web", True, started_at=T0 - 100.0)
    t.observe(T0, FakeView(), None)  # jobs=None: nothing is ever job-covered
    assert t.blocks("ServiceDown", T0) is True  # watch-start still armed


# --- Check 1 / L2: the hold-off ends at the first good probe ------------------------------
def test_sd_holdoff_ends_at_first_good_probe():
    f = Feed(started_at=T0 - 100.0)
    steady(f, T0 - 10.0)
    crash(f, T0, T0 - 1.0)
    assert f.blocks("ServiceDown") is True
    f.tick(T0 + 50.0, up=1)
    assert f.blocks("ServiceDown") is False


def test_no_health_holdoff_ends_when_running_reads_1():
    f = Feed(service="worker", has_health=False, started_at=T0 - 100.0)
    steady(f, T0 - 10.0)
    crash(f, T0, T0 - 1.0)
    assert f.blocks("ServiceDown") is True
    f.tick(T0 + 60.0, running=1)
    assert f.blocks("ServiceDown") is False  # L2: running == 1 is the good probe here


def test_with_health_only_up_ends_the_holdoff():
    f = Feed(started_at=T0 - 100.0)
    steady(f, T0 - 10.0)
    crash(f, T0, T0 - 1.0)
    f.tick(T0 + 50.0, running=1)  # running says 1 but the health probe still says down
    assert f.blocks("ServiceDown") is True
    f.tick(T0 + 60.0, up=1)
    assert f.blocks("ServiceDown") is False


def test_holdoff_needs_a_proven_good_probe():
    f = Feed(started_at=T0 - 100.0)
    steady(f, T0 - 10.0)
    crash(f, T0, T0 - 1.0)
    f.tick(T0 + 50.0, up=BLIND)
    assert f.blocks("ServiceDown") is True
    f.tick(T0 + 60.0, up=Value(value=1, state="ok", source="runtime", at=T0 + 60.0,
                               trust="UNTRUSTED"))
    assert f.blocks("ServiceDown") is True  # an untrusted 1 is no proof
    f.tick(T0 + 70.0, up=1)
    assert f.blocks("ServiceDown") is False


def test_sd_holdoff_ends_start_s_after_armed():
    f = Feed(started_at=T0 - 100.0)
    steady(f, T0 - 10.0)
    crash(f, T0, T0 - 1.0)
    assert f.t.blocks("ServiceDown", T0 + 119.0) is True
    assert f.t.blocks("ServiceDown", T0 + 121.0) is False  # start_s after it armed, probe or not


def test_start_s_zero_holds_nothing():
    f = Feed(start_s=0.0, started_at=T0 - 100.0)
    steady(f, T0 - 10.0)
    f.tick(T0 - 5.0, up=0, running=0)  # down tick
    crash(f, T0, T0 - 1.0)
    assert f.blocks("ServiceDown") is False
    assert f.blocks("SlowResponses") is False
    assert f.starts() == 1  # the count does not care about start_s


# --- Check 2 / H5: the arm limit ----------------------------------------------------------
def test_crash_loop_arms_once_per_600s():
    f = Feed(started_at=T0 - 100.0)
    steady(f, T0 - 10.0)
    crash(f, T0, T0 - 1.0)  # crash 1: arms (the limit is empty)
    f.tick(T0 + 30.0, up=1)  # back up: the hold-off ends
    crash(f, T0 + 60.0, T0 + 59.0)  # crash 2, 60 s later: the limit refuses
    assert f.blocks("ServiceDown") is False
    f.tick(T0 + 700.0, up=1)  # past the 600 s limit
    crash(f, T0 + 730.0, T0 + 729.0)
    assert f.blocks("ServiceDown") is True


def test_arm_limit_is_per_service():
    web = Feed(started_at=T0 - 100.0)
    worker = Feed(service="worker", has_health=False, started_at=T0 - 100.0)
    steady(web, T0 - 10.0)
    crash(web, T0, T0 - 1.0)  # web arms at T0
    steady(worker, T0 - 5.0)
    crash(worker, T0 + 30.0, T0 + 29.0)  # worker has its own limit
    assert worker.t.blocks("ServiceDown", T0 + 31.0) is True


# --- Check 3 / D3: a job start and a release always arm; watch-start arms -----------------
def test_job_start_arms_past_the_limit():
    f = Feed(started_at=T0 - 100.0)
    steady(f, T0 - 20.0)
    f.tick(T0 - 15.0, up=0)  # down tick
    crash(f, T0 - 10.0, T0 - 11.0)  # unexplained: arms, is counted, takes the limit for 600 s
    f.tick(T0 + 100.0, up=1)  # hold-off ends
    f.set_jobs(FakeJobs([FakeJob(started_at=T0 + 113.0)]))  # a Clockbot job, still running
    crash(f, T0 + 115.0, T0 + 114.0)  # 125 s after the unexplained arm: the limit would refuse
    assert f.t.blocks("ServiceDown", T0 + 120.0) is True  # D3: a job start always arms
    assert f.starts(T0 + 116.0) == 1  # the job start is not counted; the crash start is


def test_release_arms_past_the_limit():
    f = Feed(started_at=T0 - 100.0)
    steady(f, T0 - 20.0)
    f.tick(T0 - 15.0, up=0)  # down tick
    crash(f, T0 - 10.0, T0 - 11.0)  # unexplained arm, limit taken until T0 - 10 + 600
    f.tick(T0 + 100.0, up=1)
    f.tick(T0 + 115.0, release_at=T0 + 114.0, up=0)  # a release: always arms (D3)
    assert f.t.blocks("ServiceDown", T0 + 120.0) is True
    assert f.starts(T0 + 116.0) == 1  # the release-tick start is not counted either


def test_watch_start_arms_after_a_clockbot_restart():
    """Packet known-bad: a Clockbot restart 5 min after a deploy gets no hold-off.

    First sight of both readings: the start value is 300 s old (no young arm) and the first
    `release_at` is not a release, so only watch-start can arm."""
    f = Feed(started_at=T0)  # Clockbot started now
    f.tick(T0, up=0, running=0, last_change_at=T0 - 300.0, release_at=T0 - 300.0)
    assert f.blocks("ServiceDown") is True
    assert f.blocks("SlowResponses") is True
    assert f.blocks("CustomerCheckFailing") is True


def test_first_sight_young_start_arms_and_takes_the_limit():
    """At first sight a value younger than start_s also counts as a start (map 1.4).

    The young arm is unexplained, so it takes the arm limit: a crash 30 s later must not
    re-arm. With an old first-sight value there is no young arm, so the crash does arm."""
    young = Feed(started_at=T0)
    young.tick(T0, up=0, running=0, last_change_at=T0 - 30.0)
    young.tick(T0 + 30.0, up=1)
    crash(young, T0 + 60.0, T0 + 59.0)
    assert young.t.blocks("ServiceDown", T0 + 70.0) is False  # the young arm took the limit

    old = Feed(started_at=T0)
    old.tick(T0, up=0, running=0, last_change_at=T0 - 300.0)
    old.tick(T0 + 30.0, up=1)
    crash(old, T0 + 60.0, T0 + 59.0)
    assert old.t.blocks("ServiceDown", T0 + 70.0) is True  # no young arm, the limit is free


# --- Check 4 / M2: a release-armed hold-off ends start_s after it armed --------------------
def test_release_holdoff_ends_start_s_after_armed():
    """A Recreate deploy whose service never comes healthy: held 120 s, not 600."""
    f = Feed(started_at=T0 - 100.0)
    steady(f, T0 - 10.0)
    f.tick(T0, release_at=T0 - 1.0, up=0)  # a release, service stays down, no acting report
    assert f.t.blocks("ServiceDown", T0 + 110.0) is True
    assert f.t.blocks("ServiceDown", T0 + 121.0) is False  # M2: start_s after it armed
    assert f.t.blocks("SlowResponses", T0 + 121.0) is False  # no acting: cleared at once


def test_release_holdoff_with_acting_stretches_slow_but_not_sd():
    f = Feed(started_at=T0 - 100.0)
    steady(f, T0 - 10.0)
    f.tick(T0, release_at=T0 - 1.0, up=0, acting=1)
    f.tick(T0 + 100.0, acting=1, up=0)
    assert f.t.blocks("ServiceDown", T0 + 125.0) is False  # SD: start_s after armed
    assert f.t.blocks("SlowResponses", T0 + 125.0) is True  # the release hold-off stretches
    f.tick(T0 + 200.0, acting=0)
    assert f.t.blocks("SlowResponses", T0 + 310.0) is True  # acting 0 at T0+200 + start_s
    assert f.t.blocks("SlowResponses", T0 + 325.0) is False


def test_release_holdoff_caps_at_600s():
    f = Feed(started_at=T0 - 100.0)
    steady(f, T0 - 10.0)
    f.tick(T0, release_at=T0 - 1.0, up=0, acting=1)
    f.tick(T0 + 700.0, acting=1, up=0)  # acting never reads 0
    assert f.t.blocks("SlowResponses", T0 + 590.0) is True
    assert f.t.blocks("SlowResponses", T0 + 601.0) is False  # the cap


def test_acting_zero_then_one_then_zero_moves_the_clear():
    f = Feed(started_at=T0 - 100.0)
    steady(f, T0 - 10.0)
    f.tick(T0, release_at=T0 - 1.0, up=0, acting=0)  # a 0 before any 1: no clear yet
    f.tick(T0 + 50.0, acting=1)
    f.tick(T0 + 100.0, acting=0)
    assert f.t.blocks("SlowResponses", T0 + 210.0) is True  # cleared at T0+100, + start_s
    assert f.t.blocks("SlowResponses", T0 + 225.0) is False


# --- Check 5 / D4: acting never arms ServiceDown -------------------------------------------
def test_acting_alone_never_arms_servicedown():
    f = Feed(started_at=T0 - 100.0)
    steady(f, T0 - 10.0)
    for t in (T0, T0 + 40.0, T0 + 130.0):
        f.tick(t, up=0, running=0, acting=1)  # systemd mid-stop: acting 1, no start event
        assert f.blocks("ServiceDown") is False


def test_acting_does_not_stretch_servicedown():
    f = Feed(started_at=T0 - 100.0)
    steady(f, T0 - 10.0)
    crash(f, T0, T0 - 1.0)  # SD armed until T0 + start_s
    f.tick(T0 + 100.0, acting=1, up=0)
    assert f.t.blocks("ServiceDown", T0 + 125.0) is False  # acting stretches nothing on SD


def test_acting_does_not_stretch_a_start_holdoff():
    f = Feed(started_at=T0 - 100.0)
    steady(f, T0 - 10.0)
    f.tick(T0 - 5.0, up=0)
    crash(f, T0, T0 - 1.0)  # a start-armed slow hold-off
    f.tick(T0 + 100.0, acting=1, up=0)
    assert f.t.blocks("SlowResponses", T0 + 125.0) is False  # only release holds stretch


# --- Check 6 / asleep: blocks R1, R2 and R3 of that service (D5) ---------------------------
def test_asleep_blocks_r1_and_r3():
    f = Feed(started_at=T0 - 100.0)
    steady(f, T0 - 10.0)
    f.tick(T0, asleep=1, up=0, running=0)
    assert f.blocks("ServiceDown") is True
    assert f.blocks("SlowResponses") is True
    assert f.blocks("CustomerCheckFailing") is True
    assert f.t.blocks("MemoryHigh", T0) is False  # no hold-offs outside R1/R2/R3


def test_asleep_ends_when_it_reads_zero():
    f = Feed(started_at=T0 - 100.0)
    steady(f, T0 - 10.0)
    f.tick(T0, asleep=1, up=0)
    f.tick(T0 + 300.0, asleep=0, up=0)
    assert f.blocks("ServiceDown") is False


def test_asleep_has_no_cap():
    f = Feed(started_at=T0 - 100.0)
    steady(f, T0 - 10.0)
    f.tick(T0, asleep=1, up=0)
    f.tick(T0 + 2000.0, asleep=1, up=0)
    assert f.blocks("ServiceDown") is True  # still asleep 33 min in: still held


def test_asleep_is_not_ended_by_a_good_probe():
    f = Feed(started_at=T0 - 100.0)
    steady(f, T0 - 10.0)
    f.tick(T0, asleep=1, up=0)
    f.tick(T0 + 30.0, asleep=1, up=1)  # only asleep == 0 ends it
    assert f.blocks("ServiceDown") is True


def test_asleep_flap_re_arms():
    f = Feed(started_at=T0 - 100.0)
    steady(f, T0 - 10.0)
    f.tick(T0, asleep=1, up=0)
    f.tick(T0 + 100.0, asleep=0, up=0)
    assert f.blocks("ServiceDown") is False
    f.tick(T0 + 200.0, asleep=1, up=0)
    assert f.blocks("ServiceDown") is True  # a fresh hold-off


# --- Check 7 / 1.5: the tracker's start count ----------------------------------------------
def test_operator_restart_of_healthy_app_is_not_counted():
    f = Feed(started_at=T0 - 100.0)
    steady(f, T0 - 10.0)  # the tick before reads up == 1
    crash(f, T0, T0 - 1.0)
    assert f.starts() == 0  # the tracker never saw it down: not a crash start
    assert f.blocks("ServiceDown") is True  # it still arms once (H5 covers an operator restart)


def test_operator_restart_of_a_down_app_is_counted():
    f = Feed(started_at=T0 - 100.0)
    steady(f, T0 - 10.0)
    crash(f, T0 - 5.0, T0 - 600.0)  # down tick
    crash(f, T0, T0 - 1.0)  # new value with the tick before proven down
    assert f.starts() == 1


def test_no_health_down_condition_uses_running():
    f = Feed(service="worker", has_health=False, started_at=T0 - 100.0)
    steady(f, T0 - 10.0)
    f.tick(T0 - 5.0, running=0)
    crash(f, T0, T0 - 1.0)
    assert f.starts() == 1


def test_prev_tick_blind_is_not_a_down_tick():
    f = Feed(started_at=T0 - 100.0)
    steady(f, T0 - 10.0)
    f.tick(T0 - 5.0, up=BLIND)
    crash(f, T0, T0 - 1.0)
    assert f.starts() == 0  # unproven: errs under; the driver's count still catches a loop


def test_with_health_down_condition_uses_up():
    f = Feed(started_at=T0 - 100.0)
    steady(f, T0 - 10.0)
    f.tick(T0 - 5.0, up=0, running=1)  # health says down, the container is up
    crash(f, T0, T0 - 1.0)
    assert f.starts() == 1


def test_first_sight_is_never_counted():
    f = Feed(started_at=T0)
    f.tick(T0, up=0, last_change_at=T0 - 30.0)  # young first sight: arms, but no count
    assert f.starts() == 0


def test_job_covered_start_is_not_counted():
    f = Feed(started_at=T0 - 100.0)
    steady(f, T0 - 10.0)
    f.tick(T0 - 5.0, up=0)
    f.set_jobs(FakeJobs([FakeJob(started_at=T0 - 2.0)]))
    crash(f, T0, T0 - 1.0)
    assert f.starts() == 0


def test_release_change_is_not_counted():
    f = Feed(started_at=T0 - 100.0)
    steady(f, T0 - 10.0)
    f.tick(T0 - 5.0, up=0)
    f.tick(T0, last_change_at=T0 - 1.0, release_at=T0 - 1.0, up=0)
    assert f.starts() == 0


def test_count_window_is_600s_from_the_change_value():
    f = Feed(started_at=T0 - 100.0)
    steady(f, T0 - 20.0)
    f.tick(T0 - 15.0, up=0, running=0)  # down tick, no change
    crash(f, T0, T0 - 16.0)  # start 1, recorded at its value T0-16 (prev tick down)
    f.tick(T0 + 500.0, up=0, last_change_at=T0 + 499.0)  # start 2 (prev tick down)
    assert f.starts(T0 + 501.0) == 2
    assert f.starts(T0 + 599.0) == 1  # the T0-16 start left the window
    assert f.starts(T0 + 1099.0) == 0


def test_tracker_starts_empty_each_clockbot_start():
    f = Feed(started_at=T0 - 100.0)
    steady(f, T0 - 10.0)
    f.tick(T0 - 5.0, up=0)
    crash(f, T0, T0 - 1.0)
    assert f.starts() == 1
    fresh = Feed(started_at=T0 + 30.0)  # a restart: new track, empty memory
    assert fresh.starts(T0 + 31.0) == 0


# --- Check 8 / window_start for B ----------------------------------------------------------
def test_window_start_is_the_latest_holdoff_end():
    f = Feed(started_at=T0 - 100.0)
    steady(f, T0 - 10.0)
    crash(f, T0, T0 - 1.0)  # SD + slow start, armed T0, end T0+120
    assert f.t.window_start("ServiceDown") == T0 + 120.0  # active: the scheduled end stands in
    assert f.t.blocks("ServiceDown", T0 + 125.0) is False  # over - and the window must not
    assert f.t.window_start("ServiceDown") == T0 + 120.0  # fall back to armed T0: held time counts


def test_window_start_moves_to_a_later_holdoff():
    f = Feed(started_at=T0 - 100.0)
    steady(f, T0 - 10.0)
    crash(f, T0, T0 - 1.0)
    f.tick(T0 + 130.0, up=0, last_change_at=T0 + 129.0)  # past the limit? no: 130 s < 600, no arm
    assert f.t.window_start("ServiceDown") == T0 + 120.0  # only the first hold-off exists


def test_window_start_family_split():
    f = Feed(started_at=T0 - 100.0)
    steady(f, T0 - 10.0)
    f.tick(T0, release_at=T0 - 1.0, up=0, acting=1)  # SD ends T0+120; slow runs to T0+320
    f.tick(T0 + 100.0, acting=1, up=0)
    f.tick(T0 + 200.0, acting=0)
    assert f.t.window_start("ServiceDown") == T0 + 120.0
    assert f.t.window_start("SlowResponses") == T0 + 320.0
    assert f.t.window_start("CustomerCheckFailing") == T0 + 320.0


def test_window_start_with_no_holdoff_is_clockbot_start():
    f = Feed(started_at=T0 - 100.0)
    steady(f, T0 - 10.0)  # watch-start's hold-offs ended at once on the good probe
    assert f.t.window_start("ServiceDown") == T0 - 10.0  # the watch-start hold-off's end
    assert f.t.window_start("MemoryHigh") == T0 - 100.0  # no hold-offs: Clockbot's start


def test_window_start_answers_every_rule_name():
    f = Feed(started_at=T0)
    f.tick(T0, up=0, last_change_at=T0 - 30.0)
    for rule in ("ServiceDown", "SlowResponses", "CustomerCheckFailing", "MemoryHigh",
                 "DiskFilling", "OutOfMemory", "WatcherBlind", "SomethingElse"):
        assert isinstance(f.t.window_start(rule), float)


def test_window_start_uses_the_provisional_armed_time_while_asleep():
    f = Feed(started_at=T0 - 100.0)
    steady(f, T0 - 10.0)
    f.tick(T0 + 400.0, asleep=1, up=0)  # an open-ended hold-off: no end known yet
    assert f.t.window_start("ServiceDown") == T0 + 400.0
    assert f.t.window_start("SlowResponses") == T0 + 400.0
    f.tick(T0 + 450.0, asleep=0, up=0)
    assert f.t.window_start("ServiceDown") == T0 + 450.0


# --- Blocks basics -------------------------------------------------------------------------
def test_blocks_are_false_once_nothing_holds():
    f = Feed(started_at=T0 - 100.0)
    steady(f, T0 - 10.0)
    for rule in ("ServiceDown", "SlowResponses", "CustomerCheckFailing", "MemoryHigh"):
        assert f.t.blocks(rule, T0 - 9.0) is False


# --- The numbers (p5-defaults.json; the map's fixed ones pinned as literals) ----------------
ROOT = Path(__file__).resolve().parents[2]


def _defaults():
    """`evals/p5-defaults.json` of this tree; a copy that lacks it asks git, run in the tree."""
    path = ROOT / "evals" / "p5-defaults.json"
    if path.exists():
        return json.loads(path.read_text(encoding="utf-8"))
    blob = subprocess.run(
        ["git", "show", "8fc206a:evals/p5-defaults.json"],
        capture_output=True, text=True, check=True, cwd=ROOT).stdout
    return json.loads(blob)


def test_track_numbers_are_the_tables():
    table = _defaults()
    assert DEFAULT_START_S == table["service_keys"]["start_s"]["default"] == 120
    slow = table["rules"]["SlowResponses"]["fixed"]["release_holdoff_max_s"]
    cust = table["rules"]["CustomerCheckFailing"]["fixed"]["release_holdoff_max_s"]
    assert DEFAULT_RELEASE_HOLDOFF_MAX_S == slow == cust == 600
    assert ARM_LIMIT_S == 600.0  # H5: once per 600 s (contract z15; map 1.7, fixed in code)
    assert COUNT_WINDOW_S == 600.0  # the tracker window == the starts_10m window (z15)
    assert JOB_TAIL_S == 10.0  # map 1.5: job end + 10 s
    assert track_module.JOB_OPEN_CAP_S == 600.0  # a job with no recorded end covers 600 s (lead's pick)
    assert track_module.JOB_HEAD_S == 1.0  # the drivers report whole seconds


# === Fix round 1 =============================================================================
# MED-1: a clock step back of more than one poll restarts the track.
def test_clock_step_back_of_an_hour_pages_as_a_fresh_start_would():
    f = Feed(started_at=T0 - 100.0)
    steady(f, T0 - 10.0)
    crash(f, T0, T0 - 1.0)  # SD armed at T0, the app stays down
    back = T0 + 30.0 - 3600.0
    f.tick(back, up=0)  # the wall clock steps back 1 h
    assert f.blocks("ServiceDown") is True  # a fresh start: watch-start arms again
    f.tick(back + 60.0, up=0)
    f.tick(back + 130.0, up=0)
    assert f.blocks("ServiceDown") is False  # free within start_s, not 3690 s later
    assert f.t.window_start("ServiceDown") <= back + 130.0  # the B window never starts ahead


def test_clock_step_back_after_the_holdoff_ended_keeps_window_start_in_the_past():
    f = Feed(started_at=T0 - 100.0)
    steady(f, T0 - 10.0)
    crash(f, T0, T0 - 1.0)
    f.tick(T0 + 30.0, up=1)  # a good probe ends the hold-off, its end frozen at T0 + 30
    back = T0 + 40.0 - 3600.0
    f.tick(back, up=1)
    assert f.t.window_start("ServiceDown") <= back
    assert f.t.window_start("SlowResponses") <= back


def test_clock_step_back_forgets_the_old_era_arm_limit():
    f = Feed(started_at=T0 - 100.0)
    steady(f, T0 - 10.0)
    f.tick(T0 - 5.0, up=0)
    crash(f, T0, T0 - 1.0)  # counted, takes the arm limit at T0
    f.tick(T0 + 30.0, up=1)  # the hold-off ends
    back = T0 + 40.0 - 3600.0
    f.tick(back, up=1)  # step back; healthy, the watch-start ends; the old value is 1 h ahead
    f.tick(back + 5.0, up=0)
    crash(f, back + 40.0, back + 39.0)  # a new start dated before the pre-step value
    assert f.t.blocks("ServiceDown", back + 41.0) is True
    assert f.starts(back + 41.0) == 1


def test_clock_step_back_of_less_than_a_poll_changes_nothing():
    f = Feed(started_at=T0 - 100.0)
    steady(f, T0 - 10.0)
    crash(f, T0, T0 - 1.0)  # SD armed at T0, until T0 + 120
    f.tick(T0 - 5.0, up=0)  # 5 s before the last tick
    assert f.t.blocks("ServiceDown", T0 + 119.0) is True
    assert f.t.blocks("ServiceDown", T0 + 121.0) is False  # the original hold-off, not a new one


# MED-2: a job with no recorded end covers 600 s after its start, no longer.
def test_a_job_with_no_end_stops_covering_after_600s():
    f = Feed(started_at=T0 - 100.0)
    f.set_jobs(FakeJobs([FakeJob(started_at=T0 - 5.0)]))  # never records an end
    f.tick(T0 - 10.0, up=0, last_change_at=T0 - 900.0)
    chg, first_unblocked = T0 - 900.0, None
    for i in range(1, 200):
        t = T0 + 10.0 * i
        if i % 6 == 0:
            chg = t - 1.0  # a crash loop: a restart every 60 s, never healthy
        f.tick(t, up=0, last_change_at=chg)
        if first_unblocked is None and not f.t.blocks("ServiceDown", t):
            first_unblocked = t
    assert first_unblocked is not None and first_unblocked <= T0 + 800.0
    assert f.starts(T0 + 1990.0) >= 9  # the restarts after the cap are counted


def test_open_job_cover_ends_at_start_plus_600_plus_the_tail():
    def counted(change_after_job_start):
        f = Feed(started_at=T0 - 100.0)
        f.set_jobs(FakeJobs([FakeJob(started_at=T0)]))
        f.tick(T0 - 10.0, up=0, last_change_at=T0 - 900.0)
        crash(f, T0 + 700.0, T0 + change_after_job_start)
        return f.starts(T0 + 701.0)

    assert counted(609.0) == 0  # inside job start + 600 + 10 s
    assert counted(611.0) == 1  # past it


# MED-3: whole-second platform times.
def test_a_clockbot_restart_seen_as_a_whole_second_is_not_a_crash_start():
    f = Feed(started_at=T0 - 100.0)
    f.set_jobs(FakeJobs([FakeJob(started_at=T0 + 0.7, ended_at=T0 + 3.0)]))
    f.tick(T0 - 10.0, up=0, last_change_at=T0 - 900.0)
    f.tick(T0 + 10.0, up=0, last_change_at=float(int(T0 + 0.9)))  # Docker reads x.0 for x.9
    assert f.starts(T0 + 11.0) == 0


def test_a_crash_one_and_a_half_seconds_before_the_job_is_still_a_crash():
    f = Feed(started_at=T0 - 100.0)
    f.set_jobs(FakeJobs([FakeJob(started_at=T0 + 0.7, ended_at=T0 + 3.0)]))
    f.tick(T0 - 10.0, up=0, last_change_at=T0 - 900.0)
    f.tick(T0 + 10.0, up=0, last_change_at=T0 + 0.7 - 1.5)
    assert f.starts(T0 + 11.0) == 1


# LOW-1: the three map numbers that had no test.
def test_a_good_probe_does_not_end_the_slow_start_holdoff():
    f = Feed(started_at=T0 - 100.0)
    steady(f, T0 - 10.0)
    f.tick(T0 - 5.0, up=0)
    crash(f, T0, T0 - 1.0)
    f.tick(T0 + 50.0, up=1)
    assert f.blocks("ServiceDown") is False  # the good probe ends the ServiceDown hold-off
    assert f.blocks("SlowResponses") is True  # the Slow/Customer start hold-off runs to start_s
    assert f.blocks("CustomerCheckFailing") is True
    assert f.t.blocks("SlowResponses", T0 + 119.0) is True
    assert f.t.blocks("SlowResponses", T0 + 121.0) is False


def test_an_unexplained_start_arms_again_exactly_600s_after_the_last_arm():
    def armed_by_a_crash_after(gap):
        f = Feed(started_at=T0 - 100.0)
        steady(f, T0 - 10.0)
        crash(f, T0, T0 - 1.0)  # unexplained: arms at T0, takes the limit
        f.tick(T0 + 30.0, up=1)
        f.tick(T0 + gap - 5.0, up=0)
        crash(f, T0 + gap, T0 + gap - 1.0)
        return f.t.blocks("ServiceDown", T0 + gap + 1.0)

    assert armed_by_a_crash_after(599.0) is False
    assert armed_by_a_crash_after(600.0) is True


def test_a_job_covers_a_start_ten_seconds_after_it_ended_not_eleven():
    def counted(after_end):
        f = Feed(started_at=T0 - 100.0)
        f.set_jobs(FakeJobs([FakeJob(started_at=T0, ended_at=T0 + 30.0)]))
        f.tick(T0 - 10.0, up=0, last_change_at=T0 - 900.0)
        crash(f, T0 + 60.0, T0 + 30.0 + after_end)
        return f.starts(T0 + 61.0)

    assert counted(5.0) == 0
    assert counted(10.0) == 0
    assert counted(11.0) == 1


# LOW-2: a last_change_at that moves backwards is not a start.
def test_a_last_change_at_moving_backwards_arms_nothing():
    f = Feed(started_at=T0 - 100.0)
    f.set_jobs(FakeJobs([FakeJob(started_at=T0 - 200.0)]))  # a job covers: no arm limit in the way
    f.tick(T0, up=1, last_change_at=T0 - 1.0)  # first sight, young: a start hold-off to T0 + 120
    f.tick(T0 + 10.0, up=1, last_change_at=T0 - 30.0)  # moved back: a pod went away, not a start
    assert f.t.blocks("SlowResponses", T0 + 125.0) is False


# LOW-4: no hidden wall-clock read.
def test_started_at_defaults_to_the_first_tick_not_the_wall_clock(monkeypatch):
    def no_wall_clock():
        raise AssertionError("time.time() was read")
    monkeypatch.setattr(time, "time", no_wall_clock)
    t = ServiceTrack("web", True)
    t.observe(T0, FakeView(), None)
    assert t.window_start("MemoryHigh") == T0


# LOW-5: a start seen on a tick that reads up 1 ends the ServiceDown hold-off on a later tick.
def test_a_start_seen_with_up_1_holds_until_the_next_good_tick():
    f = Feed(started_at=T0 - 100.0)
    steady(f, T0 - 10.0)
    f.tick(T0, up=1, last_change_at=T0 - 0.5)  # the probe answered from the old process
    assert f.blocks("ServiceDown") is True
    f.tick(T0 + 10.0, up=1)
    assert f.blocks("ServiceDown") is False


def test_a_release_seen_with_up_1_holds_until_the_next_good_tick():
    f = Feed(started_at=T0 - 100.0)
    steady(f, T0 - 10.0)
    f.tick(T0, up=1, release_at=T0 - 0.5)  # a release: the same race as a start
    assert f.blocks("ServiceDown") is True
    f.tick(T0 + 10.0, up=1)
    assert f.blocks("ServiceDown") is False


# LOW-6: a stale start arms no hold-off.
def test_a_start_older_than_start_s_arms_nothing():
    f = Feed(started_at=T0 - 100.0)
    f.tick(T0 - 10.0, up=1, last_change_at=T0 - 4000.0)
    f.tick(T0 + 3600.0, up=0, last_change_at=T0 + 600.0)  # a 50-min-old start seen only now
    assert f.t.blocks("ServiceDown", T0 + 3601.0) is False
    assert f.t.blocks("SlowResponses", T0 + 3601.0) is False


# === Fix round 1, second part ================================================================
# R5-SEAM: a Recreate deploy's replacement start lands a tick after release_at.
def _release_then_start(f, start_tick_change):
    steady(f, T0 - 10.0)
    f.tick(T0 - 5.0, up=0)  # the app is down when the deploy begins
    f.tick(T0, up=0, release_at=T0 - 1.0)  # the new ReplicaSet appears: tick n
    f.tick(T0 + 10.0, up=0, last_change_at=start_tick_change)  # tick n+1: the replacement starts


def test_a_start_after_the_release_inside_its_holdoff_is_the_releases_start():
    f = Feed(started_at=T0 - 100.0)
    _release_then_start(f, T0 + 5.0)
    assert f.starts() == 0  # not a crash start
    # and it took no arm limit: a real crash after the hold-off ends still arms
    f.tick(T0 + 140.0, up=0)
    crash(f, T0 + 150.0, T0 + 149.0)
    assert f.t.blocks("ServiceDown", T0 + 151.0) is True
    assert f.starts() == 1


def test_a_start_dated_before_the_release_still_counts():
    f = Feed(started_at=T0 - 100.0)
    _release_then_start(f, T0 - 3.0)  # older than release_at (T0 - 1)
    assert f.starts() == 1


def test_a_start_after_the_release_holdoff_ended_is_a_crash_start():
    f = Feed(started_at=T0 - 100.0)
    steady(f, T0 - 10.0)
    f.tick(T0 - 5.0, up=0)
    f.tick(T0, up=0, release_at=T0 - 1.0)
    f.tick(T0 + 130.0, up=0)  # past start_s: the release hold-off is over
    f.tick(T0 + 140.0, up=0, last_change_at=T0 + 139.0)
    assert f.starts() == 1


# (1) the step-back threshold is the track's poll_s.
def test_step_back_threshold_follows_poll_s_5():
    f = Feed(started_at=T0 - 100.0, poll_s=5.0)
    steady(f, T0 - 20.0)
    crash(f, T0, T0 - 1.0)  # SD armed at T0, until T0 + 120
    f.tick(T0 - 10.0, up=0)  # 10 s back, more than one 5 s poll: a restart, watch-start at T0 - 10
    assert f.t.blocks("ServiceDown", T0 + 115.0) is False  # the new hold-off ended at T0 + 110


def test_step_back_threshold_follows_poll_s_20():
    f = Feed(started_at=T0 - 100.0, poll_s=20.0)
    steady(f, T0 - 20.0)
    crash(f, T0, T0 - 1.0)
    f.tick(T0 - 15.0, up=0)  # 15 s back: over a fixed 10 s poll, under one 20 s poll: jitter
    assert f.t.blocks("ServiceDown", T0 + 115.0) is True  # the original hold-off, to T0 + 120


def test_poll_s_defaults_to_the_readings_poll():
    from clockbot.readings.ring import POLL_S
    assert ServiceTrack("web", True).poll_s == POLL_S


# === Fix round 2: rollout_at (a rollout of any kind, `kubectl rollout restart` included) ======
def _baseline_rollout(f, t=T0 - 5.0):
    steady(f, T0 - 10.0)
    f.tick(t, rollout_at=T0 - 700.0)  # the first reading: a baseline, never a change


def test_a_scripted_rollout_restart_has_no_crash_starts_and_no_arm():
    """3 replicas, a new pod about every 40 s, the app flaps down just before each start,
    acting 1 throughout then 0. release_at never moves. start_s 30 so that only the acting
    stretch (not the start_s of the first hold-off) can cover the later pods."""
    f = Feed(started_at=T0 - 100.0, start_s=30.0)
    _baseline_rollout(f)
    f.tick(T0, up=0, acting=1, rollout_at=T0 - 1.0)  # the new ReplicaSet: acting begins
    starts = {T0 + 5.0, T0 + 45.0, T0 + 85.0}
    chg = None
    t = T0 + 5.0
    while t <= T0 + 100.0:
        if t in starts:
            chg = t - 1.0
        flap = (t + 5.0) in starts  # the app flaps down the tick before each start
        f.tick(t, up=0 if flap else 1, acting=1, **({} if chg is None else {"last_change_at": chg}))
        t += 5.0
    assert f.starts(T0 + 100.0) == 0  # none counted toward CrashLooping
    f.tick(T0 + 110.0, up=1, acting=0)  # the rollout is over
    f.tick(T0 + 165.0, up=0)  # a real crash twice start_s after acting reads 0
    crash(f, T0 + 170.0, T0 + 169.0)
    assert f.t.blocks("ServiceDown", T0 + 171.0) is True  # it arms: no arm limit was used
    assert f.starts(T0 + 171.0) == 1


def test_a_start_one_tick_after_rollout_at_moves_is_the_rollouts():
    f = Feed(started_at=T0 - 100.0)
    _baseline_rollout(f)
    f.tick(T0 - 3.0, up=0)
    f.tick(T0, up=0, rollout_at=T0 - 1.0)  # the new ReplicaSet (release_at does not move)
    f.tick(T0 + 10.0, up=0, last_change_at=T0 + 5.0)  # tick n+1: the replacement starts
    assert f.starts() == 0
    f.tick(T0 + 140.0, up=0)
    crash(f, T0 + 150.0, T0 + 149.0)
    assert f.t.blocks("ServiceDown", T0 + 151.0) is True  # the arm limit is free
    assert f.starts() == 1


def test_a_start_before_rollout_at_still_counts():
    f = Feed(started_at=T0 - 100.0)
    _baseline_rollout(f)
    f.tick(T0 - 3.0, up=0)
    f.tick(T0, up=0, rollout_at=T0 - 1.0)
    f.tick(T0 + 10.0, up=0, last_change_at=T0 - 3.0)  # dated 2 s before the rollout: past the margin
    assert f.starts() == 1


def test_the_first_rollout_at_reading_is_a_baseline():
    f = Feed(started_at=T0 - 100.0)
    f.tick(T0 - 10.0, up=1, acting=0, rollout_at=T0 - 30.0, last_change_at=T0 - 900.0)
    assert f.blocks("ServiceDown") is False  # watch-start ended on the good probe: no rollout hold
    assert f.blocks("SlowResponses") is False
    f.tick(T0, up=1, acting=0, rollout_at=T0 - 30.0)  # the same value again: nothing
    assert f.blocks("SlowResponses") is False
    f.tick(T0 + 10.0, up=1, acting=0, rollout_at=T0 + 5.0)  # a new one: now it is a rollout
    assert f.blocks("SlowResponses") is True
    assert f.blocks("ServiceDown") is True


def test_rollout_at_holds_slow_while_acting_and_start_s_after():
    f = Feed(started_at=T0 - 100.0)
    _baseline_rollout(f)
    f.tick(T0, up=1, acting=1, rollout_at=T0 - 1.0)
    f.tick(T0 + 300.0, up=1, acting=1)
    assert f.t.blocks("SlowResponses", T0 + 310.0) is True  # acting 1: held past start_s
    f.tick(T0 + 320.0, acting=0)
    assert f.t.blocks("SlowResponses", T0 + 430.0) is True
    assert f.t.blocks("SlowResponses", T0 + 445.0) is False  # start_s after acting reads 0


def test_rollout_at_and_release_at_on_one_tick_arm_once():
    f = Feed(started_at=T0 - 100.0)
    _baseline_rollout(f)
    f.tick(T0, up=0, release_at=T0 - 1.0, rollout_at=T0 - 1.0)
    assert sum(1 for h in f.t._holds if h.kind == "slow_release") == 1


def test_a_platform_without_rollout_at_changes_nothing():
    f = Feed(started_at=T0 - 100.0)
    steady(f, T0 - 10.0)
    f.tick(T0 - 5.0, up=0)
    crash(f, T0, T0 - 1.0)  # no rollout_at anywhere: the crash counts as before
    assert f.starts() == 1
    assert f.t.blocks("ServiceDown", T0 + 1.0) is True


def test_rollout_at_does_not_touch_the_rollback_template_reads():
    """The rollback template is release_at and previous_release_*: the track never reads the
    previous_release_* names, and moving rollout_at does not change its reads of release_at."""
    class Spy(FakeView):
        def __init__(self):
            super().__init__()
            self.reads = []

        def read(self, name):
            self.reads.append(name)
            return super().read(name)

    f = Feed(started_at=T0 - 100.0)
    f.view = Spy()
    f.tick(T0 - 10.0, up=1, release_at=T0 - 600.0, rollout_at=T0 - 700.0)
    f.view.reads.clear()
    f.tick(T0, up=1, release_at=T0 - 600.0, rollout_at=T0 - 1.0)
    f.view = Spy()
    f.tick(T0 + 10.0, up=1, release_at=T0 - 600.0, rollout_at=T0 - 1.0)
    assert not [n for n in f.view.reads if "previous_release" in n]
    assert "web.release_at" in f.view.reads
    # a moving rollout_at is no release: the release-only start rule sees no release change
    g = Feed(started_at=T0 - 100.0)
    g.tick(T0 - 10.0, up=1, release_at=T0 - 600.0, rollout_at=T0 - 700.0)
    g.tick(T0, up=1, release_at=T0 - 600.0, rollout_at=T0 - 1.0)
    assert g.t._prev_release == T0 - 600.0


def test_rollout_at_moving_backwards_is_no_rollout():
    f = Feed(started_at=T0 - 100.0)
    _baseline_rollout(f)  # rollout_at T0 - 700
    f.tick(T0, up=1, acting=0, rollout_at=T0 - 800.0)  # the newest ReplicaSet was deleted
    assert f.blocks("SlowResponses") is False
    assert f.blocks("ServiceDown") is False


# === Fix round 2: the re-review's four LOWs, and the crash-loop guard ========================
def test_ahead_of_clock_margin_follows_poll_s_20():
    f = Feed(started_at=T0 - 100.0, poll_s=20.0)
    steady(f, T0 - 20.0)
    f.tick(T0, up=0, last_change_at=T0 + 35.0)  # dated 35 s ahead of our clock
    f.tick(T0 + 20.0, up=0, last_change_at=T0 + 30.0)  # falls to 10 s ahead: within one 20 s poll
    assert f.starts(T0 + 100.0) == 0  # a falling value (a pod went away), not a start


def test_r5_seam_needs_a_release_holdoff_not_any_holdoff():
    f = Feed(started_at=T0 - 100.0)
    steady(f, T0 - 20.0)
    f.tick(T0 - 10.0, up=0)
    crash(f, T0, T0 - 1.0)  # an unexplained start arms a start hold-off, no release anywhere
    crash(f, T0 + 30.0, T0 + 29.0)  # a second crash inside it is still a crash start
    assert f.starts(T0 + 31.0) == 2


def test_small_backward_jitter_does_not_move_the_step_back_reference():
    f = Feed(started_at=T0 - 100.0)  # poll_s 10
    steady(f, T0 - 20.0)
    crash(f, T0, T0 - 1.0)  # SD armed at T0, until T0 + 120
    f.tick(T0 - 8.0, up=0)  # 8 s back: jitter
    assert f.t.blocks("ServiceDown", T0 + 115.0) is True
    f.tick(T0 - 16.0, up=0)  # 16 s below the latest tick seen: a step back, the track restarts
    assert f.t.blocks("ServiceDown", T0 + 115.0) is False  # the fresh hold-off ended at T0 + 104


@pytest.mark.parametrize("marker", ["release_at", "rollout_at"])
def test_a_crash_loop_inside_a_release_or_rollout_holdoff_is_not_hidden(marker):
    """acting stays 1 after a bad deploy, so the hold-off runs to its 600 s cap and the track
    takes the new version's starts as the release's own: the tracker's count stays 0. The loop
    still shows through the driver's own `starts_10m` reading (what CrashLooping reads), which
    the track passes on untouched, and no hold-off blocks CrashLooping or holds ServiceDown on
    after start_s."""
    f = Feed(started_at=T0 - 100.0)
    _baseline_rollout(f)
    f.tick(T0, up=0, acting=1, **{marker: T0 - 1.0})  # the release or rollout begins
    for n in range(1, 15):
        t = T0 + 20.0 * n
        f.tick(t - 10.0, up=0, acting=1, starts_10m=n - 1)  # down, flapping
        f.tick(t, up=0, acting=1, starts_10m=n, last_change_at=t - 1.0)  # a new start every 20 s
        assert f.t.blocks("CrashLooping", t) is False  # no hold-off exists for CrashLooping
    assert f.t.blocks("ServiceDown", T0 + 300.0) is False  # held only start_s, not while acting
    assert f.starts(T0 + 300.0) == 0  # the exempt starts stay out of the tracker's count
    assert f.view.read("web.starts_10m").value == 14  # the driver's count is passed on untouched


# === Fix round 3: a chain of release/rollout hold-offs is capped from its first arm ==========
def _reroll_loop(marker, acting, seconds=900.0, restart_every=20.0, reroll_every=30.0,
                 start_s=None):
    """A new release_at / rollout_at every 30 s while every pod crash-loops (a start every 20 s,
    the app down on every tick). Ticks every 5 s from T0; the first arm is at T0."""
    f = Feed(started_at=T0 - 100.0, **({} if start_s is None else {"start_s": start_s}))
    _baseline_rollout(f)
    f.tick(T0 - 3.0, release_at=T0 - 610.0)
    seen = {}
    t = T0
    while t <= T0 + seconds:
        k = int((t - T0) // reroll_every)
        kw = {"up": 0, marker: T0 - 1.0 + k * reroll_every}
        if acting is not None:
            kw["acting"] = acting
        if (t - T0) % restart_every == 5.0:
            kw["last_change_at"] = t - 1.0
        f.tick(t, **kw)
        seen[t - T0] = (f.t.blocks("ServiceDown", t), f.starts(t),
                        f.t.blocks("CustomerCheckFailing", t))
        t += 5.0
    return f, seen


@pytest.mark.parametrize("marker,acting", [("rollout_at", 1), ("release_at", 1), ("release_at", None)])
def test_a_reroll_loop_goes_quiet_for_600s_from_its_first_arm_not_for_ever(marker, acting):
    f, seen = _reroll_loop(marker, acting)
    assert seen[100.0][0] is True  # ServiceDown held while the chain's first start_s runs
    assert seen[130.0][0] is False  # LOW-C2: free by first arm + start_s + one poll, not 600 s
    assert seen[300.0][2] is True and seen[595.0][2] is True  # Slow/Customer keep the 600 s
    assert seen[595.0][1] == 0  # nothing counted inside the cap
    assert seen[600.0][2] is False  # Slow/Customer eligible at the cap
    assert seen[600.0 + 10.0][1] >= 1  # starts count again in the tracker's own count
    assert seen[700.0][1] >= 3  # CrashLooping's 3 in 10 min is reached by the tracker


def test_separate_rollouts_20_minutes_apart_each_get_a_full_holdoff():
    f = Feed(started_at=T0 - 100.0)
    _baseline_rollout(f)
    f.tick(T0, up=0, acting=1, rollout_at=T0 - 1.0)
    for t in range(10, 701, 10):
        f.tick(T0 + t, up=0, acting=1)
    assert f.t.blocks("SlowResponses", T0 + 590.0) is True
    assert f.t.blocks("SlowResponses", T0 + 601.0) is False
    f.tick(T0 + 720.0, up=1, acting=0)  # over
    for t in range(1190, 1201, 10):
        f.tick(T0 + t, up=1, acting=0)
    f.tick(T0 + 1200.0, up=0, acting=1, rollout_at=T0 + 1199.0)  # a second, separate rollout
    for t in range(1210, 1901, 10):
        f.tick(T0 + t, up=0, acting=1)
    assert f.t.blocks("SlowResponses", T0 + 1200.0 + 590.0) is True  # its own full hold-off
    assert f.t.blocks("SlowResponses", T0 + 1200.0 + 601.0) is False


# R6-SEAM-2: a node clock a little behind makes a release's own start look older.
def test_a_start_half_a_second_before_the_release_is_still_the_releases():
    f = Feed(started_at=T0 - 100.0)
    _release_then_start(f, T0 - 1.0 - 0.5)  # release_at is T0 - 1
    assert f.starts() == 0


def test_a_start_two_seconds_before_the_release_is_a_crash_start():
    f = Feed(started_at=T0 - 100.0)
    _release_then_start(f, T0 - 1.0 - 2.0)
    assert f.starts() == 1


# === Fix round 4 =============================================================================
# MED-C1: a loop whose period equals a hold-off's own length must not start a fresh chain.
@pytest.mark.parametrize("period,start_s", [(120.0, 120.0), (180.0, 180.0)])
def test_a_reroll_loop_at_the_holdoff_length_is_still_one_chain(period, start_s):
    """No acting reading, the app fully down, a new release_at every `start_s` (Argo CD's 180 s
    with start_s 180): every re-roll lands on the tick the last hold-off ends. One chain, so
    it is capped from its first arm, not renewed at every re-roll."""
    f, seen = _reroll_loop("release_at", None, seconds=1800.0, reroll_every=period,
                           start_s=start_s, restart_every=10.0 ** 6)
    assert seen[start_s - 10.0][0] is True  # held first
    assert all(seen[t][0] is False for t in seen if t >= start_s + 10.0)  # ServiceDown free
    assert all(seen[t][2] is False for t in seen if t >= 610.0)  # Slow/Customer free at the cap


def test_a_180s_loop_with_acting_does_not_leave_customer_check_silent():
    """The chain must be kept alive by the Slow/Customer release hold-off too: ServiceDown's
    hold-off alone ends 60 s before each 180 s re-roll."""
    f, seen = _reroll_loop("rollout_at", 1, seconds=1800.0, reroll_every=180.0,
                           restart_every=10.0 ** 6)
    assert seen[595.0][2] is True  # held inside the cap
    assert all(seen[t][2] is False for t in seen if t >= 610.0)  # free after it, for good


# U3': a start on the tick rollout_at moves is the rollout's business, as on a release tick.
def test_a_start_on_the_rollout_at_tick_is_not_counted_or_armed():
    f = Feed(started_at=T0 - 100.0)
    _baseline_rollout(f)
    f.tick(T0 - 3.0, up=0)
    f.tick(T0, up=0, rollout_at=T0 - 1.0, last_change_at=T0 - 0.5)  # both move on one tick
    assert f.starts() == 0


# U6: after a clock step back, a rollout_at lower than the one before is still a new rollout.
def test_a_rollout_at_below_a_pre_step_value_is_a_rollout():
    f = Feed(started_at=T0 - 100.0)
    f.tick(T0 - 10.0, up=1, acting=0, rollout_at=T0 + 500.0)  # dated ahead of our clock
    assert f.blocks("SlowResponses") is False
    f.tick(T0, up=1, acting=0, rollout_at=T0 - 5.0)
    assert f.blocks("SlowResponses") is True


# V1: after the chain's cap a start on a re-roll tick counts as a crash start again.
def test_a_start_on_a_reroll_tick_after_the_cap_is_counted():
    f = Feed(started_at=T0 - 100.0)
    _baseline_rollout(f)
    for k in range(0, 21):  # a re-roll every 30 s from T0 to T0 + 600
        f.tick(T0 + 30.0 * k, up=0, acting=1, rollout_at=T0 - 1.0 + 30.0 * k)
    f.tick(T0 + 625.0, up=0, acting=1)
    f.tick(T0 + 630.0, up=0, acting=1, rollout_at=T0 + 629.0, last_change_at=T0 + 629.5)
    assert f.starts() == 1


# V4: acting is followed by a release hold-off that the chain's cap has cut but that is not over
# on its own terms: the last re-roll (T0 + 630, acting 1 all along) is up until T0 + 1230, so a
# new rollout at T0 + 1210 is still the same chain, whose cap is long past.
def test_acting_keeps_a_capped_chain_alive():
    f = Feed(started_at=T0 - 100.0)
    _baseline_rollout(f)
    for k in range(0, 22):  # re-rolls to T0 + 630, past the cap at T0 + 600
        f.tick(T0 + 30.0 * k, up=0, acting=1, rollout_at=T0 - 1.0 + 30.0 * k)
    for t in range(640, 1210, 10):
        f.tick(T0 + float(t), up=0, acting=1)  # no more re-rolls, acting stays 1
    f.tick(T0 + 1210.0, up=0, acting=1, rollout_at=T0 + 1209.0)  # one more
    assert f.t.blocks("SlowResponses", T0 + 1220.0) is False


def test_the_track_refuses_a_release_holdoff_cap_shorter_than_its_start_window():
    """LOW-D1: a cap under `start_s` would end a hold-off before its own start window does."""
    with pytest.raises(ValueError) as e:
        ServiceTrack("web", True, start_s=120.0, release_holdoff_max_s=60.0)
    text = str(e.value)
    assert "60" in text and "120" in text  # both values named
    assert "release_holdoff_max_s" in text and "start_s" in text
    ServiceTrack("web", True, start_s=120.0, release_holdoff_max_s=120.0)  # equal is allowed
    ServiceTrack("web", True, start_s=120.0, release_holdoff_max_s=600.0)
