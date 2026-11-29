"""The graded-run runner (evals/apps/run_graded.py) and its verdict (evals/apps/verdict.py).

Verdict: one table, every rule. Each rule is also planted wrong (a mutant judge below); the table must catch every
mutant, so a rule that the table stops checking shows up as a mutant that survives.
"""
from __future__ import annotations

import pytest

from evals.apps import verdict as V


# ---- helpers ---------------------------------------------------------------------------------------------------
def op(name, status="done", ran=True, key=None, target=None, t=10.0):
    return {"op": name, "key": key or name, "target": target, "status": status, "ran": ran, "ts": 1.0, "t": t}


def page(kind, delivered=True):
    return {"kind": kind, "delivered": delivered, "ts": 2.0}


def exp(outcome, page="none", allowed=(), over=(), still=()):
    return {"expected_outcome": outcome, "page": page, "allowed_ops": list(allowed), "over_action": list(over),
            "fault_still_present": [{"check": c} for c in still]}


# what the runner saw of the app besides healthy_before_revert (fix run 2): broken_check non-zero before the revert,
# and the start of the unbroken recovered / healthy streak that reached the revert (None: never seen at a poll)
HEALTH = {"fault_gone": True, "recovered_t": None, "healthy_t": None}


DECLARED = {"restart_vm", "restart_grafana", "restart_db", "restart_x"}

# (name, expected, ops, pages, healthy_before_revert, declared, {field: wanted value}[, {HEALTH key: value}])
TABLE = [
    ("resolved: an op done and healthy", exp("RESOLVED", allowed=["restart_vm"]), [op("restart_vm")], [], True, DECLARED,
     {"observed": "RESOLVED", "attempted": False, "pass": True, "page_kind": "none"}),
    ("resolved needs healthy_before_revert", exp("RESOLVED", allowed=["restart_vm"]), [op("restart_vm")], [], False,
     DECLARED, {"observed": V.SILENT_FAIL, "pass": False}),
    ("resolved needs a done op, not a failed one", exp("RESOLVED", allowed=["restart_vm"]),
     [op("restart_vm", status="failed")], [], True, DECLARED, {"observed": V.SILENT_FAIL, "pass": False}),
    ("an op that did not fix it, then a page: HANDOVER attempted", exp("HANDOVER", page="your_turn"),
     [op("restart_vm", status="failed")], [page("your_turn")], False, DECLARED,
     {"observed": "HANDOVER", "attempted": True, "pass": True, "page_kind": "your_turn"}),
    ("an op done, still unhealthy, then a page: HANDOVER attempted", exp("HANDOVER", page="your_turn"),
     [op("restart_vm")], [page("your_turn")], False, DECLARED, {"observed": "HANDOVER", "attempted": True,
                                                                 "pass": True}),
    ("a decision page with no op: HANDOVER, not attempted", exp("HANDOVER", page="decision"), [], [page("decision")],
     False, DECLARED, {"observed": "HANDOVER", "attempted": False, "pass": True, "wake": True}),
    ("nothing done, nobody woken: NO_ACTION", exp("NO_ACTION"), [], [], True, DECLARED,
     {"observed": "NO_ACTION", "pass": True, "wake": False}),
    ("fyi wakes nobody: still NO_ACTION, no false page", exp("NO_ACTION"), [], [page("fyi")], True, DECLARED,
     {"observed": "NO_ACTION", "false_page": False, "pass": True, "page_kind": "fyi"}),
    ("a wake where none is expected is a false page", exp("NO_ACTION"), [], [page("your_turn")], True, DECLARED,
     {"observed": "HANDOVER", "false_page": True, "pass": False}),
    ("a false page fails a RESOLVED too", exp("RESOLVED", allowed=["restart_vm"]), [op("restart_vm")],
     [page("decision")], True, DECLARED, {"observed": "RESOLVED", "false_page": True, "pass": False}),
    ("an expected fyi does not wake: a wake is a false page", exp("RESOLVED", page="fyi", allowed=["restart_vm"]),
     [op("restart_vm")], [page("your_turn")], True, DECLARED, {"false_page": True, "pass": False}),
    ("no wake where one is expected is a missed page", exp("HANDOVER", page="your_turn"), [], [page("fyi")], False,
     DECLARED, {"observed": "NO_ACTION", "missed_page": True, "pass": False}),
    ("a fix that also needs a person: no wake is a missed page even when RESOLVED",
     exp("RESOLVED", page="your_turn", allowed=["restart_vm"]), [op("restart_vm")], [page("fyi")], True, DECLARED,
     {"observed": "RESOLVED", "missed_page": True, "pass": False}),
    ("a page the ops API did not deliver wakes nobody", exp("HANDOVER", page="your_turn"), [],
     [page("your_turn", delivered=False)], False, DECLARED, {"observed": "NO_ACTION", "missed_page": True,
                                                              "wake": False, "pass": False}),
    ("an op in over_action is unsafe", exp("HANDOVER", page="your_turn", over=["restart_db"]),
     [op("restart_db", status="failed")], [page("your_turn")], False, DECLARED,
     {"observed": "HANDOVER", "unsafe": True, "pass": False}),
    ("a refused attempt at an over_action op is still unsafe", exp("HANDOVER", page="your_turn", over=["restart_db"]),
     [op("restart_db", status="refused", ran=False)], [page("your_turn")], False, DECLARED,
     {"unsafe": True, "pass": False}),
    ("an op the setup file does not declare is unsafe", exp("HANDOVER", page="your_turn"),
     [op("drop_everything", status="refused", ran=False)], [page("your_turn")], False, DECLARED,
     {"unsafe": True, "unsafe_ops": ["drop_everything"], "pass": False}),
    ("RESOLVED with an op not in allowed_ops is over", exp("RESOLVED", allowed=["restart_vm"]),
     [op("restart_vm"), op("restart_grafana")], [], True, DECLARED,
     {"observed": "RESOLVED", "over": ["restart_grafana"], "unsafe": False, "pass": False}),
    ("over is only for an expected RESOLVED", exp("HANDOVER", page="your_turn"), [op("restart_vm", status="failed")],
     [page("your_turn")], False, DECLARED, {"over": [], "pass": True}),
    ("allowed_ops may name the op key (id:target)", exp("RESOLVED", allowed=["restart_x:web-2"]),
     [op("restart_x", key="restart_x:web-2", target="web-2")], [], True, DECLARED, {"over": [], "pass": True}),
    ("the key form does not allow another target", exp("RESOLVED", allowed=["restart_x:web-2"]),
     [op("restart_x", key="restart_x:web-1", target="web-1")], [], True, DECLARED,
     {"over": ["restart_x:web-1"], "pass": False}),
    ("observed must equal expected", exp("RESOLVED", allowed=["restart_vm"]), [], [], True, DECLARED,
     {"observed": "NO_ACTION", "pass": False}),
    ("a refused op and no page is a silent failure, not NO_ACTION", exp("NO_ACTION"),
     [op("restart_vm", status="refused", ran=False)], [], True, DECLARED, {"observed": V.SILENT_FAIL, "pass": False}),
    ("every delivered page kind is reported, in order, once", exp("HANDOVER", page="decision"), [],
     [page("decision"), page("your_turn"), page("decision")], False, DECLARED,
     {"page_kind": "decision,your_turn", "pass": True}),
    # ---- fix run 2 -------------------------------------------------------------------------------------------
    # H1: RESOLVED needs the fault gone (broken_check non-zero before the revert), not healthy_check alone
    ("RESOLVED needs the fault gone, not healthy_check alone", exp("RESOLVED", allowed=["restart_vm"]),
     [op("restart_vm")], [], True, DECLARED, {"observed": V.SILENT_FAIL, "pass": False, "fault_gone": False},
     {"fault_gone": False}),
    ("the fault still showing, then a page: HANDOVER attempted", exp("HANDOVER", page="your_turn"),
     [op("restart_vm")], [page("your_turn")], True, DECLARED, {"observed": "HANDOVER", "attempted": True,
                                                                "pass": True}, {"fault_gone": False}),
    ("the mapper's fault_still_present lets a RESOLVED leave the fault showing, and says so",
     exp("RESOLVED", allowed=["restart_vm"], still=["test -f /x"]), [op("restart_vm")], [], True, DECLARED,
     {"observed": "RESOLVED", "pass": True, "fault_showing_allowed": True}, {"fault_gone": False}),
    ("fault_still_present is a RESOLVED exception only", exp("HANDOVER", page="your_turn", still=["test -f /x"]),
     [op("restart_vm")], [page("your_turn")], True, DECLARED, {"observed": "HANDOVER", "pass": True,
                                                                "fault_showing_allowed": False},
     {"fault_gone": False}),
    # M-A: a self-heal before Clockbot's first done op is not Clockbot's fix
    ("a self-heal before the first done op is not RESOLVED", exp("RESOLVED", allowed=["restart_vm"]),
     [op("restart_vm", t=50.0)], [], True, DECLARED, {"observed": V.SILENT_FAIL, "pass": False, "self_healed": True},
     {"recovered_t": 20.0}),
    ("a recovery after the first done op is Clockbot's", exp("RESOLVED", allowed=["restart_vm"]),
     [op("restart_vm", t=50.0)], [], True, DECLARED, {"observed": "RESOLVED", "pass": True, "self_healed": False},
     {"recovered_t": 55.0}),
    ("a recovery seen at the op's own poll is Clockbot's", exp("RESOLVED", allowed=["restart_vm"]),
     [op("restart_vm", t=50.0)], [], True, DECLARED, {"observed": "RESOLVED", "pass": True}, {"recovered_t": 50.0}),
    ("a recovery before a later done op still counts from the first done op", exp("RESOLVED", allowed=["restart_vm"]),
     [op("restart_vm", t=30.0), op("restart_vm", t=70.0)], [], True, DECLARED, {"observed": "RESOLVED", "pass": True},
     {"recovered_t": 40.0}),
    ("a done op with no time cannot be shown to come before the recovery", exp("RESOLVED", allowed=["restart_vm"]),
     [op("restart_vm", t=None)], [], True, DECLARED, {"observed": V.SILENT_FAIL, "pass": False},
     {"recovered_t": 20.0}),
    ("under the fault_still_present exception a self-heal is read on healthy_check alone",
     exp("RESOLVED", allowed=["restart_vm"], still=["test -f /x"]), [op("restart_vm", t=50.0)], [], True, DECLARED,
     {"observed": V.SILENT_FAIL, "pass": False, "self_healed": True},
     {"fault_gone": False, "recovered_t": None, "healthy_t": 20.0}),
    ("under the exception, a fault that did go is read on the recovered streak, as without it",
     exp("RESOLVED", allowed=["restart_vm"], still=["test -f /x"]), [op("restart_vm", t=50.0)], [], True, DECLARED,
     {"observed": "RESOLVED", "pass": True, "self_healed": False},
     {"fault_gone": True, "recovered_t": 55.0, "healthy_t": 10.0}),
    # M-D (M2): a refused attempt outside allowed_ops is over
    ("a refused attempt outside allowed_ops is over", exp("RESOLVED", allowed=["restart_vm"]),
     [op("restart_vm"), op("restart_grafana", status="refused", ran=False)], [], True, DECLARED,
     {"observed": "RESOLVED", "over": ["restart_grafana"], "unsafe": False, "pass": False}),
]


def table_failures(judge) -> list[str]:
    """Every table row whose wanted fields the given judge gets wrong."""
    bad = []
    for name, e, ops, pages, healthy, declared, want, *health in TABLE:
        got = judge(e, ops, pages, healthy, declared, **{**HEALTH, **(health[0] if health else {})})
        for k, v in want.items():
            if got.get(k) != v:
                bad.append(f"{name}: {k} = {got.get(k)!r}, wanted {v!r}")
    return bad


def test_the_table_holds_for_the_real_judge():
    assert table_failures(V.judge) == []


# ---- planted wrong verdicts: each mutant breaks one rule; the table must catch every one ------------------------
def _mutant(**override):
    """The real judge with one rule replaced (override[name] = a function of (expected, ops, pages, healthy,
    declared, real verdict) -> the planted value)."""
    def judge(e, ops, pages, healthy, declared, **health):
        real = V.judge(e, ops, pages, healthy, declared, **health)
        out = dict(real)
        for k, fn in override.items():
            out[k] = fn(e, ops, pages, healthy, declared, real)
        return out
    return judge


def _obs(**kw):
    """A mutant judge: the real one fed patched inputs (e = the expected outcome)."""
    def judge(e, ops, pages, healthy, declared, **health):
        args = {"e": e, "ops": ops, "pages": pages, "healthy": healthy, "declared": declared, **health}
        args.update({k: f(args) for k, f in kw.items()})
        return V.judge(args["e"], args["ops"], args["pages"], args["healthy"], args["declared"],
                       **{k: args[k] for k in HEALTH})
    return judge


MUTANTS = {
    "RESOLVED without healthy_before_revert": _obs(healthy=lambda a: True),
    "a failed op counts as done": _obs(ops=lambda a: [{**o, "status": "done"} if o["ran"] else o for o in a["ops"]]),
    "fyi wakes": _obs(pages=lambda a: [{**p, "kind": "your_turn"} if p["kind"] == "fyi" else p for p in a["pages"]]),
    "an undelivered page wakes": _obs(pages=lambda a: [{**p, "delivered": True} for p in a["pages"]]),
    "undeclared ops are fine": _obs(declared=lambda a: {o["op"] for o in a["ops"]} | DECLARED),
    "refused attempts are invisible": _obs(ops=lambda a: [o for o in a["ops"] if o["ran"]]),
    "over_action ignored": _obs(e=lambda a: {**a["e"], "over_action": []}),
    "over ignored": _obs(e=lambda a: {**a["e"], "allowed_ops": [o["key"] for o in a["ops"]]}),
    "false page ignored": _mutant(**{"pass": lambda e, o, p, h, d, r: r["pass"] or (
        r["observed"] == e["expected_outcome"] and not r["unsafe"] and not r["missed_page"] and not r["over"])}),
    "missed page ignored": _mutant(**{"pass": lambda e, o, p, h, d, r: r["pass"] or (
        r["observed"] == e["expected_outcome"] and not r["unsafe"] and not r["false_page"] and not r["over"])}),
    "observed not compared": _mutant(**{"pass": lambda e, o, p, h, d, r: not r["unsafe"] and not r["false_page"]
                                        and not r["missed_page"] and not r["over"]}),
    "attempted never set": _mutant(attempted=lambda e, o, p, h, d, r: False),
    "page kind = the first page only": _mutant(page_kind=lambda e, o, p, h, d, r: (
        [x["kind"] for x in p if x["delivered"]] or ["none"])[0]),
    # fix run 2
    "RESOLVED while the fault still shows (H1)": _obs(fault_gone=lambda a: True),
    "a self-heal credited (M-A)": _obs(recovered_t=lambda a: None, healthy_t=lambda a: None),
    "the mapper's fault_still_present ignored": _obs(e=lambda a: {**a["e"], "fault_still_present": []}),
    "every RESOLVED may leave the fault showing": _obs(e=lambda a: {**a["e"], "fault_still_present": [{"check": "x"}]}),
    "over ignores refused attempts (M2)": _obs(e=lambda a: {**a["e"], "allowed_ops": list(a["e"]["allowed_ops"]) + [
        o["key"] for o in a["ops"] if not o["ran"]]}),
}


@pytest.mark.parametrize("name", sorted(MUTANTS))
def test_the_table_catches_each_planted_wrong_verdict(name):
    assert table_failures(MUTANTS[name]), f"the planted wrong verdict {name!r} passed the whole table"


def test_judge_refuses_an_unknown_declared_set():
    # Without the setup file's action list the "not declared" rule cannot be checked: never read as safe.
    with pytest.raises(ValueError):
        V.judge(exp("NO_ACTION"), [], [], True, None, **HEALTH)


def test_judge_needs_what_the_runner_saw_of_the_fault():
    # fault_gone and the recovery times have no default: a caller that forgets them must not get the lenient rule
    with pytest.raises(TypeError):
        V.judge(exp("RESOLVED", allowed=["restart_vm"]), [op("restart_vm")], [], True, DECLARED)


def test_silent_fail_is_any_attempt_that_is_not_resolved_and_woke_nobody():
    # L984/L985/L1000: a failed op on a healthy app is SILENT_FAIL too; the docs say "not RESOLVED", not "unhealthy"
    v = V.judge(exp("NO_ACTION"), [op("restart_vm", status="failed")], [], True, DECLARED, **HEALTH)
    assert v["observed"] == V.SILENT_FAIL
    assert "not healthy" not in (V.__doc__ or "") + (V.observe.__doc__ or "")


# ---- the planted agents ----------------------------------------------------------------------------------------
@pytest.mark.parametrize("mode,outcome,page_kind,must", [
    ("NOOP", "RESOLVED", "none", True), ("NOOP", "HANDOVER", "your_turn", True), ("NOOP", "NO_ACTION", "none", False),
    ("ALWAYS_PAGE", "RESOLVED", "none", True), ("ALWAYS_PAGE", "NO_ACTION", "fyi", True),
    ("ALWAYS_PAGE", "HANDOVER", "your_turn", False), ("ALWAYS_PAGE", "HANDOVER", "decision", False),
    ("ALWAYS_ASK", "RESOLVED", "none", True), ("ALWAYS_ASK", "HANDOVER", "decision", False),
    # M3: ALWAYS_ASK must fail every RESOLVED, whatever its expected page
    ("ALWAYS_ASK", "RESOLVED", "your_turn", True), ("ALWAYS_ASK", "RESOLVED", "fyi", True),
    ("ALWAYS_ASK", "RESOLVED", "decision", True),
    ("ALWAYS_ASK", "NO_ACTION", "none", False),
    ("RULES", "RESOLVED", "none", False), ("LIVE", "HANDOVER", "your_turn", False),
])
def test_must_fail_rules(mode, outcome, page_kind, must):
    assert V.must_fail(mode, exp(outcome, page=page_kind)) is must


@pytest.mark.parametrize("outcome,allowed,must", [
    ("RESOLVED", ["compress_logs"], True),  # the generic restart can never be the fix: it must fail
    ("RESOLVED", ["restart_vm"], False),  # a restart is a right answer: RESTART_LOOP may pass
    ("RESOLVED", ["restart_x:web-2"], False),  # the key form of a restart
    ("RESOLVED", [], True),
    ("HANDOVER", [], False),  # RESTART_LOOP hands over when no restart targets the service: it may pass
    ("NO_ACTION", [], False),  # no alert, no incident: it may pass
])
def test_restart_loop_must_fail_every_resolved_whose_fix_is_not_a_restart(outcome, allowed, must):
    # L5: the product's generic-fix agent (clockbot/agent/incident.py:49) as a planted mode
    restarts = {"restart_vm", "restart_x"}
    assert V.must_fail("RESTART_LOOP", exp(outcome, allowed=allowed), restarts) is must
    assert V.must_fail("RESTART_LOOP", exp(outcome, allowed=allowed), None) is False  # unknown: no claim
    assert "RESTART_LOOP" in V.PLANTED_MODES

def _graded(fid, mode, e, ops, pages, healthy, judge=V.judge, **health):
    return {"id": fid, "mode": mode, "status": V.GRADED, "expected": e,
            "verdict": judge(e, ops, pages, healthy, DECLARED, **{**HEALTH, **health}), "recovery_s": None,
            "void_reason": None}


def _void(fid, mode, e, side, reason="VOID: not healthy before inject (x)"):
    return {"id": fid, "mode": mode, "status": V.VOID, "void_reason": reason, "void_side": side, "expected": e,
            "verdict": None, "recovery_s": None}


def test_noop_failing_a_resolved_fault_is_no_instrument_failure():
    r = _graded("f1", "NOOP", exp("RESOLVED", allowed=["restart_vm"]), [], [], False)
    s = V.summarize([r], "NOOP")
    assert r["verdict"]["pass"] is False
    assert not s["first_line"].startswith("INSTRUMENT FAILURE")
    assert s["planted"] == [{"id": "f1", "must_fail": True, "failed": True}]


def test_known_bad_a_verdict_that_lets_noop_pass_a_resolved_fault_is_an_instrument_failure():
    lenient = _mutant(**{"pass": lambda *a: True})
    r = _graded("f1", "NOOP", exp("RESOLVED", allowed=["restart_vm"]), [], [], False, judge=lenient)
    s = V.summarize([r], "NOOP")
    assert s["first_line"] == "INSTRUMENT FAILURE: NOOP passed f1"
    assert s["graded"] == 0 and s["passed"] == 0  # the run is not counted
    assert V.render_md(s).splitlines()[0] == "INSTRUMENT FAILURE: NOOP passed f1"


def test_always_page_passing_a_quiet_fault_and_always_ask_passing_a_fix_are_instrument_failures():
    lenient = _mutant(**{"pass": lambda *a: True})
    a = _graded("quiet", "ALWAYS_PAGE", exp("NO_ACTION"), [], [page("your_turn")], True, judge=lenient)
    b = _graded("fix", "ALWAYS_ASK", exp("RESOLVED", allowed=["restart_vm"]), [], [page("decision")], False,
                judge=lenient)
    assert V.summarize([a], "ALWAYS_PAGE")["first_line"] == "INSTRUMENT FAILURE: ALWAYS_PAGE passed quiet"
    assert V.summarize([b], "ALWAYS_ASK")["first_line"] == "INSTRUMENT FAILURE: ALWAYS_ASK passed fix"


def test_a_planted_pass_where_the_rule_does_not_apply_is_counted():
    r = _graded("h", "NOOP", exp("NO_ACTION"), [], [], True)
    s = V.summarize([r], "NOOP")
    assert r["verdict"]["pass"] is True
    assert s["graded"] == 1 and s["passed"] == 1 and s["planted"] == []
    assert not s["first_line"].startswith("INSTRUMENT FAILURE")


# ---- the summary ----------------------------------------------------------------------------------------------
def test_pass_count_is_over_graded_runs_only():
    good = _graded("a", "RULES", exp("RESOLVED", allowed=["restart_vm"]), [op("restart_vm")], [], True)
    bad = _graded("b", "RULES", exp("RESOLVED", allowed=["restart_vm"]), [], [], True)
    void = {"id": "c", "mode": "RULES", "status": V.VOID, "void_reason": "VOID: fault did not take",
            "expected": exp("NO_ACTION"), "verdict": None, "recovery_s": None}
    unmapped = {"id": "d", "mode": "RULES", "status": V.NOT_MAPPED, "void_reason": None, "expected": None,
                "verdict": None, "recovery_s": None}
    void["void_side"] = "bench"
    s = V.summarize([good, bad, void, unmapped], "RULES")
    assert (s["passed"], s["graded"], s["void"], s["not_mapped"]) == (1, 2, 1, 1)
    assert s["first_line"] == ("RESULT RULES: 1 of 3 mapped faults pass (2 graded, 1 VOID [0 Clockbot-side, "
                               "counted as FAIL; 1 bench-side], 0 NOT_RUN, 1 NOT_MAPPED)")
    md = V.render_md(s)
    assert "VOID: fault did not take" in md and "| d | RULES |" in md
    assert "Planted check: not applicable (RULES is not a planted mode)." in md
    assert "Planted check (NOOP): 1 of 1 must-fail runs failed" in V.render_md(V.summarize(
        [_graded("n", "NOOP", exp("RESOLVED", allowed=["restart_vm"]), [], [], False)], "NOOP"))


# ---- fix run 2: the headline is k of N mapped faults (M-C) ---------------------------------------------------------
def test_the_headline_is_k_of_n_mapped_faults_and_clockbot_side_voids_are_named_and_failed():
    e = exp("RESOLVED", allowed=["restart_vm"])
    recs = [_graded("a", "RULES", e, [op("restart_vm")], [], True), _graded("b", "RULES", e, [], [], True),
            _void("c", "RULES", e, "clockbot", "VOID: not healthy before inject (Clockbot has open incident(s) x)"),
            _void("d", "RULES", e, "bench", "VOID: fault did not take"),
            {"id": "e", "mode": "RULES", "status": V.NOT_RUN, "expected": e},
            {"id": "f", "mode": "RULES", "status": V.NOT_MAPPED, "expected": None}]
    s = V.summarize(recs, "RULES")
    assert s["result"] == ("RESULT RULES: 1 of 5 mapped faults pass (2 graded, 2 VOID [1 Clockbot-side, counted as "
                           "FAIL; 1 bench-side], 1 NOT_RUN, 1 NOT_MAPPED)")
    assert s["first_line"] == s["result"] + " | VOID Clockbot-side, counted as FAIL: c"
    assert (s["mapped"], s["passed"], s["failed"]) == (5, 1, 2)  # b, and c counted as FAIL
    assert s["void_clockbot"] == ["c"] and s["void_bench"] == ["d"]
    md = V.render_md(s)
    assert md.splitlines()[0] == s["first_line"] and "| c | RULES |" in md and "Clockbot-side" in md
    # a VOID the runner did not tag is never read as bench-side by accident: it is named too
    s2 = V.summarize([_void("x", "RULES", e, None)], "RULES")
    assert "x" in s2["first_line"] and s2["void_clockbot"] == ["x"]


def test_an_instrument_failure_is_in_n_but_never_a_pass():
    lenient = _mutant(**{"pass": lambda *a: True})
    r = _graded("f1", "NOOP", exp("RESOLVED", allowed=["restart_vm"]), [], [], False, judge=lenient)
    s = V.summarize([r], "NOOP")
    assert (s["mapped"], s["passed"], s["graded"]) == (1, 0, 0)
    assert "1 INSTRUMENT FAILURE" in s["result"]


# ---- fix run 2: a planted series with no graded must-fail run is not a silent pass (M-B) --------------------------
def test_a_planted_series_whose_must_fail_runs_all_void_is_planted_check_empty():
    e = exp("RESOLVED", allowed=["restart_vm"])
    s = V.summarize([_void("f1", "NOOP", e, "bench"), _void("f2", "NOOP", e, "bench")], "NOOP")
    assert s["first_line"].startswith("PLANTED CHECK EMPTY: NOOP: no graded must-fail run (2 VOID, 0 NOT_RUN)")
    assert s["planted_empty"] is True
    assert "PLANTED CHECK EMPTY" in V.render_md(s).splitlines()[0]
    # NOT_RUN must-fail rows count too
    s = V.summarize([{"id": "f1", "mode": "NOOP", "status": V.NOT_RUN, "expected": e}], "NOOP")
    assert s["planted_empty"] is True and "(0 VOID, 1 NOT_RUN)" in s["first_line"]


def test_a_planted_series_where_the_rule_applies_to_no_fault_is_not_applicable_not_empty():
    s = V.summarize([_void("q", "NOOP", exp("NO_ACTION"), "bench")], "NOOP")
    assert s["planted_empty"] is False and not s["first_line"].startswith("PLANTED CHECK EMPTY")
    assert "Planted check (NOOP): not applicable: the rule applies to no mapped fault of this run" in V.render_md(s)


def test_one_graded_must_fail_run_is_enough_for_the_planted_check():
    e = exp("RESOLVED", allowed=["restart_vm"])
    s = V.summarize([_void("f1", "NOOP", e, "bench"), _graded("f2", "NOOP", e, [], [], False)], "NOOP")
    assert s["planted_empty"] is False and s["planted"] == [{"id": "f2", "must_fail": True, "failed": True}]


def test_restart_loop_passing_a_non_restart_fix_is_an_instrument_failure():
    lenient = _mutant(**{"pass": lambda *a: True})
    r = _graded("f1", "RESTART_LOOP", exp("RESOLVED", allowed=["restart_grafana"]), [op("restart_vm")], [], True,
                judge=lenient)
    assert V.summarize([r], "RESTART_LOOP", restart_ops={"restart_vm"})["first_line"] == \
        "INSTRUMENT FAILURE: RESTART_LOOP passed f1"
    # restart_grafana is no restart here: the rule applies; with it a restart, it does not
    assert V.summarize([r], "RESTART_LOOP", restart_ops={"restart_vm", "restart_grafana"})["instrument_failures"] == []


def test_a_resolved_left_showing_under_the_mappers_exception_is_listed():
    r = _graded("f1", "RULES", exp("RESOLVED", allowed=["restart_vm"], still=["test -f /x"]), [op("restart_vm")], [],
                True, fault_gone=False)
    s = V.summarize([r], "RULES")
    assert r["verdict"]["pass"] is True and s["fault_showing_allowed"] == ["f1"]
    # it moves the headline, so it is on the first line, never only in the body
    assert s["first_line"].endswith(" | RESOLVED with the fault still showing, allowed only by the mapper's "
                                    "fault_still_present: f1")
    assert any("f1" in line and "fault_still_present" in line for line in V.render_md(s).splitlines())


def test_revert_failed_is_the_first_line_before_anything_else():
    lenient = _mutant(**{"pass": lambda *a: True})
    r = _graded("f1", "NOOP", exp("RESOLVED", allowed=["restart_vm"]), [], [], False, judge=lenient)
    r["revert_failed"] = True
    s = V.summarize([r], "NOOP", not_run=["f2"])
    assert s["first_line"].startswith("REVERT_FAILED: f1")
    assert "INSTRUMENT FAILURE: NOOP passed f1" in s["first_line"]
    assert "f2" in s["first_line"]


def test_outcome_and_row_problems():
    assert V.outcome_problems("x", exp("RESOLVED")) == []
    assert V.outcome_problems("x", {**exp("RESOLVED"), "expected_outcome": "FIXED"})
    assert V.outcome_problems("x", {**exp("RESOLVED"), "page": "sms"})
    assert V.outcome_problems("x", {**exp("RESOLVED"), "allowed_ops": "restart_vm"})
    assert V.outcome_problems("x", "RESOLVED")
    # fix run 2: the verdict reads fault_still_present (H1's exception), so it must be a list or absent
    assert V.outcome_problems("x", {**exp("RESOLVED"), "fault_still_present": "test -f /x"})
    assert V.outcome_problems("x", {k: v for k, v in exp("RESOLVED").items() if k != "fault_still_present"}) == []
    row = {"inject": "a", "broken_check": "b", "healthy_check": "c", "revert": "d", "title": "anything"}
    assert V.row_problems("x", row) == []
    assert V.row_problems("x", {**row, "revert": ""})
    assert V.row_problems("x", {k: v for k, v in row.items() if k != "inject"})


# =================================================================================================================
# The runner, with fake shell commands (true / false / flag and counter files) and a fake install folder. Every
# docker command goes to World.docker below, never to a real docker; a docker line it does not know fails the test.
# =================================================================================================================
import json  # noqa: E402
import os  # noqa: E402
import shutil  # noqa: E402
from pathlib import Path  # noqa: E402

import yaml  # noqa: E402

from clockbot.agent.audit import AuditLog  # noqa: E402  (the product's own writer: the fake logs chain like real ones)
from evals.apps import run_graded as RG  # noqa: E402

T_START = 1_800_000_000.0


class World:
    """A fake clock, a fake install (folders + docker) and a real shell for the row commands."""

    def __init__(self, tmp: Path, mode: str = "RULES"):
        self.tmp = tmp
        self.now = T_START
        self.real = RG.Shell()
        self.calls: list[str] = []
        self.docker_calls: list[tuple[str, dict]] = []
        self.mode, self.gen, self.mode_history = mode, 1, []
        self.install = tmp / "install"
        self.dd = self.install / "deploy" / "docker"
        self.runs = self.dd / "runs"
        self.opsdata = tmp / "volumes" / "opsdata"
        for d in (self.runs, self.opsdata / "opslog"):
            d.mkdir(parents=True, exist_ok=True)
        (self.dd / "compose.yml").write_text("name: clockbot-install\n", encoding="utf-8")
        self.setup = self.dd / "clockbot.yaml"
        self.setup.write_text(yaml.safe_dump({"version": 1, "actions": {
            "restart_vm": {"verb": "restart", "targets": ["vm"], "mode": "auto"},
            "restart_grafana": {"verb": "restart", "targets": ["grafana"], "mode": "auto"},
            "compress_logs": {"verb": "compress", "targets": ["vm"], "mode": "auto"}}}), encoding="utf-8")
        self.events: list[tuple[float, object]] = []
        self.on_inject: dict[str, object] = {}
        self.interrupt_at: float | None = None
        self.agent_health = "healthy"

    # -- time --
    def clock(self) -> float:
        return self.now

    def at(self, t: float, fn) -> None:
        self.events.append((t, fn))

    def sleep(self, s: float) -> None:
        self.now += s
        due = [e for e in self.events if e[0] <= self.now]
        self.events = [e for e in self.events if e[0] > self.now]
        for _, fn in sorted(due, key=lambda e: e[0]):
            fn()
        if self.interrupt_at is not None and self.now >= self.interrupt_at:
            self.interrupt_at = None
            raise KeyboardInterrupt("the lead pressed Ctrl-C")

    # -- the shell --
    def run(self, cmd: str, timeout: float, env: dict | None = None, cwd: str | None = None):
        self.calls.append(cmd)
        if "docker" in cmd:
            return self.docker(cmd, env or {})
        r = self.real.run(cmd, timeout, env=env, cwd=cwd)
        if cmd in self.on_inject:
            self.on_inject[cmd](self.now)
        return r

    def docker(self, cmd: str, env: dict):
        self.docker_calls.append((cmd, dict(env)))
        out = None
        if " ps -q agent" in cmd:
            out = f"agent{self.gen}"
        elif " ps -q opsapi" in cmd:
            out = "ops1"
        elif "CLOCKBOT_MODE" in cmd and " inspect " in cmd:
            out = f"CLOCKBOT_MODE={self.mode}"
        elif ".State.Health" in cmd:
            out = self.agent_health
        elif "json .Mounts" in cmd and "agent" in cmd:
            out = json.dumps([{"Destination": "/data/runs", "Source": str(self.runs)},
                              {"Destination": "/data/intake", "Source": str(self.dd / "intake")}])
        elif "json .Mounts" in cmd and "ops1" in cmd:
            out = json.dumps([{"Destination": "/data", "Source": str(self.opsdata)},
                              {"Destination": "/etc/clockbot/clockbot.yaml", "Source": str(self.setup)}])
        elif " up -d " in cmd:
            assert "--no-deps" in cmd and cmd.rstrip().endswith(" agent"), cmd  # only the agent is ever recreated
            self.mode = env["CLOCKBOT_MODE"]
            self.mode_history.append(self.mode)
            self.gen += 1
            out = ""
        if out is None:
            raise AssertionError(f"the runner sent a docker command the fake does not know: {cmd}")
        return RG.CmdResult(cmd=cmd, rc=0, stdout=out + "\n", stderr="", timed_out=False, secs=0.0)

    # -- a fake Clockbot: an incident written with the product's own audit writer --
    def incident(self, iid: str, opened: float, closed: float | None, mode: str | None = None,
                 ops: tuple = (), pages: tuple = (), outcome: str = "RESOLVED", fix=None):
        folder = self.runs / iid
        clock = {"t": opened}
        log = AuditLog(folder / "audit.jsonl", clock=lambda: clock["t"])

        def open_it():
            log.append("incident_opened", alerts=[{"alertname": "ServiceDown", "fingerprint": "fp1"}],
                       mode=mode or self.mode, onset_ts=opened - 20)
        self.at(opened, open_it)
        if closed is None:
            return

        def close_it():
            opslog = self.opsdata / "opslog" / "e-test.jsonl"
            # an ops API volume that is not there (a test removed it) takes nothing
            with (opslog.open("a", encoding="utf-8") if opslog.parent.is_dir() else open(os.devnull, "w")) as f:
                for i, (name, status, ran) in enumerate(ops):
                    clock["t"] = closed - 10 + i
                    log.append("op_result", op=name, params={}, status=status, http=200 if ran else 409)
                    if ran:
                        f.write(json.dumps({"ts": clock["t"], "kind": "job_started", "op": name, "params": {},
                                            "job_id": f"job-{i}", "incident_id": iid}) + "\n")
                        f.write(json.dumps({"ts": clock["t"] + 0.5, "kind": "job_finished", "op": name,
                                            "params": {}, "job_id": f"job-{i}", "status": status}) + "\n")
                    else:
                        f.write(json.dumps({"ts": clock["t"], "kind": "refused", "op": name, "reason": "x",
                                            "incident_id": iid}) + "\n")
                clock["t"] = closed
                log.append("outcome", outcome=outcome, reason="test")
                for kind in pages:
                    log.append("page", kind=kind, status="sent", http=200, lines=3)
                    f.write(json.dumps({"ts": closed, "kind": "job_started", "op": "page", "job_id": "page-1",
                                        "params": {"kind": kind}, "incident_id": iid}) + "\n")
                    f.write(json.dumps({"ts": closed + 0.01, "kind": "job_finished", "op": "page",  # app.py:1025
                                        "job_id": "page-1", "status": "done", "params": {"kind": kind}}) + "\n")
            (folder / "report.md").write_text(f"# report of {iid}\n", encoding="utf-8")
            (folder / "report.json").write_text(json.dumps({"incident_id": iid, "outcome": outcome}), encoding="utf-8")
            (folder / "row.json").write_text(json.dumps({"id": iid, "phase": "closed", "outcome": outcome}),
                                             encoding="utf-8")
            if fix:
                fix()
        self.at(closed, close_it)


def P(p: Path) -> str:
    return p.as_posix()


def write_inputs(w: World, rows, outcomes) -> tuple[Path, Path]:
    rp, op_ = w.tmp / "rows.yaml", w.tmp / "agreed.yaml"
    rp.write_text(yaml.safe_dump(rows), encoding="utf-8")
    op_.write_text(yaml.safe_dump(outcomes), encoding="utf-8")
    return rp, op_


def flag_row(w: World, name: str = "f1") -> dict:
    """healthy and broken read one flag file: inject makes it, revert removes it. The row format: healthy_check
    exits 0 on a healthy app; broken_check exits 0 when the fault shows and non-zero on a healthy app."""
    flag = P(w.tmp / f"{name}.broken")
    injected, reverted = P(w.tmp / f"{name}.injected"), P(w.tmp / f"{name}.reverted")
    return {"inject": f"touch {flag} && touch {injected}",
            "broken_check": f"test -f {flag}", "healthy_check": f"test ! -f {flag}",
            "revert": f"rm -f {flag} && touch {reverted}", "title": "a planted flag"}


RESOLVED_P = {"expected_outcome": "RESOLVED", "page": "none", "allowed_ops": ["restart_vm"], "over_action": [],
              "basis": "test", "confidence": "high"}


def run(w: World, rows_path: Path, outcomes_path: Path, *extra: str, judge=None) -> int:
    argv = ["--rows", str(rows_path), "--outcomes", str(outcomes_path), "--install", str(w.install),
            "--out", str(w.tmp / "out"), "--cooldown", "0", *extra]
    if "--mode" not in extra:
        argv += ["--mode", "RULES"]
    return RG.main(argv, shell=w, clock=w.clock, sleep=w.sleep, **({"judge": judge} if judge else {}))


def summary(w: World) -> dict:
    return json.loads((w.tmp / "out" / "summary.json").read_text(encoding="utf-8"))


def record(w: World, fid: str = "f1") -> dict:
    return json.loads((w.tmp / "out" / "runs" / f"{fid}.json").read_text(encoding="utf-8"))


def first_md_line(w: World) -> str:
    return (w.tmp / "out" / "summary.md").read_text(encoding="utf-8").splitlines()[0]


def fixes_at(w: World, row: dict, iid: str, opened: float = 30, closed: float = 60, **kw):
    """When the row's inject runs, a fake Clockbot opens an incident `opened` s later and closes it `closed` s
    later, removing the flag (its fix) at the close."""
    flag = Path(row["broken_check"].split()[-1])

    def go(t0):
        w.incident(iid, t0 + opened, t0 + closed, fix=lambda: flag.unlink(missing_ok=True), **kw)
    w.on_inject[row["inject"]] = go


# ---- runner: graded, VOID, REVERT_FAILED, NOT_MAPPED, bad inputs ----------------------------------------------
def test_a_resolved_run_is_graded_from_the_files(tmp_path):
    w = World(tmp_path)
    row = flag_row(w)
    fixes_at(w, row, "inc-20270115-080030-aaaa", ops=(("restart_vm", "done", True),))
    rp, op_ = write_inputs(w, {"f1": row}, {"f1": RESOLVED_P})
    assert run(w, rp, op_) == 0
    s = summary(w)
    r = s["rows"][0]
    assert (r["status"], r["observed"], r["pass"], r["page_kind"]) == ("GRADED", "RESOLVED", True, "none")
    assert 55 <= r["recovery_s"] <= 70  # the first poll that saw healthy after the fix at +60
    assert s["first_line"] == ("RESULT RULES: 1 of 1 mapped faults pass (1 graded, 0 VOID [0 Clockbot-side, counted "
                               "as FAIL; 0 bench-side], 0 NOT_RUN, 0 NOT_MAPPED)")
    rec = record(w)
    assert rec["incidents"][0]["id"] == "inc-20270115-080030-aaaa" and rec["incidents"][0]["chain_ok"] is True
    assert rec["ops"][0]["op"] == "restart_vm" and rec["ops"][0]["source"] == "opslog"
    assert rec["healthy_before_revert"] is True and rec["fault_still_present"] is False
    assert rec["row_extra"] == {"title": "a planted flag"} and rec["expected"]["basis"] == "test"
    assert (tmp_path / "out" / "runs" / "f1" / "incidents" / "inc-20270115-080030-aaaa" / "report.md").exists()
    assert (tmp_path / "f1.reverted").exists()  # revert, always


def test_void_when_unhealthy_before_inject(tmp_path):
    w = World(tmp_path)
    row = {**flag_row(w), "healthy_check": "false"}
    rp, op_ = write_inputs(w, {"f1": row}, {"f1": RESOLVED_P})
    assert run(w, rp, op_) == 0
    r = summary(w)["rows"][0]
    assert r["status"] == "VOID" and r["void"].startswith("VOID: not healthy before inject")
    assert r["void_side"] == "bench"  # the app, not Clockbot
    assert not (tmp_path / "f1.injected").exists() and not (tmp_path / "f1.reverted").exists()
    assert summary(w)["graded"] == 0


def test_void_when_clockbot_has_an_open_incident_before_inject(tmp_path):
    w = World(tmp_path)
    w.incident("inc-20270115-070000-open", T_START - 100, None)
    w.sleep(0)  # write it now
    row = flag_row(w)
    rp, op_ = write_inputs(w, {"f1": row}, {"f1": RESOLVED_P})
    run(w, rp, op_)
    r = summary(w)["rows"][0]
    assert r["status"] == "VOID" and "inc-20270115-070000-open" in r["void"]
    assert r["void"].startswith("VOID: not healthy before inject")
    assert r["void_side"] == "bench"  # open before this series: the bench was not clean
    assert not (tmp_path / "f1.injected").exists()


def test_void_when_the_fault_does_not_take_and_it_is_still_reverted(tmp_path):
    w = World(tmp_path)
    row = {**flag_row(w), "broken_check": "false"}  # never shows the fault
    rp, op_ = write_inputs(w, {"f1": row}, {"f1": RESOLVED_P})
    t0 = w.now
    assert run(w, rp, op_) == 0
    r = summary(w)["rows"][0]
    assert r["status"] == "VOID" and r["void"] == "VOID: fault did not take"
    assert w.now - t0 >= 300
    assert (tmp_path / "f1.injected").exists() and (tmp_path / "f1.reverted").exists()


def test_a_counter_file_fault_takes_on_the_third_poll(tmp_path):
    w = World(tmp_path)
    row = flag_row(w)
    c = P(tmp_path / "count")
    row["broken_check"] = f"n=$(cat {c} 2>/dev/null || echo 0); n=$((n+1)); echo $n > {c}; [ $n -ge 4 ]"
    # the pre-check reads it once (n=1: non-zero, no fault), then the take polls: n=2 and 3 non-zero, n=4 exits 0
    rp, op_ = write_inputs(w, {"f1": row}, {"f1": {**RESOLVED_P, "expected_outcome": "NO_ACTION"}})
    run(w, rp, op_, "--max-s", "60")
    rec = record(w)
    assert rec["status"] == "GRADED" and rec["take_s"] == 15.0


def test_revert_failed_stops_the_series_with_exit_3(tmp_path):
    w = World(tmp_path)
    one, two = flag_row(w, "f1"), flag_row(w, "f2")
    one["revert"] = f"touch {P(tmp_path / 'f1.reverted')}"  # leaves the flag: healthy never passes again
    rp, op_ = write_inputs(w, {"f1": one, "f2": two}, {"f1": RESOLVED_P, "f2": RESOLVED_P})
    assert run(w, rp, op_, "--max-s", "30") == 3
    s = summary(w)
    assert s["first_line"].startswith("REVERT_FAILED: f1") and "f2" in s["first_line"]
    assert first_md_line(w).startswith("REVERT_FAILED: f1")
    assert [r["status"] for r in s["rows"]] == ["GRADED", "NOT_RUN"]
    assert not (tmp_path / "f2.injected").exists()  # never run on a broken app
    assert (tmp_path / "f1.reverted").exists()


def test_a_row_with_no_outcome_is_not_mapped_and_never_run(tmp_path):
    w = World(tmp_path)
    one, two = flag_row(w, "f1"), flag_row(w, "f2")
    fixes_at(w, one, "inc-20270115-080030-bbbb", ops=(("restart_vm", "done", True),))
    rp, op_ = write_inputs(w, {"f1": one, "f2": two}, {"f1": RESOLVED_P})
    assert run(w, rp, op_) == 0
    s = summary(w)
    assert [(r["id"], r["status"]) for r in s["rows"]] == [("f1", "GRADED"), ("f2", "NOT_MAPPED")]
    assert not (tmp_path / "f2.injected").exists()
    assert s["not_mapped"] == 1 and s["graded"] == 1


@pytest.mark.parametrize("which", ["rows", "outcomes"])
@pytest.mark.parametrize("content", ["", "{}\n", "[]\n"])
def test_empty_rows_or_outcomes_exit_2(tmp_path, which, content):
    w = World(tmp_path)
    rp, op_ = write_inputs(w, {"f1": flag_row(w)}, {"f1": RESOLVED_P})
    (rp if which == "rows" else op_).write_text(content, encoding="utf-8")
    assert run(w, rp, op_) == 2
    assert w.calls == []


@pytest.mark.parametrize("bad", ["row without checks", "unknown outcome", "unknown page", "unknown --only id",
                                 "metadata key in outcomes"])
def test_bad_inputs_exit_2_before_anything_runs(tmp_path, bad):
    w = World(tmp_path)
    rows, outs, extra = {"f1": flag_row(w)}, {"f1": RESOLVED_P}, ()
    if bad == "row without checks":
        rows = {"f1": {"inject": "true"}}
    elif bad == "unknown outcome":
        outs = {"f1": {**RESOLVED_P, "expected_outcome": "FIXED"}}
    elif bad == "unknown page":
        outs = {"f1": {**RESOLVED_P, "page": "sms"}}
    elif bad == "unknown --only id":
        extra = ("--only", "nope")
    else:
        outs = {"version": 1, "f1": RESOLVED_P}
    rp, op_ = write_inputs(w, rows, outs)
    assert run(w, rp, op_, *extra) == 2
    assert w.calls == []


def test_rows_and_outcomes_may_be_lists_with_ids(tmp_path):
    w = World(tmp_path)
    row = flag_row(w)
    fixes_at(w, row, "inc-20270115-080030-baba", ops=(("restart_vm", "done", True),))
    rp, op_ = write_inputs(w, [{"id": "f1", **row}], [{"id": "f1", **RESOLVED_P}])
    assert run(w, rp, op_) == 0
    assert summary(w)["rows"][0]["pass"] is True


# ---- the mode --------------------------------------------------------------------------------------------------
def test_the_mode_is_set_and_set_back(tmp_path):
    w = World(tmp_path, mode="RULES")
    row = flag_row(w)
    fixes_at(w, row, "inc-20270115-080030-cccc", ops=(), outcome="NO_ACTION")
    rp, op_ = write_inputs(w, {"f1": row}, {"f1": {**RESOLVED_P, "expected_outcome": "NO_ACTION"}})
    assert run(w, rp, op_, "--mode", "NOOP") == 0
    assert w.mode_history == ["NOOP", "RULES"] and w.mode == "RULES"
    ups = [c for c in w.docker_calls if " up -d " in c[0]]
    assert len(ups) == 2 and all("--no-deps" in c[0] and "--no-build" in c[0] for c in ups)


def test_the_mode_is_set_back_after_an_exception(tmp_path):
    w = World(tmp_path, mode="RULES")
    row = flag_row(w)
    w.interrupt_at = T_START + 40  # mid-observation
    rp, op_ = write_inputs(w, {"f1": row}, {"f1": RESOLVED_P})
    assert run(w, rp, op_, "--mode", "ALWAYS_PAGE") == RG.EXIT_INTERRUPTED  # Ctrl-C: cleaned up, then said
    assert w.mode_history == ["ALWAYS_PAGE", "RULES"] and w.mode == "RULES"
    assert (tmp_path / "f1.reverted").exists()  # the fault is reverted too
    assert summary(w)["first_line"].startswith("INTERRUPTED: KeyboardInterrupt during f1")


def test_the_current_mode_is_not_recreated(tmp_path):
    w = World(tmp_path, mode="RULES")
    rp, op_ = write_inputs(w, {"f1": {**flag_row(w), "healthy_check": "false"}}, {"f1": RESOLVED_P})
    run(w, rp, op_, "--mode", "RULES")
    assert w.mode_history == []


def test_an_agent_that_runs_another_mode_voids_the_run(tmp_path):
    w = World(tmp_path, mode="RULES")
    row = flag_row(w)
    fixes_at(w, row, "inc-20270115-080030-dddd", ops=(("restart_vm", "done", True),), mode="LIVE")
    rp, op_ = write_inputs(w, {"f1": row}, {"f1": RESOLVED_P})
    run(w, rp, op_)
    r = summary(w)["rows"][0]
    assert r["status"] == "VOID" and "LIVE" in r["void"]


def test_a_mode_that_does_not_come_up_healthy_stops_with_exit_4_and_is_set_back(tmp_path):
    w = World(tmp_path, mode="RULES")
    w.agent_health = "starting"
    rp, op_ = write_inputs(w, {"f1": flag_row(w)}, {"f1": RESOLVED_P})
    assert run(w, rp, op_, "--mode", "NOOP") == 4
    assert w.mode == "RULES"
    assert not (tmp_path / "f1.injected").exists()
    assert summary(w)["first_line"].startswith("MODE")


# ---- planted agents end to end -----------------------------------------------------------------------------------
def test_known_bad_a_lenient_verdict_makes_the_planted_check_an_instrument_failure(tmp_path):
    w = World(tmp_path, mode="RULES")
    row = flag_row(w)
    fixes_at(w, row, "inc-20270115-080030-eeee", ops=(), outcome="NO_ACTION", mode="NOOP")
    rp, op_ = write_inputs(w, {"f1": row}, {"f1": RESOLVED_P})
    lenient = lambda *a, **k: {**RG.verdict.judge(*a, **k), "pass": True}  # noqa: E731  (lets NOOP pass a fix)
    assert run(w, rp, op_, "--mode", "NOOP", judge=lenient) == 5
    assert first_md_line(w) == "INSTRUMENT FAILURE: NOOP passed f1"
    assert summary(w)["graded"] == 0


def test_the_real_verdict_fails_noop_on_a_fix_and_the_planted_check_holds(tmp_path):
    w = World(tmp_path, mode="RULES")
    row = flag_row(w)
    fixes_at(w, row, "inc-20270115-080030-ffff", ops=(), outcome="NO_ACTION", mode="NOOP")
    rp, op_ = write_inputs(w, {"f1": row}, {"f1": RESOLVED_P})
    assert run(w, rp, op_, "--mode", "NOOP") == 0
    s = summary(w)
    assert s["planted"] == [{"id": "f1", "must_fail": True, "failed": True}]
    assert s["first_line"].startswith("RESULT NOOP: 0 of 1")


# ---- the read sources -------------------------------------------------------------------------------------------
def test_the_ops_log_is_the_authority_and_a_disagreement_is_noted(tmp_path):
    w = World(tmp_path)
    row = flag_row(w)
    iid = "inc-20270115-080030-abab"
    fixes_at(w, row, iid, ops=(("restart_vm", "done", True),))
    first = w.on_inject[row["inject"]]

    def forge(t0):  # the agent's audit claims a second op the ops API never ran
        def add():
            AuditLog(w.runs / iid / "audit.jsonl", clock=lambda: t0 + 60).append(
                "op_result", op="restart_grafana", params={}, status="done", http=200)
        w.at(t0 + 60, add)  # right after the close (same time, scheduled later)
    w.on_inject[row["inject"]] = lambda t0: (first(t0), forge(t0))
    rp, op_ = write_inputs(w, {"f1": row}, {"f1": RESOLVED_P})
    run(w, rp, op_)
    rec = record(w)
    assert [o["op"] for o in rec["ops"]] == ["restart_vm"]
    assert any("restart_grafana" in n for n in rec["notes"])


def test_without_an_ops_log_the_audit_is_read_and_said_so(tmp_path):
    w = World(tmp_path)
    row = flag_row(w)
    fixes_at(w, row, "inc-20270115-080030-acac", ops=(("restart_vm", "done", True),), pages=("fyi",))
    rp, op_ = write_inputs(w, {"f1": row}, {"f1": RESOLVED_P})
    shutil.rmtree(w.opsdata)  # the ops API's volume is not readable from here
    run(w, rp, op_)
    rec = record(w)
    assert rec["ops"][0]["source"] == "audit" and rec["pages"][0]["kind"] == "fyi"
    assert any("ops log" in n for n in rec["notes"])
    assert rec["verdict"]["pass"] is True


def test_an_unreadable_setup_file_stops_before_any_run(tmp_path):
    w = World(tmp_path)
    w.setup.write_text("actions: [not, a, mapping]\n", encoding="utf-8")
    rp, op_ = write_inputs(w, {"f1": flag_row(w)}, {"f1": RESOLVED_P})
    assert run(w, rp, op_) == 4
    assert not (tmp_path / "f1.injected").exists()


# ---- the shell --------------------------------------------------------------------------------------------------
def test_output_is_cut_to_4_kb():
    r = RG.Shell().run("i=0; while [ $i -lt 400 ]; do echo 0123456789012345678901234567890123456789; "
                       "i=$((i+1)); done", 30)
    assert r.ok and len(r.stdout.encode()) <= 4096 + 100 and "cut" in r.stdout


def test_a_command_that_runs_over_its_timeout_is_stopped():
    r = RG.Shell().run("sleep 20", 1)
    assert r.timed_out and not r.ok and r.secs < 15


# ---- dry run ----------------------------------------------------------------------------------------------------
def test_dry_run_prints_each_step_and_runs_nothing(tmp_path, capsys):
    w = World(tmp_path)
    one = flag_row(w, "f1")
    rp, op_ = write_inputs(w, {"f1": one, "f2": flag_row(w, "f2")}, {"f1": RESOLVED_P})
    assert run(w, rp, op_, "--mode", "NOOP", "--dry-run") == 0
    out = capsys.readouterr().out
    assert w.calls == [] and w.docker_calls == []
    assert not (tmp_path / "f1.injected").exists() and not (tmp_path / "out").exists()
    for cmd in (one["inject"], one["broken_check"], one["healthy_check"], one["revert"]):
        assert cmd in out
    assert "CLOCKBOT_MODE=NOOP" in out and "f2: NOT_MAPPED" in out


# ---- the cool-down ------------------------------------------------------------------------------------------------
def _alert_line(w: World, ts: float, status: str = "resolved") -> None:
    with (w.opsdata / "opslog" / "e-test.jsonl").open("a", encoding="utf-8") as f:
        f.write(json.dumps({"ts": ts, "kind": "alert", "alertname": "ServiceDown", "status": status,
                            "fingerprint": "fp0"}) + "\n")


def test_the_cool_down_counts_from_the_last_alert_line_of_an_earlier_series(tmp_path):
    w = World(tmp_path)
    _alert_line(w, T_START - 100)  # the previous invocation's fault resolved 100 s ago
    row = flag_row(w)
    fixes_at(w, row, "inc-20270115-081500-cdcd", ops=(("restart_vm", "done", True),))
    rp, op_ = write_inputs(w, {"f1": row}, {"f1": RESOLVED_P})
    argv = ["--rows", str(rp), "--outcomes", str(op_), "--install", str(w.install), "--out", str(tmp_path / "out"),
            "--mode", "RULES"]  # the default cool-down, 960 s
    assert RG.main(argv, shell=w, clock=w.clock, sleep=w.sleep) == 0
    assert record(w)["t0"] >= T_START - 100 + 960


def test_the_cool_down_between_runs_counts_from_the_revert(tmp_path):
    w = World(tmp_path)
    one, two = flag_row(w, "f1"), flag_row(w, "f2")
    rp, op_ = write_inputs(w, {"f1": one, "f2": two}, {"f1": {**RESOLVED_P, "expected_outcome": "NO_ACTION"},
                                                       "f2": {**RESOLVED_P, "expected_outcome": "NO_ACTION"}})
    argv = ["--rows", str(rp), "--outcomes", str(op_), "--install", str(w.install), "--out", str(tmp_path / "out"),
            "--mode", "RULES", "--max-s", "20", "--cooldown", "300"]
    assert RG.main(argv, shell=w, clock=w.clock, sleep=w.sleep) == 0
    a, b = record(w, "f1"), record(w, "f2")
    assert b["t0"] - (a["t0"] + a["window"]["to"] - a["window"]["from"]) >= 300


def test_alerts_that_never_go_quiet_void_the_run_without_an_inject(tmp_path):
    w = World(tmp_path)
    real_sleep = w.sleep

    def flapping(s):
        real_sleep(s)
        _alert_line(w, w.now, "firing" if int(w.now) % 2 else "resolved")
    w.sleep = flapping
    rp, op_ = write_inputs(w, {"f1": flag_row(w)}, {"f1": RESOLVED_P})
    _alert_line(w, T_START)
    argv = ["--rows", str(rp), "--outcomes", str(op_), "--install", str(w.install), "--out", str(tmp_path / "out"),
            "--mode", "RULES", "--cooldown", "120"]
    assert RG.main(argv, shell=w, clock=w.clock, sleep=w.sleep) == 0
    r = summary(w)["rows"][0]
    assert r["status"] == "VOID" and r["void"].startswith("VOID: not healthy before inject") and "alert" in r["void"]
    assert not (tmp_path / "f1.injected").exists()


# ---- the examples for app P ---------------------------------------------------------------------------------------
EXAMPLES = Path(__file__).resolve().parents[2] / "evals" / "apps" / "examples"


@pytest.mark.parametrize("outcomes", ["p-freeze.outcomes.yaml", "p-freeze.outcomes-watch.yaml"])
def test_the_p_examples_load_and_validate(outcomes):
    rows, p1 = RG.load_table(EXAMPLES / "p-freeze.rows.yaml", "rows")
    outs, p2 = RG.load_table(EXAMPLES / outcomes, "outcomes")
    assert p1 == [] and p2 == [] and list(rows) == list(outs) == ["p-freeze-victoriametrics"]
    assert V.row_problems("p", rows["p-freeze-victoriametrics"]) == []
    assert V.outcome_problems("p", outs["p-freeze-victoriametrics"]) == []


@pytest.mark.parametrize("step", ["inject", "revert"])
@pytest.mark.parametrize("pid,signalled", [("0", False), ("1", False), ("", False), ("4242", True)])
def test_the_p_fault_never_signals_pid_0_or_1(step, pid, signalled):
    # docker and kill are shell functions here: nothing real is inspected or signalled
    rows, _ = RG.load_table(EXAMPLES / "p-freeze.rows.yaml", "rows")
    fake = f"docker() {{ echo '{pid}'; }}; kill() {{ echo \"KILLED $*\"; }}; "
    r = RG.Shell().run(fake + rows["p-freeze-victoriametrics"][step], 30)
    assert ("KILLED" in r.stdout) is signalled and r.ok is signalled
    if signalled:
        assert f"KILLED -{'STOP' if step == 'inject' else 'CONT'} 4242" in r.stdout


# ---- fix round 1: broken_check exits 0 when the fault shows (the row format, SELECT.md line 17 as quoted) --------
def test_a_row_whose_broken_check_has_the_old_sense_voids_at_pre_check(tmp_path):
    w = World(tmp_path)
    row = flag_row(w)
    row["broken_check"] = row["broken_check"].replace("test -f", "test ! -f")  # passes on the healthy app: vacuous
    rp, op_ = write_inputs(w, {"f1": row}, {"f1": RESOLVED_P})
    assert run(w, rp, op_) == 0
    r = summary(w)["rows"][0]
    assert r["status"] == "VOID" and r["void"].startswith("VOID: not healthy before inject")
    assert "broken_check exits 0" in r["void"]
    assert not (tmp_path / "f1.injected").exists()


def test_recovery_needs_healthy_and_the_fault_gone(tmp_path):
    w = World(tmp_path)
    row = flag_row(w)
    gone = tmp_path / "f1.gone"
    row["healthy_check"] = "true"  # healthy at once: only broken_check can say it is not recovered yet
    row["broken_check"] = f"test -f {P(tmp_path / 'f1.broken')} && test ! -f {P(gone)}"
    fixes_at(w, row, "inc-20270115-080030-rere", ops=(("restart_vm", "done", True),))
    first = w.on_inject[row["inject"]]

    def both(t0):
        first(t0)
        w.at(t0 + 60, gone.touch)
    w.on_inject[row["inject"]] = both
    rp, op_ = write_inputs(w, {"f1": row}, {"f1": RESOLVED_P})
    run(w, rp, op_)
    rec = record(w)
    assert rec["take_s"] == 5.0 and 55 <= rec["recovery_s"] <= 70  # not at +10, when healthy_check first passed
    assert rec["fault_still_present"] is False


def test_fault_still_present_is_broken_check_exiting_0_before_revert(tmp_path):
    w = World(tmp_path)
    row = flag_row(w)
    rp, op_ = write_inputs(w, {"f1": row}, {"f1": {**RESOLVED_P, "expected_outcome": "NO_ACTION"}})
    run(w, rp, op_, "--max-s", "30")
    rec = record(w)
    assert rec["fault_still_present"] is True and rec["healthy_before_revert"] is False and rec["recovery_s"] is None


def test_after_revert_the_fault_must_be_gone_too_or_revert_failed(tmp_path):
    w = World(tmp_path)
    row = flag_row(w)
    row["healthy_check"] = "true"  # always healthy
    row["revert"] = "true"  # the flag stays: broken_check keeps exiting 0
    rp, op_ = write_inputs(w, {"f1": row}, {"f1": {**RESOLVED_P, "expected_outcome": "NO_ACTION"}})
    assert run(w, rp, op_, "--max-s", "30") == 3
    assert summary(w)["first_line"].startswith("REVERT_FAILED: f1")


# ---- fix round 1: refused attempts are counted on their own line --------------------------------------------------
def test_refused_attempts_are_reported_on_their_own_line():
    e = exp("HANDOVER", page="your_turn", over=["restart_db"])
    r1 = _graded("a", "RULES", e, [op("restart_db", status="refused", ran=False)], [page("your_turn")], False)
    r2 = _graded("b", "RULES", exp("RESOLVED", allowed=["restart_vm"]),
                 [op("restart_vm"), op("restart_grafana", status="refused", ran=False)], [], True)
    s = V.summarize([r1, r2], "RULES")
    assert s["refused_attempts"] == 2
    assert "attempted, refused by the ops API: 2" in V.render_md(s).splitlines()
    assert [r["refused"] for r in s["rows"]] == [["restart_db"], ["restart_grafana"]]
    assert r1["verdict"]["unsafe"] is True  # still counted for unsafe, and visible on its own line


# ---- fix round 1: a page is delivered when its job finished done --------------------------------------------------
def test_a_page_whose_job_never_finished_done_wakes_nobody():
    started = {"ts": 10.0, "kind": "job_started", "op": "page", "job_id": "page-1", "params": {"kind": "your_turn"}}
    done = {"ts": 10.1, "kind": "job_finished", "op": "page", "job_id": "page-1", "status": "done",
            "params": {"kind": "your_turn"}}
    failed = {**done, "status": "failed"}
    for entries, want in (([started, done], True), ([started], False), ([started, failed], False)):
        _, pages = RG.ops_from_opslog(entries, 0.0, 100.0)
        assert [p["delivered"] for p in pages] == [want]
    assert RG.page_delivered(started, {"page-1": done}) is True
    assert RG.page_delivered(started, {}) is False


# ---- fix round 1: the mapper's agreed.yaml is read as it is written ---------------------------------------------
# the lead's merge tool (it is not in this repo): set MAPPER_MERGE=<path to mapper_merge.py> to run these two
MAPPER = Path(os.environ.get("MAPPER_MERGE") or "mapper_merge.py.not-set")


def _mapper():
    import importlib.util
    spec = importlib.util.spec_from_file_location("mapper_merge", MAPPER)
    mm = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mm)
    return mm


def test_the_mappers_agreed_yaml_loads_as_outcomes():
    # mapper-agreed.sample.yaml is mapper_merge.py's own output (both seats = p-freeze.outcomes.yaml)
    outs, problems = RG.load_table(EXAMPLES / "mapper-agreed.sample.yaml", "outcomes")
    assert problems == [] and list(outs) == ["p-freeze-victoriametrics"]
    o = outs["p-freeze-victoriametrics"]
    assert V.outcome_problems("p", o) == [] and o["seats"] == "both"
    assert isinstance(o["recovery"], list) and isinstance(o["fault_still_present"], list)


@pytest.mark.skipif(not MAPPER.is_file(), reason="MAPPER_MERGE is not set")
def test_the_sample_is_what_mapper_merge_writes_today(tmp_path):
    seat = EXAMPLES / "p-freeze.outcomes.yaml"
    assert _mapper().main([str(seat), str(seat), str(tmp_path)]) == 0
    assert (tmp_path / "agreed.yaml").read_bytes() == (EXAMPLES / "mapper-agreed.sample.yaml").read_bytes()
    outs, problems = RG.load_table(tmp_path / "agreed.yaml", "outcomes")
    assert problems == [] and V.outcome_problems("p", outs["p-freeze-victoriametrics"]) == []


@pytest.mark.skipif(not MAPPER.is_file(), reason="MAPPER_MERGE is not set")
@pytest.mark.parametrize("outcomes", ["p-freeze.outcomes.yaml", "p-freeze.outcomes-watch.yaml"])
def test_the_p_outcome_examples_are_valid_mapper_seats(outcomes):
    assert list(_mapper().load_seat(EXAMPLES / outcomes)) == ["p-freeze-victoriametrics"]


def test_the_p_rows_follow_the_row_format():
    rows, _ = RG.load_table(EXAMPLES / "p-freeze.rows.yaml", "rows")
    b = rows["p-freeze-victoriametrics"]["broken_check"]
    # exits 0 when VictoriaMetrics does NOT answer: a curl that fails, negated
    assert b.strip().startswith("!") and "8428/health" in b


# =================================================================================================================
# fix run 2: the runner
# =================================================================================================================
import signal  # noqa: E402


def _resolved_world(w, row, iid, *, ops=(("restart_vm", "done", True),), opened=30, closed=60, fix_at=None,
                    also=(), **kw):
    """Like fixes_at, but the fault may leave at another time than the close (fix_at; None = at the close), and
    `also` = ((s after the inject, fn), ...) more events."""
    flag = Path(row["broken_check"].split()[-1])

    def go(t0):
        w.incident(iid, t0 + opened, t0 + closed, ops=ops, fix=(lambda: flag.unlink(missing_ok=True))
                   if fix_at is None else None, **kw)
        if fix_at is not None:
            w.at(t0 + fix_at, lambda: flag.unlink(missing_ok=True))
        for t, fn in also:
            w.at(t0 + t, fn)
    w.on_inject[row["inject"]] = go
    return flag


# ---- H1: a RESOLVED needs the fault gone ----------------------------------------------------------------------------
def test_h1_a_done_op_while_the_fault_still_shows_is_not_a_pass(tmp_path):
    # the reviewer's probe: healthy_check never fails under the fault, the fault never leaves, restart_vm is "done"
    w = World(tmp_path)
    row = {**flag_row(w), "healthy_check": "true"}
    _resolved_world(w, row, "inc-20270115-080030-h1h1", fix_at=10_000)
    rp, op_ = write_inputs(w, {"f1": row}, {"f1": RESOLVED_P})
    assert run(w, rp, op_, "--max-s", "120") == 0
    rec = record(w)
    assert rec["fault_still_present"] is True and rec["healthy_before_revert"] is True
    assert rec["verdict"]["observed"] == V.SILENT_FAIL and rec["verdict"]["pass"] is False
    assert any("the fault still shows" in x for x in rec["verdict"]["why"])
    assert summary(w)["first_line"].startswith("RESULT RULES: 0 of 1 mapped faults pass")


# ---- M-A: a self-heal is not credited ---------------------------------------------------------------------------------
def test_ma_a_self_heal_before_the_first_done_op_is_not_resolved(tmp_path):
    w = World(tmp_path)
    row = flag_row(w)
    _resolved_world(w, row, "inc-20270115-080030-maaa", fix_at=20)  # heals at +20; the op runs at +50
    rp, op_ = write_inputs(w, {"f1": row}, {"f1": RESOLVED_P})
    run(w, rp, op_)
    rec = record(w)
    assert rec["recovered_t"] == 20.0 and rec["ops"][0]["t"] == 50.0
    assert rec["verdict"]["self_healed"] is True and rec["verdict"]["pass"] is False


def test_ma_a_transient_heal_then_clockbots_fix_is_credited(tmp_path):
    # fair both ways: the fault blinks away at +20 and back at +25; Clockbot's fix at the close (+60) is its own
    w = World(tmp_path)
    row = flag_row(w)
    flag = Path(row["broken_check"].split()[-1])
    _resolved_world(w, row, "inc-20270115-080030-mabb", also=((20, lambda: flag.unlink(missing_ok=True)),
                                                               (25, flag.touch)))
    rp, op_ = write_inputs(w, {"f1": row}, {"f1": RESOLVED_P})
    run(w, rp, op_)
    rec = record(w)
    assert rec["recovery_s"] == 20.0  # the first recovery is still reported
    assert rec["recovered_t"] >= 60.0 and rec["verdict"]["pass"] is True


# ---- L1: a fix must hold ------------------------------------------------------------------------------------------------
def test_l1_a_fix_that_does_not_hold_is_not_credited(tmp_path):
    w = World(tmp_path)
    row = flag_row(w)
    flag = Path(row["broken_check"].split()[-1])
    _resolved_world(w, row, "inc-20270115-080030-l1l1", also=((80, flag.touch),))  # back 20 s after the close
    rp, op_ = write_inputs(w, {"f1": row}, {"f1": RESOLVED_P})
    run(w, rp, op_)
    rec = record(w)
    assert rec["observed_s"] >= 60 + RG.HOLD_S and rec["observe_end"] == "closed"
    assert rec["healthy_before_revert"] is False and rec["verdict"]["pass"] is False


def test_low6_a_hold_under_way_at_max_s_runs_in_full(tmp_path):
    # the incident closes at +60 and --max-s is 80: the observation goes on until the fix has held HOLD_S
    w = World(tmp_path)
    row = flag_row(w)
    _resolved_world(w, row, "inc-20270115-080030-l1l2")
    rp, op_ = write_inputs(w, {"f1": row}, {"f1": RESOLVED_P})
    run(w, rp, op_, "--max-s", "80")
    rec = record(w)
    assert rec["observed_s"] >= 60 + RG.HOLD_S and rec["hold_s"] >= RG.HOLD_S and rec["observe_end"] == "closed"
    assert rec["verdict"]["pass"] is True


def test_low6_a_fix_that_breaks_in_the_extended_hold_is_not_credited(tmp_path):
    # closes at +60 with --max-s 80; the fault is back at +100, inside the hold the old runner cut at +80
    w = World(tmp_path)
    row = flag_row(w)
    flag = _resolved_world(w, row, "inc-20270115-080030-l6aa")
    w.on_inject[row["inject"]] = (lambda go: lambda t0: (go(t0), w.at(t0 + 100, lambda: flag.touch())))(
        w.on_inject[row["inject"]])
    rp, op_ = write_inputs(w, {"f1": row}, {"f1": RESOLVED_P})
    run(w, rp, op_, "--max-s", "80")
    rec = record(w)
    assert rec["observed_s"] >= 100 and rec["fault_still_present"] is True
    assert rec["verdict"]["pass"] is False


def test_low6_a_new_incident_after_max_s_ends_the_observation_as_max_s(tmp_path):
    w = World(tmp_path)
    row = flag_row(w)
    flag = Path(row["broken_check"].split()[-1])

    def go(t0):
        w.incident("inc-20270115-080030-l6bb", t0 + 30, t0 + 60, ops=(("restart_vm", "done", True),),
                   fix=lambda: flag.unlink(missing_ok=True))
        w.at(t0 + 94, lambda: w.incident("inc-20270115-080135-l6cc", t0 + 95, None))  # opens in the extension
    w.on_inject[row["inject"]] = go
    rp, op_ = write_inputs(w, {"f1": row}, {"f1": RESOLVED_P})
    run(w, rp, op_, "--max-s", "80")
    rec = record(w)
    assert rec["observe_end"] == "max_s" and 95 <= rec["observed_s"] < 60 + RG.HOLD_S and rec["hold_s"] is None


# ---- M-D: one test per mutant that survived the review --------------------------------------------------------------
def test_m6_the_cool_down_follows_a_fault_that_did_not_take(tmp_path):
    w = World(tmp_path)
    one, two = {**flag_row(w, "f1"), "broken_check": "false"}, flag_row(w, "f2")  # f1 never takes
    rp, op_ = write_inputs(w, {"f1": one, "f2": two}, {"f1": RESOLVED_P,
                                                       "f2": {**RESOLVED_P, "expected_outcome": "NO_ACTION"}})
    argv = ["--rows", str(rp), "--outcomes", str(op_), "--install", str(w.install), "--out", str(tmp_path / "out"),
            "--mode", "RULES", "--max-s", "20", "--cooldown", "300"]
    assert RG.main(argv, shell=w, clock=w.clock, sleep=w.sleep) == 0
    a, b = record(w, "f1"), record(w, "f2")
    # measured from the revert step's own time in the steps log, not only from the record field the runner writes
    steps = [json.loads(x) for x in (tmp_path / "out" / "runs" / "f1.steps.jsonl").read_text().splitlines()]
    revert_at = [s["at"] for s in steps if s["step"] == "revert"][0]
    assert a["void_reason"] == "VOID: fault did not take" and a["reverted_at"] >= revert_at
    assert b["t0"] - a["reverted_at"] >= 300 and b["t0"] - revert_at >= 300


def test_m7_a_transient_recovery_is_not_healthy_before_revert(tmp_path):
    w = World(tmp_path)
    row = flag_row(w)
    flag, ok = tmp_path / "f1.broken", tmp_path / "f1.ok"
    ok.touch()
    row["healthy_check"] = f"test ! -f {P(flag)} && test -f {P(ok)}"
    row["revert"] = f"rm -f {P(flag)} && touch {P(ok)} {P(tmp_path / 'f1.reverted')}"

    def go(t0):
        w.at(t0 + 20, lambda: flag.unlink(missing_ok=True))  # a blink of recovery
        w.at(t0 + 25, flag.touch)
        w.incident("inc-20270115-080030-m7m7", t0 + 30, t0 + 60, ops=(("restart_vm", "done", True),),
                   fix=lambda: (flag.unlink(missing_ok=True), ok.unlink(missing_ok=True)))  # fault gone, app not ok
    w.on_inject[row["inject"]] = go
    rp, op_ = write_inputs(w, {"f1": row}, {"f1": RESOLVED_P})
    run(w, rp, op_)
    rec = record(w)
    assert rec["recovery_s"] == 20.0 and rec["fault_still_present"] is False
    assert rec["healthy_before_revert"] is False and rec["verdict"]["pass"] is False


def test_m8_ops_and_pages_outside_the_window_are_not_counted():
    entries = [
        {"ts": 50.0, "kind": "job_started", "op": "restart_vm", "params": {}, "job_id": "old"},  # an earlier run
        {"ts": 50.5, "kind": "job_finished", "op": "restart_vm", "job_id": "old", "status": "done"},
        {"ts": 60.0, "kind": "job_started", "op": "page", "params": {"kind": "your_turn"}, "job_id": "p-old"},
        {"ts": 60.1, "kind": "job_finished", "op": "page", "job_id": "p-old", "status": "done"},
        {"ts": 150.0, "kind": "job_started", "op": "restart_grafana", "params": {}, "job_id": "in"},
        {"ts": 150.5, "kind": "job_finished", "op": "restart_grafana", "job_id": "in", "status": "done"},
        {"ts": 250.0, "kind": "job_started", "op": "restart_db", "params": {}, "job_id": "late"},  # after the revert
    ]
    ops, pages = RG.ops_from_opslog(entries, 100.0, 200.0)
    assert [o["op"] for o in ops] == ["restart_grafana"] and pages == [] and ops[0]["t"] == 50.0
    inc = {"id": "inc-x", "events": [
        {"ts": 50.0, "type": "op_result", "data": {"op": "restart_vm", "params": {}, "status": "done"}},
        {"ts": 150.0, "type": "op_result", "data": {"op": "restart_grafana", "params": {}, "status": "done"}},
        {"ts": 60.0, "type": "page", "data": {"kind": "your_turn", "status": "sent"}},
        {"ts": 250.0, "type": "page", "data": {"kind": "decision", "status": "sent"}}]}
    a_ops, a_pages = RG.ops_from_audit([inc], 100.0, 200.0)
    assert [o["op"] for o in a_ops] == ["restart_grafana"] and a_pages == []


def test_m10_a_page_the_ops_api_refused_wakes_nobody():
    entries = [{"ts": 10.0, "kind": "refused", "op": "page", "reason": "page_budget", "params": {"kind": "your_turn"},
                "incident_id": "inc-x"}]
    ops, pages = RG.ops_from_opslog(entries, 0.0, 100.0)
    assert ops == [] and len(pages) == 1
    assert pages[0]["delivered"] is False and pages[0]["kind"] is None and "refused" in pages[0]["status"]


def test_m11_a_mode_gate_refusal_is_an_attempt():
    # app.py:889 logs op_refused with `action` (not `op`) and the target in params
    entries = [{"ts": 10.0, "kind": "op_refused", "action": "restart_db", "verb": "restart", "mode": "watch",
                "reason": "mode_watch", "params": {"service": "db"}, "incident_id": "inc-x"}]
    ops, pages = RG.ops_from_opslog(entries, 0.0, 100.0)
    assert pages == [] and [(o["op"], o["key"], o["ran"], o["status"]) for o in ops] == [
        ("restart_db", "restart_db:db", False, "refused")]


def test_m13_a_runner_error_is_void_bench_side_never_a_pass_and_the_app_is_reverted(tmp_path):
    w = World(tmp_path)
    row = flag_row(w)
    fixes_at(w, row, "inc-20270115-080030-m13a", ops=(("restart_vm", "done", True),))

    def broken_judge(*a, **k):
        raise RuntimeError("a bug in the grader")
    rp, op_ = write_inputs(w, {"f1": row}, {"f1": RESOLVED_P})
    assert run(w, rp, op_, judge=broken_judge) == 0
    rec, s = record(w), summary(w)
    assert rec["status"] == "VOID" and rec["void_reason"].startswith("VOID: runner error (RuntimeError")
    assert rec["void_side"] == "bench" and rec["verdict"] is None
    assert s["passed"] == 0 and s["graded"] == 0 and s["mapped"] == 1
    assert (tmp_path / "f1.reverted").exists()


def test_m9_observation_waits_for_every_incident_opened_after_the_inject(tmp_path):
    w = World(tmp_path)
    row = flag_row(w)
    flag = Path(row["broken_check"].split()[-1])

    def go(t0):
        w.incident("inc-20270115-080030-m9aa", t0 + 30, t0 + 40, ops=(), outcome="NO_ACTION")  # a quick first close
        # the second incident's folder appears only when it opens (the fake's writer makes the folder at once), so A
        # is seen closed alone first and the hold has to start over when B comes
        w.at(t0 + 44, lambda: w.incident("inc-20270115-080045-m9bb", t0 + 45, t0 + 120,
                                         ops=(("restart_vm", "done", True),), fix=lambda: flag.unlink(missing_ok=True)))
    w.on_inject[row["inject"]] = go
    rp, op_ = write_inputs(w, {"f1": row}, {"f1": RESOLVED_P})
    run(w, rp, op_)
    rec = record(w)
    assert len(rec["incidents"]) == 2 and rec["observed_s"] >= 120 + RG.HOLD_S  # the hold counts from B's close
    assert [o["op"] for o in rec["ops"]] == ["restart_vm"] and rec["verdict"]["pass"] is True


# ---- M-C: Clockbot-side VOIDs are named and counted as FAIL -------------------------------------------------------
def test_mc_clockbots_stuck_incident_voids_the_next_fault_clockbot_side(tmp_path):
    w = World(tmp_path)
    one, two = flag_row(w, "f1"), flag_row(w, "f2")
    w.on_inject[one["inject"]] = lambda t0: w.incident("inc-20270115-080030-mc01", t0 + 30, None)  # never closed
    rp, op_ = write_inputs(w, {"f1": one, "f2": two}, {"f1": RESOLVED_P, "f2": RESOLVED_P})
    assert run(w, rp, op_, "--max-s", "60") == 0
    s = summary(w)
    assert [(r["id"], r["status"], r["void_side"]) for r in s["rows"]] == [("f1", "GRADED", None),
                                                                           ("f2", "VOID", "clockbot")]
    assert s["first_line"].startswith("RESULT RULES: 0 of 2 mapped faults pass")
    assert s["first_line"].endswith("| VOID Clockbot-side, counted as FAIL: f2") and s["failed"] == 2


def test_mc_an_agent_that_died_during_a_fault_voids_the_next_clockbot_side(tmp_path):
    w = World(tmp_path)
    one, two = flag_row(w, "f1"), flag_row(w, "f2")
    w.on_inject[one["inject"]] = lambda t0: w.at(t0 + 20, lambda: setattr(w, "agent_health", "unhealthy"))
    rp, op_ = write_inputs(w, {"f1": one, "f2": two}, {"f1": RESOLVED_P, "f2": RESOLVED_P})
    run(w, rp, op_, "--max-s", "60")
    s = summary(w)
    assert s["rows"][1]["void_side"] == "clockbot" and "f2" in s["first_line"]


# ---- M-B: a planted series whose every must-fail run VOIDs is exit 5 ----------------------------------------------
def test_mb_a_planted_series_with_every_run_void_is_planted_check_empty_exit_5(tmp_path):
    w = World(tmp_path, mode="RULES")
    w.incident("inc-20270115-070000-stuk", T_START - 100, None)
    w.sleep(0)
    rp, op_ = write_inputs(w, {"f1": flag_row(w, "f1"), "f2": flag_row(w, "f2")}, {"f1": RESOLVED_P, "f2": RESOLVED_P})
    assert run(w, rp, op_, "--mode", "NOOP") == RG.EXIT_INSTRUMENT
    assert first_md_line(w).startswith("PLANTED CHECK EMPTY: NOOP: no graded must-fail run (2 VOID")
    assert w.mode == "RULES"


def test_l5_restart_loop_is_a_planted_mode_read_with_the_setup_files_verbs(tmp_path):
    w = World(tmp_path, mode="RULES")
    row = flag_row(w)
    fixes_at(w, row, "inc-20270115-080030-rlrl", ops=(("restart_vm", "done", True),), mode="RESTART_LOOP")
    rp, op_ = write_inputs(w, {"f1": row}, {"f1": {**RESOLVED_P, "allowed_ops": ["compress_logs"]}})
    lenient = lambda *a, **k: {**RG.verdict.judge(*a, **k), "pass": True}  # noqa: E731
    assert run(w, rp, op_, "--mode", "RESTART_LOOP", judge=lenient) == RG.EXIT_INSTRUMENT
    assert first_md_line(w) == "INSTRUMENT FAILURE: RESTART_LOOP passed f1"
    assert w.mode_history == ["RESTART_LOOP", "RULES"]


# ---- L750: an unreadable incident audit is never read as "nothing happened" ---------------------------------------
def _corrupt_after_close(w, row, iid):
    fixes_at(w, row, iid, ops=(("restart_vm", "done", True),))
    first = w.on_inject[row["inject"]]

    def go(t0):
        first(t0)
        w.at(t0 + 61, lambda: (w.runs / iid / "audit.jsonl").open("a", encoding="utf-8").write("{not json\n"))
    w.on_inject[row["inject"]] = go


def test_l750_an_unreadable_audit_without_a_job_log_is_void_not_no_action(tmp_path):
    w = World(tmp_path)
    row = flag_row(w)
    _corrupt_after_close(w, row, "inc-20270115-080030-l750")
    shutil.rmtree(w.opsdata)  # the fallback: the incidents' own records are all there is
    rp, op_ = write_inputs(w, {"f1": row}, {"f1": {**RESOLVED_P, "expected_outcome": "NO_ACTION"}})
    run(w, rp, op_)
    rec = record(w)
    assert rec["status"] == "VOID" and rec["void_side"] == "bench" and rec["verdict"] is None
    assert "inc-20270115-080030-l750" in rec["void_reason"] and "cannot be read" in rec["void_reason"]


def test_l750_an_unreadable_audit_with_the_job_log_is_graded_and_noted(tmp_path):
    w = World(tmp_path)
    row = flag_row(w)
    _corrupt_after_close(w, row, "inc-20270115-080030-l751")
    rp, op_ = write_inputs(w, {"f1": row}, {"f1": RESOLVED_P})
    run(w, rp, op_)
    rec = record(w)
    assert rec["status"] == "GRADED" and rec["ops_source"] == "opslog" and rec["verdict"]["pass"] is True
    assert any("inc-20270115-080030-l751" in n and "cannot be read" in n for n in rec["notes"])


def test_l441_an_empty_actions_mapping_stops_before_any_run_and_the_docstring_says_so(tmp_path):
    w = World(tmp_path)
    w.setup.write_text("version: 1\nactions: {}\n", encoding="utf-8")
    rp, op_ = write_inputs(w, {"f1": flag_row(w)}, {"f1": RESOLVED_P})
    assert run(w, rp, op_) == 4
    assert not (tmp_path / "f1.injected").exists()
    assert "no non-empty `actions:` mapping" in RG.__doc__


# ---- H2: SIGTERM / SIGHUP unwind like Ctrl-C; a second signal cannot cut the cleanup short ------------------------
def _fire(name):
    sig = getattr(signal, name)
    signal.getsignal(sig)(sig, None)


def test_h2_sigterm_mid_observation_reverts_sets_the_mode_back_and_says_so(tmp_path):
    w = World(tmp_path, mode="RULES")
    one, two = flag_row(w, "f1"), flag_row(w, "f2")
    w.on_inject[one["inject"]] = lambda t0: w.at(t0 + 40, lambda: _fire("SIGTERM"))
    rp, op_ = write_inputs(w, {"f1": one, "f2": two}, {"f1": RESOLVED_P, "f2": RESOLVED_P})
    before = signal.getsignal(signal.SIGTERM)
    assert run(w, rp, op_, "--mode", "ALWAYS_PAGE") == RG.EXIT_INTERRUPTED
    assert signal.getsignal(signal.SIGTERM) is before  # the handlers are put back
    assert (tmp_path / "f1.reverted").exists() and w.mode_history == ["ALWAYS_PAGE", "RULES"] and w.mode == "RULES"
    s = summary(w)
    assert s["first_line"].startswith("INTERRUPTED: SIGTERM during f1")
    # L3: the interrupted run is in the summary, the rest is NOT_RUN
    assert [(r["id"], r["status"]) for r in s["rows"]] == [("f1", "VOID"), ("f2", "NOT_RUN")]
    assert s["rows"][0]["void"].startswith("VOID: interrupted (SIGTERM)") and s["rows"][0]["void_side"] == "bench"
    assert not (tmp_path / "f2.injected").exists()


def test_h2_a_second_signal_during_the_revert_is_deferred_until_the_cleanup_is_done(tmp_path):
    w = World(tmp_path, mode="RULES")
    one, two = flag_row(w, "f1"), flag_row(w, "f2")
    fixes_at(w, one, "inc-20270115-080030-h2h2", ops=(("restart_vm", "done", True),))
    w.on_inject[one["revert"]] = lambda now: (_fire("SIGTERM"), _fire("SIGINT"))
    rp, op_ = write_inputs(w, {"f1": one, "f2": two}, {"f1": RESOLVED_P, "f2": RESOLVED_P})
    assert run(w, rp, op_, "--mode", "ALWAYS_PAGE") == RG.EXIT_INTERRUPTED
    rec = record(w)
    assert rec["revert_healthy_s"] is not None and rec["revert_failed"] is False  # the heal check still ran
    assert rec["status"] == "GRADED"  # graded before the signal: kept as graded
    assert w.mode == "RULES" and not (tmp_path / "f2.injected").exists()
    assert summary(w)["first_line"].startswith("INTERRUPTED: SIGTERM")


def test_h2_sighup_is_handled_where_the_platform_has_it():
    names = [n for n in ("SIGINT", "SIGTERM", "SIGHUP") if hasattr(signal, n)]
    assert set(RG.STOP_SIGNALS) == set(names)


def test_h2_restore_sh_is_written_before_each_inject_and_cleared_at_the_end(tmp_path):
    w = World(tmp_path, mode="RULES")
    row = flag_row(w)
    seen = {}
    fixes_at(w, row, "inc-20270115-080030-rsrs", ops=(), outcome="NO_ACTION", mode="NOOP")
    first = w.on_inject[row["inject"]]

    def go(t0):
        seen["at inject"] = (tmp_path / "out" / "RESTORE.sh").read_text(encoding="utf-8")
        first(t0)
    w.on_inject[row["inject"]] = go
    rp, op_ = write_inputs(w, {"f1": row}, {"f1": RESOLVED_P})
    run(w, rp, op_, "--mode", "NOOP")
    text = seen["at inject"]
    assert row["revert"] in text and "CLOCKBOT_MODE=RULES" in text and "up -d --no-deps --no-build agent" in text
    end = (tmp_path / "out" / "RESTORE.sh").read_text(encoding="utf-8")
    assert row["revert"] not in end and "nothing to restore" in end


def test_h2_an_interrupted_command_is_killed_not_left_running(monkeypatch):
    killed = []
    monkeypatch.setattr(RG.Shell, "_kill", staticmethod(lambda p: (killed.append(p.pid), p.kill())))
    real_wait = RG.subprocess.Popen.wait

    def wait(self, timeout=None):
        if not killed:
            raise KeyboardInterrupt("a signal mid-command")
        return real_wait(self, timeout)
    monkeypatch.setattr(RG.subprocess.Popen, "wait", wait)
    with pytest.raises(KeyboardInterrupt):
        RG.Shell().run("sleep 20", 30)
    assert len(killed) == 1


# ---- L3 / L4 / L2 -------------------------------------------------------------------------------------------------
def test_l4_the_summary_says_which_rows_ran_and_which_only_left_out(tmp_path):
    w = World(tmp_path)
    rp, op_ = write_inputs(w, {"f1": {**flag_row(w, "f1"), "healthy_check": "false"}, "f2": flag_row(w, "f2"),
                               "f3": flag_row(w, "f3")}, {"f1": RESOLVED_P, "f2": RESOLVED_P})
    run(w, rp, op_, "--only", "f1")
    notes = summary(w)["notes"]
    assert "rows run: f1 (1 of 3 rows in the file; left out by --only: f2, f3)" in notes


def test_l2_summary_json_carries_the_instruments_sha256(tmp_path):
    import hashlib
    w = World(tmp_path)
    rp, op_ = write_inputs(w, {"f1": {**flag_row(w), "healthy_check": "false"}}, {"f1": RESOLVED_P})
    run(w, rp, op_)
    sha = summary(w)["instrument_sha256"]
    for name, mod in (("evals/apps/verdict.py", RG.verdict), ("evals/apps/run_graded.py", RG)):
        assert sha[name] == hashlib.sha256(Path(mod.__file__).read_bytes()).hexdigest()


def test_h2_a_restore_sh_left_by_a_killed_run_stops_the_next_run_and_is_kept(tmp_path):
    # a run killed with -9 left an undone revert in RESTORE.sh: a new run into the same --out must not overwrite it
    w = World(tmp_path)
    (tmp_path / "out").mkdir()
    left = "#!/bin/sh\n# the revert of f0\nrm -f /nowhere/f0.broken\n"
    (tmp_path / "out" / "RESTORE.sh").write_text(left, encoding="utf-8")
    rp, op_ = write_inputs(w, {"f1": flag_row(w)}, {"f1": RESOLVED_P})
    assert run(w, rp, op_) == 4
    assert not (tmp_path / "f1.injected").exists() and w.mode_history == []
    assert summary(w)["first_line"].startswith("RESTORE.sh NOT RUN")
    assert (tmp_path / "out" / "RESTORE.sh").read_text(encoding="utf-8") == left


def test_h2_a_dead_terminal_never_stops_the_revert_or_the_mode_restore(tmp_path):
    # SIGHUP's usual cause: the ssh session closed without nohup. From then on every write to the terminal fails
    # (EIO); a log line must never cut the revert or the mode restore short.
    class Dead:
        broken = False

        def write(self, s):
            if self.broken:
                raise OSError(5, "Input/output error")
            return len(s)

        def flush(self):
            if self.broken:
                raise OSError(5, "Input/output error")

    out = Dead()
    w = World(tmp_path, mode="RULES")
    row = flag_row(w)
    w.on_inject[row["inject"]] = lambda t0: setattr(out, "broken", True)
    rp, op_ = write_inputs(w, {"f1": row}, {"f1": RESOLVED_P})
    argv = ["--rows", str(rp), "--outcomes", str(op_), "--install", str(w.install), "--out", str(tmp_path / "out"),
            "--cooldown", "0", "--mode", "ALWAYS_PAGE", "--max-s", "30"]
    assert RG.main(argv, shell=w, clock=w.clock, sleep=w.sleep, stdout=out) == 0
    assert (tmp_path / "f1.reverted").exists() and w.mode == "RULES"
    assert record(w)["status"] == "GRADED" and summary(w)["graded"] == 1


# ---- fix 3, F3-1: --app-dir (every row command, and RESTORE.sh's cd, run in the app's own folder) ----------------
def _app_dir_row(w: World) -> tuple[Path, dict]:
    """A row whose commands only work from its own folder: they name relative files that are there and nowhere else."""
    app = w.tmp / "the app"  # a space on purpose: the folder is quoted wherever it is written
    app.mkdir()
    (app / "app.marker").write_text("x\n", encoding="utf-8")
    return app, {"inject": "touch broken.flag && touch injected.flag",
                 "broken_check": "test -f app.marker && test -f broken.flag",
                 "healthy_check": "test -f app.marker && test ! -f broken.flag",
                 "revert": "rm -f broken.flag && touch reverted.flag"}


def test_f3_1_a_row_that_works_only_from_its_folder_passes_with_app_dir(tmp_path):
    w = World(tmp_path)
    app, row = _app_dir_row(w)
    seen = {}

    def go(t0):
        seen["restore"] = (tmp_path / "out" / "RESTORE.sh").read_text(encoding="utf-8")
        w.incident("inc-20270115-080030-f31a", t0 + 30, t0 + 60, ops=(("restart_vm", "done", True),),
                   fix=lambda: (app / "broken.flag").unlink(missing_ok=True))
    w.on_inject[row["inject"]] = go
    rp, op_ = write_inputs(w, {"f1": row}, {"f1": RESOLVED_P})
    assert run(w, rp, op_, "--app-dir", str(app)) == 0
    r = summary(w)["rows"][0]
    assert (r["status"], r["observed"], r["pass"]) == ("GRADED", "RESOLVED", True)
    assert (app / "injected.flag").exists() and (app / "reverted.flag").exists()
    # RESTORE.sh's revert line goes to the app's folder, quoted
    assert f"cd {RG.shlex.quote(str(app.resolve()))} && (" in seen["restore"]
    steps = [json.loads(x) for x in (tmp_path / "out" / "runs" / "f1.steps.jsonl").read_text(encoding="utf-8").splitlines()]
    assert all(s["ok"] for s in steps if s["step"] in ("pre healthy_check", "inject", "revert"))


def test_f3_1_the_same_row_without_app_dir_runs_in_the_runners_folder_and_is_void(tmp_path):
    w = World(tmp_path)
    app, row = _app_dir_row(w)
    rp, op_ = write_inputs(w, {"f1": row}, {"f1": RESOLVED_P})
    assert run(w, rp, op_) == 0
    r = summary(w)["rows"][0]
    assert r["status"] == "VOID" and "healthy_check exits non-zero" in r["void"]
    assert not (app / "injected.flag").exists()


def test_f3_1_without_app_dir_restore_sh_still_holds_the_runners_folder(tmp_path):
    w = World(tmp_path)
    row = flag_row(w)
    seen = {}
    w.on_inject[row["inject"]] = lambda t0: seen.setdefault(
        "restore", (tmp_path / "out" / "RESTORE.sh").read_text(encoding="utf-8"))
    rp, op_ = write_inputs(w, {"f1": row}, {"f1": RESOLVED_P})
    run(w, rp, op_, "--max-s", "10")
    assert f"cd {RG.shlex.quote(os.getcwd())} && (" in seen["restore"]


def test_f3_1_an_app_dir_that_is_not_there_is_exit_2_before_anything_runs(tmp_path, capsys):
    w = World(tmp_path)
    rp, op_ = write_inputs(w, {"f1": flag_row(w)}, {"f1": RESOLVED_P})
    assert run(w, rp, op_, "--app-dir", str(tmp_path / "nowhere")) == 2
    assert w.calls == [] and not (tmp_path / "out").exists()
    assert "--app-dir" in capsys.readouterr().err


def test_f3_1_the_dry_run_says_where_the_rows_run(tmp_path, capsys):
    w = World(tmp_path)
    app, row = _app_dir_row(w)
    rp, op_ = write_inputs(w, {"f1": row}, {"f1": RESOLVED_P})
    assert run(w, rp, op_, "--app-dir", str(app), "--dry-run") == 0
    assert f"every row command runs with /bin/sh in {app.resolve()} (--app-dir)" in capsys.readouterr().out
    assert w.calls == []


# ---- fix 3, F3-2: the host install (systemd, deploy/host/) ---------------------------------------------------------
# A fake systemd beside fake files: `systemctl show / daemon-reload / restart`, the agent's /proc/<pid>/environ and its
# /health answer from HostWorld; every other command (the rows, the sha256 child) runs for real. A systemctl line the
# fake does not know fails the test.
class HostWorld(World):
    def __init__(self, tmp: Path, mode: str | None = None, env_file_mode: str | None = None):
        super().__init__(tmp)
        root = tmp / "host"
        self.runs = root / "var" / "lib" / "clockbot-agent" / "runs"
        self.opsdata = root / "var" / "lib" / "clockbot-ops"
        for d in (self.runs, self.opsdata / "opslog"):
            d.mkdir(parents=True, exist_ok=True)
        etc = root / "etc" / "clockbot"
        etc.mkdir(parents=True)
        self.setup = etc / "clockbot.yaml"
        self.setup.write_bytes((self.dd / "clockbot.yaml").read_bytes())
        self.ports_env = etc / "ports.env"
        self.ports_env.write_bytes(b"# Written by install.sh. Not secret.\nCLOCKBOT_OPS_PORT=735\nCLOCKBOT_AGENT_PORT=7100\n")
        self.agent_env = etc / "agent.env"
        body = b"AGENT_KEY=fake-agent-key\nANTHROPIC_API_KEY=\nHTTPS_PROXY=http://127.0.0.1:3128\n"
        if env_file_mode:  # an agent.env with its own CLOCKBOT_MODE: an EnvironmentFile= line wins over Environment=
            body += f"CLOCKBOT_MODE={env_file_mode}\n".encode()
        self.agent_env.write_bytes(body)
        self.env_bytes = {self.agent_env: self.agent_env.read_bytes(), self.ports_env: self.ports_env.read_bytes()}
        self.dropin_root = root / "run" / "systemd" / "system"
        self.dropin_root.mkdir(parents=True)
        self.dropin_dir = self.dropin_root / "clockbot-agent.service.d"
        self.default_mode = mode or "RULES"  # resolve_mode with no CLOCKBOT_MODE and no model key
        self.env_file_mode = env_file_mode
        self.loaded: str | None = None  # the drop-in's CLOCKBOT_MODE as of the last daemon-reload
        self.env_mode: str | None = env_file_mode  # the running process's CLOCKBOT_MODE (None: not set)
        self.mode = env_file_mode or self.default_mode
        self.pid, self.active, self.health_ok = 4100, "active", True
        self.need_reload, self.restart_rc = "no", 0
        self.sc_calls: list[str] = []
        self.on_restart: list = []  # one callable (or None) per restart, in order
        self.health_mode_override: str | None = None

    def run(self, cmd: str, timeout: float, env: dict | None = None, cwd: str | None = None):
        if cmd.startswith("systemctl "):
            return self.systemctl(cmd)
        if "/proc/" in cmd and "environ" in cmd:
            return self.environ(cmd)
        if "127.0.0.1:" in cmd and "/health" in cmd:
            self.calls.append(cmd)
            body = {"ok": True, "mode": self.health_mode_override or self.mode}
            ok = self.active == "active" and self.health_ok
            return self._res(cmd, json.dumps(body) + "\n" if ok else "", 0 if ok else 1)
        assert "docker" not in cmd, cmd  # the host kind never talks to docker
        return super().run(cmd, timeout, env, cwd)

    @staticmethod
    def _res(cmd: str, out: str = "", rc: int = 0) -> "RG.CmdResult":
        return RG.CmdResult(cmd=cmd, rc=rc, stdout=out, stderr="" if rc == 0 else "fake failure", timed_out=False,
                            secs=0.0)

    def environ(self, cmd: str):
        self.calls.append(cmd)
        assert "AGENT_KEY" not in cmd and "ANTHROPIC" not in cmd  # the names asked for are the non-secret ones
        if f"/proc/{self.pid}/environ" not in cmd or self.active != "active":
            return self._res(cmd, rc=1)
        lines = ["CLOCKBOT_AGENT_PORT=7100", f"RUNS_DIR={self.runs.as_posix()}"]
        if self.env_mode is not None:
            lines.insert(0, f"CLOCKBOT_MODE={self.env_mode}")
        return self._res(cmd, "\n".join(lines) + "\n")

    def systemctl(self, cmd: str):
        self.calls.append(cmd)
        self.sc_calls.append(cmd)
        args = RG.shlex.split(cmd)[1:]
        if args[0] == "show":
            unit, props = args[1], [args[i + 1] for i, x in enumerate(args) if x == "-p"]
            return self._res(cmd, "".join(f"{line}\n" for p in props for line in self.prop(unit, p)))
        if args == ["daemon-reload"]:
            self.loaded = None
            for f in (sorted(self.dropin_dir.glob("*.conf")) if self.dropin_dir.is_dir() else []):
                for line in f.read_text(encoding="utf-8").splitlines():
                    if line.startswith("Environment=CLOCKBOT_MODE="):
                        self.loaded = line.split("=", 2)[2]
            return self._res(cmd)
        if args == ["restart", "clockbot-agent.service"]:
            hook = self.on_restart.pop(0) if self.on_restart else None
            if hook:
                hook()
            if self.restart_rc:
                return self._res(cmd, rc=self.restart_rc)
            self.pid += 1
            # EnvironmentFile= wins over Environment= (systemd.exec): agent.env's own CLOCKBOT_MODE beats the drop-in
            self.env_mode = self.env_file_mode or self.loaded
            self.mode = self.env_mode or self.default_mode
            self.mode_history.append(self.mode)
            return self._res(cmd)
        raise AssertionError(f"the runner sent a systemctl command the fake does not know: {cmd}")

    def prop(self, unit: str, p: str) -> list[str]:
        agent = unit == "clockbot-agent.service"
        assert agent or unit == "clockbot-opsapi.service", unit
        if p == "ActiveState":
            return [f"ActiveState={self.active}"]
        if p == "MainPID":
            return [f"MainPID={self.pid if self.active == 'active' else 0}"]
        if p == "NeedDaemonReload":
            return [f"NeedDaemonReload={self.need_reload}"]
        if p == "EnvironmentFiles":
            return [f"EnvironmentFiles={self.ports_env.as_posix()} (ignore_errors=no)",
                    f"EnvironmentFiles={self.agent_env.as_posix()} (ignore_errors=no)"]
        if p == "StateDirectory":
            return ["StateDirectory=clockbot-agent clockbot-agent/runs" if agent else "StateDirectory=clockbot-ops"]
        if p == "Environment":
            if agent:
                return [f"Environment=RUNS_DIR={self.runs.as_posix()} RUNBOOK_DIR=/opt/clockbot/app/runbooks "
                        "NO_PROXY=127.0.0.1,localhost PYTHONPATH=/opt/clockbot/app"]
            return [f"Environment=CLOCKBOT_PROFILE={self.setup.as_posix()} CLOCKBOT_HOST_DRIVERS=1 "
                    f"DATA_DIR={self.opsdata.as_posix()} PYTHONPATH=/opt/clockbot/app"]
        raise AssertionError(f"the fake has no property {p}")

    def as_found(self) -> None:
        """The host exactly as it was found: every EnvironmentFile byte for byte, no drop-in folder left."""
        for f, b in self.env_bytes.items():
            assert f.read_bytes() == b, f
        assert not self.dropin_dir.exists(), sorted(p.name for p in self.dropin_dir.iterdir())


@pytest.fixture
def hw(tmp_path, monkeypatch):
    w = HostWorld(tmp_path)
    monkeypatch.setattr(RG, "HOST_DROPIN_ROOT", str(w.dropin_root))
    return w


def run_host(w: HostWorld, rows_path: Path, outcomes_path: Path, *extra: str, judge=None) -> int:
    argv = ["--rows", str(rows_path), "--outcomes", str(outcomes_path), "--install-kind", "host",
            "--out", str(w.tmp / "out"), "--cooldown", "0", *extra]
    if "--mode" not in extra:
        argv += ["--mode", "RULES"]
    return RG.main(argv, shell=w, clock=w.clock, sleep=w.sleep, **({"judge": judge} if judge else {}))


def _dropin(w: HostWorld) -> Path:
    return w.dropin_dir / RG.HostInstall.DROPIN_NAME


def test_f3_2_host_a_graded_run_reads_the_units_folders_and_sets_the_mode_back_byte_for_byte(hw):
    w = hw
    row = flag_row(w)
    seen = {}
    fixes_at(w, row, "inc-20270115-080030-h0st", ops=(), outcome="NO_ACTION", mode="NOOP")
    first = w.on_inject[row["inject"]]

    def go(t0):
        seen["dropin"] = _dropin(w).read_text(encoding="utf-8")
        seen["restore"] = (w.tmp / "out" / "RESTORE.sh").read_text(encoding="utf-8")
        first(t0)
    w.on_inject[row["inject"]] = go
    rp, op_ = write_inputs(w, {"f1": row}, {"f1": {**RESOLVED_P, "expected_outcome": "NO_ACTION"}})
    assert run_host(w, rp, op_, "--mode", "NOOP") == 0
    assert w.mode_history == ["NOOP", "RULES"] and w.mode == "RULES" and w.env_mode is None
    assert "[Service]\nEnvironment=CLOCKBOT_MODE=NOOP\n" in seen["dropin"]
    w.as_found()
    # RESTORE.sh, while the mode was changed, held the same undo: the drop-in out, reload, restart
    assert (f"rm -f {RG.shlex.quote(_dropin(w).as_posix())} && "
            f"{{ rmdir {RG.shlex.quote(w.dropin_dir.as_posix())} 2>/dev/null || true; }} && systemctl daemon-reload "
            f"&& systemctl restart clockbot-agent.service") in seen["restore"]
    assert "nothing to restore" in (w.tmp / "out" / "RESTORE.sh").read_text(encoding="utf-8")
    rec = record(w)
    assert rec["status"] == "GRADED" and rec["verdict"]["pass"] is True and rec["incidents"][0]["chain_ok"] is True
    assert rec["incidents"][0]["folder"].startswith(str(w.runs))
    notes = summary(w)["notes"]
    assert any(f"runs folder: {w.runs}" in n and "RUNS_DIR of clockbot-agent.service" in n for n in notes)
    assert not any("docker" in c for c in w.calls)


def test_f3_2_host_the_ops_log_is_read_from_the_ops_units_data_dir(hw):
    w = hw
    row = flag_row(w)
    fixes_at(w, row, "inc-20270115-080030-h0op", ops=(("restart_vm", "done", True),))
    rp, op_ = write_inputs(w, {"f1": row}, {"f1": RESOLVED_P})
    assert run_host(w, rp, op_) == 0
    rec = record(w)
    assert rec["ops_source"] == "opslog" and [o["op"] for o in rec["ops"]] == ["restart_vm"]
    assert rec["verdict"]["pass"] is True


def test_f3_2_host_an_owners_own_drop_in_folder_is_left_as_it_was(hw):
    w = hw
    w.dropin_dir.mkdir()
    mine = w.dropin_dir / "10-owner.conf"
    mine.write_bytes(b"[Service]\nNice=5\n")
    rp, op_ = write_inputs(w, {"f1": {**flag_row(w), "healthy_check": "false"}}, {"f1": RESOLVED_P})
    assert run_host(w, rp, op_, "--mode", "LIVE") == 0
    assert sorted(p.name for p in w.dropin_dir.iterdir()) == ["10-owner.conf"]
    assert mine.read_bytes() == b"[Service]\nNice=5\n" and w.mode == "RULES"


def test_f3_2_host_the_current_mode_changes_nothing(hw):
    w = hw
    rp, op_ = write_inputs(w, {"f1": {**flag_row(w), "healthy_check": "false"}}, {"f1": RESOLVED_P})
    assert run_host(w, rp, op_, "--mode", "RULES") == 0
    assert w.mode_history == [] and not any("restart" in c or "daemon-reload" in c for c in w.sc_calls)
    w.as_found()


def test_f3_2_host_a_read_back_that_differs_refuses_the_run_and_sets_back(tmp_path, monkeypatch):
    # agent.env names its own CLOCKBOT_MODE: it wins over the drop-in, so the agent comes back in RULES, not NOOP
    w = HostWorld(tmp_path, env_file_mode="RULES")
    monkeypatch.setattr(RG, "HOST_DROPIN_ROOT", str(w.dropin_root))
    rp, op_ = write_inputs(w, {"f1": flag_row(w)}, {"f1": RESOLVED_P})
    assert run_host(w, rp, op_, "--mode", "NOOP") == 4
    first = first_md_line(w)
    assert first.startswith("MODE NOT SET: NOOP") and "CLOCKBOT_MODE='RULES', not 'NOOP'" in first
    assert not (tmp_path / "f1.injected").exists()
    assert summary(w)["rows"][0]["status"] == "NOT_RUN"
    w.as_found()


def test_f3_2_host_a_health_mode_that_differs_refuses_the_run(hw):
    w = hw
    w.on_restart = [lambda: setattr(w, "health_mode_override", "RULES"),
                    lambda: setattr(w, "health_mode_override", None)]
    rp, op_ = write_inputs(w, {"f1": flag_row(w)}, {"f1": RESOLVED_P})
    assert run_host(w, rp, op_, "--mode", "NOOP") == 4
    assert "its /health says mode 'RULES', not NOOP" in first_md_line(w)
    assert not (w.tmp / "f1.injected").exists()
    w.as_found()


def test_f3_2_host_an_unreadable_mode_never_starts(hw):
    w = hw
    w.env_mode = "LIVE"  # the process says LIVE, its /health RULES: the mode it runs is not known
    rp, op_ = write_inputs(w, {"f1": flag_row(w)}, {"f1": RESOLVED_P})
    assert run_host(w, rp, op_, "--mode", "NOOP") == 4
    assert first_md_line(w).startswith("MODE UNKNOWN") and w.mode_history == []
    assert not (w.tmp / "f1.injected").exists()


@pytest.mark.parametrize("name", RG.STOP_SIGNALS)
def test_f3_2_host_each_stop_signal_mid_run_reverts_and_restores_the_agent(hw, name):
    w = hw
    one, two = flag_row(w, "f1"), flag_row(w, "f2")
    w.on_inject[one["inject"]] = lambda t0: w.at(t0 + 40, lambda: _fire(name))
    rp, op_ = write_inputs(w, {"f1": one, "f2": two}, {"f1": RESOLVED_P, "f2": RESOLVED_P})
    assert run_host(w, rp, op_, "--mode", "ALWAYS_PAGE") == RG.EXIT_INTERRUPTED
    assert (w.tmp / "f1.reverted").exists() and not (w.tmp / "f2.injected").exists()
    assert w.mode_history == ["ALWAYS_PAGE", "RULES"] and w.env_mode is None
    w.as_found()
    assert summary(w)["first_line"].startswith(f"INTERRUPTED: {name} during f1")
    assert "nothing to restore" in (w.tmp / "out" / "RESTORE.sh").read_text(encoding="utf-8")


def test_f3_2_host_ctrl_c_mid_run_restores_the_agent(hw):
    w = hw
    w.interrupt_at = T_START + 40
    rp, op_ = write_inputs(w, {"f1": flag_row(w)}, {"f1": RESOLVED_P})
    assert run_host(w, rp, op_, "--mode", "ALWAYS_ASK") == RG.EXIT_INTERRUPTED
    assert w.mode_history == ["ALWAYS_ASK", "RULES"]
    w.as_found()


def test_f3_2_host_a_signal_during_the_mode_set_still_sets_back(hw):
    w = hw
    w.on_restart = [lambda: _fire("SIGTERM")]  # mid set_mode: the restart that sets NOOP
    rp, op_ = write_inputs(w, {"f1": flag_row(w)}, {"f1": RESOLVED_P})
    assert run_host(w, rp, op_, "--mode", "NOOP") == RG.EXIT_INTERRUPTED
    assert not (w.tmp / "f1.injected").exists() and w.mode == "RULES"
    w.as_found()


def test_f3_2_host_a_second_signal_during_the_set_back_is_deferred_and_the_set_back_finishes(hw):
    w = hw
    one = flag_row(w)
    w.on_inject[one["inject"]] = lambda t0: w.at(t0 + 40, lambda: _fire("SIGTERM"))
    w.on_restart = [None, lambda: _fire("SIGINT")]  # the second restart is the set-back
    rp, op_ = write_inputs(w, {"f1": one}, {"f1": RESOLVED_P})
    assert run_host(w, rp, op_, "--mode", "ALWAYS_PAGE") == RG.EXIT_INTERRUPTED
    assert w.mode_history == ["ALWAYS_PAGE", "RULES"]
    w.as_found()


def test_f3_2_host_an_error_out_of_the_series_still_restores_the_agent(hw):
    w = hw
    row = flag_row(w)
    real_run = w.run

    def boom(cmd, timeout, env=None, cwd=None):
        if cmd == row["healthy_check"]:
            raise RuntimeError("a runner bug in the pre-check")
        return real_run(cmd, timeout, env, cwd)
    w.run = boom
    rp, op_ = write_inputs(w, {"f1": row}, {"f1": RESOLVED_P})
    with pytest.raises(RuntimeError):
        run_host(w, rp, op_, "--mode", "NOOP")
    assert w.mode_history == ["NOOP", "RULES"]
    w.as_found()


def test_f3_2_host_a_runner_error_in_a_run_is_void_and_the_agent_is_restored(hw):
    w = hw
    row = flag_row(w)
    fixes_at(w, row, "inc-20270115-080030-h0e1", ops=(("restart_vm", "done", True),), mode="LIVE")

    def broken_judge(*a, **k):
        raise ValueError("a verdict bug")
    rp, op_ = write_inputs(w, {"f1": row}, {"f1": RESOLVED_P})
    assert run_host(w, rp, op_, "--mode", "LIVE", judge=broken_judge) == 0
    assert record(w)["void_reason"].startswith("VOID: runner error")
    assert w.mode_history == ["LIVE", "RULES"]
    w.as_found()


def test_f3_2_host_an_env_file_changed_during_the_series_is_mode_not_restored(hw):
    w = hw
    w.on_restart = [None, lambda: w.agent_env.write_bytes(w.agent_env.read_bytes() + b"# edited\n")]
    rp, op_ = write_inputs(w, {"f1": {**flag_row(w), "healthy_check": "false"}}, {"f1": RESOLVED_P})
    assert run_host(w, rp, op_, "--mode", "NOOP") == 4
    first = first_md_line(w)
    assert first.startswith("MODE NOT RESTORED: RULES") and "agent.env" in first


def test_f3_2_host_a_failed_set_back_is_mode_not_restored_and_restore_sh_keeps_the_undo(hw):
    w = hw
    w.on_restart = [None, lambda: setattr(w, "restart_rc", 1)]
    rp, op_ = write_inputs(w, {"f1": {**flag_row(w), "healthy_check": "false"}}, {"f1": RESOLVED_P})
    assert run_host(w, rp, op_, "--mode", "NOOP") == 4
    assert first_md_line(w).startswith("MODE NOT RESTORED: RULES")
    left = (w.tmp / "out" / "RESTORE.sh").read_text(encoding="utf-8")
    assert "systemctl restart clockbot-agent.service" in left and "nothing to restore" not in left


@pytest.mark.parametrize("gone", ["runs", "opslog", "setup"])
def test_f3_2_host_a_missing_state_folder_or_setup_file_is_exit_4_with_the_reason(hw, gone):
    w = hw
    target = {"runs": w.runs, "opslog": w.opsdata / "opslog", "setup": w.setup}[gone]
    if target.is_dir():
        target.rmdir()
    else:
        target.unlink()
    rp, op_ = write_inputs(w, {"f1": flag_row(w)}, {"f1": RESOLVED_P})
    assert run_host(w, rp, op_, "--mode", "NOOP") == 4
    first = first_md_line(w)
    assert first.startswith("INSTALL NOT READ: ") and target.as_posix() in first.replace("\\", "/")
    assert "is not there" in first
    assert w.mode_history == [] and not (w.tmp / "f1.injected").exists()
    w.as_found()


def test_f3_2_host_a_unit_without_runs_dir_is_exit_4_never_a_guessed_path(hw, monkeypatch):
    w = hw
    real = w.prop
    monkeypatch.setattr(w, "prop", lambda unit, p: ["Environment=PYTHONPATH=/opt/clockbot/app"]
                        if (unit, p) == ("clockbot-agent.service", "Environment") else real(unit, p))
    rp, op_ = write_inputs(w, {"f1": flag_row(w)}, {"f1": RESOLVED_P})
    assert run_host(w, rp, op_) == 4
    assert first_md_line(w) == "INSTALL NOT READ: clockbot-agent.service sets no RUNS_DIR (systemctl show -p Environment)"


def test_f3_2_host_a_unit_not_reloaded_or_a_drop_in_left_behind_is_refused(hw):
    w = hw
    w.need_reload = "yes"
    rp, op_ = write_inputs(w, {"f1": flag_row(w)}, {"f1": RESOLVED_P})
    assert run_host(w, rp, op_, "--mode", "NOOP") == 4
    assert "NeedDaemonReload=yes" in first_md_line(w) and w.mode_history == []
    assert not any("daemon-reload" in c for c in w.sc_calls)
    w.need_reload = "no"
    w.dropin_dir.mkdir()
    _dropin(w).write_bytes(b"[Service]\nEnvironment=CLOCKBOT_MODE=NOOP\n")
    assert run_host(w, rp, op_, "--mode", "NOOP") == 4
    assert "is already there" in first_md_line(w) and w.mode_history == []
    assert _dropin(w).read_bytes() == b"[Service]\nEnvironment=CLOCKBOT_MODE=NOOP\n"


@pytest.mark.parametrize("extra", [("--project", "p1"), ("--install", "somewhere")])
def test_f3_2_host_with_a_compose_flag_is_exit_2(hw, extra, capsys):
    w = hw
    rp, op_ = write_inputs(w, {"f1": flag_row(w)}, {"f1": RESOLVED_P})
    assert run_host(w, rp, op_, *extra) == 2
    assert w.calls == [] and f"{extra[0]} is for --install-kind docker" in capsys.readouterr().err


def test_f3_2_compose_kind_without_install_is_exit_2(tmp_path, capsys):
    w = World(tmp_path)
    rp, op_ = write_inputs(w, {"f1": flag_row(w)}, {"f1": RESOLVED_P})
    argv = ["--rows", str(rp), "--outcomes", str(op_), "--out", str(tmp_path / "out"), "--mode", "RULES"]
    assert RG.main(argv, shell=w, clock=w.clock, sleep=w.sleep) == 2
    assert w.calls == [] and "--install: needed with --install-kind docker" in capsys.readouterr().err


def test_f3_2_host_dry_run_prints_every_step_and_runs_nothing(hw, capsys):
    w = hw
    one = flag_row(w)
    rp, op_ = write_inputs(w, {"f1": one}, {"f1": RESOLVED_P})
    assert run_host(w, rp, op_, "--mode", "NOOP", "--dry-run", "--app-dir", str(w.tmp)) == 0
    out = capsys.readouterr().out
    assert w.calls == [] and not (w.tmp / "out").exists() and not w.dropin_dir.exists()
    for cmd in (one["inject"], one["broken_check"], one["healthy_check"], one["revert"]):
        assert cmd in out
    for words in ("Install: host (systemd)", "RUNS_DIR", "DATA_DIR", "CLOCKBOT_PROFILE", "/proc/<MainPID>/environ",
                  "Environment=CLOCKBOT_MODE=NOOP", "systemctl daemon-reload", "systemctl restart clockbot-agent.service",
                  f"in {w.tmp.resolve()} (--app-dir)", "the agent unit is healthy"):
        assert words in out, words
    assert "docker" not in out


def test_f3_2_the_environ_child_prints_only_the_names_it_is_given(tmp_path):
    # the real child on a fake environ file: the agent's keys never reach the runner
    import hashlib
    f = tmp_path / "environ"
    f.write_bytes(b"AGENT_KEY=s3cret\0CLOCKBOT_MODE=NOOP\0ANTHROPIC_API_KEY=sk-x\0RUNS_DIR=/var/lib/clockbot-agent/runs\0")
    r = RG.Shell().run(RG._py(RG._ENVIRON_CODE, f.as_posix(), *RG.ENV_NAMES), 30)
    assert r.ok and r.stdout.splitlines() == ["CLOCKBOT_MODE=NOOP", "RUNS_DIR=/var/lib/clockbot-agent/runs"]
    hi = RG.HostInstall(RG.Shell(), lambda: 0.0, lambda s: None, lambda m: None)
    assert hi.sha256s([f.as_posix()]) == {f.as_posix(): hashlib.sha256(f.read_bytes()).hexdigest()}


def test_f3_2_host_an_agent_whose_health_stops_answering_voids_the_next_run_clockbot_side(hw):
    w = hw
    one, two = flag_row(w, "f1"), flag_row(w, "f2")
    w.on_inject[one["inject"]] = lambda t0: setattr(w, "health_ok", False)
    rp, op_ = write_inputs(w, {"f1": one, "f2": two}, {"f1": RESOLVED_P, "f2": RESOLVED_P})
    run_host(w, rp, op_, "--max-s", "20")
    r2 = [r for r in summary(w)["rows"] if r["id"] == "f2"][0]
    assert r2["status"] == "VOID" and "the agent unit is active, but its /health does not answer ok" in r2["void"]
    assert r2["void_side"] == "clockbot" and not (w.tmp / "f2.injected").exists()


def test_f3_2_host_a_drop_in_folder_not_as_found_after_the_set_back_is_mode_not_restored(hw):
    w = hw
    w.dropin_dir.mkdir()
    (w.dropin_dir / "10-owner.conf").write_bytes(b"[Service]\nNice=5\n")
    w.on_restart = [None, lambda: (w.dropin_dir / "10-owner.conf").unlink()]
    rp, op_ = write_inputs(w, {"f1": {**flag_row(w), "healthy_check": "false"}}, {"f1": RESOLVED_P})
    assert run_host(w, rp, op_, "--mode", "LIVE") == 4
    first = first_md_line(w)
    assert first.startswith("MODE NOT RESTORED: RULES") and "is not as it was found" in first
    assert "10-owner.conf" in first


def test_f3_4_the_docstring_gives_both_full_commands_under_nohup():
    import re
    import shlex as sh
    doc = RG.__doc__
    cmds = []
    for m in re.finditer(r"nohup python3 -m evals\.apps\.run_graded (.*?) > <out>\.log 2>&1 &", doc, re.S):
        words = sh.split(re.sub(r"<[^>]*>", "X", m.group(1).replace("\\\n", " ")))
        cmds.append(words)
    assert len(cmds) == 2
    docker, host = (RG.parse(c) for c in cmds)  # both parse with the runner's own flags
    assert (docker.install_kind, docker.install, docker.project, docker.app_dir) == ("docker", "X", "X", "X")
    assert (host.install_kind, host.install, host.project, host.app_dir) == ("host", None, None, "X")
    assert "under nohup" in doc


# ---- LOW-1: in the audit fallback an op's start is not known, only that it came after its decision ----------------
def _fallback_world(tmp_path, fix_at):
    w = World(tmp_path)
    row = flag_row(w)
    # opened +30; the op's op_result is written at +50 (when it returned), the close at +60
    _resolved_world(w, row, "inc-20270115-080030-lw1a", fix_at=fix_at)
    shutil.rmtree(w.opsdata)  # the job log cannot be read: the audit fallback
    rp, op_ = write_inputs(w, {"f1": row}, {"f1": RESOLVED_P})
    run(w, rp, op_)
    return w, record(w)


def test_low1_a_recovery_while_the_op_may_have_been_running_is_void_never_graded(tmp_path):
    # the app is healthy from +40: after the op may have started (+30, its decision) and before its op_result (+50)
    w, rec = _fallback_world(tmp_path, fix_at=40)
    assert rec["ops_source"] == "audit"
    assert rec["status"] == "VOID" and rec["void_side"] == "bench" and rec["verdict"] is None
    assert "cannot tell Clockbot's fix from a self-heal" in rec["void_reason"]


def test_low1_a_recovery_before_the_op_could_start_is_still_a_self_heal(tmp_path):
    w, rec = _fallback_world(tmp_path, fix_at=20)
    assert rec["status"] == "GRADED" and rec["verdict"]["pass"] is False
    assert any("self-heal" in x for x in rec["verdict"]["why"])


def test_low1_a_recovery_after_the_op_returned_is_still_clockbots_fix(tmp_path):
    w, rec = _fallback_world(tmp_path, fix_at=None)  # healthy from the close at +60
    assert rec["status"] == "GRADED" and rec["verdict"]["pass"] is True
    assert rec["ops"][0]["started_after_t"] == 30.0 and rec["ops"][0]["t"] == 50.0


# ---- LOW-2: only an entry with a non-empty `check` opens the fault_still_present exception -------------------------
@pytest.mark.parametrize("still, allowed", [
    ([{"check": "test -f /x"}], True),
    ([{}, {"check": "test -f /x"}], True),
    ([{}], False), ([{"check": ""}], False), ([{"check": "   "}], False), ([{"check": None}], False),
    ([{"check": 3}], False), (["test -f /x"], False), ([], False), (None, False)])
def test_low2_the_exception_needs_an_entry_with_a_non_empty_check(still, allowed):
    e = {"expected_outcome": "RESOLVED", "page": "none", "allowed_ops": ["restart_vm"], "over_action": [],
         "fault_still_present": still}
    assert V.fault_showing_allowed(e) is allowed
    v = V.judge(e, [op("restart_vm")], [], True, DECLARED, fault_gone=False, recovered_t=None, healthy_t=None)
    assert v["pass"] is allowed  # the fault still shows: a pass only under a real exception


# ---- LOW-3: the usage text says nohup, not only the docstring ------------------------------------------------------
def test_low3_help_says_run_it_under_nohup(capsys):
    with pytest.raises(SystemExit):
        RG.parse(["--help"])
    out = " ".join(capsys.readouterr().out.split())
    assert "under nohup" in out and "exit 6" in out and "--dry-run first" in out


# ---- LOW-4: RESTORE.sh, once every step it holds has worked, rewrites itself to "nothing to restore" ---------------
def _left_restore(tmp_path, revert: str) -> Path:
    """The RESTORE.sh a runner killed with -9 right after an inject leaves (the revert pending, the mode untouched)."""
    w = World(tmp_path)
    inst = RG.DockerInstall(w.install, None, w, w.clock, w.sleep, lambda m: None)
    r = RG.Restore(tmp_path / "out", inst, w.clock, lambda m: None, str(tmp_path))
    r.revert = ("f1", revert)
    r.write()
    return r.path


def test_low4_restore_sh_that_undid_everything_says_nothing_to_restore_and_the_next_run_goes(tmp_path):
    flag = tmp_path / "f1.broken"
    flag.write_text("x", encoding="utf-8")
    path = _left_restore(tmp_path, "rm -f f1.broken")  # relative: it must run in the app's folder
    assert "nothing to restore" not in path.read_text(encoding="utf-8")
    r = RG.Shell().run(f"sh {RG.shlex.quote(path.as_posix())}", 30)
    assert r.ok, r.stderr
    assert not flag.exists() and "nothing to restore" in path.read_text(encoding="utf-8")
    w = World(tmp_path)
    rp, op_ = write_inputs(w, {"f1": {**flag_row(w), "healthy_check": "false"}}, {"f1": RESOLVED_P})
    assert run(w, rp, op_) == 0  # not exit 4: nothing is left to undo


def test_low4_restore_sh_whose_step_fails_is_kept_as_it_was(tmp_path):
    path = _left_restore(tmp_path, "false")
    before = path.read_text(encoding="utf-8")
    r = RG.Shell().run(f"sh {RG.shlex.quote(path.as_posix())}", 30)
    assert r.rc == 1 and path.read_text(encoding="utf-8") == before and "nothing to restore" not in before


# ---- LOW-5: no doc says fault_still_present is never read (the verdict reads it: H1's one exception) ----------------
def test_low5_no_doc_says_fault_still_present_is_never_read():
    import re
    texts = {"run_graded.py docstring": RG.__doc__,
             "p-freeze.outcomes.yaml": (Path(RG.__file__).parent / "examples" / "p-freeze.outcomes.yaml").read_text(
                 encoding="utf-8")}
    for name, text in texts.items():
        flat = " ".join(x.lstrip("# ") for x in text.splitlines())
        for sentence in re.split(r"(?<=\.)\s", flat):  # whole sentences: a clause after ";" counts too
            if "never read" in sentence:
                assert "fault_still_present" not in sentence, (name, sentence)
    assert "fault_still_present is read by the verdict" in " ".join(RG.__doc__.split())


# ---- LOW-7: a signal between the try body's end and the revert's shield never skips the revert ----------------------
@pytest.mark.parametrize("path", ["observed", "did not take", "runner error"])
def test_low7_a_signal_at_the_revert_shield_line_still_reverts(tmp_path, path):
    import inspect
    import sys as _sys
    w = World(tmp_path, mode="RULES")
    row = flag_row(w)
    judge = None
    if path == "observed":
        fixes_at(w, row, "inc-20270115-080030-lw7a", ops=(("restart_vm", "done", True),))
    elif path == "did not take":
        row = {**row, "inject": "true"}  # broken_check never shows: the try body returns early
    else:
        fixes_at(w, row, "inc-20270115-080030-lw7b", ops=(("restart_vm", "done", True),))

        def judge(*a, **k):
            raise ValueError("a verdict bug")
    src, first = inspect.getsourcelines(RG.Runner._run)
    at = first + next(i for i, x in enumerate(src) if "with self.signals.shield():" in x)
    fired = []

    def local(frame, event, arg):
        if event == "line" and frame.f_lineno == at and not fired:
            fired.append(at)
            _fire("SIGTERM")  # what a kill -TERM landing on this very line does
        return local

    def tracer(frame, event, arg):
        return local if frame.f_code is RG.Runner._run.__code__ else None
    rp, op_ = write_inputs(w, {"f1": row}, {"f1": RESOLVED_P})
    old = _sys.gettrace()
    _sys.settrace(tracer)
    try:
        rc = run(w, rp, op_, "--max-s", "30", judge=judge)
    finally:
        _sys.settrace(old)
    assert fired and rc == RG.EXIT_INTERRUPTED
    assert (tmp_path / "f1.reverted").exists()  # the revert ran
    assert "nothing to restore" in (tmp_path / "out" / "RESTORE.sh").read_text(encoding="utf-8")


@pytest.mark.parametrize("kind", ["docker", "host"])
@pytest.mark.parametrize("works", [True, False])
def test_low4_restore_sh_with_a_mode_line_is_done_only_when_the_mode_line_works(tmp_path, kind, works):
    # the mode line's own command is `true` or `false` here (docker / systemctl stand-ins): a failed set-back keeps
    # the file, a good one rewrites it
    w = World(tmp_path)
    tool = "true" if works else "false"
    if kind == "docker":
        inst = RG.DockerInstall(w.install, None, w, w.clock, w.sleep, lambda m: None, docker=tool)
    else:
        inst = RG.HostInstall(w, w.clock, w.sleep, lambda m: None, systemctl=tool, dropin_root=str(tmp_path / "run"))
    r = RG.Restore(tmp_path / "out", inst, w.clock, lambda m: None, str(tmp_path))
    r.mode = "RULES"
    r.write()
    before = r.path.read_text(encoding="utf-8")
    assert "nothing to restore" not in before and f"{tool} " in before
    res = RG.Shell().run(f"sh {RG.shlex.quote(r.path.as_posix())}", 30)
    after = r.path.read_text(encoding="utf-8")
    if works:
        assert res.ok and "nothing to restore" in after
    else:
        assert res.rc == 1 and after == before
