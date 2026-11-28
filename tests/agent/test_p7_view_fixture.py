"""The two view fixtures are the G1 view of their setup files (sealed, lane TA; written against lane R's pure function).

## Interface assumptions
 1. `clockbot.opsapi.agentview.profile_view(profile) -> dict` (lane R's M3 function: what `GET /v1/profile` answers for a loaded
    `Profile`; the plan's critic answers, M3).
 2. The comparison is on the structure the agent tests rely on, not on prose or defaults the loader may spell differently:
    the `sha256` (the fixtures carry a made-up one), `description`, `label`, `unit`, `params`, `params_one_of`, `cause` and
    `budget` are left out. Everything below is compared exactly: app name and hold_s; each service's kind, health (bool), logs,
    depends_on, members and external; each action's verb, targets, mode, undo, reversible, degrades, offered and its `when`
    lines; runbooks with phases; runbook_fallback; impact; recovery; each declared reading's kind, trust and service.
 3. A fixture that drifts from its file is a red test here, so a builder who edits `sandbox/clockbot.yaml` away from the view the
    agent tests were written on is told, and the fixtures are never edited by a builder.
"""
from pathlib import Path

import pytest

from .p7kit import view_dict

REPO = Path(__file__).resolve().parents[2]
FILES = {"sandbox": REPO / "sandbox" / "clockbot.yaml", "p": REPO / "tests" / "agent" / "fixtures" / "app_p" / "clockbot.yaml"}


def structure(v: dict) -> dict:
    return {
        "app": {"name": v["app"]["name"], "hold_s": v["app"]["hold_s"]},
        "services": {s: {k: d[k] for k in ("kind", "health", "logs", "depends_on", "members", "external")}
                     for s, d in v["services"].items()},
        "actions": {a: {**{k: d[k] for k in ("verb", "targets", "mode", "undo", "reversible", "degrades", "offered")},
                        "when": [(c["reading"], c["op"], c["value"]) for c in d["when"]]}
                    for a, d in v["actions"].items()},
        "runbooks": {a: [list(e) for e in es] for a, es in v["runbooks"].items()},
        "runbook_fallback": v["runbook_fallback"],
        "impact": [(c["reading"], c["op"], c["value"]) for c in v["impact"]],
        "recovery": {a: [(c["reading"], c["op"], c["value"]) for c in cs] for a, cs in v["recovery"].items()},
        "readings": {r: (d["kind"], d["trust"], d["service"]) for r, d in v["readings"].items()},
    }


@pytest.mark.parametrize("name", ["p", "sandbox"])
def test_the_fixture_is_the_view_of_its_file(name):
    from clockbot.opsapi.agentview import profile_view
    from clockbot.profile import load
    got = profile_view(load(FILES[name]))
    assert structure(got) == structure(view_dict(name))


def test_known_bad_the_view_of_one_file_is_never_the_other_files_fixture():
    from clockbot.opsapi.agentview import profile_view
    from clockbot.profile import load
    assert structure(profile_view(load(FILES["p"]))) != structure(view_dict("sandbox"))
