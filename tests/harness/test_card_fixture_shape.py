"""N12: tools/dash_fixture.py's card keys, per state, are the keys the card service really serves.

The service adds `source` and `injected_at` to harness/card.py's cards (harness/card_service.py `_running`, `_finished`),
so the guard compares with `CardService.snapshot()`, not with card.py alone. Known-bad first: a planted extra and a
planted missing key must each be reported by the comparison.
"""
from __future__ import annotations

from tools.dash_fixture import build_fixture_data

from .test_card_service import RID, T0, Rig


def served(tmp_path, monkeypatch, running: bool) -> dict:
    rig = Rig(tmp_path, monkeypatch, defer=running)
    rig.at(T0 - 2).svc.step()
    rig.svc.probe_step()
    rig.chaos.press(at=T0)
    rig.at(T0 + 1).svc.step()
    (c,) = rig.cards_now()
    assert c["run_id"] == RID and (c["word"] == "RUNNING") is running, c
    return c


def drift(fixture_card: dict, served_card: dict) -> list[str]:
    out = [f"fixture lacks {k!r}" for k in sorted(set(served_card) - set(fixture_card))]
    return out + [f"fixture has {k!r}, the service does not serve it" for k in sorted(set(fixture_card) - set(served_card))]


def fixture_card(state: str) -> dict:
    (c,) = build_fixture_data(state, now=1795846400.0)["card"]["/card"]["cards"]
    return c


def test_the_comparison_reports_a_planted_extra_and_a_planted_missing_key(tmp_path, monkeypatch):
    s = served(tmp_path, monkeypatch, running=False)
    assert drift(s, s) == []
    assert drift({**s, "bonus": 1}, s) == ["fixture has 'bonus', the service does not serve it"]
    assert drift({k: v for k, v in s.items() if k != "source"}, s) == ["fixture lacks 'source'"]
    assert drift({}, s) != [] and drift({}, {}) == []  # an empty card is compared, never waved through


def test_the_fixtures_running_card_has_the_keys_and_the_nameless_template_the_service_serves(tmp_path, monkeypatch):
    s = served(tmp_path, monkeypatch, running=True)
    f = fixture_card("incident")
    assert drift(f, s) == []
    assert f["template"] is None and s["template"] is None  # the public card never names a running fault


def test_the_fixtures_finished_card_has_the_keys_the_service_serves(tmp_path, monkeypatch):
    assert drift(fixture_card("resolved"), served(tmp_path, monkeypatch, running=False)) == []


def test_the_quiet_fixture_has_no_card():
    assert build_fixture_data("quiet", now=1795846400.0)["card"]["/card"]["cards"] == []
