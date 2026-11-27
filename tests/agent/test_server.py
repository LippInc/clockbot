import pytest

from clockbot.agent import server


def test_server_reads_clockbot_mode(monkeypatch, tmp_path):
    monkeypatch.setenv("RUNS_DIR", str(tmp_path))
    monkeypatch.setenv("CLOCKBOT_MODE", "NOOP")
    app = server.create_app(agent_key="k")
    assert app.state.manager.mode == "NOOP"


def test_server_defaults_to_rules(monkeypatch, tmp_path):
    monkeypatch.setenv("RUNS_DIR", str(tmp_path))
    monkeypatch.delenv("CLOCKBOT_MODE", raising=False)
    assert server.create_app(agent_key="k").state.manager.mode == "RULES"


def test_server_refuses_a_mode_it_does_not_have(monkeypatch, tmp_path):
    # a LIVE run must never quietly run as RULES under the LIVE label
    monkeypatch.setenv("RUNS_DIR", str(tmp_path))
    monkeypatch.setenv("CLOCKBOT_MODE", "LIVE")
    with pytest.raises(ValueError):
        server.create_app(agent_key="k")
