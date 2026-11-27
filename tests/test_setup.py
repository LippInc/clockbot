"""tools/setup.py: keys generated once, and one explicit mode for the agent and the grader."""
import importlib.util
from pathlib import Path

spec = importlib.util.spec_from_file_location("setup_tool", Path(__file__).resolve().parents[1] / "tools" / "setup.py")
setup_tool = importlib.util.module_from_spec(spec)
spec.loader.exec_module(setup_tool)


def run(tmp_path, text):
    env = tmp_path / ".env"
    env.write_text(text, encoding="utf-8")
    assert setup_tool.main(["setup.py", str(env)]) == 0
    return setup_tool.read_env(env)


def test_key_present_means_live(tmp_path):
    assert run(tmp_path, "ANTHROPIC_API_KEY=sk-test\n")["CLOCKBOT_MODE"] == "LIVE"


def test_no_key_means_rules(tmp_path):
    assert run(tmp_path, "ANTHROPIC_API_KEY=\n")["CLOCKBOT_MODE"] == "RULES"
    assert run(tmp_path, "")["CLOCKBOT_MODE"] == "RULES"


def test_an_explicit_mode_is_kept(tmp_path):
    assert run(tmp_path, "ANTHROPIC_API_KEY=sk-test\nCLOCKBOT_MODE=RULES\n")["CLOCKBOT_MODE"] == "RULES"


def test_keys_are_generated_once(tmp_path):
    first = run(tmp_path, "ANTHROPIC_API_KEY=\n")
    again = setup_tool.read_env(tmp_path / ".env")
    assert setup_tool.main(["setup.py", str(tmp_path / ".env")]) == 0
    assert setup_tool.read_env(tmp_path / ".env") == again == first
    assert all(first[k] for k in setup_tool.GENERATED)


def test_compose_gives_agent_and_grader_the_same_mode_default():
    import yaml
    c = yaml.safe_load((Path(__file__).resolve().parents[1] / "docker-compose.yml").read_text(encoding="utf-8"))
    assert c["services"]["agent"]["environment"]["CLOCKBOT_MODE"] == c["services"]["grader"]["environment"]["CLOCKBOT_MODE"]
