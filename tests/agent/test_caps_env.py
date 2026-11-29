"""The spend caps can be set for a deployment: CLOCKBOT_INCIDENT_USD and CLOCKBOT_DAY_USD (dollars, more than 0).
Unset means the defaults ($0.25 per incident, $2 per UTC day). A value that is not a positive number stops the
start, never guessed: a cap typed wrong must not turn into no cap."""
from __future__ import annotations

import pytest

from clockbot.agent import server
from clockbot.agent.model import Caps

from .test_incident import VIEW


def test_unset_keeps_the_defaults():
    caps = Caps.from_env({})
    assert (caps.incident_usd, caps.day_usd) == (Caps().incident_usd, Caps().day_usd) == (0.25, 2.0)
    assert Caps.from_env({"CLOCKBOT_DAY_USD": "  "}).day_usd == 2.0


def test_both_caps_are_read():
    caps = Caps.from_env({"CLOCKBOT_INCIDENT_USD": "0.5", "CLOCKBOT_DAY_USD": "20"})
    assert (caps.incident_usd, caps.day_usd) == (0.5, 20.0)
    assert caps.max_steps == Caps().max_steps and caps.prompt_tokens == Caps().prompt_tokens


@pytest.mark.parametrize("raw", ["abc", "0", "-1", "inf", "nan", "1e999", "$5"])
def test_a_cap_that_is_not_a_positive_number_stops_the_start(raw):
    # Known-bads: each of these would be no cap, or a cap that blocks every call, if it were taken.
    for var in ("CLOCKBOT_INCIDENT_USD", "CLOCKBOT_DAY_USD"):
        with pytest.raises(ValueError, match=var):
            Caps.from_env({var: raw})


def test_an_incident_cap_over_the_day_cap_stops_the_start():
    with pytest.raises(ValueError, match="CLOCKBOT_INCIDENT_USD"):
        Caps.from_env({"CLOCKBOT_INCIDENT_USD": "5", "CLOCKBOT_DAY_USD": "2"})


def test_the_agent_server_uses_them_in_live_mode(monkeypatch, tmp_path):
    monkeypatch.setenv("RUNS_DIR", str(tmp_path))
    monkeypatch.setenv("CLOCKBOT_MODE", "LIVE")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test-not-a-real-key")
    monkeypatch.setenv("CLOCKBOT_DAY_USD", "7.5")
    gw = server.create_app(agent_key="k", view=VIEW).state.manager.model
    assert gw.caps.day_usd == 7.5 and gw.caps.incident_usd == 0.25


def test_the_agent_server_refuses_a_bad_cap(monkeypatch, tmp_path):
    monkeypatch.setenv("RUNS_DIR", str(tmp_path))
    monkeypatch.setenv("CLOCKBOT_MODE", "LIVE")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test-not-a-real-key")
    monkeypatch.setenv("CLOCKBOT_DAY_USD", "unlimited")
    with pytest.raises(ValueError, match="CLOCKBOT_DAY_USD"):
        server.create_app(agent_key="k", view=VIEW)
