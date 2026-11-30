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


def test_a_key_added_after_the_first_run_turns_live_on(tmp_path, capsys):
    # README order slip: setup.py first (no key -> RULES), the key pasted in after, setup.py again. Before the fix the
    # file kept CLOCKBOT_MODE=RULES for good, so the demo ran without the model and nothing said so.
    env = tmp_path / ".env"
    assert setup_tool.main(["setup.py", str(env)]) == 0
    assert setup_tool.read_env(env)["CLOCKBOT_MODE"] == "RULES"
    assert "No ANTHROPIC_API_KEY yet" in capsys.readouterr().out
    env.write_text(env.read_text(encoding="utf-8").replace("ANTHROPIC_API_KEY=", "ANTHROPIC_API_KEY=sk-test", 1),
                   encoding="utf-8")
    assert setup_tool.main(["setup.py", str(env)]) == 0
    assert setup_tool.read_env(env)["CLOCKBOT_MODE"] == "LIVE"
    out = capsys.readouterr().out
    assert "CLOCKBOT_MODE is now LIVE" in out and "docker compose up -d" in out and "sk-test" not in out, out
    assert env.read_text(encoding="utf-8").count("CLOCKBOT_MODE=") == 1


def test_the_key_taken_out_again_means_rules_again(tmp_path):
    env = tmp_path / ".env"
    env.write_text("ANTHROPIC_API_KEY=sk-test\n", encoding="utf-8")
    assert setup_tool.main(["setup.py", str(env)]) == 0
    assert setup_tool.read_env(env)["CLOCKBOT_MODE"] == "LIVE"
    env.write_text(env.read_text(encoding="utf-8").replace("ANTHROPIC_API_KEY=sk-test", 'ANTHROPIC_API_KEY=""', 1),
                   encoding="utf-8")
    assert setup_tool.main(["setup.py", str(env)]) == 0
    assert setup_tool.read_env(env)["CLOCKBOT_MODE"] == "RULES"


def test_an_owners_own_mode_line_is_never_rewritten(tmp_path, capsys):
    assert run(tmp_path, "ANTHROPIC_API_KEY=\nCLOCKBOT_MODE=LIVE\n")["CLOCKBOT_MODE"] == "LIVE"
    assert "No ANTHROPIC_API_KEY yet" not in capsys.readouterr().out
    env = tmp_path / ".env"
    env.write_text("CLOCKBOT_MODE=RULES\nANTHROPIC_API_KEY=sk-test\n", encoding="utf-8")   # first line: no marker above it
    assert setup_tool.main(["setup.py", str(env)]) == 0
    assert setup_tool.read_env(env)["CLOCKBOT_MODE"] == "RULES"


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


def test_the_folders_the_containers_write_to_exist_and_any_uid_may_write(tmp_path):
    # The agent runs as uid 10001; on Linux Docker creates a missing bind folder owned by root.
    run(tmp_path, "")
    for name in setup_tool.BIND_DIRS:
        d = tmp_path / name
        assert d.is_dir(), name
        if hasattr(__import__("os"), "geteuid"):  # mode bits are only meaningful on POSIX hosts
            assert d.stat().st_mode & 0o777 == 0o777, name


def test_every_writable_bind_mount_in_compose_is_made_by_setup():
    import re
    compose = (Path(__file__).resolve().parents[1] / "docker-compose.yml").read_text(encoding="utf-8")
    writable = {m.group(1) for m in re.finditer(r'"\./([A-Za-z0-9_.-]+):/[^":]+"', compose)}
    assert writable, "no writable bind mount found: the pattern is broken"
    assert writable <= set(setup_tool.BIND_DIRS), writable - set(setup_tool.BIND_DIRS)
