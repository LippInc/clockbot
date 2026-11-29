"""The grader's RUNNING card never names the fault: the name appears once the run's verdict is out.

The public demo serves /card/card to every visitor, and a Surprise me run keeps its fault hidden until the run closes.
A running card that carried `template` named it about a second after the press (demo-relay review H1).
Known-bad first: `leaks` is fed a planted card that names the fault and must say so before any green is trusted.
"""
from __future__ import annotations

import json

from harness.card import running, waiting_for_eval

from .test_card import FIXED
from .test_card_service import RID, T0, Rig

FAULT = "disk-fill"


def leaks(card: dict, name: str = FAULT) -> bool:
    """True when the fault's name is anywhere in the card JSON the public can read."""
    return bool(name) and name in json.dumps(card)


def test_the_leak_check_itself_fails_a_planted_card():
    planted = {**running(run_id=RID, template="x", seed=None, injected_at=T0, now=T0 + 5, cap_s=300, hold_s=90,
                         closed=False, samples=0, incident_id=None), "template": FAULT}
    assert leaks(planted) is True
    assert leaks({"run_id": RID, "template": None, "word": "RUNNING"}) is False
    assert leaks({}, "") is False  # an empty name never reads as a pass of the check


def test_running_card_does_not_carry_the_fault_name():
    c = running(run_id=RID, template=FAULT, seed=None, injected_at=T0, now=T0 + 5, cap_s=300, hold_s=90,
                closed=False, samples=0, incident_id=None)
    assert not leaks(c), c
    assert c["template"] is None and c["word"] == "RUNNING"
    held = running(run_id=RID, template=FAULT, seed=None, injected_at=T0, now=T0 + 95, cap_s=300, hold_s=90,
                   closed=True, samples=3, incident_id="inc-20261129-100000-ab12")
    assert not leaks(held), held


def test_waiting_for_eval_card_does_not_carry_the_fault_name():
    c = waiting_for_eval(run_id=RID, template=FAULT, seed=11, injected_at=T0, incident_id=None)
    assert not leaks(c), c
    assert c["template"] is None and c["word"] == "RUNNING"


def test_the_card_service_serves_no_fault_name_while_the_check_runs_and_names_it_after(tmp_path, monkeypatch):
    rig = Rig(tmp_path, monkeypatch, defer=True)
    rig.at(T0 - 2).svc.step()
    rig.svc.probe_step()
    rig.chaos.press(template=FAULT, at=T0)
    rig.at(T0 + 1).svc.step()
    (c,) = rig.cards_now()
    assert c["word"] == "RUNNING" and not leaks(c), c
    assert not leaks(rig.svc.snapshot()), "nothing the card service serves names the fault while it runs"
    rig.deferred.pop()()  # the check ends: its verdict carries the fault
    (done,) = rig.cards_now()
    assert done["word"] != "RUNNING" and done["template"] == FAULT


def test_the_card_service_waiting_for_make_eval_serves_no_fault_name(tmp_path, monkeypatch):
    rig = Rig(tmp_path, monkeypatch)
    rig.at(T0 - 2).svc.step()
    rig.svc.probe_step()
    rig.chaos.press(template=FAULT, at=T0, seed=11)
    rig.at(T0 + 1).svc.step()
    (c,) = rig.at(T0 + 5).cards_now()
    assert c["word"] == "RUNNING" and "make eval" in c["line"]
    assert not leaks(c), c


def test_a_not_graded_card_of_the_run_still_in_flight_does_not_name_the_fault(tmp_path, monkeypatch):
    """N3: the VOID / NOT_CHECKED card is written at once, while the injected fault is still the active run and Clockbot
    is still working on it. The card service serves it nameless until the run is no longer the active one."""
    rig = Rig(tmp_path, monkeypatch, problems=["2 alerts are pending or firing"])
    rig.at(T0 - 2).svc.step()
    rig.svc.probe_step()
    rig.chaos.press(template=FAULT, at=T0)
    rig.at(T0 + 1).svc.step()
    (c,) = rig.cards_now()
    assert c["word"] == "UNKNOWN" and c["run_id"] == RID, c
    assert not leaks(c), c
    assert not leaks(rig.svc.snapshot()), "nothing served names the fault while its run is the active one"
    rig.chaos.active = None  # the run is over: the card names what it graded, as before
    rig.at(T0 + 100).svc.step()
    (done,) = rig.cards_now()
    assert done["template"] == FAULT, done


def test_the_verdict_route_of_a_not_graded_run_still_in_flight_does_not_name_the_fault(tmp_path, monkeypatch):
    """F1 (fix 2 review): GET /verdict/{run_id} returned the stored VOID record, `template` included, while the run was
    still the active one. Same rig as the card test above; the route's body must be nameless until the run ends."""
    from fastapi.testclient import TestClient

    from harness import card_service as cs

    rig = Rig(tmp_path, monkeypatch, problems=["2 alerts are pending or firing"])
    rig.at(T0 - 2).svc.step()
    rig.svc.probe_step()
    rig.chaos.press(template=FAULT, at=T0)
    rig.at(T0 + 1).svc.step()
    client = TestClient(cs.create_app(rig.svc))
    r = client.get(f"/verdict/{RID}")
    assert r.status_code == 200, r.text
    assert r.json()["verdict"].get("graded") is False, "the probe needs a not-graded record to mean anything"
    assert not leaks(r.json()), r.text
    rig.chaos.active = None  # the run is over: the verdict names what it graded, as before
    rig.at(T0 + 100).svc.step()
    done = client.get(f"/verdict/{RID}")
    assert done.status_code == 200 and FAULT in json.dumps(done.json()), done.text
