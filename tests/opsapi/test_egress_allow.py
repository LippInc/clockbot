"""The ops egress proxy's allow list, rendered from the setup file (`clockbot.opsapi.egressallow`), and the proxy's
allow-file mode (`clockbot.egress.allow_from_env`). No network: the renderer reads env values and prints host:port."""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from clockbot import egress
from clockbot.opsapi import egressallow
from clockbot.pages import senders as page_senders
from clockbot.profile import load

REPO = Path(__file__).resolve().parents[2]
SLACK_PATH = "T000TEST/B000TEST/" + "x" * 24  # test text in a Slack-shaped path; never sent anywhere

BASE = """version: 1
app: {name: notes, description: "A small notes app for the renderer tests."}
services:
  web: {platform: {kind: docker, project: notes, service: web}, health: "http://web:8000/healthz"}
"""


def setup_file(tmp_path: Path, page: str | None, extra_services: str = "") -> Path:
    f = tmp_path / "clockbot.yaml"
    f.write_text(BASE + extra_services + "actions: {}\n" + (page + "\n" if page else ""), encoding="utf-8")
    return f


def render(tmp_path, page, env, extra_services=""):
    return egressallow.allow_list(load(str(setup_file(tmp_path, page, extra_services))), env)


def test_ntfy_slack_and_webhook_render_their_sink_host_on_443(tmp_path):
    assert render(tmp_path, "page: {kind: ntfy, url_env: NTFY_URL}",
                  {"NTFY_URL": "https://ntfy.sh/clockbot-oncall?auth=tok"}) == ["ntfy.sh:443"]
    assert render(tmp_path, "page: {kind: slack, url_env: SLACK_WEBHOOK_URL}",
                  {"SLACK_WEBHOOK_URL": f"https://hooks.slack.com/services/{SLACK_PATH}"}) == ["hooks.slack.com:443"]
    assert render(tmp_path, "page: {kind: webhook, url_env: HOOK, secret_env: HOOK_SECRET}",
                  {"HOOK": "https://Pager.Example.com:8443/in", "HOOK_SECRET": "s" * 32}) == ["pager.example.com:8443"]


def test_a_private_http_sink_renders_its_own_port(tmp_path):
    assert render(tmp_path, "page: {kind: webhook, url_env: HOOK}", {"HOOK": "http://receiver:8080/page"}) == [
        "receiver:8080"]
    assert render(tmp_path, "page: {kind: ntfy, url_env: NTFY_URL}", {"NTFY_URL": "http://10.0.0.5/alerts"}) == [
        "10.0.0.5:80"]


def test_a_file_page_or_none_lists_nothing_and_a_managed_platform_lists_its_api(tmp_path):
    assert render(tmp_path, 'page: {kind: file, path: "/data/pages-sent.jsonl"}', {}) == []
    assert render(tmp_path, None, {}) == []
    vercel = "  site: {platform: {kind: vercel, project: notes-site}, health: \"https://notes.example.com/\"}\n"
    assert render(tmp_path, "page: {kind: ntfy, url_env: NTFY_URL}", {"NTFY_URL": "https://ntfy.sh/t"}, vercel) == [
        "api.vercel.com:443", "ntfy.sh:443"]
    assert "api.anthropic.com:443" not in egressallow.MANAGED_API.values()


@pytest.mark.parametrize("page, env, words", [
    ("page: {kind: ntfy, url_env: NTFY_URL}", {}, "env NTFY_URL not set"),
    ("page: {kind: slack, url_env: SLACK_WEBHOOK_URL}", {"SLACK_WEBHOOK_URL": "http://hooks.slack.com/services/x"},
     page_senders.URL_WHY),
    ("page: {kind: ntfy, url_env: NTFY_URL}", {"NTFY_URL": "https://ntfy.sh/"}, "not a topic url in env NTFY_URL"),
    ("page: {kind: webhook, url_env: HOOK, secret_env: HOOK_SECRET}", {"HOOK": "https://p.example.com/in"},
     "env HOOK_SECRET not set"),
    ("page: {kind: webhook, url_env: HOOK}", {"HOOK": "http://[fd00::5]:8080/in"}, "IPv6"),
    ("page: {kind: webhook, url_env: HOOK}", {"HOOK": "https://p.example.com:0/in"}, "bad url in env HOOK"),
])
def test_what_does_not_render_is_refused_naming_the_setting(tmp_path, page, env, words):
    with pytest.raises(egressallow.RenderError) as err:
        render(tmp_path, page, env)
    assert words in str(err.value)


def run_cli(*args, env=None):
    base = {k: v for k, v in os.environ.items() if k not in ("NTFY_URL", "SLACK_WEBHOOK_URL")}
    return subprocess.run([sys.executable, "-m", "clockbot.opsapi.egressallow", *args], capture_output=True, text=True,
                          cwd=REPO, env={**base, "PYTHONPATH": str(REPO), **(env or {})}, timeout=60)


def test_the_command_prints_one_line_and_never_the_url(tmp_path):
    f = setup_file(tmp_path, "page: {kind: slack, url_env: SLACK_WEBHOOK_URL}")
    out = run_cli(str(f), env={"SLACK_WEBHOOK_URL": f"https://hooks.slack.com/services/{SLACK_PATH}"})
    assert out.returncode == 0 and out.stdout == "hooks.slack.com:443\n"
    assert SLACK_PATH not in out.stdout + out.stderr


def test_a_render_failure_exits_2_with_nothing_on_stdout(tmp_path):
    f = setup_file(tmp_path, "page: {kind: slack, url_env: SLACK_WEBHOOK_URL}")
    out = run_cli(str(f))
    assert out.returncode == 2 and out.stdout == ""
    assert "env SLACK_WEBHOOK_URL not set" in out.stderr
    bad = run_cli(str(setup_file(tmp_path, "page: {kind: pager}")))
    assert bad.returncode == 2 and bad.stdout == ""  # a file that does not load renders nothing either
    secret_in_url = run_cli(str(f), env={"SLACK_WEBHOOK_URL": f"http://hooks.slack.com/services/{SLACK_PATH}"})
    assert secret_in_url.returncode == 2 and SLACK_PATH not in secret_in_url.stderr + secret_in_url.stdout


def test_env_files_are_read_and_win_over_the_process_environment(tmp_path):
    f = setup_file(tmp_path, "page: {kind: ntfy, url_env: NTFY_URL}")
    envf = tmp_path / "ops.env"
    envf.write_text("# keys\n\nAGENT_KEY=abc\n; also a comment\nNTFY_URL=\"https://ntfy.example.org/oncall\"\n"
                    "not a line\n", encoding="utf-8")
    out = run_cli(str(f), "--env-file", str(envf), env={"NTFY_URL": "https://ntfy.sh/other"})
    assert out.returncode == 0 and out.stdout == "ntfy.example.org:443\n", out.stderr
    missing = run_cli(str(f), "--env-file", str(tmp_path / "nope.env"))
    assert missing.returncode == 2 and "nope.env" in missing.stderr


# ---- the proxy's allow-file mode ------------------------------------------------------------------------------------

def test_the_proxy_reads_its_list_from_the_file_and_ignores_egress_allow(tmp_path):
    allow = tmp_path / "ops-egress.allow"
    allow.write_text("ntfy.sh:443,api.vercel.com:443\n", encoding="ascii")
    got = egress.allow_from_env({"EGRESS_ALLOW_FILE": str(allow), "EGRESS_ALLOW": "api.anthropic.com:443"})
    assert got == ["ntfy.sh:443", "api.vercel.com:443"]
    allow.write_text("\n", encoding="ascii")
    assert egress.allow_from_env({"EGRESS_ALLOW_FILE": str(allow)}) == []  # empty allows nothing, no default list
    assert egress.allow_from_env({}) == ["api.anthropic.com:443"]  # the agent's proxy, as before


def test_a_missing_allow_file_stops_the_proxy(tmp_path, capsys):
    with pytest.raises(SystemExit) as err:
        egress.allow_from_env({"EGRESS_ALLOW_FILE": str(tmp_path / "gone.allow")})
    assert err.value.code == 2 and "gone.allow" in capsys.readouterr().err
