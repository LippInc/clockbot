"""The per-service track (map 1.4 and 1.5): hold-off events, hold-offs, and the start count.

One `ServiceTrack` per service, built at Clockbot start and fed at every tick with
`observe(now, view, jobs)`. It answers the hold-off questions the state tracker asks:

- `blocks(rule, now)`: is a hold-off blocking that rule's line for this service right now?
  "ServiceDown" (R1 A and B) is blocked by the ServiceDown hold-off and by asleep;
  "SlowResponses" and "CustomerCheckFailing" (R2, R3) by the Slow/Customer hold-offs and by
  asleep (D5). Every other rule name reads False - no hold-off exists for it.
- `window_start(rule)`: the later of the end of the latest hold-off of that rule's family and
  Clockbot's start - the floor for ServiceDown B's window (H1, read by P5-3b's `down_b`).
  It answers every rule name (P5-3b asks it for "SlowResponses" too). A hold-off that has not
  ended yet contributes its scheduled end (`start_s` after it armed); the asleep hold-off has
  none - its armed time stands in (B is blocked while it is active anyway). The asleep hold-off
  counts in both families: it blocks R1 as well as R2 and R3.
- `starts_10m(t)`: the tracker's own count of starts in the 600 s before `t` (contract z15),
  the second input of CrashLooping's fire and clear.

Events seen per service per tick (TRUSTED readings only): a start (`last_change_at` reads a
larger value - one that moves back is no start; it arms a hold-off only when it is younger than
`start_s`, and at first sight a value younger than `start_s` counts too), a release
(`release_at` reads a new value - the first appearance is not a release, P5-blind Q7),
asleep (`asleep == 1`), and watch-start (Clockbot's first tick, once per Clockbot start).

A Clockbot restart mid-rollout drops the release hold-off: the first `release_at` after a
restart is not a release (Q7), watch-start ends at the first good probe, and from then only a
`last_change_at` younger than `start_s` holds Slow/Customer. SlowResponses or CustomerCheckFailing
can page for the rest of such a rollout (map 1.4: memory only; to be said in the docs).

A wall clock that steps back by more than one poll (`poll_s`, default the readings `POLL_S`)
restarts the track as the rings restart their series: no hold-off, start or arm limit of the old era survives, Clockbot's start is
the step tick, and watch-start arms again. The platform's last `last_change_at` and
`release_at` are kept: they are not times of ours, so the step itself is no start or release.

Hold-offs (map 1.4): the ServiceDown hold-off (armed by start, release, watch-start) ends at
the first good probe (`up == 1`; a no-health service: `running == 1`, L2) or `start_s` after
it armed (M2: a release-armed one too). A start seen on a tick that reads `up 1` ends it on a
later tick only. The Slow/Customer start hold-off ends `start_s` after
it armed. The Slow/Customer release hold-off ends `start_s` after `acting` reads 0 - at once
if the driver has no acting - capped 600 s after it armed. The Slow/Customer watch-start
hold-off ends at the first good probe or `start_s`. The asleep hold-off ends when `asleep`
reads 0, with no cap. `acting` never arms a ServiceDown hold-off (D4) and never stretches a
start-armed one: only a release-armed Slow/Customer hold-off stretches while `acting` is 1.

Arm limit (H5): a start that no record explains arms at most once per service per 600 s. A
start inside a Clockbot job on this service always arms (D3), and a release always arms. A
start on the same tick as a release is the release's business - the release arms; the start
does not arm a second time. Job-covered and release-tick starts are never counted by the
tracker (map 1.5).

A start dated no earlier than the latest `release_at`, read while a release hold-off is active,
is the release's own start (a Recreate deploy shows `release_at` a tick before the replacement
pod starts): it is not counted and does not arm as an unexplained start.

`rollout_at` (k8s only; absent elsewhere, then nothing changes) is the newest ReplicaSet of any
kind. When it moves forward it arms the same hold-offs as a release - ServiceDown, and Slow/
Customer kept up while `acting` is 1 and `start_s` after it reads 0 - and the starts inside them
(value >= the latest release_at/rollout_at) are the rollout's own, as for a release. Its first
reading is a baseline. It is never used for the rollback template (release_at and previous_release_*;
the track reads neither of the latter).

A chain of release or rollout hold-offs - each armed while another is still up, as a GitOps or CI
loop re-rolling every 30 s does, `acting` stretching them - keeps a rule quiet for at most
`release_holdoff_max_s` (600 s) from the chain's FIRST arm (ServiceDown's release-armed hold-offs
are cut at the chain's first arm + `start_s`: a down service is never quiet longer, map M2). A re-arm inside the chain never moves
that end; the chain ends only when no release-armed hold-off is up on its own terms (one that
ends on the tick of the next re-arm still links the chain). After the
cap the starts count again in the tracker's own count (CrashLooping can fire on it even when
the driver's count stays low). A start dated up to `JOB_HEAD_S` (1 s) before the latest
`release_at`/`rollout_at` still counts as the release's own: the start is stamped by a node clock,
the release by the API server's.

Tracker count (map 1.5): a new `last_change_at` counts as one start only when the tick before
read proven down (`up == 0`, no health: `running == 0`), no Clockbot job covers it
(job start - 1 s <= value <= job end + 10 s; a running job covers up to now + 10 s, and a job
with no recorded end covers no more than 600 s after its start), and
`release_at` did not change. The start's timestamp is the `last_change_at` value. First sight
never counts (the documented map 1.5 gap), and a blind tick before the change counts nothing:
both err under, and the driver's own count still catches a crash loop. The count lives in
memory and starts empty at each Clockbot start.

`jobs` is the ops API's job store (4.7); its read interface is set in the P5-6 brief. This
module proposes and uses: `jobs.for_service(service, now)` returning records with
`.started_at` (unix seconds) and `.ended_at` (unix seconds, or None while running). `None`
means no job store: nothing is job-covered. The constructor signature is this packet's
proposal; 4.7 pins only the four methods.
"""
from __future__ import annotations

import math
from dataclasses import dataclass

from clockbot.profile.schema import TRUSTED
from clockbot.readings.ring import POLL_S
from clockbot.readings.value import OK

DEFAULT_START_S = 120.0  # p5-defaults.json `service_keys.start_s.default` (range 0-600, closed)
DEFAULT_RELEASE_HOLDOFF_MAX_S = 600.0  # p5-defaults.json `release_holdoff_max_s`, both rules
ARM_LIMIT_S = 600.0  # H5: an unexplained start arms once per 600 s (contract z15; map 1.3: fixed in code)
COUNT_WINDOW_S = 600.0  # the tracker's window, the same as starts_10m's (contract z15)
JOB_TAIL_S = 10.0  # map 1.5: a job covers a start up to job end + 10 s
JOB_OPEN_CAP_S = 600.0  # a job with no recorded end covers starts for this long after its start
JOB_HEAD_S = 1.0  # Docker and k8s report whole seconds: a start may read this much before the job
PRUNE_S = 3600.0  # an ended hold-off is forgotten after an hour
STARTS_GRACE_S = 120.0  # kept starts a little past the window: starts_10m(t) may look back

_SD = "servicedown"  # blocks R1 A and B
_SLOW_START = "slow_start"  # } together they block R2 and R3
_SLOW_RELEASE = "slow_release"  # }
_SLOW_WATCH = "slow_watch"  # }
_ASLEEP = "asleep"  # blocks R1, R2 and R3 lines of this service (D5)

_SD_FAMILY = (_SD,)
_SLOW_FAMILY = (_SLOW_START, _SLOW_RELEASE, _SLOW_WATCH)
_R1_R2_R3_FAMILIES = _SD_FAMILY + _SLOW_FAMILY + (_ASLEEP,)


def _proven_number(value) -> float | None:
    """The number of a proven reading: state ok, trust TRUSTED, a finite number. Else None."""
    if value is None or value.state != OK or value.trust != TRUSTED:
        return None
    raw = value.value
    if isinstance(raw, bool) or not isinstance(raw, (int, float)) or not math.isfinite(raw):
        return None
    return float(raw)


@dataclass
class _Hold:
    kind: str
    armed_at: float
    end: float | None = None  # frozen once ended (good probe, asleep 0, or expiry); None while open
    from_release: bool = False  # armed by a release (ServiceDown or Slow/Customer)
    natural_end: float | None = None  # when it ended on its own terms, chain cap aside (frozen)
    cap: float | None = None  # the chain's end: a release-armed hold-off never outlives it
    same_tick_probe_ends: bool = False  # a good probe on the arming tick ends it (watch-start only)
    last_acting: float | None = None  # _SLOW_RELEASE only: the latest tick acting read 1
    cleared_at: float | None = None  # _SLOW_RELEASE: the first acting 0 after the latest 1


class ServiceTrack:
    """Hold-offs and the start count for one service (map 1.4, 1.5)."""

    def __init__(self, service: str, has_health: bool, start_s: float = DEFAULT_START_S,
                 release_holdoff_max_s: float = DEFAULT_RELEASE_HOLDOFF_MAX_S,
                 started_at: float | None = None, poll_s: float = POLL_S):
        self.service = service
        self.has_health = bool(has_health)
        self.start_s = float(start_s)
        self.release_holdoff_max_s = float(release_holdoff_max_s)
        if self.release_holdoff_max_s < self.start_s:
            raise ValueError(f"release_holdoff_max_s ({self.release_holdoff_max_s:g}) is shorter than start_s "
                             f"({self.start_s:g}): the hold-off cap may not be shorter than the start window")
        self.poll_s = float(poll_s)  # the poll period; P5-6 passes ReadingsSource's
        self._started_at = None if started_at is None else float(started_at)  # None: first observe
        self._last_now: float | None = None
        self._holds: list[_Hold] = []
        self._starts: list[float] = []  # the tracker's start timestamps (`last_change_at` values)
        self._watch_started = False
        self._prev_down = False  # the tick before read proven down
        self._prev_change: float | None = None  # the last proven `last_change_at` value
        self._prev_release: float | None = None  # the last proven `release_at` value
        self._prev_rollout: float | None = None  # the last proven `rollout_at` value (k8s only)
        self._last_unexplained: float | None = None  # the last unexplained-start arm (H5)
        self._chain_start: float | None = None  # the first arm of the current release chain
        self._chain_cap: float | None = None  # ... plus the cap: the end of Slow/Customer's chain

    # -- the tick -----------------------------------------------------------------
    def observe(self, now: float, view, jobs) -> None:
        """One poll tick: see the events, arm and end hold-offs, keep the count."""
        if self._started_at is None:
            self._started_at = now  # Clockbot's first tick (map 1.2), never a wall-clock read here
        if self._last_now is not None and now < self._last_now - self.poll_s:
            self._restart(now)  # the wall clock stepped back: the old era's times are a lie
        else:  # a step back of less than a poll is jitter: the latest tick time stands
            self._last_now = now if self._last_now is None else max(self._last_now, now)
        first = not self._watch_started
        self._watch_started = True

        # Expiry first, so an acting run that starts after a hold-off ended cannot re-open it.
        for hold in self._holds:
            if hold.natural_end is None:
                natural = self._natural_candidate(hold)
                if natural is not None and now >= natural:
                    hold.natural_end = natural
            if hold.end is None:
                candidate = self._end_candidate(hold)
                if candidate is not None and now >= candidate:
                    hold.end = candidate

        up = _proven_number(view.read(f"{self.service}.up"))
        running = _proven_number(view.read(f"{self.service}.running"))
        acting = _proven_number(view.read(f"{self.service}.acting"))
        asleep = _proven_number(view.read(f"{self.service}.asleep"))
        change = _proven_number(view.read(f"{self.service}.last_change_at"))
        release = _proven_number(view.read(f"{self.service}.release_at"))
        rollout = _proven_number(view.read(f"{self.service}.rollout_at"))  # absent: None

        # Events (map 1.4).
        release_changed = (release is not None and self._prev_release is not None
                           and release != self._prev_release)
        # `rollout_at` (k8s: a ReplicaSet of any kind was created, `rollout restart` included)
        # arms the release hold-offs as `release_at` does. Its first reading is a baseline;
        # a value moving back (a ReplicaSet deleted) is no rollout.
        rollout_changed = (rollout is not None and self._prev_rollout is not None
                           and rollout != self._prev_rollout
                           and (rollout > self._prev_rollout
                                or self._prev_rollout > now + self.poll_s))
        rollout_event = release_changed or rollout_changed
        # A chain of overlapping release/rollout hold-offs (a GitOps or CI loop re-rolling every
        # 30 s) keeps a rule quiet for at most `release_holdoff_max_s` from its FIRST arm: a
        # re-arm inside the chain never moves that end, and the chain lasts as long as some
        # release-armed hold-off is up on its own terms. After the cap, starts count again.
        # A hold-off that ends on this very tick still links the chain: a loop whose period is
        # the hold-off's own length re-arms on exactly that tick.
        chain_alive = any(h.from_release and (h.natural_end is None or h.natural_end >= now)
                          for h in self._holds)
        if rollout_event and (not chain_alive or self._chain_cap is None):
            self._chain_start = now
            self._chain_cap = now + self.release_holdoff_max_s
        rollout_live = rollout_event and now < self._chain_cap  # this tick's event is still held
        # A value moving back is no start (k8s: the newest pod went away) - unless the value
        # before is ahead of our clock by more than a poll: no real start is dated in the
        # future, so that value is from before a clock step back, and any other value is new.
        start_new = (change is not None and self._prev_change is not None
                     and change != self._prev_change
                     and (change > self._prev_change or self._prev_change > now + self.poll_s))
        # R5-SEAM: a Recreate deploy's new ReplicaSet (release_at) shows a tick before its
        # replacement pod starts. A start dated no earlier than the latest release, read while a
        # release hold-off is still active, is the release's own start: it is not a crash start
        # and not an unexplained arm. (Holds of this tick are not armed yet: the release tick's
        # own start is the rollout event's business.)
        refs = [v for v in (release if release is not None else self._prev_release,
                            rollout if rollout is not None else self._prev_rollout)
                if v is not None]
        release_ref = max(refs) if refs else None
        release_start = (start_new and not rollout_live and release_ref is not None
                         and change >= release_ref - JOB_HEAD_S  # node clock vs API-server clock
                         and any(h.from_release and self._is_active(h, now) for h in self._holds))
        start_first = change is not None and self._prev_change is None
        start_event = start_new or start_first
        start_young = change is not None and now - change < self.start_s  # an old start arms nothing
        job_covered = start_event and self._job_covers(jobs, change, now)
        asleep_on = asleep is not None and asleep == 1.0

        # Arming. watch-start once per Clockbot start; a release always arms (D3); a job start
        # always arms; an unexplained start once per 600 s (H5). A start on the release tick is
        # the release's business: the release arms, the start does not arm a second time.
        if first:
            self._arm(_SD, now, same_tick_probe_ends=True)
            self._arm(_SLOW_WATCH, now, same_tick_probe_ends=True)
        if rollout_event:
            # ServiceDown on a down app is never quiet longer than start_s from the chain's first
            # arm (map M2: "a Recreate deploy silent for 600 s" is the known-bad); the 600 s
            # cap stays for Slow/Customer.
            sd_cap = min(self._chain_cap, self._chain_start + self.start_s)
            self._arm(_SD, now, from_release=True, cap=sd_cap)
            self._arm(_SLOW_RELEASE, now, from_release=True, cap=self._chain_cap)
        if start_event and start_young and not rollout_live and not release_start:
            if job_covered or self._last_unexplained is None \
                    or now - self._last_unexplained >= ARM_LIMIT_S:
                self._arm(_SD, now)
                self._arm(_SLOW_START, now)
                if not job_covered:
                    self._last_unexplained = now

        # `acting` stretches only a release-armed Slow/Customer hold-off (D4).
        for hold in self._holds:
            if hold.kind == _SLOW_RELEASE and hold.natural_end is None:
                if acting is not None and acting == 1.0:
                    hold.last_acting = now
                    hold.cleared_at = None
                elif (acting is not None and acting == 0.0
                        and hold.last_acting is not None and hold.cleared_at is None):
                    hold.cleared_at = now

        # Ends. A good probe ends the ServiceDown and Slow/Customer watch-start hold-offs - a
        # healthy service is not held (L2). A hold-off armed on this very tick by a start or a
        # release ends on a later tick only (map 1.4: "after it armed"): the probe may have
        # answered from the process the start replaced. Watch-start has no such race.
        good_probe = (up == 1.0) if self.has_health else (running == 1.0)
        if good_probe:
            for hold in self._holds:
                if (hold.kind in (_SD, _SLOW_WATCH) and hold.end is None
                        and (hold.armed_at < now or hold.same_tick_probe_ends)):
                    hold.end = now
        if asleep is not None and asleep == 0.0:
            for hold in self._holds:
                if hold.kind == _ASLEEP and hold.end is None:
                    hold.end = now
        if asleep_on and not any(h.kind == _ASLEEP and self._is_active(h, now)
                                 for h in self._holds):
            self._arm(_ASLEEP, now)

        # The tracker's count (map 1.5). The arm limit does not gate it: every crash start
        # counts, whether or not its hold-off arms.
        if (start_new and not job_covered and not rollout_live and not release_start
                and self._prev_down):
            self._starts.append(change)  # the start's timestamp is the last_change_at value

        # Bookkeeping for the next tick.
        self._prev_down = (up == 0.0) if self.has_health else (running == 0.0)
        if change is not None:
            self._prev_change = change
        if release is not None:
            self._prev_release = release
        if rollout is not None:
            self._prev_rollout = rollout
        self._starts = [s for s in self._starts if s > now - COUNT_WINDOW_S - STARTS_GRACE_S]
        self._holds = [h for h in self._holds if h.end is None or h.end >= now - PRUNE_S]

    def _restart(self, now: float) -> None:
        """The clock stepped back more than one poll: restart as the rings restart their series.
        No hold-off, start or arm limit of the old era survives, and Clockbot's start is now, so
        the B window never starts in the future. Watch-start arms again at this tick. The last
        `last_change_at` and `release_at` stay: they are the platform's, not times of ours."""
        self._holds = []
        self._starts = []
        self._last_unexplained = None
        self._chain_start = None
        self._chain_cap = None
        self._watch_started = False
        self._started_at = now
        self._last_now = now

    # -- the questions ------------------------------------------------------------
    def blocks(self, rule: str, now: float) -> bool:
        """Is a hold-off blocking that rule's line for this service at `now`? (map 1.4)"""
        if rule == "ServiceDown":
            kinds, with_asleep = _SD_FAMILY, True
        elif rule in ("SlowResponses", "CustomerCheckFailing"):
            kinds, with_asleep = _SLOW_FAMILY, True
        else:
            return False  # no hold-off exists for any other rule
        for hold in self._holds:
            if hold.kind in kinds or (with_asleep and hold.kind == _ASLEEP):
                if self._is_active(hold, now):
                    return True
        return False

    def window_start(self, rule: str) -> float:
        """The later of the end of the latest hold-off of the rule's family and Clockbot's
        start. While a hold-off is active its scheduled end stands in for its end (`start_s`
        after it armed, or the release candidate, cut at its chain's cap); only asleep, which has
        none, stands in with its armed time."""
        if rule == "ServiceDown":
            kinds = _SD_FAMILY + (_ASLEEP,)
        elif rule in ("SlowResponses", "CustomerCheckFailing"):
            kinds = _SLOW_FAMILY + (_ASLEEP,)
        else:
            kinds = ()  # no hold-off exists for any other rule: Clockbot's start
        latest = 0.0 if self._started_at is None else self._started_at  # None: never observed
        for hold in self._holds:
            if hold.kind in kinds:
                end = hold.end if hold.end is not None else self._end_candidate(hold)
                if end is None:  # open-ended (asleep) and not ended yet: the armed time
                    end = hold.armed_at
                latest = max(latest, end)
        return latest

    def starts_10m(self, now: float) -> int:
        """The tracker's own count of starts in the 600 s before `now` (contract z15)."""
        return sum(1 for s in self._starts if now - COUNT_WINDOW_S < s <= now)

    # -- internals ----------------------------------------------------------------
    def _arm(self, kind: str, now: float, same_tick_probe_ends: bool = False,
             from_release: bool = False, cap: float | None = None) -> None:
        self._holds.append(_Hold(kind=kind, armed_at=now, from_release=from_release, cap=cap,
                                 same_tick_probe_ends=same_tick_probe_ends))

    def _end_candidate(self, hold: _Hold) -> float | None:
        """When this hold-off ends, as far as is known now: its own end, cut at the end of its
        release chain. None: no end known (asleep)."""
        candidate = self._natural_candidate(hold)
        if candidate is not None and hold.cap is not None:
            candidate = min(candidate, hold.cap)
        return candidate

    def _natural_candidate(self, hold: _Hold) -> float | None:
        """When this hold-off ends on its own terms, the chain cap aside."""
        if hold.kind == _ASLEEP:
            return None  # no cap
        if hold.kind == _SLOW_RELEASE:
            cap = hold.armed_at + self.release_holdoff_max_s
            if hold.last_acting is not None and hold.cleared_at is None:
                return cap  # acting has run and has not read 0 yet: the cap is the only end
            cleared = hold.cleared_at if hold.cleared_at is not None else hold.armed_at
            return min(cleared + self.start_s, cap)
        return hold.armed_at + self.start_s  # _SD, _SLOW_START, _SLOW_WATCH

    def _is_active(self, hold: _Hold, now: float) -> bool:
        if hold.end is not None:
            return now < hold.end
        candidate = self._end_candidate(hold)
        return candidate is None or now < candidate

    def _job_covers(self, jobs, change_at: float | None, now: float) -> bool:
        """Does a Clockbot job on this service cover the start (map 1.5: job start <= the new
        value <= job end + 10 s; a running job covers up to now + 10 s). Two margins: the
        platforms report whole seconds, so a start may read up to 1 s before the job began; and a
        job with no recorded end covers no more than 600 s after its start."""
        if jobs is None or change_at is None:
            return False
        for job in jobs.for_service(self.service, now):
            if job.ended_at is not None:
                ended = job.ended_at
            else:
                ended = min(now, job.started_at + JOB_OPEN_CAP_S)
            if job.started_at - JOB_HEAD_S <= change_at <= ended + JOB_TAIL_S:
                return True
        return False
