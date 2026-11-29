"""D2-T: a stranger can make a first incident. The README and each deploy README carry, after the install, what
`check --test-alert` does and one real-alert recipe for a `generic` source. The recipe is read from the README text
itself, so the doc and these checks cannot drift: its YAML loads in a minimal setup file, its body passes through the
generic adapter with that source and gives one firing alert, and its commands send that body to the route."""
import json
import re
import shlex
import time
from pathlib import Path

import pytest
import yaml

from clockbot.alerts.adapters import ADAPTERS
from clockbot.profile import load

ROOT = Path(__file__).resolve().parents[2]
DOCS = {"README.md": ROOT / "README.md", "host": ROOT / "deploy/host/README.md",
        "docker": ROOT / "deploy/docker/README.md"}
FENCE = re.compile(r"```(\w+)\n(.*?)```", re.S)
SECRET = "s3cret-token-value"
TITLE = "First incident, two ways"


def recipe(name: str, text: str | None = None) -> dict:
    """The first-incident section of a doc: its YAML, its body and its commands, as written there."""
    text = DOCS[name].read_text(encoding="utf-8") if text is None else text
    start = text.find(TITLE)
    assert start >= 0, f"{name}: no '{TITLE}' section"
    heading_end = text.find("\n", start)
    nxt = re.search(r"\n#{1,6} ", text[heading_end:])   # the section ends at the next heading of any level
    section = text[start:heading_end + nxt.start()] if nxt else text[start:]
    found = FENCE.findall(section)
    yamls = [b for lang, b in found if lang == "yaml"]
    bodies = [b for lang, b in found if lang == "json"]
    cmds = [b.strip() for lang, b in found if lang == "bash"]
    assert len(yamls) == 1 and len(bodies) == 1 and cmds, f"{name}: want one yaml, one json and a command: {found}"
    return {"section": section, "yaml": yamls[0], "body": bodies[0].strip(), "cmds": cmds}


def minimal_file(tmp_path, source_yaml: str) -> Path:
    """The host README's own step-1 file (one service, `web`) with the recipe's `alerts:` lines added."""
    host = FENCE.findall(DOCS["host"].read_text(encoding="utf-8"))
    base = yaml.safe_load(next(b for lang, b in host if lang == "yaml" and "services:" in b))
    base.update(yaml.safe_load(source_yaml))
    path = tmp_path / "clockbot.yaml"
    path.write_text(yaml.safe_dump(base), encoding="utf-8")
    return path


def source_info(profile) -> dict:
    src = next(x for x in profile.alerts.sources if x.id == "mycheck")
    return {**src.model_dump(mode="json", by_alias=True), "id": src.id, "services": list(profile.services)}


def parse(info, body: str, secret=SECRET, token=SECRET):
    return ADAPTERS["generic"].parse(body.encode(), {"Authorization": f"Bearer {token}"}, info, secret, time.time())


@pytest.mark.parametrize("name", list(DOCS))
def test_the_recipes_yaml_loads_in_a_minimal_file_and_its_body_gives_one_firing_alert(name, tmp_path):
    r = recipe(name)
    profile = load(minimal_file(tmp_path, r["yaml"]))
    assert [s.id for s in profile.alerts.sources] == ["builtin", "mycheck"]
    parsed = parse(source_info(profile), r["body"])
    assert parsed.refusal is None and len(parsed.alerts) == 1
    [a] = parsed.alerts
    assert (a.name, a.status, a.service, a.source) == ("CheckoutSlow", "firing", "web", "mycheck")
    gone = parse(source_info(profile), r["body"].replace('"down"', '"up"'))
    assert [x.status for x in gone.alerts] == ["resolved"], "the doc says the same body with status up resolves it"


@pytest.mark.parametrize("name", list(DOCS))
def test_known_bad_the_checks_fail_on_a_recipe_that_does_not_work(name, tmp_path):
    r = recipe(name)
    profile = load(minimal_file(tmp_path, r["yaml"]))
    info = source_info(profile)
    assert parse(info, r["body"].replace('"down"', '"broken"')).refusal.startswith("unknown_status")
    assert parse(info, r["body"], token="not-the-secret").refusal == "bad_signature"
    assert parse(info, r["body"].replace('"id"', '"ident"')).refusal == "missing_field:fingerprint"
    with pytest.raises(Exception):   # a source that lost its secret name is a file the loader refuses
        load(minimal_file(tmp_path, r["yaml"].replace("      secret_env: ALERT_WEBHOOK_TOKEN\n", "")))


def _command_parts(cmd: str):
    """(url, authorization header word, payload) of a curl command, with the `$(...)` token lookup left as written."""
    words = shlex.split(cmd.replace("\n", " "))
    url = next(w for w in words if w.startswith("http://"))
    header = next(w for w in words if w.startswith("Authorization: Bearer"))
    return url, header, words[words.index("-d") + 1]


@pytest.mark.parametrize("name", list(DOCS))
def test_each_command_sends_the_recipes_body_to_the_sources_route_with_the_install_token(name):
    r = recipe(name)
    host_url, docker_url = "http://127.0.0.1:470/v1/alerts/in/mycheck", "http://opsapi:7000/v1/alerts/in/mycheck"
    wanted = {"host": [host_url], "docker": [docker_url], "README.md": [host_url, docker_url]}[name]
    urls = []
    for cmd in r["cmds"]:
        url, header, payload = _command_parts(cmd)
        urls.append(url)
        assert json.loads(payload) == json.loads(r["body"])
        assert header.startswith("Authorization: Bearer $(") and "ALERT_WEBHOOK_TOKEN=" in header
        if "opsapi:7000" in url:   # the Docker install's ops API is not on the host: the command runs on the app's network
            assert "docker run --rm --network" in cmd and "APP_NETWORK=" in cmd and "deploy/docker/.env" in cmd
        else:
            assert url.startswith("http://127.0.0.1:470/") and "/etc/clockbot/ops.env" in cmd
    assert urls == wanted


@pytest.mark.parametrize("name", list(DOCS))
def test_each_doc_says_what_the_test_alert_does_and_where_its_report_is(name):
    section = recipe(name)["section"]
    for phrase in ("check --test-alert", "never runs a fix", "never calls the model", "report.md"):
        assert phrase in section, f"{name}: the first-incident section does not say {phrase!r}"


def test_known_bad_the_doc_checks_fail_on_a_doc_with_no_recipe():
    with pytest.raises(AssertionError):
        recipe("host", "## Install\n\nnothing here\n")
    with pytest.raises(AssertionError):
        recipe("host", TITLE + "\n\n```bash\ncurl x\n```\n")


@pytest.mark.parametrize("name", list(DOCS))
def test_the_section_sits_right_after_the_install(name):
    text = DOCS[name].read_text(encoding="utf-8")
    at = text.find(TITLE)
    assert at >= 0
    after = {"README.md": "Before you trust it", "host": "### 4. Look", "docker": "If `proxyconf` fails"}[name]
    assert 0 < text.find(after) - at < 5000, "the page's next step follows the section within a screen or two"
    before = {"host": "### 2. Install", "docker": "## 4. Up", "README.md": "## Use it on your own app"}[name]
    assert 0 < at - text.find(before) < 12000
