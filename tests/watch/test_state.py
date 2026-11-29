"""Target state (map v2 sections 4.3-4.5): one episode per rule target, the transitions once
each, restore, the forward after a restart (M3), and reload (M4).

`triggers`, `track` and the intake are other packets, so this file stands on duck-typed fakes
that follow `build/returns/p5-3.md` (the target and ctx attributes) and map 4.7 (the service
track). Where a verdict is needed from real samples, the product's own `Rings.held` makes it.
"""
from __future__ import annotations

import hashlib
import json
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from clockbot.alerts.record import make_id
from clockbot.readings import MET, NOT_MET, Rings, ok
from clockbot.watch import state
from clockbot.watch.state import Tracker

NC = "not_checked"
ROOT = Path(__file__).resolve().parents[2]


# ---- fakes -----------------------------------------------------------------------------------

@dataclass(frozen=True)
class FakeTarget:
    rule: str
    target: str
    service: str | None
    settings: dict = field(default_factory=dict)
    health: bool = True
    lines: tuple = ()
    severity: str = "critical"

    @property
    def fingerprint(self) -> str:
        return f"builtin/{self.rule}/{self.target}"


def down(for_s=20, svc="web") -> FakeTarget:
    return FakeTarget("ServiceDown", svc, svc, {"for_s": for_s})


def memory(above=0.9, for_s=120) -> FakeTarget:
    return FakeTarget("MemoryHigh", "web", "web", {"above": above, "for_s": for_s}, severity="warning")


def crash() -> FakeTarget:
    return FakeTarget("CrashLooping", "web", "web", {"starts": 3})


def blind() -> FakeTarget:
    return FakeTarget("WatcherBlind", "app", None, {})


def disk() -> FakeTarget:
    return FakeTarget("DiskFilling", "disk:/var/log/notes", None, {"above": 0.9, "for_s": 60},
                      severity="warning")


class FakeTrack:
    """The service track of map 4.7: `blocks`, `window_start`, `starts_10m`."""

    def __init__(self):
        self.blocked: set[str] = set()
        self.windows: dict[str, float | None] = {}
        self.starts = 0
        self.asked: list[tuple] = []
        self.starts_asked_at = None

    def blocks(self, rule, now):
        self.asked.append((rule, now))
        return rule in self.blocked

    def window_start(self, rule):
        return self.windows.get(rule)

    def starts_10m(self, t):
        self.starts_asked_at = t
        return self.starts


def tracker(*targets, track=None, **kw) -> Tracker:
    tr = Tracker("builtin", {"web": track or FakeTrack()}, **kw)
    tr.reload(list(targets))
    return tr


def alert_line(alert, status=None, kind="alert", **extra) -> dict:
    """What the intake writes for one change (map 4.2)."""
    return {"kind": kind, "source": alert.source, "key": alert.key, "id": alert.id,
            "name": alert.name, "status": status or alert.status,
            "fingerprint": alert.fingerprint, "service": alert.service,
            "starts_at": alert.starts_at, "ends_at": alert.ends_at, **extra}


def fired(tr, tg, now=100.0):
    """Drive one target to firing at `now` and return the firing alert."""
    out = tr.step(tg, MET, NOT_MET, now)
    assert out.change is not None and out.change.status == "firing"
    return out.change


# ---- transitions, once each (4.3) ------------------------------------------------------------

def test_idle_to_firing_sends_one_firing_record_with_the_contract_shape():
    tg = down(for_s=20)
    tr = tracker(tg)
    out = tr.step(tg, MET, NOT_MET, 100.0)
    a = out.change
    assert a.status == "firing"
    assert a.source == "builtin" and a.name == "ServiceDown"
    assert a.fingerprint == "builtin/ServiceDown/web" and a.key == "builtin:builtin/ServiceDown/web"
    assert a.starts_at == 80.0  # tick minus the fire hold (for_s 20)
    assert a.id == make_id("builtin", "builtin/ServiceDown/web", 80.0)
    assert a.ends_at is None and a.severity == "critical" and a.service == "web"
    assert a.labels == {"alertname": "ServiceDown", "rule": "ServiceDown", "target": "web",
                        "severity": "critical", "service": "web"}
    assert "ServiceDown" in a.annotations["summary"] and "web" in a.annotations["summary"]
    assert out.reassert is None and out.reforward is None


def test_a_record_with_no_service_has_no_service_label():
    tg = disk()
    tr = Tracker("builtin", {})
    tr.reload([tg])
    a = tr.step(tg, MET, NOT_MET, 100.0).change
    assert a.service is None and "service" not in a.labels
    assert a.labels["target"] == "disk:/var/log/notes" and a.labels["severity"] == "warning"


def test_a_re_assert_is_not_a_change():
    """Known-bad: a re-assert returns a change (the intake would log and forward it twice)."""
    tg = down()
    tr = tracker(tg)
    first = fired(tr, tg, 100.0)
    for t in (110.0, 120.0, 130.0):
        out = tr.step(tg, MET, NOT_MET, t)
        assert out.change is None
        assert out.reassert == first  # same id, same starts_at: the book counts no change
        assert out.reforward is None


def test_clear_sends_one_resolved_with_the_same_id_and_the_tick_as_ends_at():
    tg = down()
    tr = tracker(tg)
    first = fired(tr, tg, 100.0)
    out = tr.step(tg, NOT_MET, MET, 200.0)
    r = out.change
    assert r.status == "resolved" and r.id == first.id and r.starts_at == first.starts_at
    assert r.ends_at == 200.0 and r.key == first.key
    assert out.reassert is None
    # resolved once: nothing more however long the clear test stays MET
    for t in (210.0, 220.0):
        out = tr.step(tg, NOT_MET, MET, t)
        assert out.change is None and out.reassert is None and out.reforward is None
    assert tr.firing() == []


def test_idle_with_nothing_met_does_nothing():
    tg = down()
    tr = tracker(tg)
    for k, (fire, clear) in enumerate(((NOT_MET, NOT_MET), (NC, NC), (NOT_MET, MET), (NC, MET))):
        out = tr.step(tg, fire, clear, 100.0 + 10 * k)
        assert (out.change, out.reassert, out.reforward) == (None, None, None)
    assert tr.firing() == []


def test_firing_with_neither_test_met_does_nothing_and_stays_firing():
    tg = down()
    tr = tracker(tg)
    fired(tr, tg, 100.0)
    for k, (fire, clear) in enumerate(((NOT_MET, NOT_MET), (NC, NC), (NC, NOT_MET), (NOT_MET, NC))):
        out = tr.step(tg, fire, clear, 110.0 + 10 * k)
        assert (out.change, out.reassert, out.reforward) == (None, None, None)
    assert len(tr.firing()) == 1


def test_not_checked_never_fires_or_clears():
    tg = down()
    tr = tracker(tg)
    assert tr.step(tg, NC, NC, 100.0).change is None
    fired(tr, tg, 110.0)
    assert tr.step(tg, NC, NC, 120.0).change is None
    assert len(tr.firing()) == 1


def test_a_refire_gets_a_new_starts_at_and_a_new_id():
    tg = down()
    tr = tracker(tg)
    first = fired(tr, tg, 100.0)
    assert tr.step(tg, NOT_MET, MET, 200.0).change.status == "resolved"
    again = fired(tr, tg, 300.0)
    assert again.starts_at == 280.0 and again.starts_at != first.starts_at
    assert again.id != first.id and again.id == make_id("builtin", "builtin/ServiceDown/web", 280.0)
    assert again.key == first.key  # one book record per target, a new episode inside it


def test_both_tests_met_stays_firing_and_re_asserts():
    """Never a resolve on contradictory evidence: a fire MET wins over a clear MET."""
    tg = down()
    tr = tracker(tg)
    first = fired(tr, tg, 100.0)
    out = tr.step(tg, MET, MET, 110.0)
    assert out.change is None and out.reassert == first


def test_the_fire_hold_comes_from_for_s_a_fixed_number_or_the_callers_override():
    mem = memory(for_s=300)
    tr = Tracker("builtin", {"web": FakeTrack()})
    tr.reload([down(for_s=45), crash(), blind(), mem])
    assert tr.step(down(for_s=45), MET, NOT_MET, 1000.0).change.starts_at == 955.0
    assert tr.step(crash(), MET, NOT_MET, 1000.0).change.starts_at == 1000.0  # no for_s: instant
    assert tr.step(blind(), MET, NOT_MET, 1000.0).change.starts_at == 980.0  # fixed 20 s hold
    assert tr.step(mem, MET, NOT_MET, 1000.0, hold_s=7.0).change.starts_at == 993.0


def test_fixed_numbers_in_state_are_the_tables():
    path = ROOT / "evals" / "p5-defaults.json"
    raw = path.read_bytes() if path.exists() else subprocess.run(
        ["git", "show", "8fc206a:evals/p5-defaults.json"], cwd=ROOT, check=True,
        capture_output=True).stdout
    table = json.loads(raw)
    digest = hashlib.sha256(json.dumps({"rules": table["rules"], "service_keys": table["service_keys"]},
                                       sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    assert digest == table["sha256"]
    assert state.WATCHER_BLIND_FIRE_HOLD_S == table["rules"]["WatcherBlind"]["fixed"]["fire_hold_s"]
    assert state.RESOLVE_AFTER_S == 900.0  # z16: every kind but alertmanager and grafana


def test_a_verdict_that_is_not_one_of_the_three_is_refused_by_name():
    tg = down()
    tr = tracker(tg)
    for bad in (True, None, "met", 1):
        with pytest.raises(ValueError, match="fire.*MET.*NOT_MET.*not_checked"):
            tr.step(tg, bad, NOT_MET, 100.0)
        with pytest.raises(ValueError, match="clear.*MET.*NOT_MET.*not_checked"):
            tr.step(tg, NOT_MET, bad, 100.0)


def test_a_target_the_tracker_was_not_given_is_refused_by_name():
    tr = tracker(down())
    with pytest.raises(ValueError, match="builtin/CrashLooping/web.*reload"):
        tr.step(crash(), MET, NOT_MET, 100.0)


# ---- hold-offs (applied here, never in fire) -------------------------------------------------

def test_a_hold_off_stops_a_fire_but_never_a_re_assert_or_a_clear():
    tg = down()
    track = FakeTrack()
    tr = tracker(tg, track=track)
    track.blocked = {"ServiceDown"}
    out = tr.step(tg, MET, NOT_MET, 100.0)
    assert out.change is None and tr.firing() == []
    assert track.asked == [("ServiceDown", 100.0)]
    track.blocked = set()
    first = fired(tr, tg, 110.0)  # the hold-off ended: the same fire test now fires
    track.blocked = {"ServiceDown"}
    out = tr.step(tg, MET, NOT_MET, 120.0)
    assert out.change is None and out.reassert == first
    out = tr.step(tg, NOT_MET, MET, 130.0)
    assert out.change.status == "resolved"


def test_the_callers_extra_block_holds_a_service_less_target_off():
    tg = blind()
    tr = Tracker("builtin", {})
    tr.reload([tg])
    assert tr.step(tg, MET, NOT_MET, 100.0, blocked=True).change is None
    assert tr.step(tg, MET, NOT_MET, 110.0).change.status == "firing"


def test_a_service_target_with_no_service_track_is_refused_by_name():
    tg = FakeTarget("ServiceDown", "api", "api", {"for_s": 20})
    tr = Tracker("builtin", {})
    tr.reload([tg])
    with pytest.raises(ValueError, match="'api'.*track"):
        tr.step(tg, MET, NOT_MET, 100.0)


def test_a_target_with_no_service_asks_no_track():
    tg = disk()
    tr = Tracker("builtin", {})
    tr.reload([tg])
    assert tr.step(tg, MET, NOT_MET, 100.0).change.status == "firing"


# ---- silent expiry (4.3) ---------------------------------------------------------------------

def test_a_firing_target_nothing_re_asserted_goes_idle_silently_after_resolve_after_s():
    tg = down()
    tr = tracker(tg)
    first = fired(tr, tg, 100.0)
    out = tr.step(tg, NC, NC, 100.0 + 900.0)  # exactly the deadline: still firing (the book's `>`)
    assert (out.change, out.reassert) == (None, None) and len(tr.firing()) == 1
    out = tr.step(tg, NC, NC, 100.0 + 900.5)
    assert (out.change, out.reassert, out.reforward) == (None, None, None)  # silent
    assert tr.firing() == []
    again = fired(tr, tg, 1100.0)  # a later fire is a new episode
    assert again.id != first.id and again.starts_at == 1080.0


def test_a_re_assert_restarts_the_expiry_clock():
    tg = down()
    tr = tracker(tg)
    fired(tr, tg, 100.0)
    tr.step(tg, MET, NOT_MET, 900.0)
    out = tr.step(tg, NC, NC, 900.0 + 800.0)
    assert len(tr.firing()) == 1 and out.change is None


def test_a_fire_met_after_the_deadline_is_a_new_episode_not_a_revival():
    """The book expired the old record; a re-assert of it would read as a change with an old id."""
    tg = down()
    tr = tracker(tg)
    first = fired(tr, tg, 100.0)
    out = tr.step(tg, MET, NOT_MET, 1100.0)
    assert out.reassert is None
    assert out.change.status == "firing" and out.change.id != first.id


def test_set_resolve_after_s_moves_the_expiry_of_an_open_alert_in_place():
    tg = down()
    tr = tracker(tg)  # 900 s
    first = fired(tr, tg, 100.0)
    tr.set_resolve_after_s(1800.0)
    out = tr.step(tg, NC, NC, 100.0 + 1000.0)  # 900 would have ended it at 1000.5; 1800 has not
    assert (out.change, out.reassert) == (None, None) and tr.firing() == [first]
    tr.step(tg, NC, NC, 100.0 + 1800.0)
    assert len(tr.firing()) == 1  # exactly the deadline: still firing (the book's `>`)
    tr.step(tg, NC, NC, 100.0 + 1800.5)
    assert tr.firing() == []


def test_set_resolve_after_s_can_shorten_the_expiry_too():
    tg = down()
    tr = tracker(tg)
    fired(tr, tg, 100.0)
    tr.set_resolve_after_s(60.0)
    tr.step(tg, NC, NC, 160.0)
    assert len(tr.firing()) == 1
    tr.step(tg, NC, NC, 161.0)
    assert tr.firing() == []


def test_resolve_after_is_the_callers_number():
    tg = down()
    tr = tracker(tg, resolve_after_s=60.0)
    fired(tr, tg, 100.0)
    tr.step(tg, NC, NC, 160.0)
    assert len(tr.firing()) == 1
    tr.step(tg, NC, NC, 161.0)
    assert tr.firing() == []


# ---- restore (4.4) ---------------------------------------------------------------------------

def test_restore_puts_back_the_firing_builtin_keys_from_the_log():
    tg, dk = down(), disk()
    src = Tracker("builtin", {"web": FakeTrack()})
    src.reload([tg, dk])
    a = fired(src, tg, 100.0)
    b = fired(src, dk, 100.0)
    tr = tracker(tg, dk)
    got = tr.restore([alert_line(a), alert_line(b)], 5000.0)
    assert sorted(x.id for x in got.alerts) == sorted([a.id, b.id])
    assert got.withdrawn == []
    assert {x.key: x for x in got.alerts}[a.key] == a  # the same record: id, starts_at, labels
    assert sorted(x.id for x in tr.firing()) == sorted([a.id, b.id])


def test_the_latest_line_for_a_key_decides():
    tg, dk, cr = down(), disk(), crash()
    src = Tracker("builtin", {"web": FakeTrack()})
    src.reload([tg, dk, cr])
    a, b, c = fired(src, tg), fired(src, dk), fired(src, cr)
    resolved = src.step(tg, NOT_MET, MET, 200.0).change
    entries = [alert_line(a), alert_line(b), alert_line(c), alert_line(resolved),
               alert_line(b, kind="alert_withdrawn", why="rule_off"),
               alert_line(a), alert_line(resolved)]

    def fresh():
        t = Tracker("builtin", {"web": FakeTrack()})
        t.reload([tg, dk, cr])
        return t

    got = fresh().restore(entries, 5000.0)
    assert [x.id for x in got.alerts] == [c.id]  # a resolved last, b withdrawn, c still firing
    expired = fresh().restore(entries + [alert_line(c, kind="alert_expired")], 5000.0)
    assert expired.alerts == []


def test_a_withdrawn_or_expired_line_may_carry_only_the_key():
    tg = down()
    a = fired(tracker(tg), tg)
    for kind in ("alert_withdrawn", "alert_expired"):
        entries = [alert_line(a), {"kind": kind, "key": a.key, "why": "x"}]
        assert tracker(tg).restore(entries, 5000.0).alerts == []


def test_other_sources_and_other_kinds_of_line_are_not_restored():
    tg = down()
    a = fired(tracker(tg), tg)
    hook = alert_line(a, source="alertmanager", key="alertmanager:abc", fingerprint="abc")
    noise = [{"kind": "job_started", "op": "restart"}, alert_line(a, kind="alert_restored"),
             alert_line(a, kind="alert_reforwarded"), hook]
    got = tracker(tg).restore([alert_line(a)] + noise, 5000.0)
    assert [x.id for x in got.alerts] == [a.id]
    assert got.withdrawn == []  # a webhook sender's line is nobody's to withdraw either
    alone = tracker(tg).restore(noise, 5000.0)  # restored/reforwarded lines say nothing
    assert alone.alerts == [] and alone.withdrawn == []


def test_a_restored_alert_whose_target_is_gone_is_withdrawn_never_restored():
    tg, dk = down(), disk()
    src = Tracker("builtin", {"web": FakeTrack()})
    src.reload([tg, dk])
    a, b = fired(src, tg), fired(src, dk)
    tr = tracker(tg)  # the file no longer has the disk
    got = tr.restore([alert_line(a), alert_line(b)], 5000.0)
    assert [x.id for x in got.alerts] == [a.id]
    assert got.withdrawn == [(b.key, "target_gone")]
    assert [x.id for x in tr.firing()] == [a.id]


def test_a_builtin_alert_line_missing_a_field_is_refused_by_name():
    tg = down()
    a = fired(tracker(tg), tg)
    line = alert_line(a)
    del line["starts_at"]
    with pytest.raises(ValueError, match="starts_at"):
        tracker(tg).restore([line], 5000.0)


def test_restore_then_empty_rings_never_sends_resolved():
    """Known-bad: restore followed by empty rings sends resolved (a not_checked clear read as MET)."""
    tg = down()
    a = fired(tracker(tg), tg)
    tr = tracker(tg)
    tr.restore([alert_line(a)], 5000.0)
    rings = Rings()
    for k in range(1, 8):  # the rings start empty after a restart: every verdict is unproven
        now = 5000.0 + 10 * k
        fire = rings.held("web.up", "==", 0, 20, now)
        clear = rings.held("web.up", "==", 1, 60, now)
        assert (fire, clear) == (NC, NC)
        out = tr.step(tg, fire, clear, now)
        assert (out.change, out.reassert, out.reforward) == (None, None, None)
    assert [x.id for x in tr.firing()] == [a.id]


def test_restore_does_not_start_the_not_met_run_or_forward():
    tg = memory()
    a = fired(tracker(tg), tg)
    tr = tracker(tg)
    got = tr.restore([alert_line(a)], 5000.0)
    assert got.alerts == [a]
    assert tr.context(tg, 5010.0).not_met_since("MemoryHigh", "web") is None
    assert not hasattr(got, "reforward")


# ---- M3: one forward at the first fresh MET --------------------------------------------------

def restored(tg, **kw):
    a = fired(tracker(tg), tg, 100.0)
    tr = tracker(tg, **kw)
    tr.restore([alert_line(a)], 5000.0)
    return tr, a


def test_a_restored_alert_is_forwarded_once_at_its_first_met_fire_test():
    """Known-bads: forwarded on restore (a forward before any fresh MET); never forwarded while
    still down (no forward at the first MET)."""
    tg = down()
    tr, a = restored(tg)
    for t in (5010.0, 5020.0):  # not MET yet: no forward
        out = tr.step(tg, NC, NC, t)
        assert (out.change, out.reassert, out.reforward) == (None, None, None)
    out = tr.step(tg, NOT_MET, NOT_MET, 5030.0)
    assert out.reforward is None
    out = tr.step(tg, MET, NOT_MET, 5040.0)
    assert out.reforward == a and out.reassert == a and out.change is None
    for t in (5050.0, 5060.0):  # once only
        out = tr.step(tg, MET, NOT_MET, t)
        assert out.reforward is None and out.reassert == a


def test_a_hold_off_does_not_stop_the_forward():
    tg = down()
    track = FakeTrack()
    track.blocked = {"ServiceDown"}
    tr, a = restored(tg, track=track)
    assert tr.step(tg, MET, NOT_MET, 5010.0).reforward == a


def test_a_restored_alert_that_clears_first_resolves_and_forwards_nothing():
    tg = down()
    tr, a = restored(tg)
    out = tr.step(tg, NOT_MET, MET, 5010.0)
    assert out.change.status == "resolved" and out.change.id == a.id and out.reforward is None
    assert tr.step(tg, MET, NOT_MET, 5020.0).reforward is None  # a new episode, not a restored one


def test_the_forward_after_a_restart_runs_on_real_ring_samples():
    tg = down(for_s=20)
    tr, a = restored(tg)
    rings = Rings()
    sent = []
    for k in range(0, 12):
        now = 5000.0 + 10 * k
        rings.append(ok("web.up", 0, "probe", now))
        fire = rings.held("web.up", "==", 0, 20, now)
        clear = rings.held("web.up", "==", 1, 60, now)
        out = tr.step(tg, fire, clear, now)
        if out.reforward:
            sent.append(now)
        assert out.change is None
    assert sent == [5020.0]  # the first tick whose 20 s window is covered by fresh samples


# ---- reload (4.5, M4) ------------------------------------------------------------------------

def test_reload_withdraws_a_firing_target_whose_rule_is_off_and_sends_no_resolve():
    """Known-bad: reload sends resolved."""
    tg, other = down(), crash()
    tr = tracker(tg, other)
    a = fired(tr, tg)
    got = tr.reload([other], declared={tg.fingerprint})
    assert got.withdrawn == [(a.key, "rule_off")]
    assert not hasattr(got, "resolved") and not hasattr(got, "alerts")
    assert tr.firing() == []


def test_reload_says_target_gone_when_the_target_is_not_in_the_file_any_more():
    tg, other = down(), crash()
    tr = tracker(tg, other)
    a = fired(tr, tg)
    assert tr.reload([other]).withdrawn == [(a.key, "target_gone")]


def test_reload_drops_an_idle_target_without_a_withdrawal():
    tg, other = down(), crash()
    tr = tracker(tg, other)
    assert tr.reload([other]).withdrawn == []
    with pytest.raises(ValueError, match="reload"):
        tr.step(tg, MET, NOT_MET, 210.0)


def test_a_withdrawn_target_that_returns_starts_a_new_episode_it_never_re_asserts_the_old_one():
    """Known-bad: a withdrawn target keeps re-asserting (its state survives the reload)."""
    tg, other = down(), crash()
    tr = tracker(tg, other)
    old = fired(tr, tg, 100.0)
    tr.reload([other])
    tr.reload([tg, other])
    assert tr.firing() == []
    out = tr.step(tg, MET, NOT_MET, 310.0)
    assert out.reassert is None
    assert out.change.status == "firing" and out.change.id != old.id


def test_a_withdrawn_target_is_never_in_a_later_tick():
    tg, other = down(), crash()
    tr = tracker(tg, other)
    fired(tr, tg, 100.0)
    tr.reload([other])
    out = tr.step(other, NC, NC, 210.0)
    assert (out.change, out.reassert, out.reforward) == (None, None, None)
    assert tr.firing() == []
    with pytest.raises(ValueError, match="reload"):
        tr.step(tg, MET, NOT_MET, 220.0)  # cannot re-assert: the tracker no longer knows it


def test_a_target_whose_numbers_changed_keeps_its_state_and_is_judged_by_the_new_numbers():
    old, other = down(for_s=20), crash()
    tr = tracker(old, other)
    first = fired(tr, old, 100.0)
    new = down(for_s=90)
    got = tr.reload([new, other])
    assert got.withdrawn == []
    out = tr.step(new, MET, NOT_MET, 210.0)
    assert out.reassert == first  # still the same episode
    out = tr.step(new, NOT_MET, MET, 220.0)
    assert out.change.status == "resolved" and out.change.id == first.id
    assert tr.step(new, MET, NOT_MET, 1000.0).change.starts_at == 910.0  # new fire hold, 90


def test_a_reload_that_changes_nothing_keeps_everything():
    tg = down()
    tr = tracker(tg)
    first = fired(tr, tg, 100.0)
    assert tr.reload([tg]).withdrawn == []
    assert tr.step(tg, MET, NOT_MET, 210.0).reassert == first


def test_a_new_target_in_a_reload_starts_idle():
    tg, other = down(), crash()
    tr = tracker(tg)
    tr.reload([tg, other])
    assert tr.step(other, MET, NOT_MET, 210.0).change.status == "firing"


# ---- not_met_since: the tracker's own record (p5-common P5-3 item 2, P5-5b note 5) ----------

def run_not_met(tr, tg, start, n, poll=10.0):
    for k in range(n):
        tr.step(tg, NOT_MET, NOT_MET, start + poll * k)


def test_not_met_since_is_the_first_tick_of_the_unbroken_run_before_now():
    tg = memory()
    tr = tracker(tg)
    assert tr.context(tg, 100.0).not_met_since("MemoryHigh", "web") is None  # nothing recorded
    run_not_met(tr, tg, 100.0, 5)  # ticks 100..140
    assert tr.context(tg, 150.0).not_met_since("MemoryHigh", "web") == 100.0
    assert tr.context(tg, 100.0 + 70).not_met_since("MemoryHigh", "web") is None  # a skipped tick


def test_a_met_or_not_checked_tick_breaks_the_run_and_it_starts_again_at_the_next_tick():
    tg = memory()
    for breaker in (MET, NC):
        tr = tracker(tg)
        run_not_met(tr, tg, 100.0, 3)  # 100, 110, 120
        tr.step(tg, breaker, NOT_MET, 130.0)
        assert tr.context(tg, 140.0).not_met_since("MemoryHigh", "web") is None
        tr.step(tg, NOT_MET, NOT_MET, 140.0)
        assert tr.context(tg, 150.0).not_met_since("MemoryHigh", "web") == 140.0


def test_a_skipped_tick_breaks_the_run():
    tg = memory()
    tr = tracker(tg)
    run_not_met(tr, tg, 100.0, 3)  # 100, 110, 120
    tr.step(tg, NOT_MET, NOT_MET, 140.0)  # 130 never came
    assert tr.context(tg, 150.0).not_met_since("MemoryHigh", "web") == 140.0
    # and the gap is seen from the ctx too, before the late tick is recorded
    tr2 = tracker(tg)
    run_not_met(tr2, tg, 100.0, 3)
    assert tr2.context(tg, 140.0).not_met_since("MemoryHigh", "web") is None


def test_a_clock_that_does_not_advance_breaks_the_run():
    tg = memory()
    tr = tracker(tg)
    run_not_met(tr, tg, 100.0, 3)
    tr.step(tg, NOT_MET, NOT_MET, 90.0)
    assert tr.context(tg, 100.0).not_met_since("MemoryHigh", "web") == 90.0


def test_a_clockbot_restart_starts_the_run_empty_and_a_reload_of_other_numbers_breaks_it():
    tg = memory(above=0.9)
    tr = tracker(tg)
    run_not_met(tr, tg, 100.0, 4)
    assert tracker(tg).context(tg, 140.0).not_met_since("MemoryHigh", "web") is None  # new process
    same = tr.reload([tg])
    assert same.withdrawn == [] and tr.context(tg, 140.0).not_met_since("MemoryHigh", "web") == 100.0
    new = memory(above=0.93)
    tr.reload([new])
    assert tr.context(new, 140.0).not_met_since("MemoryHigh", "web") is None
    tr.step(new, NOT_MET, NOT_MET, 140.0)
    assert tr.context(new, 150.0).not_met_since("MemoryHigh", "web") == 140.0


def test_the_run_is_kept_per_target():
    a, b = memory(), FakeTarget("MemoryHigh", "worker", "worker", {"above": 0.9, "for_s": 120})
    tr = Tracker("builtin", {"web": FakeTrack(), "worker": FakeTrack()})
    tr.reload([a, b])
    tr.step(a, NOT_MET, NOT_MET, 100.0)
    tr.step(b, MET, NOT_MET, 100.0)
    tr.step(a, NOT_MET, NOT_MET, 110.0)
    tr.step(b, NOT_MET, NOT_MET, 110.0)
    assert tr.context(a, 120.0).not_met_since("MemoryHigh", "web") == 100.0
    assert tr.context(b, 120.0).not_met_since("MemoryHigh", "worker") == 110.0


def test_the_ctx_refuses_a_question_about_another_target():
    tg = memory()
    tr = tracker(tg)
    with pytest.raises(ValueError, match="MemoryHigh/web"):
        tr.context(tg, 100.0).not_met_since("MemoryHigh", "worker")
    with pytest.raises(ValueError, match="MemoryHigh/web"):
        tr.context(tg, 100.0).not_met_since("ServiceDown", "web")


def test_the_flat_clear_path_needs_600_s_of_unbroken_not_met_ticks():
    """A stand-in for MemoryHigh's flat clear (`now - since >= 600` with the fire test NOT_MET now)
    on the tracker's record: it resolves at tick 700, and a skipped tick pushes it back."""
    tg = memory()

    def resolves_at(skip):
        tr = tracker(tg)
        fired(tr, tg, 90.0)
        for k in range(0, 200):
            now = 100.0 + 10 * k
            if now == skip:
                continue
            since = tr.context(tg, now).not_met_since("MemoryHigh", "web")
            clear = MET if (since is not None and now - since >= 600.0) else NOT_MET
            out = tr.step(tg, NOT_MET, clear, now)
            if out.change is not None:
                return now
        return None

    assert resolves_at(None) == 700.0
    assert resolves_at(300.0) == 910.0  # the run restarts at 310: 310 + 600


def test_ctx_hands_window_start_and_starts_10m_to_the_services_track():
    tg = down()
    track = FakeTrack()
    track.windows = {"ServiceDown": 1234.0}
    track.starts = 2
    tr = tracker(tg, track=track)
    ctx = tr.context(tg, 1300.0)
    assert ctx.window_start("ServiceDown") == 1234.0
    assert ctx.window_start("SlowResponses") is None
    assert ctx.starts_10m(1290.0) == 2 and track.starts_asked_at == 1290.0


def test_ctx_window_start_answers_every_rule_name_it_is_asked_for():
    """P5-3b asks for "SlowResponses" (slow_b), the ServiceDown B test for "ServiceDown"."""
    track = FakeTrack()
    track.windows = {"ServiceDown": 1234.0, "SlowResponses": 1300.0}
    for tg in (down(), FakeTarget("SlowResponses", "web", "web", {"above_s": 2.0, "for_s": 60})):
        ctx = tracker(tg, track=track).context(tg, 1400.0)
        assert ctx.window_start("SlowResponses") == 1300.0  # whichever target's context asks
        assert ctx.window_start("ServiceDown") == 1234.0


def test_ctx_for_a_target_with_no_service_has_no_track_to_ask():
    tg = disk()
    tr = Tracker("builtin", {})
    tr.reload([tg])
    ctx = tr.context(tg, 100.0)
    with pytest.raises(ValueError, match="no service"):
        ctx.window_start("ServiceDown")
    with pytest.raises(ValueError, match="no service"):
        ctx.starts_10m(100.0)


def test_the_ctx_is_for_a_known_target():
    tr = tracker(down())
    with pytest.raises(ValueError, match="builtin/CrashLooping/web.*reload"):
        tr.context(crash(), 100.0)


# ---- reset -----------------------------------------------------------------------------------

def test_reset_forgets_every_episode_and_run_but_keeps_the_targets():
    tg = memory()
    tr = tracker(tg)
    fired(tr, tg, 100.0)
    tr.reset()
    assert tr.firing() == []
    assert tr.context(tg, 110.0).not_met_since("MemoryHigh", "web") is None
    assert tr.step(tg, MET, NOT_MET, 120.0).change.status == "firing"  # a new episode, no reload needed


# ---- round 2 ---------------------------------------------------------------------------------

# MED-1: after a silent end the tracker keeps the expired record and resolves it later.

def test_a_silently_ended_episode_resolves_once_with_its_old_id_when_the_clear_test_is_met_later():
    """Known-bad: the silent end forgets the record, so a later clear can never resolve it."""
    tg = down()
    tr = tracker(tg)
    first = fired(tr, tg, 100.0)
    out = tr.step(tg, NC, NC, 1100.0)  # 1000 s of nothing: the book expired it, the episode ends
    assert (out.change, out.reassert) == (None, None) and tr.firing() == []
    out = tr.step(tg, NOT_MET, MET, 1110.0)
    r = out.change
    assert r.status == "resolved" and r.id == first.id and r.starts_at == first.starts_at
    assert r.ends_at == 1110.0 and r.key == first.key
    for t in (1120.0, 1130.0):  # once only
        out = tr.step(tg, NOT_MET, MET, t)
        assert (out.change, out.reassert, out.reforward) == (None, None, None)


def test_a_restored_alert_that_cannot_gather_fresh_samples_in_time_still_resolves_later():
    """A restored MemoryHigh or DiskFillingSoon alert whose clear needs more than 900 s of fresh
    samples: it ends silently at restore + 900 s and the late clear resolves it with the old id."""
    tg = memory()
    tr, a = restored(tg)
    for k in range(1, 100):  # 990 s of unproven verdicts
        assert tr.step(tg, NC, NC, 5000.0 + 10 * k).change is None
    assert tr.firing() == []
    out = tr.step(tg, NOT_MET, MET, 6000.0)
    assert out.change.status == "resolved" and out.change.id == a.id and out.reforward is None


def test_a_memory_run_broken_by_a_skipped_tick_still_resolves_after_the_silent_end():
    """The flat clear (600 s unbroken NOT_MET) broken late by a skipped tick would end silently
    at 900 s; the late clear still resolves the old record."""
    tg = memory()
    tr = tracker(tg)
    a = fired(tr, tg, 90.0)
    got = None
    for k in range(0, 400):
        now = 100.0 + 10 * k
        if now == 500.0:
            continue  # a skipped tick, 410 s into the episode
        since = tr.context(tg, now).not_met_since("MemoryHigh", "web")
        clear = MET if (since is not None and now - since >= 600.0) else NOT_MET
        out = tr.step(tg, NOT_MET, clear, now)
        if out.change is not None:
            got = (now, out.change)
            break
    assert got is not None and got[1].status == "resolved" and got[1].id == a.id
    assert got[0] == 510.0 + 600.0


def test_a_new_fire_after_a_silent_end_is_a_new_episode_and_the_old_record_is_dropped():
    tg = down()
    tr = tracker(tg)
    first = fired(tr, tg, 100.0)
    tr.step(tg, NC, NC, 1100.0)
    again = fired(tr, tg, 1200.0)
    assert again.id != first.id
    assert tr.step(tg, NOT_MET, MET, 1300.0).change.id == again.id  # resolves the new one only
    assert tr.step(tg, NOT_MET, MET, 1310.0).change is None  # nothing left of the old one


def test_a_blocked_fire_after_a_silent_end_does_not_resolve_the_old_record():
    tg = down()
    track = FakeTrack()
    tr = tracker(tg, track=track)
    fired(tr, tg, 100.0)
    tr.step(tg, NC, NC, 1100.0)
    track.blocked = {"ServiceDown"}
    out = tr.step(tg, MET, MET, 1110.0)  # fire wins over clear, even held off
    assert (out.change, out.reassert, out.reforward) == (None, None, None)


def test_a_target_that_leaves_the_file_after_a_silent_end_leaves_no_resolve_behind():
    tg, other = down(), crash()
    tr = tracker(tg, other)
    fired(tr, tg, 100.0)
    tr.step(tg, NC, NC, 1100.0)
    assert tr.reload([other]).withdrawn == []  # the book already expired it: nothing to withdraw
    tr.reload([tg, other])
    assert tr.step(tg, NOT_MET, MET, 1200.0).change is None


# LOW-1: a new episode never reuses an old episode's id.

def test_a_refire_after_a_reload_that_lengthens_for_s_gets_a_new_id():
    """Known-bad: starts_at = tick - hold lands on the old starts_at (80) again."""
    old, other = down(for_s=20), crash()
    tr = tracker(old, other)
    first = fired(tr, old, 100.0)  # starts_at 80
    assert tr.step(old, NOT_MET, MET, 120.0).change.status == "resolved"
    new = down(for_s=70)
    tr.reload([new, other])
    again = tr.step(new, MET, NOT_MET, 150.0).change  # 150 - 70 = 80 again
    assert again.id != first.id and again.starts_at > first.starts_at
    assert again.starts_at >= 120.0  # never before the last episode ended


def test_a_refire_after_a_clock_step_back_gets_a_new_id():
    tg = down()
    tr = tracker(tg)
    first = fired(tr, tg, 1000.0)
    assert tr.step(tg, NOT_MET, MET, 1100.0).change.status == "resolved"
    again = tr.step(tg, MET, NOT_MET, 120.0).change  # the clock went back 980 s
    assert again.id != first.id


def test_a_fire_after_a_silent_end_and_a_clock_step_back_never_reuses_the_old_id():
    tg = down(for_s=20)
    tr = tracker(tg, resolve_after_s=60.0)
    first = fired(tr, tg, 100.0)
    tr.step(tg, NC, NC, 200.0)  # the silent end
    again = tr.step(tg, MET, NOT_MET, 100.0).change  # the clock stepped back to the old tick
    assert again.id != first.id and again.starts_at > first.starts_at


def test_a_restored_alert_that_resolves_then_refires_gets_a_new_id():
    tg = down()
    tr, a = restored(tg)
    assert tr.step(tg, NOT_MET, MET, 5010.0).change.id == a.id
    again = tr.step(tg, MET, NOT_MET, 5020.0).change
    assert again.id != a.id and again.starts_at > a.starts_at


# LOW-2: not_met_since never returns a time later than now.

def test_not_met_since_is_never_later_than_now_after_a_clock_step_back():
    """Known-bad: the ctx at 500 answers 1000."""
    tg = memory()
    tr = tracker(tg)
    run_not_met(tr, tg, 1000.0, 5)  # 1000..1040
    assert tr.context(tg, 500.0).not_met_since("MemoryHigh", "web") is None
    assert tr.context(tg, 1040.0).not_met_since("MemoryHigh", "web") is None  # the same tick
    since = tr.context(tg, 1050.0).not_met_since("MemoryHigh", "web")
    assert since is not None and since <= 1050.0


# LOW-3: step twice at the same now.

def test_a_second_step_at_the_same_now_breaks_the_run():
    """Known-bad: equal time keeps the run (`0 <=`)."""
    tg = memory()
    tr = tracker(tg)
    run_not_met(tr, tg, 100.0, 3)  # 100, 110, 120
    tr.step(tg, NOT_MET, NOT_MET, 120.0)
    assert tr.context(tg, 130.0).not_met_since("MemoryHigh", "web") == 120.0


def test_a_second_step_at_the_same_now_is_no_second_change():
    tg = down()
    tr = tracker(tg)
    first = fired(tr, tg, 100.0)
    out = tr.step(tg, MET, NOT_MET, 100.0)
    assert out.change is None and out.reassert == first
    assert tr.step(tg, NOT_MET, MET, 110.0).change.status == "resolved"
    assert tr.step(tg, NOT_MET, MET, 110.0).change is None


# LOW-6: a missing for_s reads the table default.

def test_a_missing_for_s_reads_the_table_default_not_zero():
    """Known-bad: a missing for_s falls back to 0."""
    path = ROOT / "evals" / "p5-defaults.json"
    raw = path.read_bytes() if path.exists() else subprocess.run(
        ["git", "show", "8fc206a:evals/p5-defaults.json"], cwd=ROOT, check=True,
        capture_output=True).stdout
    rules = json.loads(raw)["rules"]
    for rule, entry in rules.items():
        want = entry["settings"].get("for_s", {}).get("default")
        if want is None:
            want = entry["fixed"].get("fire_hold_s", 0)
        tg = FakeTarget(rule, "app", None, {})
        tr = Tracker("builtin", {})
        tr.reload([tg])
        assert tr.step(tg, MET, NOT_MET, 10000.0).change.starts_at == 10000.0 - want, rule
    assert state.FOR_S_DEFAULTS == {r: e["settings"]["for_s"]["default"] for r, e in rules.items()
                                    if "for_s" in e["settings"]}


# ---- round 3 ---------------------------------------------------------------------------------

# LOW-8: a new episode never starts in the future, whatever the clock did.

def test_a_refire_after_a_clock_step_back_does_not_start_in_the_future():
    """Known-bad: the floor at the last end puts starts_at 980 s past now."""
    tg = down()
    tr = tracker(tg)
    first = fired(tr, tg, 1000.0)  # starts_at 980
    assert tr.step(tg, NOT_MET, MET, 1100.0).change.status == "resolved"
    again = tr.step(tg, MET, NOT_MET, 120.0).change  # the clock went back 980 s
    assert again.starts_at <= 120.0
    assert again.id != first.id


def test_an_id_nudge_never_pushes_a_start_past_now():
    """Known-bad: the nudge is always upward, so a start equal to the old one and to `now`
    (a rule with no hold) lands after `now`."""
    tg = crash()
    tr = tracker(tg, resolve_after_s=60.0)
    first = fired(tr, tg, 100.0)  # no hold: starts_at 100
    assert tr.step(tg, NC, NC, 200.0).change is None  # the silent end
    again = tr.step(tg, MET, NOT_MET, 100.0).change  # the clock is back at the old tick
    assert again.starts_at <= 100.0 and again.id != first.id


# Round 4 (L158): on a forward clock an old episode's id never comes back.

def test_fire_silent_end_fire_silent_end_fire_never_repeats_an_id_on_a_forward_clock():
    """Known-bad: a silent end does not count as an end, so the new starts keep flooring at the
    same old end and the third fire gets the first one's id (@7220.000)."""
    tg = down(for_s=300)
    tr = tracker(tg, resolve_after_s=60.0)
    ids = [fired(tr, tg, 7000.0).id]
    tr.step(tg, MET, NOT_MET, 7190.0)
    assert tr.step(tg, NOT_MET, MET, 7220.0).change.status == "resolved"  # last end: 7220
    ids.append(fired(tr, tg, 7330.0).id)  # starts_at 7220.000 (floored at the end)
    assert tr.step(tg, NC, NC, 7391.0).change is None  # a silent end
    ids.append(fired(tr, tg, 7392.0).id)  # 7220.001 (the nudge)
    assert tr.step(tg, NC, NC, 7453.0).change is None  # a silent end
    third = fired(tr, tg, 7454.0)
    ids.append(third.id)
    assert len(set(ids)) == 4, ids
    assert third.starts_at >= 7391.0  # after the last silent end, not floored at 7220 again


def test_a_fixed_random_forward_clock_run_never_repeats_an_id():
    """Seed 54, for_s 300, resolve_after_s 60: fires, silent ends and resolves in a random order on
    a clock that only moves forward; every firing id is new."""
    import random
    rng = random.Random(54)
    tg = down(for_s=300)
    tr = tracker(tg, resolve_after_s=60.0)
    now, ids = 7000.0, []
    for _ in range(600):
        now += rng.choice((10.0, 10.0, 10.0, 30.0, 61.0, 70.0))
        fire, clear = rng.choice(((MET, NOT_MET), (NC, NC), (NOT_MET, MET), (NC, NC)))
        out = tr.step(tg, fire, clear, now)
        if out.change is not None and out.change.status == "firing":
            ids.append(out.change.id)
    assert len(ids) > 20  # the run really fires many episodes
    assert len(ids) == len(set(ids))


# LOW-9: the two plants that survived round 2.

def test_after_a_reset_a_clear_resolves_nothing_from_the_old_epoch():
    """Known-bad: reset() keeps the silently ended record, so a clear resolves it into the new epoch."""
    tg = down()
    tr = tracker(tg)
    fired(tr, tg, 100.0)
    assert tr.step(tg, NC, NC, 1100.0).change is None  # the silent end keeps the record
    tr.reset()
    out = tr.step(tg, NOT_MET, MET, 1110.0)
    assert (out.change, out.reassert, out.reforward) == (None, None, None)


def test_a_refire_after_a_restore_never_reuses_the_restored_id():
    """Known-bad: restore does not remember the restored start, so the id repeats."""
    tg = down()
    a = fired(tracker(tg), tg, 100.0)  # starts_at 80
    tr = tracker(tg, resolve_after_s=60.0)
    tr.restore([alert_line(a)], 5000.0)
    assert tr.step(tg, NC, NC, 5100.0).change is None  # the silent end
    again = tr.step(tg, MET, NOT_MET, 100.0).change  # the clock stepped back: 100 - 20 = 80 again
    assert again.id != a.id and again.starts_at <= 100.0
