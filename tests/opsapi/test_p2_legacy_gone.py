"""Part 2's legacy lane: the ops API knows an app only from its setup file.

- `CLOCKBOT_PROFILE` unset or `legacy` is refused at start with one plain line naming the setup file it needs, exit
  code 2, on every way in: `create_app`, `python -m clockbot.opsapi` (the product launcher) and
  `python -m sandbox.demo.opsapi` (the sandbox launcher). With the sandbox file the sandbox launcher builds the app.
- The built-in shop table's routes are gone: `/v1/metrics`, `/v1/flags`, `/v1/ledger` and `/v1/disk` answer 404.
- Shadow mode, the runbook loader and the alias are gone: no module, no setting, and an `alias` line is refused in
  any file, a sandbox one included.
"""
from __future__ import annotations

import importlib.util
import os
import subprocess
import sys

import httpx
import pytest

from clockbot.opsapi import app as opsapp
from clockbot.opsapi import config
from clockbot.profile import ProfileError, load
from clockbot.profile.load import ALIAS_GONE
from tests.opsapi.test_p2_core_kit import AGENT, REPO, make, profile_text  # noqa: F401  (make: the fixture)

SANDBOX_FILE = REPO / "sandbox" / "clockbot.yaml"
LINE = "file: " + opsapp.NO_PROFILE


def _settings(tmp_path) -> config.Settings:
    return config.Settings(data_dir=tmp_path / "data", agent_key="agent-test-key")


# ---- scope 1: refused at start -------------------------------------------------------------------------------
@pytest.mark.parametrize("value", [None, "", "legacy", "  legacy  "])
def test_create_app_without_a_setup_file_is_refused_with_one_line_naming_the_file(tmp_path, monkeypatch, value):
    if value is None:
        monkeypatch.delenv("CLOCKBOT_PROFILE", raising=False)
    else:
        monkeypatch.setenv("CLOCKBOT_PROFILE", value)
    with pytest.raises(ProfileError) as e:
        opsapp.create_app(_settings(tmp_path), http=httpx.AsyncClient(), drivers={}, readings=object())
    assert [str(r) for r in e.value.reasons] == [LINE]
    assert "CLOCKBOT_PROFILE" in LINE and "clockbot.yaml" in LINE
    assert not (tmp_path / "data").exists() or not list((tmp_path / "data").rglob("*.jsonl")), "nothing was logged"


def _run(module: str, value: str | None, tmp_path) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if k not in ("CLOCKBOT_PROFILE", "CLOCKBOT_PROFILE_SHADOW")}
    if value is not None:
        env["CLOCKBOT_PROFILE"] = value
    env["DATA_DIR"] = str(tmp_path / "data")
    env["PYTHONPATH"] = str(REPO)
    return subprocess.run([sys.executable, "-m", module], cwd=REPO, env=env, capture_output=True, text=True,
                          timeout=110)


@pytest.mark.parametrize("module", ["clockbot.opsapi", "sandbox.demo.opsapi"])
@pytest.mark.parametrize("value", ["legacy", None])
def test_both_launchers_exit_2_with_the_one_line_on_legacy_or_unset(tmp_path, module, value):
    out = _run(module, value, tmp_path)
    assert out.returncode == 2, (out.returncode, out.stderr[-2000:])
    assert out.stderr.strip().splitlines() == [LINE], out.stderr[-2000:]


def test_the_sandbox_launcher_builds_the_app_on_the_sandbox_file(tmp_path, monkeypatch):
    from sandbox.demo import opsapi as launcher
    monkeypatch.setenv("CLOCKBOT_PROFILE", str(SANDBOX_FILE))
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "data"))
    app = launcher.build({"CLOCKBOT_PROFILE": str(SANDBOX_FILE), "PLATFORM_KEY": "k" * 12}, http=httpx.AsyncClient())
    assert app.state.profile.sha256 == load(SANDBOX_FILE).sha256
    assert app.state.registry is not None


def test_the_launchers_refuse_legacy_before_building_anything():
    from clockbot.opsapi import launch
    from sandbox.demo import opsapi as launcher
    built = []
    for env in ({}, {"CLOCKBOT_PROFILE": "legacy"}, {"CLOCKBOT_PROFILE": " "}):
        for build in (launch.build, launcher.build):
            with pytest.raises(ProfileError) as e:
                build(env, create=lambda **kw: built.append(kw))
            assert [str(r) for r in e.value.reasons] == [LINE]
    assert built == []


# ---- scope 2: the built-in table's routes ----------------------------------------------------------------------
async def test_the_shop_table_routes_are_gone(make):
    rig = make(profile_text("  restart_web: {verb: restart, targets: [web], mode: watch}\n"))
    for path in ("/v1/metrics/error_ratio_5xx", "/v1/flags", "/v1/ledger", "/v1/disk"):
        r = await rig.client.get(path, headers=AGENT)
        assert r.status_code == 404, (path, r.status_code, r.text)
    assert not hasattr(rig.app.state, "tel")


def test_the_ops_api_holds_no_built_in_op_table():
    for name in ("OP_PARAMS", "NoParams", "ServiceParams", "FlagParams"):
        assert not hasattr(opsapp, name), name
    for name in ("LOG_SERVICES", "FLAG_CHANGES", "MUTATING_OPS"):
        assert not hasattr(config, name), name
    assert set(config.BUDGETS) == {"page", "intake_page", "test_page"}  # page budgets only (check-live: test pages)


# ---- scopes 3, 4, 7: shadow mode, the alias, the runbook loader -----------------------------------------------
def test_shadow_mode_and_the_runbook_loader_are_gone():
    assert importlib.util.find_spec("clockbot.opsapi.shadow") is None
    assert importlib.util.find_spec("clockbot.runbooks") is None
    assert not (REPO / "runbooks").exists()
    for rel in ("docker-compose.yml", "sandbox/demo/opsapi.py", "clockbot/opsapi/app.py", "clockbot/opsapi/launch.py",
                "clockbot/opsapi/config.py", "Dockerfile"):
        text = (REPO / rel).read_text(encoding="utf-8")
        assert "CLOCKBOT_PROFILE_SHADOW" not in text, rel
        assert "RUNBOOK_DIR" not in text and "runbook_dir" not in text, rel
    assert not hasattr(config.Settings(), "runbook_dir")


@pytest.mark.parametrize("line", ["alias: {op: set_flag, params: {name: degraded_mode, value: 'on'}}", "alias:"])
@pytest.mark.parametrize("folder", ["sandbox", "elsewhere"])
def test_an_alias_is_refused_in_any_file(tmp_path, folder, line):
    text = SANDBOX_FILE.read_text(encoding="utf-8")
    old = "  flag_degraded_on:\n"
    assert text.count(old) == 1
    text = text.replace(old, old + f"    {line}\n")
    f = tmp_path / folder / "clockbot.yaml"
    f.parent.mkdir()
    f.write_text(text, encoding="utf-8")
    with pytest.raises(ProfileError) as e:
        load(f)
    got = [(r.path, r.message) for r in e.value.reasons if r.path.startswith("actions.")]  # elsewhere: demo is refused too
    assert got == [("actions.flag_degraded_on.alias", f"flag_degraded_on: {ALIAS_GONE}")], got


def test_the_registry_has_no_alias_code():
    from clockbot.opsapi import registry as reg
    assert not hasattr(reg, "AliasGroup")
    for name in ("alias", "aliases", "alias_declaration"):
        assert not hasattr(reg.Registry, name), name
    assert not hasattr(reg.Entry, "op_key")
