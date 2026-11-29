"""State for each rule target (map v2 sections 4.3-4.5): one episode per rule target.

The watcher asks the rules for two verdicts each tick, `fire` and `clear` (MET, NOT_MET or
not_checked, from `triggers`, `slow_mixed`, `forecast`), and hands them to `Tracker.step`.
`step` keeps the target's episode and answers what to send:

- idle -> firing: the fire test is MET and no hold-off blocks it. `Step.change` is the firing
  record (`starts_at` = tick minus the fire hold, `id = make_id(source, fingerprint, starts_at)`).
- firing, fire test still MET: `Step.reassert` is the same record (same id), which the watcher
  gives the intake so the book's expiry clock restarts. It is never a change. A hold-off never
  stops a re-assert or a clear.
- firing -> resolved: the clear test is MET (the fire test is not). `Step.change` is the same
  record as resolved with `ends_at` = tick. A fire MET wins over a clear MET at the same tick:
  contradictory evidence never resolves.
- firing, neither test MET: nothing. Once `resolve_after_s` has passed with no re-assert, the
  episode ends silently (the book expired it and said so). The expired record is kept: if the
  clear test is MET later while the target is idle, one `resolved` goes out with the old id (an
  alert whose clear needs more fresh samples than the expiry allows, such as a restored
  MemoryHigh, still resolves). A fire is a new episode and drops the kept record; a new
  episode's id never repeats an old one's.

Only MET moves an episode, so a not_checked verdict (empty rings after a restart, a dead source)
never fires and never resolves. Hold-offs are applied here, not in `fire`: the target's service
track says `blocks(rule, now)` (a blind-style target with no service gets the caller's `blocked`).

A Clockbot restart (4.4): `restore(entries, now)` rebuilds the episodes the job log says are
still firing and hands the records back for the book. Nothing is forwarded then; each restored
episode is forwarded once (`Step.reforward`) at its first tick whose fire test is MET on fresh
samples, whatever hold-off is in force (M3). A restored key whose target is gone from the file is
withdrawn (`target_gone`), never restored and never resolved.

A reload (4.5, M4): `reload(targets)` keeps the episode of every target still in the file,
whatever its numbers, and drops the rest: a firing one is reported as withdrawn (`rule_off` or
`target_gone`), never resolved. After a withdrawal the target has no state left to re-assert.

The tracker also records what the triggers cannot rebuild from the 900 s ring (p5-common, P5-3's
interface item 2, and P5-5b note 5): `context(target, now)` is the `ctx` the triggers read.
`ctx.not_met_since(rule, target)` is the tick from which this target's fire test read NOT_MET at
every tick up to the tick before `now`; the run breaks on a MET or not_checked tick, a skipped
tick, a clock that did not advance, a Clockbot restart (the record is in memory only) and a reload
that changes the target's numbers, and starts again at the next tick. `ctx.window_start(rule)` and
`ctx.starts_10m(t)` are the service track's (`track.ServiceTrack`) answers for the target's
service.

Duck-typed, nothing imported from the packets that build them: a target has `rule`, `target`,
`service`, `fingerprint`, `severity` and `settings` (the attributes of `build/returns/p5-3.md`
plus P5-2's `fingerprint` and `severity`); a track has `blocks(rule, now)`,
`window_start(rule)` and `starts_10m(t)`.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any, Collection, Iterable, Mapping, Sequence

from clockbot.alerts.book import DEFAULT_RESOLVE_AFTER_S
from clockbot.alerts.record import Alert, make_id
from clockbot.readings.ring import HELD_NOT_CHECKED, MET, NOT_MET, POLL_S

# The one fixed fire hold a rule has that is not a setting: evals/p5-defaults.json
# rules.WatcherBlind.fixed.fire_hold_s (the test compares it to the table).
WATCHER_BLIND_FIRE_HOLD_S = 20.0
# z16: every source kind but alertmanager and grafana expires a silent firing alert after 900 s.
RESOLVE_AFTER_S = DEFAULT_RESOLVE_AFTER_S
# The `for_s` default of every rule that has one (evals/p5-defaults.json, the test compares them),
# for a target whose settings lack it.
FOR_S_DEFAULTS = {"ServiceDown": 20, "SlowResponses": 60, "CustomerCheckFailing": 60,
                  "MemoryHigh": 120, "DiskFilling": 60, "DiskFillingSoon": 3600}
# The least a new episode's start moves past an old one's so the two ids differ (ids carry
# milliseconds).
ID_NUDGE_S = 0.001
# A tick is skipped when it comes more than this many poll periods after the one before it.
SKIPPED_TICK_POLLS = 1.5

_VERDICTS = (MET, NOT_MET, HELD_NOT_CHECKED)


@dataclass(frozen=True)
class Step:
    """What one tick of one target asks the watcher to send (all None = nothing).

    `change` goes to `intake.accept`; so does `reassert` (the book counts it as no change).
    `reforward` goes to `intake.reforward`, once per restored episode."""

    change: Alert | None = None
    reassert: Alert | None = None
    reforward: Alert | None = None


@dataclass(frozen=True)
class Restored:
    """`alerts` go to `intake.restore`; each `(key, why)` in `withdrawn` goes to
    `intake.withdraw`. The book never held a withdrawn key."""

    alerts: list[Alert]
    withdrawn: list[tuple[str, str]]


@dataclass(frozen=True)
class Reloaded:
    """Each `(key, why)` goes to `intake.withdraw`; no resolve is ever sent for it."""

    withdrawn: list[tuple[str, str]]


class _State:
    def __init__(self, target, settings: dict):
        self.target = target
        self.settings = settings
        self.alert: Alert | None = None  # the firing record; None = idle
        self.last_assert = 0.0  # the last tick the fire test was MET (or the restore)
        self.forward_due = False  # restored and not yet forwarded (M3)
        self.expired: Alert | None = None  # the record the silent end left, kept to resolve later
        self.last_start: float | None = None  # starts_at of the latest episode (ids never repeat)
        self.last_end: float | None = None  # when the latest episode was resolved
        self.since: float | None = None  # first tick of the unbroken NOT_MET run
        self.last_tick: float | None = None


class Context:
    """The `ctx` the triggers read, for one target at one tick."""

    def __init__(self, tracker: "Tracker", state: _State, now: float):
        self._tracker = tracker
        self._state = state
        self._now = now

    def not_met_since(self, rule: str, target: str) -> float | None:
        t = self._state.target
        if (rule, target) != (t.rule, t.target):
            raise ValueError(f"asked about {rule}/{target}, but this context is for "
                             f"{t.rule}/{t.target}")
        st = self._state
        if st.since is None or st.last_tick is None:
            return None
        if not self._tracker._next_tick(st.last_tick, self._now):
            return None  # a tick was skipped, or `now` is not after the last recorded tick
        return st.since

    def window_start(self, rule: str) -> float | None:
        return self._tracker._track_of(self._state.target).window_start(rule)

    def starts_10m(self, t: float) -> int:
        return self._tracker._track_of(self._state.target).starts_10m(t)


class Tracker:
    """The episodes of one builtin source's rule targets."""

    def __init__(self, source_id: str, tracks: Mapping[str, Any], *, poll_s: float = POLL_S,
                 resolve_after_s: float = RESOLVE_AFTER_S):
        """`tracks` maps a service id to its track; the watcher keeps it current (the tracker
        reads it live). `resolve_after_s` is the source's expiry (z16)."""
        self.source_id = source_id
        self._tracks = tracks
        self._gap_s = SKIPPED_TICK_POLLS * poll_s
        self._resolve_after_s = resolve_after_s
        self._states: dict[str, _State] = {}

    def set_resolve_after_s(self, resolve_after_s: float) -> None:
        """Move the source's expiry (z16) in place. Every open alert, its id and its last assert stay;
        the new number is the one the next `step` compares against (a reload of the file that changed
        only `resolve_after_s`)."""
        self._resolve_after_s = resolve_after_s

    # ---- the tick ----------------------------------------------------------------------------

    def context(self, target, now: float) -> Context:
        """The `ctx` for `triggers.fire(target, view, ctx, now)` at this tick."""
        return Context(self, self._state(target), now)

    def step(self, target, fire: str, clear: str, now: float, *, hold_s: float | None = None,
             blocked: bool = False) -> Step:
        """One tick of one target. `fire` and `clear` are MET, NOT_MET or not_checked. `hold_s`
        overrides the fire hold that sets `starts_at` (default: the rule's `for_s`, or 20 s for
        WatcherBlind, or 0). `blocked` is a hold-off the service track cannot know (WatcherBlind's
        until the control probe has answered once)."""
        _check_verdict("fire", fire)
        _check_verdict("clear", clear)
        st = self._state(target)
        st.target = target
        self._record(st, fire, now)
        if st.alert is not None and now - st.last_assert > self._resolve_after_s:
            # The book expired it; a re-assert would read as a change. The record is kept: a
            # clear test met later (an alert that needs more fresh samples than the expiry
            # allows) still resolves it with its own id.
            st.expired, st.alert = st.alert, None
            st.forward_due = False
            # A silent end is an end: later starts floor at it, so ids do not come round again.
            st.last_end = now if st.last_end is None else max(st.last_end, now)
        if st.alert is None:
            if fire == MET:
                if self._held_off(target, now, blocked):
                    return Step()
                hold = _hold_s(target) if hold_s is None else float(hold_s)
                starts_at = _new_starts_at(now - hold, now, st)
                st.alert = _firing_alert(self.source_id, target, starts_at, hold,
                                         make_id(self.source_id, target.fingerprint, starts_at))
                st.expired = None  # a new episode supersedes the silently ended one
                st.last_start = starts_at
                st.last_assert = now
                st.forward_due = False
                return Step(change=st.alert)
            if clear == MET and st.expired is not None:
                resolved = _resolved(st.expired, target, now)
                st.expired = None
                st.last_end = now
                return Step(change=resolved)
            return Step()
        if fire == MET:
            st.last_assert = now
            forward, st.forward_due = st.forward_due, False
            return Step(reassert=st.alert, reforward=st.alert if forward else None)
        if clear == MET:
            resolved = _resolved(st.alert, target, now)
            st.alert = None
            st.forward_due = False
            st.last_end = now
            return Step(change=resolved)
        return Step()

    def firing(self) -> list[Alert]:
        return [s.alert for s in self._states.values() if s.alert is not None]

    # ---- a restart (4.4) ---------------------------------------------------------------------

    def restore(self, entries: Iterable[Mapping], now: float) -> Restored:
        """Put back every builtin key whose latest log line says firing. `entries` is the job
        log's current epoch. Call `reload` with the file's targets first: a key whose target
        the tracker does not know is withdrawn as `target_gone`. Webhook alerts (other sources) and lines of other kinds say
        nothing; `alert_withdrawn` and `alert_expired` end a key."""
        latest: dict[str, Mapping | None] = {}
        for e in entries:
            kind = e.get("kind")
            if kind == "alert":
                if e.get("source") != self.source_id:
                    continue
                for f in ("id", "fingerprint", "status", "starts_at"):
                    if f not in e:
                        raise ValueError(f"alert log line seq {e.get('seq')} lacks '{f}'")
                if e["status"] not in ("firing", "resolved"):
                    raise ValueError(f"alert log line seq {e.get('seq')} has status "
                                     f"{e['status']!r}, not firing or resolved")
                latest[f"{self.source_id}:{e['fingerprint']}"] = e if e["status"] == "firing" else None
            elif kind in ("alert_withdrawn", "alert_expired"):
                if "key" not in e:
                    raise ValueError(f"{kind} log line seq {e.get('seq')} lacks 'key'")
                latest[e["key"]] = None
        alerts: list[Alert] = []
        withdrawn: list[tuple[str, str]] = []
        for key, line in latest.items():
            if line is None:
                continue
            st = self._states.get(line["fingerprint"])
            if st is None:
                withdrawn.append((key, "target_gone"))
                continue
            st.alert = _firing_alert(self.source_id, st.target, float(line["starts_at"]),
                                     _hold_s(st.target), line["id"])
            st.last_assert = now
            st.forward_due = True
            st.expired = None
            st.last_start = st.alert.starts_at
            alerts.append(st.alert)
        return Restored(alerts=alerts, withdrawn=withdrawn)

    # ---- a reload (4.5) ----------------------------------------------------------------------

    def reload(self, targets: Sequence, *, declared: Collection[str] = ()) -> Reloaded:
        """Apply the file's new targets. `declared` holds the fingerprints still in the file
        but switched off: a withdrawn key among them says `rule_off`, any other `target_gone`."""
        new = {t.fingerprint: t for t in targets}
        if len(new) != len(targets):
            raise ValueError("two targets share one fingerprint")
        withdrawn: list[tuple[str, str]] = []
        for fp in [fp for fp in self._states if fp not in new]:
            st = self._states.pop(fp)
            if st.alert is not None:
                withdrawn.append((st.alert.key, "rule_off" if fp in declared else "target_gone"))
        for fp, target in new.items():
            settings = dict(target.settings)
            st = self._states.get(fp)
            if st is None:
                self._states[fp] = _State(target, settings)
                continue
            if st.settings != settings:
                st.since = None  # the run was judged by other numbers
                st.last_tick = None
            st.target, st.settings = target, settings
        return Reloaded(withdrawn=withdrawn)

    def reset(self) -> None:
        """The harness reset: forget every episode and run, keep the targets."""
        for st in self._states.values():
            st.alert = None
            st.expired = None
            st.last_start = None
            st.last_end = None
            st.forward_due = False
            st.since = None
            st.last_tick = None

    # ---- inside ------------------------------------------------------------------------------

    def _state(self, target) -> _State:
        st = self._states.get(target.fingerprint)
        if st is None:
            raise ValueError(f"{target.fingerprint} is not a target of this tracker; reload it first")
        return st

    def _track_of(self, target):
        if target.service is None:
            raise ValueError(f"{target.fingerprint} has no service, so there is no track to ask")
        track = self._tracks.get(target.service)
        if track is None:
            raise ValueError(f"{target.fingerprint}: service '{target.service}' has no track in the tracker")
        return track

    def _held_off(self, target, now: float, blocked: bool) -> bool:
        if blocked:
            return True
        if target.service is None:
            return False
        return bool(self._track_of(target).blocks(target.rule, now))

    def _next_tick(self, last_tick: float, now: float) -> bool:
        """Is `now` the tick after `last_tick`: later, and within 1.5 polls?"""
        return 0 < now - last_tick <= self._gap_s

    def _record(self, st: _State, fire: str, now: float) -> None:
        if st.last_tick is not None and not self._next_tick(st.last_tick, now):
            st.since = None  # a skipped tick, or a clock that did not advance
        if fire == NOT_MET:
            if st.since is None:
                st.since = now
        else:
            st.since = None
        st.last_tick = now


def _check_verdict(which: str, v) -> None:
    if not isinstance(v, str) or v not in _VERDICTS:
        raise ValueError(f"{which} verdict must be one of MET, NOT_MET, not_checked; got {v!r}")


def _hold_s(target) -> float:
    if target.rule == "WatcherBlind":
        return WATCHER_BLIND_FIRE_HOLD_S
    return float(target.settings.get("for_s", FOR_S_DEFAULTS.get(target.rule, 0)))


def _new_starts_at(starts_at: float, now: float, st: _State) -> float:
    """A new episode starts after the last one ended (a resolve or a silent end) and never at
    the last one's start, so on a clock that only moves forward its id (`make_id` of the start,
    in milliseconds) is never an old episode's. It never starts after `now`, whatever the clock
    did: the floor is capped at `now`, and an id nudge that would pass `now` goes the other way.
    After a clock step back the start can sit below the last end, and an exact-millisecond match
    with an OLDER episode's start is not guarded (LOW, accepted by the lead)."""
    if st.last_end is not None:
        starts_at = max(starts_at, min(st.last_end, now))
    if st.last_start is not None and round(starts_at, 3) == round(st.last_start, 3):
        starts_at = st.last_start + ID_NUDGE_S
        if starts_at > now:
            starts_at = st.last_start - ID_NUDGE_S
    return starts_at


def _resolved(alert: Alert, target, now: float) -> Alert:
    return replace(alert, status="resolved", ends_at=now, annotations={
        "summary": f"{target.rule} on {target.target}: clear test held, resolved at tick {now:.0f}"})


def _firing_alert(source: str, target, starts_at: float, hold_s: float, alert_id: str) -> Alert:
    labels = {"alertname": target.rule, "rule": target.rule, "target": target.target,
              "severity": target.severity}
    if target.service is not None:
        labels["service"] = target.service
    return Alert(id=alert_id, source=source, name=target.rule, status="firing",
                 severity=target.severity, fingerprint=target.fingerprint,
                 service=target.service, starts_at=starts_at, ends_at=None, labels=labels,
                 annotations={"summary": f"{target.rule} on {target.target}: fire test held "
                                         f"{hold_s:g} s"})
