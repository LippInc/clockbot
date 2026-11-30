"""The kill drill's judge: a clean kill passes, and each broken promise planted into the facts fails."""
import copy

import pytest

from harness import kill_drill as kd

T = 1_800_000_100.0


def clean_switch_kill() -> dict:
    """A switch killed in its second probe: flip and confirm never ran, router unchanged."""
    return {
        "kill_http": 200,
        "kill": {"locked": True, "at": T,
                 "cancelled": {"job_id": "job-1", "op": "switch_back",
                               "cancelled_steps": ["probe_previous_2", "probe_previous_3", "flip", "confirm"]}},
        "oplog": [
            {"ts": T - 5, "kind": "job_started", "op": "switch_back", "job_id": "job-1"},
            {"ts": T - 3, "kind": "step_done", "op": "switch_back", "job_id": "job-1", "step": "probe_previous_1"},
            {"ts": T + 0.001, "kind": "kill", "by": "kill-drill"},
            {"ts": T + 0.01, "kind": "job_finished", "op": "switch_back", "job_id": "job-1", "status": "cancelled",
             "cancelled_steps": ["probe_previous_2", "probe_previous_3", "flip", "confirm"]},
            {"ts": T + 0.02, "kind": "kill_done", "by": "kill-drill"},
            {"ts": T + 2, "kind": "job_started", "op": "page", "job_id": "page-1", "incident_id": "inc-x"},
            {"ts": T + 2.01, "kind": "job_finished", "op": "page", "job_id": "page-1", "status": "done"},
        ],
        "router_before": "blue", "router_after": "blue", "locked_after": True,
        "agent": {"incident": "inc-x", "chain_ok": True, "chain_reason": "", "open_at_kill": True,
                  "killed_event": True, "outcomes": ["KILLED"]},
    }


def test_a_clean_kill_passes():
    assert kd.check_round(clean_switch_kill()) == []


def test_a_kill_with_no_job_running_passes():
    f = clean_switch_kill()
    f["kill"]["cancelled"] = None
    f["oplog"] = [e for e in f["oplog"] if e.get("job_id") != "job-1"]
    assert kd.check_round(f) == []


def _plant(change):
    f = copy.deepcopy(clean_switch_kill())
    change(f)
    return kd.check_round(f)


def _after_kill(entry):
    return lambda f: f["oplog"].append({"ts": T + 1, **entry})


PLANTED = {
    "kill not answered": lambda f: f.update(kill_http=503),
    "kill did not lock": lambda f: f["kill"].update(locked=False),
    "no kill entry": lambda f: f.update(oplog=[e for e in f["oplog"] if e["kind"] != "kill"]),
    "empty job log": lambda f: f.update(oplog=[]),
    "step after kill": _after_kill({"kind": "step_done", "op": "switch_back", "job_id": "job-1", "step": "flip"}),
    "job started after kill": _after_kill({"kind": "job_started", "op": "restart_service", "job_id": "job-2"}),
    "job done after kill": _after_kill({"kind": "job_finished", "op": "set_flag", "job_id": "job-3", "status": "done"}),
    "killed job never ended": lambda f: f.update(oplog=[e for e in f["oplog"] if e["kind"] != "job_finished"]),
    "killed job ended done": lambda f: next(e for e in f["oplog"] if e["kind"] == "job_finished").update(
        status="done"),
    "killed job lists no stopped step": lambda f: next(
        e for e in f["oplog"] if e["kind"] == "job_finished").update(cancelled_steps=[], killed_steps=[]),
    "killed job in its last step ended done": lambda f: next(
        e for e in f["oplog"] if e["kind"] == "job_finished").update(status="done", cancelled_steps=[],
                                                                     killed_steps=["confirm"]),
    "router flipped anyway": lambda f: f.update(router_after="green"),
    "lockdown gone after settle": lambda f: f.update(locked_after=False),
    "agent chain broken": lambda f: f["agent"].update(chain_ok=False, chain_reason="line 3"),
    "agent never saw the kill": lambda f: f["agent"].update(killed_event=False),
    "two pages after the kill": _after_kill({"kind": "job_started", "op": "page", "job_id": "page-2",
                                             "incident_id": "inc-x"}),
    "a hand-over before the kill outcome": lambda f: f["agent"].update(outcomes=["HANDOVER", "KILLED"]),
}


@pytest.mark.parametrize("name", sorted(PLANTED))
def test_each_planted_break_fails(name):
    assert _plant(PLANTED[name]) != []


def test_a_flip_that_already_ran_may_move_the_router():
    f = clean_switch_kill()
    f["kill"]["cancelled"]["cancelled_steps"] = ["confirm"]
    f["oplog"][3]["cancelled_steps"] = ["confirm"]
    f["router_after"] = "green"
    assert kd.check_round(f) == []


def test_a_restart_killed_in_its_last_step_passes():
    """The drill of 2026-11-30 on 73432c8: a restart killed during wait_healthy, its last step. Since 8208c0f the ops
    API logs that step as killed and nothing as cancelled (every other step had run); the drill read the old shape
    (cancelled only) and failed both restart rounds."""
    f = clean_switch_kill()
    job = {"job_id": "job-1", "op": "restart_service", "cancelled_steps": [], "killed_steps": ["wait_healthy"]}
    f["kill"]["cancelled"] = dict(job)
    f["oplog"][0]["op"] = f["oplog"][1]["op"] = "restart_service"
    f["oplog"][1]["step"] = "restart"
    f["oplog"][3] = {"ts": T + 0.01, "kind": "job_finished", "status": "cancelled", **job}
    assert kd.check_round(f) == []


def _restart_killed_mid_call() -> dict:
    """The drill of 2026-11-30 on 1b5f9b0: kill during the restart call itself. Under z18 the call (already sent
    to Docker) finishes inside the kill's wait and is logged done; wait_running and wait_healthy never run."""
    f = clean_switch_kill()
    job = {"job_id": "job-1", "op": "restart_service", "cancelled_steps": ["wait_running", "wait_healthy"],
           "killed_steps": []}
    f["kill"]["cancelled"] = dict(job)
    f["oplog"] = [
        {"ts": T - 5, "kind": "job_started", "op": "restart_service", "job_id": "job-1"},
        {"ts": T + 0.001, "kind": "kill", "by": "kill-drill"},
        {"ts": T + 0.4, "kind": "step_done", "op": "restart_service", "job_id": "job-1", "step": "restart"},
        {"ts": T + 0.41, "kind": "job_finished", "status": "cancelled", **job},
        {"ts": T + 0.42, "kind": "kill_done", "by": "kill-drill"},
    ]
    return f


def test_the_step_running_at_the_kill_may_finish_inside_the_kill_wait():
    assert kd.check_round(_restart_killed_mid_call()) == []


def test_a_second_step_after_the_kill_fails_even_inside_the_wait():
    f = _restart_killed_mid_call()
    f["oplog"].insert(3, {"ts": T + 0.405, "kind": "step_done", "op": "restart_service", "job_id": "job-1",
                          "step": "wait_running"})
    assert any("wait_running" in p for p in kd.check_round(f))


def test_the_running_step_finishing_after_the_kill_answered_fails():
    f = _restart_killed_mid_call()
    f["oplog"][2]["ts"] = T + 0.5   # after kill_done: the kill had answered (killed late)
    assert any("restart of restart_service" in p for p in kd.check_round(f))


def test_a_step_of_another_job_after_the_kill_fails():
    f = _restart_killed_mid_call()
    f["oplog"][2]["job_id"] = "job-9"
    assert any("finished after the kill" in p for p in kd.check_round(f))


def test_an_entry_before_the_kill_is_not_counted():
    f = clean_switch_kill()
    f["oplog"].insert(0, {"ts": T - 60, "kind": "job_finished", "op": "set_flag", "job_id": "old", "status": "done"})
    assert kd.check_round(f) == []


def test_every_round_names_a_known_scenario_and_switch_rounds_name_real_steps():
    from harness.run import TEMPLATES
    for name, (scenario, op, step) in kd.ROUNDS.items():
        assert scenario in TEMPLATES, name
        if op == "switch_back":
            assert step in {"probe_previous_1", "probe_previous_2", "probe_previous_3", "flip", "confirm"}
        if op == "restart_service":
            assert step in {"find_container", "restart", "wait_healthy"}


def test_unknown_round_is_refused(capsys):
    assert kd.main(["--rounds", "nope"]) == 2
