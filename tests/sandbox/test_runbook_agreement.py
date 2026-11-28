"""F6: the sandbox setup file's runbooks and today's legacy table must agree, alert by alert.

Legacy table = `runbooks/*.yaml` (each alert's `ops` for a firing alert, `on_resolve` for a resolved one, in file
order) with the agent's `PRIORITY` re-ordering applied on top (`clockbot/agent/rules.py`, the order the agent tries
a firing alert's ops in; read from the frozen golden record since part 7 took it out of the code). The sandbox file
must give the same order for every alert. Part 7 dropped the A1 aliases from the file, so each flag action's id
stands for its legacy key through LEGACY_KEY below (the same rename the grader's harness/opkeys.yaml makes); an
action that still has `alias: {op, params}` stands for `set_flag {name, value}`. Each entry's `on:` must
be `firing` for a legacy `ops` entry and `resolved` for an `on_resolve` entry. A plain id (no `on:`) allows firing
or recently resolved, which is wider than the legacy table, so it counts as a disagreement.

The file `sandbox/clockbot.yaml` does not exist before part 2. These tests then FAIL, naming the file; they never skip.
The comparison itself is checked on known-bad tables at the bottom (they pass today: they test this checker).
"""
from __future__ import annotations

import copy
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
SANDBOX_FILE = ROOT / "sandbox" / "clockbot.yaml"
RUNBOOK_DIR = ROOT / "runbooks"


# ---------------------------------------------------------------------------------------------------------
# the two sides, as plain data
# ---------------------------------------------------------------------------------------------------------
def op_key(op: str, params: dict) -> str:
    """The agent's key for an op: the flag changes carry their pair (`set_flag:log_level=info`), the rest the op name."""
    if op == "set_flag":
        return f"set_flag:{params['name']}={params['value']}"
    return op


# Part 7: the four flag actions' ids and the legacy keys they replace (map P10; harness/opkeys.yaml says the same).
LEGACY_KEY = {"flag_log_level_info": "set_flag:log_level=info", "flag_degraded_on": "set_flag:degraded_mode=on",
              "flag_degraded_off": "set_flag:degraded_mode=off",
              "flag_recommendations_off": "set_flag:recommendations=off"}


def legacy_priority() -> dict:
    try:
        from tests.golden.frozen import frozen_const
        return frozen_const("clockbot.agent.rules", "PRIORITY")
    except Exception as e:  # noqa: BLE001
        pytest.fail(f"cannot read the agent's legacy PRIORITY table from the frozen golden record: {e!r}")


def legacy_table() -> dict[str, dict[str, list[str]]]:
    """{alert: {"firing": [keys in the agent's try order], "resolved": [keys]}} from runbooks/*.yaml and PRIORITY."""
    priority = legacy_priority()
    files = sorted(RUNBOOK_DIR.glob("*.yaml"))
    assert files, f"no legacy runbooks found in {RUNBOOK_DIR}"
    out: dict[str, dict[str, list[str]]] = {}
    for f in files:
        raw = yaml.safe_load(f.read_text(encoding="utf-8"))
        name = str(raw["alert"])

        def keys(items):
            return [op_key(str(i["op"]), {k: str(v) for k, v in (i.get("params") or {}).items()}) for i in items or []]

        firing = keys(raw.get("ops"))
        order = priority.get(name)
        if order:
            rank = {k: i for i, k in enumerate(order)}
            firing.sort(key=lambda k: rank.get(k, rank.get(k.split(":", 1)[0], len(order))))  # stable, like the agent's sort
        out[name] = {"firing": firing, "resolved": keys(raw.get("on_resolve"))}
    return out


def file_table(doc: dict) -> tuple[dict[str, dict[str, list[str]]], list[str]]:
    """The same shape from a parsed setup file, through the aliases; plus every problem found while reading it."""
    problems: list[str] = []
    actions = doc.get("actions") or {}

    def key_of(action_id: str, where: str):
        act = actions.get(action_id)
        if act is None:
            problems.append(f"{where}: names action {action_id!r}, which the file does not declare")
            return None
        alias = act.get("alias")
        if alias:
            params = {k: str(v) for k, v in (alias.get("params") or {}).items()}
            try:
                return op_key(str(alias["op"]), params)
            except KeyError as e:
                problems.append(f"{where}: alias of {action_id!r} lacks {e}")
                return None
        return LEGACY_KEY.get(action_id, action_id)  # the other ids are today's op keys

    out: dict[str, dict[str, list[str]]] = {}
    for alert, entries in (doc.get("runbooks") or {}).items():
        side: dict[str, list[str]] = {"firing": [], "resolved": []}
        for i, e in enumerate(entries):
            where = f"runbooks.{alert}[{i}]"
            if isinstance(e, str):
                problems.append(f"{where}: plain id {e!r} allows firing and resolved; the legacy table lists it under one "
                                "(write {action, on})")
                continue
            # YAML 1.1 reads an unquoted `on:` key as the boolean True; the loader keeps it as the word `on`
            phase = e.get("on", e.get(True)) if isinstance(e, dict) else None
            if not isinstance(e, dict) or "action" not in e or phase not in ("firing", "resolved"):
                problems.append(f"{where}: {e!r} is not {{action, on: firing|resolved}}")
                continue
            k = key_of(str(e["action"]), where)
            if k is not None:
                side[phase].append(k)
        out[str(alert)] = side
    return out, problems


def agreement_problems(legacy: dict, doc: dict) -> list[str]:
    got, problems = file_table(doc)
    for alert in sorted(set(legacy) | set(got)):
        if alert not in got:
            problems.append(f"{alert}: has a legacy runbook but the sandbox file has none")
            continue
        if alert not in legacy:
            problems.append(f"{alert}: the sandbox file has a runbook the legacy table does not")
            continue
        for side in ("firing", "resolved"):
            if legacy[alert][side] != got[alert][side]:
                problems.append(f"{alert} ({side}): legacy order {legacy[alert][side]} but the file gives {got[alert][side]}")
    return problems


def sandbox_doc() -> dict:
    if not SANDBOX_FILE.is_file():
        pytest.fail(f"missing {SANDBOX_FILE}: part 2 writes the sandbox as setup file number 1; "
                    "this test never skips because a missing file is the failure it exists to catch")
    doc = yaml.safe_load(SANDBOX_FILE.read_text(encoding="utf-8"))
    assert isinstance(doc, dict), f"{SANDBOX_FILE} is not a mapping"
    return doc


# ---------------------------------------------------------------------------------------------------------
# the real check
# ---------------------------------------------------------------------------------------------------------
def test_the_sandbox_file_exists():
    assert SANDBOX_FILE.is_file(), f"missing {SANDBOX_FILE}"


def test_every_alert_agrees_with_the_legacy_runbook_order_and_on():
    legacy = legacy_table()
    problems = agreement_problems(legacy, sandbox_doc())
    assert not problems, "sandbox/clockbot.yaml and the legacy runbooks disagree:\n  " + "\n  ".join(problems)


def test_the_legacy_side_reads_what_the_agent_does():
    """The legacy table this test builds: the two alerts the agent re-orders, and the ones with an on_resolve."""
    legacy = legacy_table()
    assert legacy["ShopMemoryHigh"]["firing"] == ["set_flag:recommendations=off", "restart_service"]
    assert legacy["ShopLogVolumeFull"]["firing"] == ["set_flag:log_level=info", "compress_logs"]
    assert legacy["ShopErrorRateHigh"]["firing"] == ["switch_back", "set_flag:degraded_mode=on"]
    assert legacy["PaymentsUnreachable"] == {"firing": ["set_flag:degraded_mode=on"], "resolved": ["set_flag:degraded_mode=off"]}
    assert legacy["ShopLatencyHigh"]["resolved"] == ["set_flag:degraded_mode=off"]


# ---------------------------------------------------------------------------------------------------------
# the checker itself, on known-good and known-bad tables (these pass today)
# ---------------------------------------------------------------------------------------------------------
def flag(n, v):
    return {"verb": "set_switch", "alias": {"op": "set_flag", "params": {"name": n, "value": v}}}


GOOD_DOC = {
    "actions": {
        "switch_back": {"verb": "rollback"}, "restart_service": {"verb": "restart"}, "compress_logs": {"verb": "compress_logs"},
        "degraded_on": flag("degraded_mode", "on"), "degraded_off": flag("degraded_mode", "off"),
        "log_info": flag("log_level", "info"), "recs_off": flag("recommendations", "off"),
    },
    "runbooks": {
        "ShopErrorRateHigh": [{"action": "switch_back", "on": "firing"}, {"action": "degraded_on", "on": "firing"}],
        "ShopLatencyHigh": [{"action": "degraded_on", "on": "firing"}, {"action": "degraded_off", "on": "resolved"}],
        "ShopMemoryHigh": [{"action": "recs_off", "on": "firing"}, {"action": "restart_service", "on": "firing"}],
        "ShopLogVolumeFull": [{"action": "log_info", "on": "firing"}, {"action": "compress_logs", "on": "firing"}],
        "PaymentsUnreachable": [{"action": "degraded_on", "on": "firing"}, {"action": "degraded_off", "on": "resolved"}],
    },
}


def mutated(fn):
    doc = copy.deepcopy(GOOD_DOC)
    fn(doc)
    return doc


def test_the_checker_reads_an_unquoted_on_key_as_yaml_does():
    doc = yaml.safe_load("""
actions: {switch_back: {verb: rollback}}
runbooks:
  ShopErrorRateHigh: [{action: switch_back, on: firing}]
""")
    assert True in doc["runbooks"]["ShopErrorRateHigh"][0], "the premise: safe_load turns the key `on` into True"
    got, problems = file_table(doc)
    assert problems == [] and got["ShopErrorRateHigh"]["firing"] == ["switch_back"]


def test_the_checker_accepts_the_right_table():
    assert agreement_problems(legacy_table(), GOOD_DOC) == []


@pytest.mark.parametrize("name,fn,fragment", [
    ("priority order lost",
     lambda d: d["runbooks"].__setitem__("ShopMemoryHigh", list(reversed(d["runbooks"]["ShopMemoryHigh"]))), "ShopMemoryHigh (firing)"),
    ("runbook's own order, not priority",
     lambda d: d["runbooks"].__setitem__("ShopLogVolumeFull", list(reversed(d["runbooks"]["ShopLogVolumeFull"]))), "ShopLogVolumeFull (firing)"),
    ("wrong on",
     lambda d: d["runbooks"]["PaymentsUnreachable"][1].__setitem__("on", "firing"), "PaymentsUnreachable"),
    ("plain id",
     lambda d: d["runbooks"]["ShopErrorRateHigh"].__setitem__(0, "switch_back"), "plain id"),
    ("missing alert", lambda d: d["runbooks"].pop("ShopLatencyHigh"), "ShopLatencyHigh"),
    ("extra alert", lambda d: d["runbooks"].__setitem__("Invented", [{"action": "switch_back", "on": "firing"}]), "Invented"),
    ("wrong flag pair", lambda d: d["actions"]["degraded_on"]["alias"]["params"].__setitem__("value", "off"), "ShopErrorRateHigh"),
    ("undeclared action", lambda d: d["runbooks"]["ShopErrorRateHigh"].append({"action": "ghost", "on": "firing"}), "ghost"),
    ("op dropped", lambda d: d["runbooks"]["ShopMemoryHigh"].pop(), "ShopMemoryHigh (firing)"),
])
def test_the_checker_refuses_a_table_that_disagrees(name, fn, fragment):
    problems = agreement_problems(legacy_table(), mutated(fn))
    assert problems, f"{name}: the checker let a disagreeing table through"
    assert any(fragment in p for p in problems), f"{name}: no problem names {fragment!r}: {problems}"


def test_a_missing_sandbox_file_is_a_failure_that_names_it(tmp_path, monkeypatch):
    """The loud-failure path itself: point the helper at a folder with no file and it must fail naming the file."""
    monkeypatch.setattr(sys.modules[__name__], "SANDBOX_FILE", tmp_path / "sandbox" / "clockbot.yaml")
    with pytest.raises(pytest.fail.Exception) as e:
        sandbox_doc()
    assert "clockbot.yaml" in str(e.value) and "missing" in str(e.value)
