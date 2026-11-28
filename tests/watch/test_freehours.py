"""Unit tests for the free-hours decision (P5-7a): the pure truth table of `freehours.decide`.

No network, no clock, no fixtures: `decide` is pure over (declared, facts, accept). Facts follow
the platform driver's `free_plan_facts` shape `{free, workspace, free_in_workspace}` (design map
4.6). Every truth-table row names its known-bad; each plant is shown red in the lane return note,
then the real implementation shown green.
"""
from __future__ import annotations

from clockbot.watch.freehours import FREE_SERVICES_LIMIT, decide


def facts(free, count, workspace="ws"):
    """A driver fact entry of the `free_plan_facts` shape."""
    return {"free": free, "workspace": workspace, "free_in_workspace": count}


def test_one_free_service_alone_is_probed():
    # Row 1: the only free service in its workspace may be probed. Known-bad: any free service
    # is skipped without `accept`, even alone (plant E).
    assert decide(["web"], {"web": facts(True, 1)}, accept=False) == {"web": True}


def test_declared_free_plus_undeclared_free_is_not_probed():
    # Row 2: the workspace count covers free services the file never declares (the platform key
    # reaches all of them), and the answer covers only declared ids. Known-bad (the packet's):
    # counting the declared free services only — that reads 1 free service and probes (plant A).
    got = decide(["web"], {"web": facts(True, 2), "extra": facts(True, 2)}, accept=False)
    assert got == {"web": False}


def test_paid_service_is_probed_even_in_a_full_workspace():
    # Row 3: a paid service is never affected, whatever else the workspace holds. Known-bad:
    # paid services skipped like free ones once the workspace is full (plant C).
    got = decide(["db", "web"], {"db": facts(False, 5), "web": facts(True, 5)}, accept=False)
    assert got == {"db": True, "web": False}


def test_unknown_facts_are_not_probed():
    # Row 4: a plan or count that cannot be read means not probed until it can be read
    # (map 4.6; departure 6). Known-bad: unreadable facts treated as probed (plant B).
    unreadable = [
        {},                              # the driver answered nothing for this service
        {"web": None},                   # the driver's read failed this round
        {"web": {"workspace": "ws"}},    # no plan in the entry
        {"web": facts("yes", 2)},        # the plan is not a bool
        {"web": facts(True, None)},      # no count for a free service
        {"web": facts(True, 2.0)},       # the count is not an int
        {"web": facts(True, "2")},       # the count is not a number
        {"web": facts(True, True)},      # the count is not a number (bool hides as int)
        {"web": facts(True, 0)},         # the count leaves out the service itself: not a true count
        {"web": facts(True, -1)},        # a negative count cannot be a count
    ]
    for fact_map in unreadable:
        assert decide(["web"], fact_map, accept=False) == {"web": False}, fact_map


def test_accept_probes_everything():
    # Row 5: `free_hours: accept` stands the whole guard down — a full workspace and unknown
    # facts included. Known-bad: `accept` ignored (plant D).
    got = decide(["web", "extra"], {"web": facts(True, 2), "extra": None}, accept=True)
    assert got == {"web": True, "extra": True}


def test_two_declared_free_services_both_skip():
    # Row 6: neither of two declared free services is probed without `accept` (the blind lane's
    # M5 case in its purest form).
    got = decide(
        ["web", "worker"],
        {"web": facts(True, 2), "worker": facts(True, 2)},
        accept=False,
    )
    assert got == {"web": False, "worker": False}


def test_only_declared_ids_get_answers():
    # Row 7: facts kept for undeclared services never enter the answer.
    got = decide(["web"], {"web": facts(True, 1), "extra": facts(True, 1)}, accept=False)
    assert got == {"web": True}
    assert set(got) == {"web"}


def test_empty_declaration_answers_empty():
    # Row 8: nothing declared, nothing decided.
    assert decide([], {"web": facts(True, 1)}, accept=False) == {}


def test_skip_starts_at_the_limit():
    # Row 9: the skip begins exactly at FREE_SERVICES_LIMIT free services in the workspace,
    # not one above it.
    under = decide(["web"], {"web": facts(True, FREE_SERVICES_LIMIT - 1)}, accept=False)
    at = decide(["web"], {"web": facts(True, FREE_SERVICES_LIMIT)}, accept=False)
    assert under == {"web": True}
    assert at == {"web": False}
