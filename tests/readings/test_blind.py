"""The blind verdict (map v2 section 1.6, packet P5-5c): `judge(probes, running, control_ok)`.

`probes` maps each health service id to its `up` Value, `running` maps service ids to their
`<svc>.running` Value (or None), `control_ok` is True, False or None (no control configured).
A tick is blind when (a) every health service reads `up == 0` with a connect-class cause
(`dns`, `refused`, `connect`) and (b) a control fails: (b1) the agent control, `control_ok is
False`, or (b2) every failing probe has cause `dns` and the driver reads `running == 1` for each.

Each truth-table row is checked on the real function and again against planted wrong rules
(`MUTANTS`): a rule that gives a wrong answer on some row makes `table_failures` name that row.
"""
from __future__ import annotations

from dataclasses import dataclass

import pytest

from clockbot.readings import blind
from clockbot.readings.value import NOT_CHECKED, OK, Value, ok, not_checked

NOW = 1000.0


@dataclass(frozen=True)
class P:
    """A probe `up` Value with the `cause` field P5-5b adds (judge reads it through getattr)."""
    value: object
    state: str = OK
    cause: str | None = None
    trust: str = "TRUSTED"


def down(cause):
    return P(0, OK, cause)


UP = P(1)
RUN1 = P(1)
RUN0 = P(0)

# (row name, probes, running, control_ok, expected verdict)
TABLE = [
    # (D1) a one-service app stopped: dns, not running, agent reachable -> not blind
    ("stopped_one_service", {"web": down("dns")}, {"web": RUN0}, True, False),
    ("stopped_one_service_no_control", {"web": down("dns")}, {"web": RUN0}, None, False),
    # the agent control failing is (b1) whatever the driver says
    ("stopped_and_agent_control_fails", {"web": down("dns")}, {"web": RUN0}, False, True),
    # attachment lost: all dns, driver says running
    ("attachment_lost_one", {"web": down("dns")}, {"web": RUN1}, True, True),
    ("attachment_lost_two", {"web": down("dns"), "db": down("dns")}, {"web": RUN1, "db": RUN1}, True, True),
    ("attachment_lost_no_control", {"web": down("dns")}, {"web": RUN1}, None, True),
    ("dns_one_running_one_not", {"web": down("dns"), "db": down("dns")}, {"web": RUN1, "db": RUN0}, True, False),
    ("dns_one_running_unknown", {"web": down("dns"), "db": down("dns")}, {"web": RUN1}, True, False),
    ("dns_running_not_checked", {"web": down("dns")},
     {"web": P(None, NOT_CHECKED)}, True, False),
    ("dns_running_missing", {"web": down("dns")}, {}, True, False),
    ("dns_running_none", {"web": down("dns")}, {"web": None}, True, False),
    # all refused
    ("refused_agent_control_fails", {"web": down("refused")}, {"web": RUN1}, False, True),
    ("refused_agent_reachable", {"web": down("refused")}, {"web": RUN1}, True, False),
    ("refused_no_control", {"web": down("refused")}, {"web": RUN1}, None, False),
    ("refused_not_dns_so_no_b2", {"web": down("refused"), "db": down("refused")},
     {"web": RUN1, "db": RUN1}, None, False),
    ("connect_agent_control_fails", {"web": down("connect")}, {"web": RUN1}, False, True),
    ("mixed_dns_refused_control_fails", {"web": down("dns"), "db": down("refused")},
     {"web": RUN1, "db": RUN1}, False, True),
    ("mixed_dns_refused_no_b2", {"web": down("dns"), "db": down("refused")},
     {"web": RUN1, "db": RUN1}, True, False),
    # all timeouts and statuses (cause None): never blind, whatever the controls say
    ("timeouts_control_fails", {"web": down(None), "db": down(None)}, {"web": RUN1, "db": RUN1}, False, False),
    ("timeouts_running_no_control", {"web": down(None)}, {"web": RUN1}, None, False),
    ("timeouts_agent_reachable", {"web": down(None)}, {"web": RUN1}, True, False),
    ("one_timeout_among_refused", {"web": down("refused"), "db": down(None)},
     {"web": RUN1, "db": RUN1}, False, False),
    ("unknown_cause_never_counts", {"web": down("weird")}, {"web": RUN1}, False, False),
    # one service answers
    ("one_answers_control_fails", {"web": down("refused"), "db": UP}, {"web": RUN1, "db": RUN1}, False, False),
    ("one_answers_dns_running", {"web": down("dns"), "db": UP}, {"web": RUN1, "db": RUN1}, True, False),
    ("all_answer", {"web": UP}, {"web": RUN1}, False, False),
    # a service whose `up` is not a checked 0 is not a failing probe
    ("up_not_checked", {"web": P(None, NOT_CHECKED, "dns")}, {"web": RUN1}, False, False),
    ("up_text_value", {"web": P("0", OK, "dns")}, {"web": RUN1}, False, False),
    # no service has health
    ("no_health_services", {}, {}, False, False),
    ("no_health_services_running", {}, {"web": RUN1}, None, False),
    # control_ok None: only (b2) can make a tick blind
    ("no_control_dns_running", {"web": down("dns")}, {"web": RUN1}, None, True),
    ("no_control_connect", {"web": down("connect")}, {"web": RUN1}, None, False),
    # running accepts bare numbers as the driver's 0 / 1
    ("running_bare_one", {"web": down("dns")}, {"web": 1}, True, True),
    ("running_bare_zero", {"web": down("dns")}, {"web": 0}, True, False),
]


def table_failures(fn):
    """Names of the TABLE rows on which `fn` gives a different verdict."""
    out = []
    for name, probes, running, control_ok, expected in TABLE:
        try:
            got = fn(probes, running, control_ok)
        except Exception as exc:  # a planted rule may crash; that is also a wrong answer
            got = type(exc).__name__
        if got != expected:
            out.append(f"{name}: expected {expected}, got {got}")
    return out


def test_truth_table_on_judge():
    assert table_failures(blind.judge) == []


@pytest.mark.parametrize("row", TABLE, ids=[r[0] for r in TABLE])
def test_each_row(row):
    name, probes, running, control_ok, expected = row
    assert blind.judge(probes, running, control_ok) is expected, name


def test_returns_a_bool():
    assert blind.judge({"web": down("dns")}, {"web": RUN1}, None) is True
    assert blind.judge({"web": UP}, {"web": RUN1}, None) is False


def test_works_with_the_real_value_class_which_has_no_cause_yet():
    """Today's Value has no `cause`: getattr gives None, a timeout-like answer, never blind."""
    up = ok("web.up", 0, "probe", NOW)
    assert getattr(up, "cause", None) is None
    assert blind.judge({"web": up}, {"web": ok("web.running", 1, "runtime", NOW)}, False) is False
    nc = not_checked("web.up", "probe", "bad url", NOW)
    assert blind.judge({"web": nc}, {}, False) is False
    assert isinstance(up, Value)


def test_real_value_running_is_read():
    p = {"web": down("dns")}
    assert blind.judge(p, {"web": ok("web.running", 1, "runtime", NOW)}, True) is True
    assert blind.judge(p, {"web": ok("web.running", 0, "runtime", NOW)}, True) is False
    assert blind.judge(p, {"web": not_checked("web.running", "runtime", "timeout", NOW)}, True) is False


def test_inputs_are_not_changed():
    probes = {"web": down("dns")}
    running = {"web": RUN1}
    blind.judge(probes, running, True)
    assert probes == {"web": down("dns")} and running == {"web": RUN1}


# Inputs outside the contract are refused loudly, naming the limit.
@pytest.mark.parametrize("control_ok", [0, 1, "yes", 0.0])
def test_control_ok_must_be_bool_or_none(control_ok):
    with pytest.raises(TypeError, match="control_ok must be True, False or None"):
        blind.judge({"web": down("dns")}, {"web": RUN1}, control_ok)


def test_running_text_is_refused():
    with pytest.raises(TypeError, match="running"):
        blind.judge({"web": down("dns")}, {"web": "yes"}, True)


def test_probes_must_be_a_mapping():
    with pytest.raises(TypeError, match="probes must be a mapping"):
        blind.judge([down("dns")], {}, True)


# ---- planted wrong rules: each must fail the truth table on a named row ----

CONNECT = ("dns", "refused", "connect")


def _is_down(v):
    return getattr(v, "state", None) == OK and getattr(v, "value", None) == 0


def _run1(running, sid):
    v = running.get(sid)
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return v == 1
    return v is not None and getattr(v, "value", None) == 1 and getattr(v, "state", OK) == OK


def _mutant(a_all=True, a_empty_false=True, connect_causes=CONNECT, b1="false", b2="dns_running"):
    def judge(probes, running, control_ok):
        vs = list(probes.items())
        if not vs and a_empty_false:
            return False
        pred = all if a_all else any
        if not pred(_is_down(v) and getattr(v, "cause", None) in connect_causes for _s, v in vs):
            return False
        if b1 == "false":
            b1_ok = control_ok is False
        elif b1 == "not_ok":  # None counted as a failing control
            b1_ok = not control_ok
        else:  # "ignored": the control never matters
            b1_ok = True
        if b2 == "dns_running":
            b2_ok = all(getattr(v, "cause", None) == "dns" and _run1(running, s) for s, v in vs)
        elif b2 == "dns_only":  # the lead's DNS-of-the-first-host control: no driver check
            b2_ok = all(getattr(v, "cause", None) == "dns" for _s, v in vs)
        else:  # "connect_running": any connect-class cause with the driver running
            b2_ok = all(_run1(running, s) for s, _v in vs)
        return b1_ok or b2_ok
    return judge


MUTANTS = {
    "lead_dns_control_without_driver_check": _mutant(b2="dns_only"),
    "timeouts_count_as_connect": _mutant(connect_causes=CONNECT + (None,)),
    "any_instead_of_all": _mutant(a_all=False),
    "no_health_reads_blind": _mutant(a_empty_false=False),
    "none_control_counts_as_failed": _mutant(b1="not_ok"),
    "control_ignored": _mutant(b1="ignored"),
    "b2_accepts_any_connect_cause": _mutant(b2="connect_running"),
}


@pytest.mark.parametrize("name", sorted(MUTANTS))
def test_planted_wrong_rule_fails_the_table(name):
    failures = table_failures(MUTANTS[name])
    assert failures, f"{name} passed the whole truth table: the table cannot tell it apart"


def test_the_contract_rule_as_a_mutant_is_clean():
    """The mutant factory with its default settings is the contract's rule: it passes the table."""
    assert table_failures(_mutant()) == []
