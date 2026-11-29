"""Install polish F6, read from deploy/docker/compose.yml and its README.

F6: every Docker install used the image tag `clockbot-install:local`, so a second install on the same host re-tagged the
first one's image. The tag is now `clockbot-install:${CLOCKBOT_IMAGE_TAG:-local}` (the default keeps an existing install
as it was). Docker is not run here (the rule for this Windows machine), so the interpolation is checked on the YAML text
with Compose's own `${NAME:-default}` rule written out below; the `docker compose config` test is for a Linux host.
"""
from __future__ import annotations

import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[2]
COMPOSE = REPO / "deploy" / "docker" / "compose.yml"
README = REPO / "deploy" / "docker" / "README.md"
TAGGED = "clockbot-install:${CLOCKBOT_IMAGE_TAG:-local}"


def compose_text() -> str:
    return COMPOSE.read_text(encoding="utf-8")


def interpolate(text: str, env: dict) -> str:
    """Compose's `${NAME:-default}`: the default when NAME is unset or empty."""
    return re.sub(r"\$\{([A-Z_]+):-([^}]*)\}", lambda m: env.get(m.group(1)) or m.group(2), text)


def image_services(doc) -> dict:
    return {n: s for n, s in doc["services"].items() if str(s.get("image", "")).startswith("clockbot-install:")}


# ---- F6 -----------------------------------------------------------------------------------------------------------
def test_f6_every_python_service_takes_its_tag_from_one_variable():
    on_image = image_services(yaml.safe_load(compose_text()))
    assert set(on_image) == {"proxyconf", "opsapi", "agent", "dashboard", "oncall", "egress",
                             "opsegressconf", "opsegress"}, sorted(on_image)
    assert {s["image"] for s in on_image.values()} == {TAGGED}, {n: s["image"] for n, s in on_image.items()}


def test_f6_the_default_keeps_an_existing_install_on_the_old_tag_and_a_second_install_gets_its_own():
    on_image = image_services(yaml.safe_load(compose_text()))
    assert {interpolate(s["image"], {}) for s in on_image.values()} == {"clockbot-install:local"}
    assert {interpolate(s["image"], {"CLOCKBOT_IMAGE_TAG": "second"}) for s in on_image.values()} == {"clockbot-install:second"}
    assert {interpolate(s["image"], {"CLOCKBOT_IMAGE_TAG": ""}) for s in on_image.values()} == {"clockbot-install:local"}


def test_f6_the_interpolation_helper_catches_a_fixed_tag():
    """A known-bad: the old file's fixed tag does not change when the variable is set, so the check above would fail on it."""
    assert interpolate("clockbot-install:local", {"CLOCKBOT_IMAGE_TAG": "second"}) == "clockbot-install:local"
    assert interpolate(TAGGED, {"CLOCKBOT_IMAGE_TAG": "second"}) == "clockbot-install:second"


def test_f6_no_service_still_names_the_fixed_tag():
    assert "clockbot-install:local" not in compose_text().replace(TAGGED, "")


def test_f6_the_header_no_longer_says_only_the_sandbox_can_live_beside_it():
    text = compose_text()
    assert "so both can live on one machine" not in text
    assert "CLOCKBOT_IMAGE_TAG" in text.split("x-health-http")[0].split("x-py")[0], "the comment above the image names the variable"


def test_f6_the_deploy_readme_tells_a_second_install_to_set_its_own_tag():
    text = README.read_text(encoding="utf-8").replace("\n", " ")
    assert re.search(r"second install on the same host sets its own `CLOCKBOT_IMAGE_TAG` in its `\.env`", text), text[:200]


def test_l1_the_second_install_advice_also_names_its_own_dashboard_port():
    """Both installs publish 127.0.0.1:${CLOCKBOT_DASHBOARD_PORT:-8080}, so a second one must set its own port too."""
    header = compose_text().split("x-health-http")[0].split("x-py")[0]
    assert "CLOCKBOT_DASHBOARD_PORT" in header, "the compose header's second-install advice leaves out the dashboard port"
    text = README.read_text(encoding="utf-8").replace(chr(10), " ")
    after = text.split("A second install on the same host", 1)[1].split("If `proxyconf` fails", 1)[0]
    assert "CLOCKBOT_DASHBOARD_PORT" in after, "the README's second-install sentence leaves out the dashboard port"


def test_l2_the_deploy_readme_wordings_read_one_way_only():
    text = README.read_text(encoding="utf-8").replace(chr(10), " ")
    assert "it starts nothing, stops nothing and changes no state" in text, "step 1 can be read as 'it starts, stops'"
    assert "the script then prints the line that applies it (step 4)" in text, "step 2: CLOCKBOT_MODE must not be the one that prints"


@pytest.mark.skipif(shutil.which("docker") is None or sys.platform == "win32",
                    reason="runs `docker compose config`: not run on the Windows machine; the YAML text tests above cover it")
def test_f6_compose_config_resolves_the_tag():
    def config(**env):
        with tempfile.TemporaryDirectory() as d:
            empty = Path(d) / "empty.env"
            empty.write_text("", encoding="utf-8")
            import os
            base = {k: v for k, v in os.environ.items() if k not in ("APP_NETWORK", "AGENT_KEY", "CLOCKBOT_IMAGE_TAG")
                    and not k.startswith("COMPOSE_")}
            r = subprocess.run(["docker", "compose", "--env-file", str(empty), "-f", str(COMPOSE), "config"],
                               capture_output=True, text=True, env={**base, "AGENT_KEY": "k" * 12,
                                                                     "APP_NETWORK": "myapp_default", **env},
                               cwd=REPO, timeout=60)
        assert r.returncode == 0, r.stderr
        return {s["image"] for n, s in yaml.safe_load(r.stdout)["services"].items() if str(s.get("image", "")).startswith("clockbot-install:")}
    assert config() == {"clockbot-install:local"}
    assert config(CLOCKBOT_IMAGE_TAG="second") == {"clockbot-install:second"}
