"""The watcher: the join of the built-in rules (map v2 sections 1, 4.1, 4.3-4.5).

`Watcher(profile, readings, intake, jobs, clock)` is the one place the finished pieces meet. Each
tick (`on_tick(now)`, a tick hook of the readings source) it

1. sweeps the alert book (`intake.sweep(now)`, tick time) before any `accept`, so a new episode
   right after a silent end gets its log line and forward;
2. feeds every service's `ServiceTrack` (hold-offs and the start count) from the readings;
3. feeds the disk forecast from every DiskFillingSoon target's reading;
4. for every target of `settings.targets(profile)`: builds the tracker's `ctx`, asks the rule for
   its fire and clear verdicts (`triggers`, `slow_mixed.slow_b`, `forecast`), and hands them to
   `Tracker.step`; `change` and `reassert` go to `intake.accept`, `reforward` to `intake.reforward`.

Nothing here decides a threshold: every number is the closed table's (`clockbot.profile.rules`),
every verdict a rule module's, every hold-off the track's. What this module adds is wiring:

* **ServiceDown on a service whose probe is skipped** (free hours, `set_probe_skip`) reads
  `<svc>.running` instead of `<svc>.up`, and its track ends its hold-off on `running == 1`. A
  skipped probe reads not_checked, so ServiceDown could never fire on `up`. Skip through
  `Watcher.set_probe_skip`, which also tells the readings source.
* **`slow_b` gets the service's ServiceDown `for_s`** from the file (the builtin source's map,
  then the service's own), else the table's default, whether or not ServiceDown is on for it:
  trigger B stands down on a down page whether or not anyone is paged for it.
* **WatcherBlind's own hold-off** is `blocked=True` until a tick has read not blind since
  Clockbot's start, at most `startup_holdoff_max_s` (120 s) from the first tick. The readings
  source does not expose the control probe's own answer, so "the control probe has answered once"
  is read as "one tick read `clockbot.blind` 0" (a blind tick needs the control to fail).
* **The app-wide CustomerCheckFailing group** (target `app`, no service) has no per-service
  hold-off of its own (a service's boot or a deploy by someone else does not hold it). Two things
  hold it. (1) Clockbot's own start window: from the first tick until every probed service has read
  good once, at most the longest `start_s` of the file. (2) Clockbot's own jobs: while a start our job
  explains holds a service the group is held the same way, at most `release_holdoff_max_s` (600 s)
  from the first tick of an unbroken stretch of such starts. A start is "ours" when the service's
  proven `last_change_at` lies inside a job window of the `JobLedger`, `[started_at - JOB_HEAD_S,
  (ended_at, or now capped at started_at + 600 s while the job runs) + JOB_TAIL_S]` (the track's own
  cover, map 1.5), and is younger than the service's `start_s` (D3: the track armed a hold-off for
  it), while the track's own hold-off is up. The newest proven start is kept per service, so a tick
  whose driver read failed holds as the tick before. Asleep (no cap), a release or a start by someone
  else, watch-start, and a job record that was merely begun on the service do not hold the group. The incident is already open and the job will
  verify or hand over: a second page during our own fix is noise. A line that still fails when the
  hold ends fires as normal. (A job that is not a restart, overlapping a restart by someone else
  inside its window, cannot be told from ours: the cap bounds it.)
* **The DiskFillingSoon sentence** adds "88% used, full in about 2.0 h" (the numbers are the forecast's) only when the forecast's
  newest sample belongs to this tick's reading (the forecast samples once a minute, so that is
  the sample of the current minute while the disk reading is live) and N is finite; otherwise the
  forecast is left out of the sentence. Never "inf", never a forecast from a reading that went away.
* **`rules: off`** (z23): `attach()` registers no hook, and `on_tick` returns at once if called.
  The readings poll runs without it.

A Clockbot restart (4.4): `restore(entries, now)` puts the job log's firing builtin alerts back
(`intake.restore`, never a forward) and withdraws the keys whose target is gone
(`intake.withdraw`). The tracker is loaded with the file's targets at construction, before any
restore, so only a key the file no longer declares is withdrawn.

A reload (4.5): `reload(profile, now)` applies the new file. A firing alert whose rule is off is
withdrawn `rule_off`, one whose target left the file `target_gone`; no resolve is ever sent. The
readings source computes its disk paths, kit disks, log tails, Prometheus address and ring length
once at construction, so a reload that changes any of them builds a NEW `ReadingsSource` (same
drivers, http client, clock, poll period, deadline and control; the probe skips are carried). Its
rings and tick log are the old ones when the ring length (`keep_s`) is the same (a reading both
files have keeps its history; a new disk's starts empty); when the length changed they start empty
and every rule reads not_checked until its windows fill again. `reload` returns the source the poll
must run from now on: the same object when nothing changed. Stopping the old `run()`, starting the
new one and re-registering any hook other than `on_tick` is the caller's. A reload that changes
only the builtin source's `resolve_after_s` keeps the tracker and every open alert and moves the
expiry in place; only a new source id (the keys' prefix) starts a new tracker.

Threads: `Watcher` and `JobLedger` belong to the event-loop thread. Nothing here is locked.

`intake` calls (map 4.2), all sync: `sweep(now)`, `accept(alerts, now)` (a list), `restore(alerts,
now)`, `reforward(alert, now)`, `withdraw(key, why, now)` (a key the book never held is a no-op).
`jobs.for_service(service, now)` returns records with `.started_at` and `.ended_at` (unix seconds;
None while running): `JobLedger` is a store that keeps that promise.
"""
from __future__ import annotations

import logging
import math
import time
from contextlib import contextmanager
from dataclasses import dataclass, replace

from clockbot.alerts.book import DEFAULT_RESOLVE_AFTER_S
from clockbot.profile.rules import RULES
from clockbot.profile.schema import TRUSTED
from clockbot.readings import ReadingsSource
from clockbot.readings.host import disk_reading_name
from clockbot.readings.ring import HELD_NOT_CHECKED, MET, NOT_MET
from clockbot.readings.value import OK
from clockbot.watch import slow_mixed, track as track_mod, triggers
from clockbot.watch.forecast import Forecast
from clockbot.watch.settings import Target, switched_off, targets
from clockbot.watch.state import Tracker
from clockbot.watch.track import ServiceTrack

log = logging.getLogger(__name__)

# Every number is the closed table's (evals/p5-defaults.json through the loader's RULES).
BLIND_STARTUP_HOLDOFF_MAX_S = float(RULES["WatcherBlind"]["fixed"]["startup_holdoff_max_s"])
RELEASE_HOLDOFF_MAX_S = float(RULES["SlowResponses"]["fixed"]["release_holdoff_max_s"])
SAMPLE_EVERY_S = float(RULES["DiskFillingSoon"]["fixed"]["sample_every_s"])
SERVICE_DOWN_FOR_S = RULES["ServiceDown"]["settings"]["for_s"]["default"]

BLIND_READING = "clockbot.blind"
FULL_NOW_H = 0.05  # a forecast of this many hours or fewer reads "full now" (one decimal would say 0.1 h)
EDGE_S = 1e-6  # float slack when comparing tick stamps; never a documented number
JOB_KEEP_S = 3600.0  # a finished job record is kept this long (the track looks back 610 s)


def _any(*results: str) -> str:
    """Three-valued OR: a MET wins, then any not_checked, else NOT_MET."""
    if MET in results:
        return MET
    return HELD_NOT_CHECKED if HELD_NOT_CHECKED in results else NOT_MET


def _proven_number(value) -> float | None:
    """The number of a proven reading (state ok, trust TRUSTED, a finite number), else None: what the
    service track reads its events from."""
    if value is None or value.state != OK or value.trust != TRUSTED:
        return None
    x = value.value
    if isinstance(x, bool) or not isinstance(x, (int, float)) or not math.isfinite(x):
        return None
    return float(x)


def _number_at(view, name: str, t: float) -> float | None:
    """The tick sample stamped exactly `t` as a number, or None."""
    v = view.value_at(name, t)
    if v is None or v.state != OK or abs(v.at - t) >= EDGE_S:
        return None
    x = v.value
    if isinstance(x, bool) or not isinstance(x, (int, float)) or not math.isfinite(x):
        return None
    return x


# ---- the job store the service track reads ---------------------------------------------------------

@dataclass
class JobRecord:
    service: str
    started_at: float
    ended_at: float | None = None  # None only while the job runs


class JobLedger:
    """The jobs the service track reads (`for_service(service, now)`): one record per Clockbot job on
    a service, `started_at` when it began and `ended_at` once it ends. The track caps a record with no
    `ended_at` at 600 s after its start, so a record must never be left open: `running(...)` closes
    its record in a `finally`, so a job that fails, is killed, or is cancelled still gets its end.

    Loop thread only: `for_service` rebinds the list that `begin` appends to, and nothing is locked.
    Call `begin`, `end`, `running` and `for_service` from the event loop's thread (the ops API runs
    its jobs as asyncio tasks there)."""

    def __init__(self, clock=time.time):
        self.clock = clock
        self._records: list[JobRecord] = []

    def begin(self, service: str, now: float | None = None) -> JobRecord:
        rec = JobRecord(service, self.clock() if now is None else float(now))
        self._records.append(rec)
        return rec

    def end(self, rec: JobRecord, now: float | None = None) -> None:
        if rec.ended_at is None:
            rec.ended_at = self.clock() if now is None else float(now)

    @contextmanager
    def running(self, service: str):
        """`with ledger.running("web"):` around a job on `service`; the record ends whatever happens
        inside (an exception, a kill, a task cancel)."""
        rec = self.begin(service)
        try:
            yield rec
        finally:
            self.end(rec)

    def for_service(self, service: str, now: float) -> list[JobRecord]:
        cut = now - JOB_KEEP_S
        self._records = [r for r in self._records if r.ended_at is None or r.ended_at >= cut]
        return [r for r in self._records if r.service == service]


# ---- the watcher ------------------------------------------------------------------------------------

def _builtin(profile):
    return next((s for s in profile.alerts.sources if s.kind == "builtin"), None)


def forecast_phrase(latest, now: float, reading_live: bool) -> str | None:
    """The forecast part of a DiskFillingSoon sentence, or None when it must be left out: no
    forecast yet, the disk reading is not live at this tick, the newest sample is not the current
    minute's (the reading went away), or the hours are not finite (a flat disk reads `inf`)."""
    if latest is None or not reading_live:
        return None
    hours, used, at = latest
    if not (at <= now + EDGE_S and now - at < SAMPLE_EVERY_S):
        return None
    if (isinstance(hours, bool) or not isinstance(hours, (int, float)) or not math.isfinite(hours)
            or isinstance(used, bool) or not isinstance(used, (int, float)) or not math.isfinite(used)):
        return None
    if hours <= FULL_NOW_H:
        return f"{used:.0%} used, full now"  # not "full in about 0.1 h": it is full
    n = f"{hours:.0f}" if hours >= 10 else f"{max(hours, 0.1):.1f}"
    return f"{used:.0%} used, full in about {n} h"


class Watcher:
    def __init__(self, profile, readings, intake, jobs=None, clock=time.time):
        self.readings = readings
        self.intake = intake
        self.jobs = jobs
        self.clock = clock
        self.forecast = Forecast()
        self.profile = profile
        self._skip: dict[str, str] = {}
        self._attached: ReadingsSource | None = None
        self._first_tick: float | None = None
        self._last_note: float | None = None  # the newest tick time seen (a step back restarts the start clock)
        self._job_hold_since: float | None = None  # the first tick of the current stretch of job hold-offs
        self._app_job_hold = False   # this tick: a Clockbot job's hold-off holds the app-wide group
        self._saw_clear = False      # a tick read `clockbot.blind` 0 since Clockbot's start
        self._last_change: dict[str, float] = {}  # each service's newest proven `last_change_at` (a failed read keeps it)
        self._good: set[str] = set()  # services that read good once since Clockbot's start
        self._tracks: dict[str, ServiceTrack] = {}
        self._targets: list[Target] = []
        self._source_id: str | None = None
        self.tracker: Tracker | None = None
        self._resolve_after_s = DEFAULT_RESOLVE_AFTER_S
        self._apply(profile, now=None)

    # ---- the file ---------------------------------------------------------------------------

    def _apply(self, profile, now: float | None) -> list[tuple[str, str]]:
        """Take `profile` as the file: builtin source, targets, tracks, tracker. Returns the keys
        to withdraw (the caller sends them)."""
        builtin = _builtin(profile)
        self._builtin = builtin
        self._rules_on = builtin is not None and builtin.rules != "off"
        source_id = builtin.id if builtin is not None else "builtin"
        resolve_after_s = float(builtin.resolve_after_s) if builtin is not None else DEFAULT_RESOLVE_AFTER_S
        self._resolve_after_s = resolve_after_s
        withdrawn: list[tuple[str, str]] = []
        if self.tracker is not None and source_id != self._source_id:
            # The source id (the keys' prefix) changed: the old tracker's open alerts are withdrawn
            # and a new tracker takes over. (An expiry that changed alone is not an identity change.)
            withdrawn += self.tracker.reload([], declared=()).withdrawn
        if self.tracker is None or source_id != self._source_id:
            self.tracker = Tracker(source_id, self._tracks, poll_s=self.readings.poll_s,
                                   resolve_after_s=resolve_after_s)
        else:
            # Same source, same keys, same open alerts: the new expiry applies from the next tick.
            self.tracker.set_resolve_after_s(resolve_after_s)
        self._source_id = source_id
        self._sync_tracks(profile)
        self.profile = profile
        new_targets = targets(profile)
        declared = switched_off(profile)
        gone = {t.target for t in self._targets if t.rule == "DiskFillingSoon"} - \
               {t.target for t in new_targets if t.rule == "DiskFillingSoon"}
        for t in self._targets:
            if t.rule == "DiskFillingSoon" and t.target in gone:
                self.forecast.forget(t)
        withdrawn += self.tracker.reload(new_targets, declared=declared).withdrawn
        self._targets = new_targets
        self._down_for = {sid: self._service_down_for_s(profile, builtin, sid) for sid in profile.services}
        self._max_start_s = float(max((svc.start_s for svc in profile.services.values()), default=0))
        return withdrawn

    def _sync_tracks(self, profile) -> None:
        for sid in [s for s in self._tracks if s not in profile.services]:
            del self._tracks[sid]
        for sid, svc in profile.services.items():
            track = self._tracks.get(sid)
            if track is None:
                self._tracks[sid] = ServiceTrack(
                    sid, svc.health is not None and sid not in self._skip, start_s=svc.start_s,
                    release_holdoff_max_s=RELEASE_HOLDOFF_MAX_S, poll_s=self.readings.poll_s)
            else:
                track.start_s = float(svc.start_s)
        self._good &= set(profile.services)
        self._last_change = {sid: v for sid, v in self._last_change.items() if sid in profile.services}
        self._skip = {sid: why for sid, why in self._skip.items() if sid in profile.services}

    @staticmethod
    def _service_down_for_s(profile, builtin, sid: str) -> float:
        """ServiceDown's `for_s` for one service from the file whether or not the rule is on for it:
        the table's default, then the builtin source's map, then the service's own."""
        for_s = SERVICE_DOWN_FOR_S
        entries = [builtin.rules.get("ServiceDown") if builtin is not None and isinstance(builtin.rules, dict) else None,
                   profile.services[sid].rules.get("ServiceDown")]
        for entry in entries:
            if isinstance(entry, dict) and "for_s" in entry:
                for_s = entry["for_s"]
        return for_s

    # ---- the readings source ----------------------------------------------------------------

    def attach(self) -> bool:
        """Register `on_tick` as a tick hook of the current readings source, once per source, and
        only while the builtin rules are on (`rules: off` registers nothing, z23). Returns whether
        the hook is registered."""
        if not self._rules_on:
            return False
        if self._attached is not self.readings:
            self.readings.add_tick_hook(self.on_tick)
            self._attached = self.readings
        return True

    def set_probe_skip(self, skip) -> None:
        """Tell the readings source which services' probes are not made (free hours), and read
        their ServiceDown from `running`."""
        skip = dict(skip)
        self.readings.set_probe_skip(skip)
        self._skip = skip

    def _probed(self, sid: str) -> bool:
        """Does this service have a probe that is made?"""
        return self.profile.services[sid].health is not None and sid not in self._skip

    # ---- the tick ---------------------------------------------------------------------------

    async def on_tick(self, now: float) -> None:
        """One tick of every rule. Returns at once with `rules: off`."""
        if not self._rules_on:
            return
        view = self.readings
        self._note(view, now)
        try:
            self.intake.sweep(now)
        except Exception as exc:
            log.warning("watcher: the alert sweep raised %s", type(exc).__name__)
        for sid, track in self._tracks.items():
            track.has_health = self._probed(sid)
            try:
                track.observe(now, view, self.jobs)
            except Exception as exc:
                log.warning("watcher: the track of %s raised %s", sid, type(exc).__name__)
            try:
                seen = _proven_number(view.read(f"{sid}.last_change_at"))
                if seen is not None:  # one failed driver read must not forget the start our job made
                    self._last_change[sid] = seen
            except Exception as exc:  # the kept start stays; the rest of the tick runs
                log.warning("watcher: the last_change_at of %s raised %s", sid, type(exc).__name__)
        try:  # after the tracks: this tick's start is already armed
            self._app_job_hold = self._job_hold(now)
        except Exception as exc:
            self._app_job_hold = False
            log.warning("watcher: the job hold-off raised %s", type(exc).__name__)
        for t in self._targets:
            if t.rule == "DiskFillingSoon":
                try:
                    self.forecast.observe(t, view, now)
                except Exception as exc:
                    log.warning("watcher: the forecast of %s raised %s", t.fingerprint, type(exc).__name__)
        for t in self._targets:
            self._tick_target(t, view, now)

    def _note(self, view, now: float) -> None:
        if self._last_note is not None and now < self._last_note - self.readings.poll_s:
            # The wall clock stepped back by more than a poll (the service track restarts the same
            # way): the start clock counts from this tick, never from a tick of the old era.
            self._first_tick = now
            self._last_note = now
        else:
            self._last_note = now if self._last_note is None else max(self._last_note, now)
            if self._first_tick is None:
                self._first_tick = now
        blind = _number_at(view, BLIND_READING, now)
        if blind == 0:
            self._saw_clear = True
        for sid, svc in self.profile.services.items():
            name = f"{sid}.up" if self._probed(sid) else f"{sid}.running"
            if _number_at(view, name, now) == 1:
                self._good.add(sid)

    def _tick_target(self, t: Target, view, now: float) -> None:
        try:
            ctx = self.tracker.context(t, now)
            fire, clear = self._verdicts(t, view, ctx, now)
            step = self.tracker.step(t, fire, clear, now, hold_s=None, blocked=self._blocked(t, now))
        except Exception as exc:
            log.warning("watcher: %s raised %s", t.fingerprint, type(exc).__name__)
            return
        try:
            for alert in (step.change, step.reassert):
                if alert is not None:
                    self.intake.accept([self._worded(alert, t, view, now)], now)
            if step.reforward is not None:
                self.intake.reforward(self._worded(step.reforward, t, view, now), now)
        except Exception as exc:
            log.warning("watcher: handing %s to the intake raised %s", t.fingerprint, type(exc).__name__)

    def _verdicts(self, t: Target, view, ctx, now: float) -> tuple[str, str]:
        if t.rule == "DiskFillingSoon":
            return self.forecast.fire(t, view, ctx, now), self.forecast.clear(t, view, ctx, now)
        seen = t
        if t.rule == "ServiceDown" and t.health and t.service in self._skip:
            seen = replace(t, health=False)  # a skipped probe reads not_checked: watch `running`
        fire = triggers.fire(seen, view, ctx, now)
        if t.rule == "SlowResponses":
            fire = _any(fire, slow_mixed.slow_b(t, view, ctx, now, down_for_s=self._down_for[t.service]))
        return fire, triggers.clear(seen, view, ctx, now)

    def _blocked(self, t: Target, now: float) -> bool:
        """The hold-offs the service track cannot know (the tracker asks the track for the rest)."""
        if t.rule == "WatcherBlind":
            return (not self._saw_clear and self._first_tick is not None
                    and now - self._first_tick < BLIND_STARTUP_HOLDOFF_MAX_S)
        if t.rule == "CustomerCheckFailing" and t.service is None:
            return self._app_job_hold or not self._start_window_over(now)
        return False

    def _job_holds(self, sid: str, now: float) -> bool:
        """Is a start that a Clockbot job explains holding this service? The track's Slow/Customer
        hold-off is up (after a wall-clock step back the track restarts and holds nothing, so nothing
        of ours holds either), and the service's newest proven `last_change_at` (kept from the ticks
        that read it, so one failed driver read does not forget the start) lies in a job window of
        the ledger (map 1.5: job start - JOB_HEAD_S to job end + JOB_TAIL_S; a job with no end counts
        600 s from its start) and is younger than `start_s`, the start the track arms its hold-off
        for (D3). Asleep, a release or a start by someone else, watch-start and a job record with no
        start of the service in its window are not ours."""
        track = self._tracks.get(sid)
        if track is None or not track.blocks("CustomerCheckFailing", now):
            return False  # the track holds nothing (after a clock step back it restarted): nothing of ours holds
        change = self._last_change.get(sid)
        if change is None or not now - change < track.start_s:
            return False
        for rec in self.jobs.for_service(sid, now):
            ended = rec.ended_at if rec.ended_at is not None else min(now, rec.started_at + track_mod.JOB_OPEN_CAP_S)
            if rec.started_at - track_mod.JOB_HEAD_S <= change <= ended + track_mod.JOB_TAIL_S:
                return True
        return False

    def _job_hold(self, now: float) -> bool:
        """Is the app-wide group held by Clockbot's own job at this tick? Any service's job hold-off
        holds it, for at most `release_holdoff_max_s` from the first tick of an unbroken stretch of
        them (the cap of a release chain); when the stretch ends the next one starts a new count."""
        if self.jobs is None or not any(self._job_holds(sid, now) for sid in self.profile.services):
            self._job_hold_since = None
            return False
        if self._job_hold_since is None or now < self._job_hold_since:
            self._job_hold_since = now  # a stretch begins (or the clock stepped back: begin again)
        return now - self._job_hold_since < RELEASE_HOLDOFF_MAX_S

    def _start_window_over(self, now: float) -> bool:
        """Clockbot's own start window for the app-wide group: over when every service that can
        read good has read good once, or the longest `start_s` has passed since the first tick."""
        need = [sid for sid, svc in self.profile.services.items()
                if self._probed(sid) or svc.platform.kind != "external"]
        if need and all(sid in self._good for sid in need):
            return True
        return self._first_tick is None or now - self._first_tick >= self._max_start_s

    def _worded(self, alert, t: Target, view, now: float):
        """The alert with its sentence: a DiskFillingSoon firing record names the forecast when the
        forecast is current and finite."""
        if t.rule != "DiskFillingSoon" or alert.status != "firing":
            return alert
        path = t.target[len("disk:"):]
        reading = view.value_at(disk_reading_name(path), now)
        live = reading is not None and reading.state == OK and abs(reading.at - now) < EDGE_S
        phrase = forecast_phrase(self.forecast.latest(t), now, live)
        if phrase is None:
            return alert
        summary = alert.annotations.get("summary", f"{t.rule} on {t.target}")
        return replace(alert, annotations={**alert.annotations, "summary": f"{summary}; {phrase}"})

    # ---- a restart, a reload, a reset -------------------------------------------------------

    def _now(self, now: float | None) -> float:
        return self.clock() if now is None else now

    def restore(self, entries, now: float | None = None):
        """A Clockbot restart (4.4): put back the log's firing builtin alerts (no forward), withdraw
        the ones whose target the file no longer has. Returns the tracker's `Restored`."""
        now = self._now(now)
        entries = list(entries)
        # A firing line is the last evidence the log holds that the alert was still asserted (a re-assert writes no
        # line). One older than the expiry is not restored firing, it would open the gate for a whole new expiry: it
        # is expired now, its `alert_expired` line written first (the sweep's line), and the tracker is told it ended.
        stale = self._stale(entries, now)
        for line in stale.values():
            self.intake.expire_stale(line)
        restored = self.tracker.restore(entries + [{"kind": "alert_expired", "key": k} for k in stale], now)
        if restored.alerts:
            self.intake.restore(restored.alerts, now)
        for key, why in restored.withdrawn:
            self.intake.withdraw(key, why, now)
        return restored

    def _stale(self, entries: list, now: float) -> dict[str, dict]:
        """The builtin keys whose latest line says firing and whose newest firing evidence (the firing line, a
        restore or a re-forward line) is older than the expiry: key -> the firing line to copy the expiry line from."""
        source = self.tracker.source_id
        line: dict[str, dict] = {}
        seen: dict[str, float] = {}
        for e in entries:
            kind, key = e.get("kind"), e.get("key")
            if kind == "alert" and e.get("source") == source and key is not None:
                if e.get("status") == "firing":
                    line[key], seen[key] = e, float(e.get("ts", now))
                else:
                    line.pop(key, None)
            elif kind in ("alert_restored", "alert_reforwarded") and key in line:
                seen[key] = float(e.get("ts", seen[key]))
            elif kind in ("alert_withdrawn", "alert_expired"):
                line.pop(key, None)
        return {k: v for k, v in line.items() if now - seen[k] > self._resolve_after_s}

    def reload(self, profile, now: float | None = None) -> ReadingsSource:
        """Apply a new file (4.5). Returns the readings source to run from now on."""
        now = self._now(now)
        old = self.readings
        was_on = self._rules_on
        for key, why in self._apply(profile, now):
            self.intake.withdraw(key, why, now)
        tail = _tail_for_reload(old, profile)
        candidate = ReadingsSource(profile, old.drivers, old.http, clock=old.clock, poll_s=old.poll_s,
                                   deadline_s=old.deadline_s, control=old.control, log_tail=tail)
        if _same_inputs(old, candidate):
            old.profile = profile  # what a tick reads live: services, readings, impact lines
            if _is_routed(old):
                old.log_tail = tail  # the routing follows the file (the same tail object when nothing about the logs changed)
            old.set_probe_skip(self._skip)  # a removed service's skip goes
            if self._rules_on and not was_on:
                self.attach()  # the rules were off and are on now: the hook was never registered
            return old
        _carry_history(old, candidate)
        candidate.set_probe_skip(self._skip)
        self.readings = candidate
        if self._attached is old:
            self._attached = None
        self.attach()
        return candidate

    def reset(self) -> None:
        """The harness reset: the tracker's episodes and the forecast history go."""
        self.tracker.reset()
        self.forecast.reset()


def _carry_history(old, new) -> None:
    """Hand the old source's rings and tick log to its replacement when both keep the same length:
    a reading both files have keeps its history (a new disk's ring starts empty, a removed one's is
    never read). A different `keep_s` leaves the new source's rings empty."""
    if old.rings.keep_s == new.rings.keep_s and old.ticks.keep_s == new.ticks.keep_s:
        new.rings, new.ticks = old.rings, old.ticks


def _is_file_tail(source) -> bool:
    from clockbot.readings.logs import FileLogTail
    return isinstance(source.log_tail, FileLogTail)


def _is_routed(source) -> bool:
    from clockbot.readings.logs import RoutedLogTail
    return isinstance(source.log_tail, RoutedLogTail)


def _routing(tail) -> tuple:
    """What a `RoutedLogTail` fixed from the file: each service's kind and why-not, the files, and for each driver-read
    service its driver and its platform (the container or unit the driver is asked for)."""
    sources = {sid: (id(driver), svc.platform) for sid, (driver, svc) in tail.driver_tail.sources.items()}
    return tail.kinds, tail.why, tail.file_tail.paths, sources


def _tail_for_reload(old, profile):
    """The log tail the source built for `profile` reads from. A `FileLogTail` source gets None (the source builds the
    new file's tail itself); a `RoutedLogTail` is built again from the new file, with the drivers the launcher gave
    `log_tail_for` (the source's own `drivers`), and the old one is kept when nothing it fixed has changed (a file
    tail's warm-up is not thrown away by a reload that did not touch the logs); any other tail was injected and stays."""
    from clockbot.readings.logs import log_tail_for
    if _is_file_tail(old):
        return None
    if not _is_routed(old):
        return old.log_tail
    new = log_tail_for(profile, old.drivers, clock=old.log_tail.file_tail.clock)
    return old.log_tail if _routing(new) == _routing(old.log_tail) else new


def _same_inputs(old, new) -> bool:
    """Is everything a source computes at construction the same? (disk and kit paths, the ring
    length, the Prometheus address, the files the logs are read from.)"""
    old_tail, new_tail = getattr(old.log_tail, "paths", None), getattr(new.log_tail, "paths", None)
    return (set(old.disk_paths) == set(new.disk_paths) and set(old.kit_paths) == set(new.kit_paths)
            and old.rings.keep_s == new.rings.keep_s and old.promql.url == new.promql.url
            and old_tail == new_tail)
