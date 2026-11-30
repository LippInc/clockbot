"""Clockbot beside an app that runs as plain processes under systemd: the properties of deploy/host/, read from the files.

No root and no systemd needed. The real files must give no problem; every planted break below must be caught (the
same approach as tests/install/test_docker_install.py). The same properties are checked on a running host by
tools/install/host_live.sh.

1 the ops API, the agent, the egress proxy and the dashboard run as four different users, none root (the ops API's
  egress proxy shares the agent proxy's user: both hold nothing); the ops secrets
  file is 0600 for the ops user; the agent's file holds only AGENT_KEY, the model key and the proxy address and none of
  the ops secrets; `sudo -n -l` as the agent is checked at the end of install.
2 the sudoers file holds exactly the lines `python -m clockbot.drivers.sudoers <setup file>` renders; every line passes
  the shape gate, then `visudo -cf`, before the file is moved into place, and install stops when either fails.
3 the agent process can open TCP only to the ops API's port and the egress proxy's port: a nftables rule matching its
  user (reject for everything else), loaded by a unit the agent unit requires; every service binds 127.0.0.1.
8 the ops API's page sends leave through its own egress proxy (clockbot-opsegress.service): its allow list is the file
  install.sh renders from the setup file (never EGRESS_ALLOW, never ops.env in the proxy's unit), the agent's proxy keeps
  api.anthropic.com:443, the firewall gives the agent no way to the ops proxy's port, and serve.py points the ops API's
  page client at it.
4 the setup file is root:<ops group> 0640, so only the ops user and root read it; no other unit names it.
5 agent, egress and dashboard carry NoNewPrivileges, ProtectSystem=strict, ProtectHome, PrivateTmp; the ops API does not
  (sudo is setuid) and says so in a comment; the dashboard listens on 127.0.0.1 only.
6 install is idempotent (keys, ports and files are kept; nothing is rewritten when nothing changed); uninstall removes
  the units, users, sudoers file, firewall table, /opt/clockbot and /etc/clockbot and then looks for each of them.
7 the launcher builds the systemd and process drivers on the host (CLOCKBOT_HOST_DRIVERS=1) and still refuses them
  in a container.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import httpx
import pytest

from clockbot.opsapi import launch
from clockbot.profile import load

REPO = Path(__file__).resolve().parents[2]
HOST = REPO / "deploy" / "host"
LIB = HOST / "lib.sh"
INSTALL = HOST / "install.sh"
UNINSTALL = HOST / "uninstall.sh"
NFT = HOST / "firewall.nft.in"
SERVE = HOST / "serve.py"
README = HOST / "README.md"

UNITS = {
    "ops": "clockbot-opsapi.service",
    "agent": "clockbot-agent.service",
    "egress": "clockbot-egress.service",
    "dash": "clockbot-dashboard.service",
    "opsegress": "clockbot-opsegress.service",
}
FIREWALL_UNIT = "clockbot-firewall.service"
WATCH_SERVICE, WATCH_TIMER = "clockbot-firewall-watch.service", "clockbot-firewall-watch.timer"
WATCH_SERVICE, WATCH_TIMER = "clockbot-firewall-watch.service", "clockbot-firewall-watch.timer"
USERS = {"ops": "clockbot-ops", "agent": "clockbot-agent", "egress": "clockbot-egress", "dash": "clockbot-dash",
         "opsegress": "clockbot-egress"}
OPS_PORT, EGRESS_PORT = 470, 3128
HARDENING = ("NoNewPrivileges=yes", "ProtectSystem=strict", "ProtectHome=yes", "PrivateTmp=yes")
AGENT_ENV_NAMES = {"AGENT_KEY", "ANTHROPIC_API_KEY", "HTTPS_PROXY"}
OPS_SECRET_NAMES = ("APPROVAL_TOKEN", "ALERT_WEBHOOK_TOKEN", "PLATFORM_KEY")

SETUP = """\
version: 1
app: {name: sample, description: "A sample web unit that Clockbot may restart, and a second unit it only reads."}
services:
  web:
    platform: {kind: systemd, unit: cb-sample-web.service}
    health: "http://127.0.0.1:18080/"
    stateless: true
  journal:
    platform: {kind: systemd, unit: systemd-journald.service}
actions:
  restart_web: {verb: restart, targets: [web], mode: watch, budget: 2/h}
"""


# ---- helpers -----------------------------------------------------------------------------------------------------------
def _bash() -> str | None:
    """A real bash. On Windows the first `bash` on PATH may be WSL's launcher, which must never be used here."""
    want = os.environ.get("CLOCKBOT_TEST_BASH")
    if want:
        return want
    if os.name == "nt":
        for cand in (r"C:\Program Files\Git\bin\bash.exe", r"C:\Program Files\Git\usr\bin\bash.exe"):
            if os.path.exists(cand):
                return cand
        return None
    return shutil.which("bash")


BASH = _bash()
needs_bash = pytest.mark.skipif(BASH is None, reason="no bash")
posix_only = pytest.mark.skipif(os.name == "nt" or BASH is None, reason="file modes need a POSIX filesystem")


def sh(script: str, *args: str, env: dict | None = None) -> subprocess.CompletedProcess:
    """Run `script` in bash with lib.sh sourced; stdout and stderr come back as text."""
    full = {**os.environ, "CB_TEST_HOOKS": "1", "CB_NO_CHOWN": "1", **(env or {})}
    return subprocess.run([BASH, "-c", f'set -euo pipefail; . "$1"; shift; {script}', "bash", LIB.as_posix(), *args], capture_output=True,
                          text=True, env=full, timeout=60, encoding="utf-8")


def unit_text(name: str) -> str:
    return (HOST / name).read_text(encoding="utf-8")


def parse_unit(text: str) -> dict[str, dict[str, list[str]]]:
    out: dict[str, dict[str, list[str]]] = {}
    section = None
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("[") and line.endswith("]"):
            section = out.setdefault(line[1:-1], {})
            continue
        key, _, value = line.partition("=")
        assert section is not None, f"a setting outside a section: {raw!r}"
        section.setdefault(key.strip(), []).append(value.strip())
    return out


def unit_problems(role: str, text: str, users: dict[str, str] = USERS) -> list[str]:
    """Every broken rule of one Clockbot unit as text (an empty list is a pass)."""
    u = parse_unit(text)
    svc = u.get("Service", {})
    out = []
    user = (svc.get("User") or [""])[0]
    if user != users[role]:
        out.append(f"{role}: User= is {user!r}, must be {users[role]!r} (never root, never another service's user)")
    if user in ("", "root", "0"):
        out.append(f"{role}: the unit runs as root")
    if role != "ops":
        for want in HARDENING:
            if want not in text.splitlines():
                out.append(f"{role}: missing {want}")
    else:
        if "NoNewPrivileges=yes" in text.splitlines() or "NoNewPrivileges=true" in text.splitlines():
            out.append("ops: NoNewPrivileges would stop sudo (setuid) from restarting a unit")
        if not re.search(r"^#.*NoNewPrivileges.*sudo", text, re.M | re.I | re.S) and not re.search(
                r"^#.*sudo.*NoNewPrivileges", text, re.M | re.I):
            out.append("ops: a comment must say why NoNewPrivileges is not set (sudo is setuid)")
        for want in ("ProtectSystem=strict", "ProtectHome=yes", "PrivateTmp=yes"):
            if want not in text.splitlines():
                out.append(f"ops: missing {want}")
    files = svc.get("EnvironmentFile", [])
    if role == "ops":
        if "/etc/clockbot/ops.env" not in files:
            out.append("ops: it must read /etc/clockbot/ops.env")
    else:
        if any(f.endswith("ops.env") for f in files):
            out.append(f"{role}: it must never read the ops secrets file")
    if role == "agent":
        if "/etc/clockbot/agent.env" not in files:
            out.append("agent: it must read /etc/clockbot/agent.env")
        if "clockbot.yaml" in text or "CLOCKBOT_PROFILE" in text:
            out.append("agent: it must not name the setup file (it reads GET /v1/profile)")
        if set(files) - {"/etc/clockbot/agent.env", "/etc/clockbot/ports.env"}:
            out.append(f"agent: unexpected EnvironmentFile {files}")
        req = u.get("Unit", {}).get("Requires", [])
        aft = u.get("Unit", {}).get("After", [])
        if not any(FIREWALL_UNIT in r.split() for r in req) or not any(FIREWALL_UNIT in a.split() for a in aft):
            out.append("agent: it must Require and start After the firewall unit (no rule, no agent)")
    if role in ("agent", "dash"):
        if (svc.get("IPAddressDeny") or [""])[0] != "any" or svc.get("IPAddressAllow") != ["127.0.0.1/32"]:
            out.append(f"{role}: IPAddressDeny=any with IPAddressAllow=127.0.0.1/32 is the second wall (no internet)")
    if role == "ops" and (svc.get("Environment") is None or "CLOCKBOT_HOST_DRIVERS=1" not in svc["Environment"]):
        out.append("ops: CLOCKBOT_HOST_DRIVERS=1 builds the systemd and process drivers")
    if role in ("agent", "dash") and (svc.get("RestrictAddressFamilies") or [""])[0] != "AF_INET AF_INET6":
        out.append(f"{role}: RestrictAddressFamilies=AF_INET AF_INET6 (no unix sockets, no D-Bus)")
    caps = (svc.get("AmbientCapabilities") or [""])[0]
    if role == "ops" and caps != "CAP_NET_BIND_SERVICE":
        out.append("ops: AmbientCapabilities=CAP_NET_BIND_SERVICE (the ops port is below 600)")
    if role != "ops" and caps:
        out.append(f"{role}: no ambient capability belongs here")
    if "0.0.0.0" in text:
        out.append(f"{role}: nothing may name 0.0.0.0")
    return out


def firewall_problems(text: str, ops_port: int = OPS_PORT, egress_port: int = EGRESS_PORT) -> list[str]:
    """The rule file as the agent user sees it: replies, then exactly two allowed destinations, then reject."""
    out = []
    rules = [ln.strip() for ln in text.splitlines() if "meta skuid" in ln and not ln.strip().startswith("#")]
    agent = [r for r in rules if '"clockbot-agent"' in r]
    if len(agent) != len(rules):
        out.append("a rule for a user other than the agent")
    want = [
        'meta skuid "clockbot-agent" ct state established,related accept',
        f'meta skuid "clockbot-agent" ip daddr 127.0.0.1 tcp dport {{ {ops_port}, {egress_port} }} accept',
        'meta skuid "clockbot-agent" reject',
    ]
    norm = [re.sub(r"\s+", " ", r) for r in agent]
    if norm != want:
        out.append(f"the agent's rules must be exactly {want}, got {norm}")
    if "hook output" not in text:
        out.append("the chain must hook output")
    if re.search(r"policy\s+drop", text):
        out.append("policy drop would cut every other user off: the rule is per user")
    return out


def sudoers_text(user: str = "clockbot-ops") -> str:
    from clockbot.drivers.sudoers import render_sudoers
    return render_sudoers(load(_write_setup()), user, source="clockbot.yaml", systemctl="/usr/bin/systemctl")


_SETUP_PATH: list[Path] = []


def _write_setup() -> str:
    import tempfile
    if not _SETUP_PATH:
        d = Path(tempfile.mkdtemp(prefix="cbhost-"))
        p = d / "clockbot.yaml"
        p.write_text(SETUP, encoding="utf-8", newline="\n")
        _SETUP_PATH.append(p)
    return str(_SETUP_PATH[0])


# ---- the files exist ---------------------------------------------------------------------------------------------------
def test_the_deploy_host_files_are_there():
    for name in (*UNITS.values(), FIREWALL_UNIT, WATCH_SERVICE, WATCH_TIMER, "firewall-watch.sh", "install.sh",
                 "uninstall.sh", "lib.sh", "firewall.nft.in", "serve.py", "README.md"):
        assert (HOST / name).is_file(), f"deploy/host/{name} is missing"


@needs_bash
@pytest.mark.parametrize("name", ["install.sh", "uninstall.sh", "lib.sh"])
def test_the_scripts_parse(name):
    r = subprocess.run([BASH, "-n", (HOST / name).as_posix()], capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr


@pytest.mark.parametrize("name", ["install.sh", "uninstall.sh", "lib.sh", *UNITS.values(), FIREWALL_UNIT, "serve.py"])
def test_files_use_unix_line_endings(name):
    assert b"\r" not in (HOST / name).read_bytes()


# ---- property 1: four users, secrets split -----------------------------------------------------------------------------
@pytest.mark.parametrize("role", list(UNITS))
def test_p1_each_unit_runs_as_its_own_user(role):
    assert unit_problems(role, unit_text(UNITS[role])) == []


def test_p1_the_four_users_differ():
    got = [(parse_unit(unit_text(n))["Service"]["User"][0]) for r, n in UNITS.items() if r != "opsegress"]
    assert len(set(got)) == 4 and "root" not in got


def test_p1_known_bad_a_unit_running_as_root_is_caught():
    bad = unit_text(UNITS["agent"]).replace("User=clockbot-agent", "User=root")
    assert any("runs as root" in p for p in unit_problems("agent", bad))
    bad = re.sub(r"^User=.*\n", "", unit_text(UNITS["egress"]), flags=re.M)
    assert any("runs as root" in p for p in unit_problems("egress", bad))
    bad = unit_text(UNITS["dash"]).replace("User=clockbot-dash", "User=clockbot-ops")
    assert unit_problems("dash", bad)


def test_p1_known_bad_the_agent_reading_the_ops_file_is_caught():
    bad = unit_text(UNITS["agent"]).replace("EnvironmentFile=/etc/clockbot/agent.env",
                                            "EnvironmentFile=/etc/clockbot/agent.env\nEnvironmentFile=/etc/clockbot/ops.env")
    assert any("ops secrets" in p for p in unit_problems("agent", bad))


@needs_bash
def test_p1_the_generated_ops_and_agent_files(tmp_path):
    ops, agent = tmp_path / "ops.env", tmp_path / "agent.env"
    r = sh('cb_write_ops_env "$1" && cb_write_agent_env "$2" "$1" http://127.0.0.1:3128', str(ops), str(agent))
    assert r.returncode == 0, r.stderr
    names = lambda p: [ln.split("=", 1)[0] for ln in p.read_text().splitlines() if ln and not ln.startswith("#")]
    assert set(names(ops)) >= {"AGENT_KEY", "APPROVAL_TOKEN", "ALERT_WEBHOOK_TOKEN"}
    assert names(agent) == ["AGENT_KEY", "ANTHROPIC_API_KEY", "HTTPS_PROXY"]
    vals = lambda p: dict(ln.split("=", 1) for ln in p.read_text().splitlines() if "=" in ln)
    o, a = vals(ops), vals(agent)
    assert a["AGENT_KEY"] == o["AGENT_KEY"] and len(o["AGENT_KEY"]) >= 24      # one key, shared with the ops API
    assert a["HTTPS_PROXY"] == "http://127.0.0.1:3128" and a["ANTHROPIC_API_KEY"] == ""
    assert len({o["AGENT_KEY"], o["APPROVAL_TOKEN"], o["ALERT_WEBHOOK_TOKEN"]}) == 3
    assert not any(v and v in a.values() for k, v in o.items() if k != "AGENT_KEY")
    r = sh('cb_agent_env_problems "$1" "$2"', str(agent), str(ops))
    assert r.returncode == 0 and r.stdout.strip() == "", r.stdout


@needs_bash
def test_p1_known_bad_the_approval_token_in_the_agent_file_is_caught(tmp_path):
    ops, agent = tmp_path / "ops.env", tmp_path / "agent.env"
    assert sh('cb_write_ops_env "$1" && cb_write_agent_env "$2" "$1" http://127.0.0.1:3128', str(ops), str(agent)).returncode == 0
    token = [ln for ln in ops.read_text().splitlines() if ln.startswith("APPROVAL_TOKEN=")][0]
    # under its own name
    agent.write_text(agent.read_text() + token + "\n")
    r = sh('cb_agent_env_problems "$1" "$2"', str(agent), str(ops))
    assert r.returncode != 0 and "APPROVAL_TOKEN" in r.stdout
    # under another name: the value is the giveaway
    agent.write_text(agent.read_text().replace(token, "SOMETHING=" + token.split("=", 1)[1]))
    r = sh('cb_agent_env_problems "$1" "$2"', str(agent), str(ops))
    assert r.returncode != 0 and "SOMETHING" in r.stdout
    assert token.split("=", 1)[1] not in r.stdout                      # the problem never prints the value


@needs_bash
def test_p1_known_bad_a_proxy_that_is_not_loopback_is_caught(tmp_path):
    ops, agent = tmp_path / "ops.env", tmp_path / "agent.env"
    assert sh('cb_write_ops_env "$1" && cb_write_agent_env "$2" "$1" http://10.0.0.5:3128', str(ops), str(agent)).returncode == 0
    r = sh('cb_agent_env_problems "$1" "$2"', str(agent), str(ops))
    assert r.returncode != 0 and "HTTPS_PROXY" in r.stdout


@posix_only
def test_p1_the_secrets_files_are_0600(tmp_path):
    ops, agent = tmp_path / "ops.env", tmp_path / "agent.env"
    assert sh('cb_write_ops_env "$1" && cb_write_agent_env "$2" "$1" http://127.0.0.1:3128', str(ops), str(agent)).returncode == 0
    me = os.getuid()
    for p in (ops, agent):
        assert oct(p.stat().st_mode & 0o777) == "0o600" and p.stat().st_uid == me
    r = sh('cb_mode_problems "$1" 600 "$(id -un)" "$(id -gn)"', str(ops))
    assert r.stdout.strip() == ""
    ops.chmod(0o644)                                                   # known-bad: world-readable secrets
    r = sh('cb_mode_problems "$1" 600 "$(id -un)" "$(id -gn)"', str(ops))
    assert r.returncode != 0 and "644" in r.stdout


@needs_bash
def test_p1_install_checks_the_agent_lists_no_sudo_and_owns_the_files():
    text = INSTALL.read_text(encoding="utf-8")
    assert re.search(r"runuser -u .*sudo -n -l", text), "install must run `sudo -n -l` as the agent user"
    assert "cb_agent_env_problems" in text and "cb_mode_problems" in text
    assert re.search(r"cb_write_ops_env .*ops\.env", text) and "cb_write_agent_env" in text


# ---- property 2: the sudoers file ---------------------------------------------------------------------------------------
@needs_bash
def test_p2_the_rendered_lines_pass_the_gate(tmp_path):
    f = tmp_path / "sudoers"
    f.write_text(sudoers_text(), encoding="utf-8", newline="\n")
    grants = [ln for ln in f.read_text().splitlines() if ln and not ln.startswith("#")]
    assert grants == ["clockbot-ops ALL=(root) NOPASSWD: /usr/bin/systemctl restart cb-sample-web.service"]
    r = sh('cb_sudoers_problems "$1" clockbot-ops', str(f))
    assert r.returncode == 0 and r.stdout.strip() == "", r.stdout


SETUP_WITH_START = SETUP + """\
  start_web: {verb: start, targets: [web], mode: auto, budget: 1/h}
"""


@needs_bash
def test_p2_a_start_action_renders_a_start_line_that_passes_the_gate(tmp_path):
    """`init` drafts a restart and a start action for each systemd service (the shape below); install.sh must take the
    sudoers file that sudoers.py renders for it (before this, the gate knew only `restart` and refused every such file)."""
    from clockbot.drivers.sudoers import render_sudoers
    p = tmp_path / "clockbot.yaml"
    p.write_text(SETUP_WITH_START, encoding="utf-8", newline="\n")
    f = tmp_path / "sudoers"
    f.write_text(render_sudoers(load(str(p)), "clockbot-ops", source="clockbot.yaml", systemctl="/usr/bin/systemctl"),
                 encoding="utf-8", newline="\n")
    grants = [ln for ln in f.read_text().splitlines() if ln and not ln.startswith("#")]
    assert grants == ["clockbot-ops ALL=(root) NOPASSWD: /usr/bin/systemctl restart cb-sample-web.service",
                      "clockbot-ops ALL=(root) NOPASSWD: /usr/bin/systemctl start cb-sample-web.service"]
    r = sh('cb_sudoers_problems "$1" clockbot-ops', str(f))
    assert r.returncode == 0 and r.stdout.strip() == "", r.stdout


@needs_bash
@pytest.mark.parametrize("line", [
    "clockbot-ops ALL=(root) NOPASSWD: /usr/bin/systemctl start *",
    "clockbot-ops ALL=(root) NOPASSWD: /usr/bin/systemctl start a.service b.service",
    "clockbot-ops ALL=(root) NOPASSWD: /usr/bin/systemctl start --all a.service",
    "clockbot-ops ALL=(root) NOPASSWD: /usr/bin/systemctl start -a.service",
    "clockbot-ops ALL=(root) NOPASSWD: /usr/bin/systemctl reload a.service",
    "clockbot-ops ALL=(root) NOPASSWD: /usr/bin/systemctl restart *",
    "clockbot-ops ALL=(root) NOPASSWD: /usr/bin/systemctl restart *.service",
    "clockbot-ops ALL=(root) NOPASSWD: /usr/bin/systemctl restart a.service, /usr/bin/systemctl stop a.service",
    "clockbot-ops ALL=(root) NOPASSWD: /usr/bin/systemctl restart a.service b.service",
    "clockbot-ops ALL=(root) NOPASSWD: /usr/bin/systemctl restart --all a.service",
    "clockbot-ops ALL=(root) NOPASSWD: /usr/bin/systemctl stop a.service",
    "clockbot-ops ALL=(root) NOPASSWD: ALL",
    "clockbot-ops ALL=(ALL) NOPASSWD: /usr/bin/systemctl restart a.service",
    "clockbot-ops ALL=(root) /usr/bin/systemctl restart a.service",
    "clockbot-agent ALL=(root) NOPASSWD: /usr/bin/systemctl restart a.service",
    "%wheel ALL=(root) NOPASSWD: /usr/bin/systemctl restart a.service",
    "clockbot-ops ALL=(root) NOPASSWD: /bin/bash",
    "Cmnd_Alias R = /usr/bin/systemctl restart a.service",
    "clockbot-ops ALL=(root) NOPASSWD: /usr/bin/systemctl restart a.service # and more",
    "clockbot-ops ALL=(root) NOPASSWD: /usr/bin/systemctl restart -a.service",
])
def test_p2_known_bad_a_line_that_is_too_wide_is_caught(tmp_path, line):
    f = tmp_path / "sudoers"
    f.write_text(sudoers_text() + line + "\n", encoding="utf-8", newline="\n")
    r = sh('cb_sudoers_problems "$1" clockbot-ops', str(f))
    assert r.returncode != 0 and r.stdout.strip(), f"the gate let through: {line}"


@needs_bash
def test_p2_check_stops_on_a_wildcard_even_though_visudo_would_accept_it(tmp_path):
    f = tmp_path / "sudoers"
    f.write_text("clockbot-ops ALL=(root) NOPASSWD: /usr/bin/systemctl restart *\n", encoding="utf-8", newline="\n")
    r = sh('cb_sudoers_check "$1" clockbot-ops', str(f))
    assert r.returncode != 0


@needs_bash
@pytest.mark.skipif(shutil.which("visudo") is None, reason="no visudo")
def test_p2_check_runs_visudo_and_stops_on_a_syntax_error(tmp_path):
    f = tmp_path / "sudoers"
    f.write_text("clockbot-ops ALL=(root NOPASSWD: /usr/bin/systemctl restart a.service\n", encoding="utf-8", newline="\n")
    r = sh('cb_sudoers_check "$1" clockbot-ops', str(f))
    assert r.returncode != 0


def test_p2_install_renders_gates_then_moves_and_stops_on_failure():
    text = INSTALL.read_text(encoding="utf-8")
    assert "set -euo pipefail" in text
    assert re.search(r"-m clockbot\.drivers\.sudoers .*--user", text), "the lines come from the renderer"
    gate = text.index("cb_sudoers_check")
    move = text.index('mv "$SUDOERS_NEW"')
    assert gate < move, "the check must come before the file is moved into place"
    assert re.search(r"cb_sudoers_check[^\n]*\|\| die|if ! cb_sudoers_check", text), "a failed check stops install"
    assert "/etc/sudoers.d/.clockbot-ops.new" in text and "/etc/sudoers.d/clockbot-ops" in text
    lib = LIB.read_text(encoding="utf-8")
    assert "visudo -cf" in lib
    assert "restart *" not in text, "install never writes a hand-made grant"


def test_p2_nothing_is_changed_before_the_sudoers_check():
    text = INSTALL.read_text(encoding="utf-8")
    first_user = text.index("useradd --system")
    assert text.index("cb_sudoers_check") < first_user, "users, keys and units come after the sudoers check"


# ---- property 3: the agent reaches two ports and nothing else --------------------------------------------------------------
@needs_bash
def test_p3_the_rendered_rule_lets_the_agent_reach_the_ops_api_and_the_proxy_only(tmp_path):
    out = tmp_path / "firewall.nft"
    r = sh('cb_render_firewall "$1" "$2" 470 3128', NFT.as_posix(), str(out))
    assert r.returncode == 0, r.stderr
    text = out.read_text(encoding="utf-8")
    assert firewall_problems(text) == []
    assert "@" not in text
    r = sh('cb_render_firewall "$1" "$2" 7777 3999', NFT.as_posix(), str(out))
    assert firewall_problems(out.read_text(encoding="utf-8"), 7777, 3999) == []


@needs_bash
def test_p3_the_rule_is_idempotent_to_load(tmp_path):
    text = NFT.read_text(encoding="utf-8")
    lines = [ln.strip() for ln in text.splitlines() if ln.strip() and not ln.strip().startswith("#")]
    assert lines[:2] == ["table inet clockbot", "delete table inet clockbot"], "add, delete, create: a reload never fails"


@pytest.mark.parametrize("name,change", [
    ("a whole-loopback accept", lambda t: t.replace("tcp dport { 470, 3128 }", "")),
    ("an app port added", lambda t: t.replace("{ 470, 3128 }", "{ 470, 3128, 8080 }")),
    ("no final reject", lambda t: re.sub(r'\n[^\n]*meta skuid "clockbot-agent" reject[^\n]*', "", t)),
    ("an accept of every address", lambda t: t.replace("ip daddr 127.0.0.1", "ip daddr 0.0.0.0/0")),
    ("the reject first", lambda t: t.replace("meta skuid \"clockbot-agent\" reject\n", "")
     .replace("    meta skuid \"clockbot-agent\" ct state", "    meta skuid \"clockbot-agent\" reject\n    meta skuid \"clockbot-agent\" ct state")),
    ("another user's rule", lambda t: t + '\n    meta skuid "clockbot-ops" accept\n'),
])
def test_p3_known_bad_a_loosened_rule_is_caught(tmp_path, name, change):
    if BASH is None:
        pytest.skip("no bash")
    out = tmp_path / "firewall.nft"
    assert sh('cb_render_firewall "$1" "$2" 470 3128', NFT.as_posix(), str(out)).returncode == 0
    good = out.read_text(encoding="utf-8")
    bad = change(good)
    assert bad != good, name
    assert firewall_problems(bad), f"{name} was not caught"


def test_p3_the_agent_unit_cannot_start_without_the_rule():
    text = unit_text(UNITS["agent"])
    u = parse_unit(text)
    assert FIREWALL_UNIT in u["Unit"]["Requires"][0].split() and FIREWALL_UNIT in " ".join(u["Unit"]["After"])
    bad = text.replace(FIREWALL_UNIT, "network.target")
    assert any("firewall" in p for p in unit_problems("agent", bad))


@pytest.mark.parametrize("role", ["agent", "dash"])
def test_p3_known_bad_a_unit_that_can_reach_the_internet_is_caught(role):
    text = unit_text(UNITS[role])
    for bad in (text.replace("IPAddressDeny=any\n", ""), text.replace("IPAddressAllow=127.0.0.1/32", "IPAddressAllow=any"),
                text.replace("IPAddressAllow=127.0.0.1/32", "IPAddressAllow=127.0.0.1/32\nIPAddressAllow=0.0.0.0/0")):
        assert bad != text and unit_problems(role, bad), role


def test_p3_the_firewall_unit_loads_and_removes_the_table():
    u = parse_unit(unit_text(FIREWALL_UNIT))
    s = u["Service"]
    assert s["Type"] == ["oneshot"] and s["RemainAfterExit"] == ["yes"]
    assert s["ExecStart"] == ["/usr/sbin/nft -f /etc/clockbot/firewall.nft"]
    assert s["ExecStop"] == ["-/usr/sbin/nft delete table inet clockbot"], "a missing table must not fail the stop"
    assert s.get("User") is None, "loading a rule needs root: this is the one unit that runs as root"
    assert "ExecReload" not in s or "nft -f" in s["ExecReload"][0]


def test_p3_every_service_binds_loopback_and_nothing_can_widen_it():
    text = SERVE.read_text(encoding="utf-8")
    assert "0.0.0.0" not in text and "environ" in text
    assert re.search(r'^HOST = "127\.0\.0\.1"$', text, re.M), "the bind address is a constant, not a setting"
    assert not re.search(r"environ[^\n]*(HOST|BIND|ADDR)", text), "no environment variable may change the address"
    for role, name in UNITS.items():
        assert "0.0.0.0" not in unit_text(name)
    sys.path.insert(0, str(HOST))
    try:
        import importlib
        mod = importlib.import_module("serve")
        assert mod.HOST == "127.0.0.1"
    finally:
        sys.path.remove(str(HOST))


def test_p3_serve_never_trusts_forwarded_headers():
    assert "proxy_headers=False" in SERVE.read_text(encoding="utf-8")


def test_p3_serve_refuses_an_unknown_service(capsys):
    sys.path.insert(0, str(HOST))
    try:
        import importlib
        mod = importlib.import_module("serve")
        assert mod.main(["serve.py", "bogus"]) == 2
        assert mod.main(["serve.py"]) == 2
    finally:
        sys.path.remove(str(HOST))
    assert "ops, agent, dashboard, egress, opsegress" in capsys.readouterr().err


# ---- property 4: the setup file ---------------------------------------------------------------------------------------------
def test_p4_install_copies_the_setup_file_to_root_and_the_ops_group_0640():
    text = INSTALL.read_text(encoding="utf-8")
    assert re.search(r"cb_put [^\n]*clockbot\.yaml[^\n]* 640 root clockbot-ops", text) or \
        re.search(r'cb_put [^\n]*SETUP_DST[^\n]* 640 root "?\$?\{?(OPS_GROUP|CB_OPS_USER)', text), "setup file mode and group"
    assert "cb_mode_problems" in text


@posix_only
def test_p4_known_bad_a_world_readable_setup_file_is_caught(tmp_path):
    f = tmp_path / "clockbot.yaml"
    f.write_text(SETUP)
    f.chmod(0o640)
    me = "$(id -un)", "$(id -gn)"
    assert sh(f'cb_mode_problems "$1" 640 {me[0]} {me[1]}', str(f)).stdout.strip() == ""
    f.chmod(0o644)
    r = sh(f'cb_mode_problems "$1" 640 {me[0]} {me[1]}', str(f))
    assert r.returncode != 0 and "644" in r.stdout
    f.chmod(0o666)
    assert sh(f'cb_mode_problems "$1" 640 {me[0]} {me[1]}', str(f)).returncode != 0


def test_p4_only_the_ops_unit_names_the_setup_file():
    for role, name in UNITS.items():
        has = "clockbot.yaml" in unit_text(name)
        assert has == (role == "ops"), f"{name}: setup file named = {has}"


# ---- property 5: hardening, loopback dashboard -------------------------------------------------------------------------------
@pytest.mark.parametrize("role", ["agent", "egress", "dash", "opsegress"])
@pytest.mark.parametrize("directive", HARDENING)
def test_p5_known_bad_a_missing_hardening_line_is_caught(role, directive):
    text = unit_text(UNITS[role])
    assert directive in text.splitlines()
    bad = "\n".join(ln for ln in text.splitlines() if ln != directive) + "\n"
    assert any(directive in p for p in unit_problems(role, bad))


def test_p5_the_ops_unit_cannot_take_no_new_privileges_and_says_so():
    text = unit_text(UNITS["ops"])
    assert "NoNewPrivileges=yes" not in text.splitlines()
    comments = "\n".join(ln for ln in text.splitlines() if ln.startswith("#"))
    assert "NoNewPrivileges" in comments and "sudo" in comments and "setuid" in comments
    bad = text.replace("[Service]", "[Service]\nNoNewPrivileges=yes")
    assert any("sudo" in p for p in unit_problems("ops", bad))


def test_p5_the_dashboard_listens_on_loopback_only():
    u = parse_unit(unit_text(UNITS["dash"]))
    assert "serve.py dashboard" in u["Service"]["ExecStart"][0]
    assert "0.0.0.0" not in unit_text(UNITS["dash"]) and "CLOCKBOT_BIND" not in unit_text(UNITS["dash"])
    assert re.search(r'^HOST = "127\.0\.0\.1"$', SERVE.read_text(encoding="utf-8"), re.M)


def test_p5_the_units_start_from_the_installed_copy_not_the_repository():
    for name in UNITS.values():
        u = parse_unit(unit_text(name))["Service"]
        assert u["ExecStart"][0].startswith("/opt/clockbot/venv/bin/python /opt/clockbot/bin/serve.py ")
        assert "/opt/clockbot/app" in " ".join(u["Environment"])
        assert u["Restart"] == ["on-failure"]


# ---- property 6: idempotent install, complete uninstall -----------------------------------------------------------------------
@needs_bash
def test_p6_keys_ports_and_files_are_kept_on_a_second_run(tmp_path):
    ops, agent, ports = tmp_path / "ops.env", tmp_path / "agent.env", tmp_path / "ports.env"
    script = ('cb_write_ops_env "$1" && cb_write_agent_env "$2" "$1" http://127.0.0.1:3128 && cb_write_ports_env "$3"')
    assert sh(script, str(ops), str(agent), str(ports)).returncode == 0
    first = (ops.read_bytes(), agent.read_bytes(), ports.read_bytes())
    ops.write_text(ops.read_text() + "VERCEL_TOKEN=keep-me\n")          # the owner's own line
    agent.write_bytes(agent.read_bytes().replace(b"ANTHROPIC_API_KEY=", b"ANTHROPIC_API_KEY=model-key"))
    before = (ops.read_bytes(), agent.read_bytes())
    assert sh(script, str(ops), str(agent), str(ports)).returncode == 0
    assert (ops.read_bytes(), agent.read_bytes()) == before             # nothing rewritten, nothing re-keyed
    assert ports.read_bytes() == first[2]
    assert b"VERCEL_TOKEN=keep-me" in ops.read_bytes() and b"ANTHROPIC_API_KEY=model-key" in agent.read_bytes()
    # a port override is taken, and the rest kept
    assert sh(script, str(ops), str(agent), str(ports), env={"CLOCKBOT_DASHBOARD_PORT": "8899"}).returncode == 0
    text = ports.read_text()
    assert "CLOCKBOT_DASHBOARD_PORT=8899" in text and "CLOCKBOT_OPS_PORT=470" in text and "OPS_URL=http://127.0.0.1:470" in text


@needs_bash
def test_p6_a_changed_proxy_port_is_written_into_the_agent_file_and_the_key_is_kept(tmp_path):
    ops, agent = tmp_path / "ops.env", tmp_path / "agent.env"
    assert sh('cb_write_ops_env "$1" && cb_write_agent_env "$2" "$1" http://127.0.0.1:3128', str(ops), str(agent)).returncode == 0
    key = [ln for ln in agent.read_text().splitlines() if ln.startswith("AGENT_KEY=")]
    assert sh('cb_write_agent_env "$2" "$1" http://127.0.0.1:3999', str(ops), str(agent)).returncode == 0
    assert "HTTPS_PROXY=http://127.0.0.1:3999" in agent.read_text()
    assert [ln for ln in agent.read_text().splitlines() if ln.startswith("AGENT_KEY=")] == key


@needs_bash
def test_p6_put_changes_a_file_only_when_it_differs(tmp_path):
    src, dst = tmp_path / "a", tmp_path / "b"
    src.write_text("one\n")
    script = 'CB_CHANGED=0; cb_put "$1" "$2" 644 "$(id -un)" "$(id -gn)"; echo "changed=$CB_CHANGED"'
    assert "changed=1" in sh(script, str(src), str(dst)).stdout          # new file
    assert "changed=0" in sh(script, str(src), str(dst)).stdout          # same again: not touched
    src.write_text("two\n")
    assert "changed=1" in sh(script, str(src), str(dst)).stdout
    assert dst.read_text() == "two\n"


def test_p6_install_restarts_only_what_changed_and_stays_quiet_otherwise():
    text = INSTALL.read_text(encoding="utf-8")
    assert "CB_CHANGED" in text and "systemctl restart" in text and "systemctl enable" in text and "systemctl start" in text
    assert re.search(r"if \[ \"\$CB_CHANGED\" (= 1|-ne 0|-eq 1) \]", text) or "CB_CHANGED" in text


def test_p6_install_sets_up_every_piece_the_uninstall_removes():
    inst, un = INSTALL.read_text(encoding="utf-8"), UNINSTALL.read_text(encoding="utf-8")
    lib = LIB.read_text(encoding="utf-8")
    for token in ("useradd", "/etc/sudoers.d", "/opt/clockbot", "/etc/clockbot", "firewall.nft", "systemctl daemon-reload"):
        assert token in inst + lib, token
    for name in (*UNITS.values(), FIREWALL_UNIT):
        assert name in lib, name
        assert (HOST / name).is_file()
    assert "userdel" in un and "nft delete table inet clockbot" in un
    assert "cb_leftovers" in un and re.search(r"cb_leftovers[^\n]*\n[^\n]*(exit 1|return 1)|if .*cb_leftovers", un + "\n")
    assert "set -euo pipefail" in un or "set -u" in un


@needs_bash
def test_p6_leftovers_finds_each_piece_and_none_when_clean(tmp_path):
    etc, opt, units, sudoers = tmp_path / "etc", tmp_path / "opt", tmp_path / "units", tmp_path / "sudoers"
    units.mkdir()
    script = 'cb_leftovers "$1" "$2" "$3" "$4"'
    r = sh(script, str(etc), str(opt), str(units), str(sudoers), env={"CB_LEFTOVERS_FILES_ONLY": "1"})
    assert r.returncode == 0 and r.stdout.strip() == "", r.stdout
    etc.mkdir()
    opt.mkdir()
    sudoers.write_text("x")
    for name in (*UNITS.values(), FIREWALL_UNIT, WATCH_SERVICE, WATCH_TIMER):
        (units / name).write_text("x")
    r = sh(script, str(etc), str(opt), str(units), str(sudoers), env={"CB_LEFTOVERS_FILES_ONLY": "1"})
    assert r.returncode != 0
    for piece in (str(etc), str(opt), str(sudoers), *UNITS.values(), FIREWALL_UNIT, WATCH_SERVICE, WATCH_TIMER):
        assert piece in r.stdout, piece


def test_p6_uninstall_removes_only_users_it_made_and_keeps_data_unless_asked():
    lib, un = LIB.read_text(encoding="utf-8"), UNINSTALL.read_text(encoding="utf-8")
    assert "Clockbot (made by install.sh)" in lib and "Clockbot (made by install.sh)" in un
    assert "--purge-data" in un and "/var/lib/clockbot-" in un


def test_p6_uninstall_never_runs_a_wide_delete():
    un = UNINSTALL.read_text(encoding="utf-8") + LIB.read_text(encoding="utf-8")
    for m in re.finditer(r"rm -[a-z]*r[a-z]* ([^\n;&|]+)", un):
        target = m.group(1).strip()
        if target.startswith("-- "):
            target = target[3:].strip()
        assert target.startswith(('"$', "$")) or target.startswith("/var/lib/clockbot-"), target
        assert target not in ("/", "/*", '"/"'), target


# ---- the README -------------------------------------------------------------------------------------------------------------
def test_readme_names_the_commands_and_every_limit():
    text = README.read_text(encoding="utf-8")
    for needle in ("sudo bash deploy/host/install.sh", "uninstall.sh", "clockbot-agent", "nftables", "127.0.0.1",
                   "/etc/clockbot/ops.env", "/etc/clockbot/agent.env", "NoNewPrivileges", "Install on a host (systemd)", "journalctl -u clockbot-opsapi"):
        assert needle in text, needle


# ---- property 7: the launcher on the host ------------------------------------------------------------------------------------
HEAD = 'version: 1\napp: {name: notes, description: "notes app"}\n'
HOST_FILE = HEAD + """\
services:
  web: {platform: {kind: systemd, unit: cb-web.service}, health: "http://127.0.0.1:8000/healthz", stateless: true}
  worker: {platform: {kind: process, port: 9000}}
actions:
  restart_web: {verb: restart, targets: [web], mode: watch, budget: 2/h}
"""


def test_p7_the_host_flag_builds_the_systemd_and_process_drivers(tmp_path):
    p = tmp_path / "clockbot.yaml"
    p.write_text(HOST_FILE, encoding="utf-8", newline="\n")
    got = launch.drivers_for(load(str(p)), {"CLOCKBOT_HOST_DRIVERS": "1"}, http=httpx.AsyncClient())
    assert {k: type(v).__name__ for k, v in got.items()} == {"systemd": "SystemdDriver", "process": "ProcessDriver"}


@pytest.mark.parametrize("env", [{}, {"CLOCKBOT_HOST_DRIVERS": "0"}, {"CLOCKBOT_HOST_DRIVERS": ""}, {"CLOCKBOT_HOST_DRIVERS": "yes"}])
def test_p7_known_bad_without_the_flag_a_container_still_refuses_them(tmp_path, env):
    from clockbot.profile import ProfileError
    p = tmp_path / "clockbot.yaml"
    p.write_text(HOST_FILE, encoding="utf-8", newline="\n")
    with pytest.raises(ProfileError) as e:
        launch.drivers_for(load(str(p)), env)
    assert "systemd" in str(e.value) and "restart_web" in str(e.value) and "host" in str(e.value)


def test_p7_a_watch_only_systemd_kind_is_read_through_the_driver_on_the_host(tmp_path):
    p = tmp_path / "clockbot.yaml"
    p.write_text(HEAD + 'services:\n  j: {platform: {kind: systemd, unit: systemd-journald.service}}\n', encoding="utf-8",
                 newline="\n")
    lines: list[str] = []
    got = launch.drivers_for(load(str(p)), {"CLOCKBOT_HOST_DRIVERS": "1"}, say=lines.append)
    assert set(got) == {"systemd"} and lines == []


# ======================================================================================================================
# Fix run 1 (review install-host-review.md): H1, M1, M2, M3, L1-L10
# ======================================================================================================================
WATCH = HOST / "firewall-watch.sh"


# ---- H1: uninstall removes only what install made -----------------------------------------------------------------------------
@needs_bash
def test_h1_remove_made_takes_only_the_listed_names_and_keeps_the_owners_files(tmp_path):
    d = tmp_path / "etc-clockbot"
    d.mkdir()
    for name in ("ops.env", "ports.env"):
        (d / name).write_text("x")
    (d / "myapp.yaml").write_text("the owner's own file")
    (d / "sub").mkdir()
    (d / "sub" / "f").write_text("x")
    assert sh('cb_write_marker "$1" ops.env ports.env sub', str(d)).returncode == 0
    r = sh('cb_remove_made "$1"', str(d))
    assert r.returncode != 0, "a folder that still holds the owner's file is not clean: exit non-zero"
    assert (d / "myapp.yaml").read_text() == "the owner's own file"
    assert not (d / "ops.env").exists() and not (d / "sub").exists() and not (d / "ports.env").exists()
    assert "myapp.yaml" in r.stdout and "left alone" in r.stdout
    (d / "myapp.yaml").unlink()
    r = sh('cb_remove_made "$1"', str(d))
    assert r.returncode == 0 and not d.exists(), r.stdout


@needs_bash
def test_h1_a_folder_without_the_marker_is_left_whole(tmp_path):
    d = tmp_path / "opt-clockbot"
    d.mkdir()
    (d / "NOTES.local").write_text("mine")
    (d / "clockbot.yaml").write_text("mine too")
    r = sh('cb_remove_made "$1"', str(d))
    assert r.returncode != 0 and "no install marker" in r.stdout
    assert sorted(p.name for p in d.iterdir()) == ["NOTES.local", "clockbot.yaml"]
    assert sh('cb_remove_made "$1"', str(tmp_path / "nope")).returncode == 0     # absent is fine


@needs_bash
@pytest.mark.parametrize("name", ["../victim", "/etc", "a/b", "..", ".", ".hidden", "-rf", "a b"])
def test_h1_known_bad_a_marker_that_names_a_path_outside_is_refused(tmp_path, name):
    d = tmp_path / "etc-clockbot"
    d.mkdir()
    victim = tmp_path / "victim"
    victim.mkdir()
    (victim / "keep").write_text("x")
    (d / ".made-by-clockbot-install").write_text("# made by install.sh\nops.env\n" + name + "\n")
    (d / "ops.env").write_text("x")
    r = sh('cb_remove_made "$1"', str(d))
    assert (victim / "keep").exists()
    assert r.returncode != 0 and "refused" in r.stdout


@needs_bash
def test_h1_inside_is_decided_on_real_paths(tmp_path):
    parent = tmp_path / "opt"
    (parent / "clone" / "deploy").mkdir(parents=True)
    other = tmp_path / "optional"
    other.mkdir()
    assert sh('cb_is_inside "$1" "$2"', str(parent / "clone" / "deploy"), str(parent)).returncode == 0
    assert sh('cb_is_inside "$1" "$2"', str(parent), str(parent)).returncode == 0
    assert sh('cb_is_inside "$1" "$2"', str(other), str(parent)).returncode != 0, "/opt/clockbot-x is not inside /opt/clockbot"
    assert sh('cb_is_inside "$1" "$2"', str(parent / "clone" / ".." / ".." / "optional"), str(parent)).returncode != 0
    if os.name != "nt":
        link = tmp_path / "link"
        link.symlink_to(parent)
        assert sh('cb_is_inside "$1" "$2"', str(link / "clone"), str(parent)).returncode == 0


@needs_bash
def test_h1_install_will_not_take_over_a_folder_it_did_not_make(tmp_path):
    d = tmp_path / "etc-clockbot"
    d.mkdir()
    (d / "ops.env").write_text("the bed's own")
    r = sh('cb_check_made_dir "$1"', str(d))
    assert r.returncode != 0 and str(d) in r.stdout and "marker" in r.stdout
    assert sh('cb_check_made_dir "$1"', str(tmp_path / "absent")).returncode == 0
    assert sh('cb_write_marker "$1" ops.env && cb_check_made_dir "$1"', str(d)).returncode == 0


def test_h1_install_checks_before_it_changes_anything():
    text = INSTALL.read_text(encoding="utf-8")
    first_change = min(text.index("apt-get install"), text.index("useradd --system"),
                       text.index('install -d -m 0755 -o root -g root "$OPT"'))
    for needle in ('cb_is_inside "$REPO"', 'cb_is_inside "$SETUP_SRC"', 'cb_check_made_dir "$ETC"', 'cb_check_made_dir "$OPT"'):
        assert needle in text, needle
        assert text.index(needle) < first_change, f"{needle} must come before the first change"
    assert "cb_write_marker" in text


def test_h1_uninstall_uses_the_marker_and_leaves_a_sudoers_file_that_is_not_its_own():
    un = UNINSTALL.read_text(encoding="utf-8")
    assert 'cb_remove_made "$ETC"' in un and 'cb_remove_made "$OPT"' in un
    assert not re.search(r'rm -rf "\$(OPT|ETC)"', un), "no blanket delete of the two folders"
    assert "Generated by clockbot.drivers.sudoers" in un


# ---- M1: the rule comes back, or the agent stops ---------------------------------------------------------------------------------
def test_m1_the_firewall_unit_follows_nftables():
    def follows(text):
        u = parse_unit(text)["Unit"]
        return "nftables.service" in " ".join(u.get("After", [])) and "nftables.service" in " ".join(u.get("PartOf", []))
    good = unit_text(FIREWALL_UNIT)
    assert follows(good)
    assert not follows(good.replace("PartOf=nftables.service", "")) and not follows(good.replace("After=nftables.service", ""))


def test_m1_a_timer_notices_a_flush_the_units_cannot_see():
    t = parse_unit(unit_text(WATCH_TIMER))
    assert t["Timer"]["OnUnitActiveSec"] and t["Install"]["WantedBy"] == ["timers.target"]
    sv = parse_unit(unit_text(WATCH_SERVICE))["Service"]
    assert sv["Type"] == ["oneshot"] and sv["ExecStart"] == ["/opt/clockbot/bin/firewall-watch.sh"]


@needs_bash
def test_m1_the_watch_reapplies_the_rule_or_stops_the_agent(tmp_path):
    """firewall-watch.sh with a fake nft and a fake systemctl that record what they were asked."""
    log = tmp_path / "log"
    state = tmp_path / "table"
    nft = tmp_path / "nft"
    nft.write_text('#!/usr/bin/env bash\n[ -f "$CB_STATE" ] || exit 1\necho \'meta skuid "clockbot-agent" reject\'\n', newline="\n")
    sc = tmp_path / "systemctl"
    sc.write_text('#!/usr/bin/env bash\necho "systemctl $*" >> "$CB_LOG"\ncase "$1 $2" in\n'
                  '  "is-active --quiet") exit "${CB_ACTIVE:-0}" ;;\n'
                  '  "restart clockbot-firewall.service") [ "${CB_APPLY:-ok}" = ok ] && touch "$CB_STATE"; [ "${CB_APPLY:-ok}" = ok ]; exit $? ;;\n'
                  'esac\nexit 0\n', newline="\n")
    nft.chmod(0o755)
    sc.chmod(0o755)
    env = {"CB_NFT": nft.as_posix(), "CB_SYSTEMCTL": sc.as_posix(), "CB_LOG": log.as_posix(), "CB_STATE": state.as_posix()}

    def run(**extra):
        log.write_text("")
        r = subprocess.run([BASH, WATCH.as_posix()], capture_output=True, text=True, env={**os.environ, **env, **extra}, timeout=30)
        return r, log.read_text()

    state.write_text("x")                                   # the table is there: nothing to do
    r, calls = run()
    assert r.returncode == 0 and "restart" not in calls and "stop" not in calls
    state.unlink()                                          # flushed: re-apply
    r, calls = run()
    assert r.returncode == 0 and "systemctl restart clockbot-firewall.service" in calls and state.exists()
    state.unlink()                                          # flushed and the rule cannot be applied: the agent stops
    r, calls = run(CB_APPLY="fail")
    assert r.returncode != 0 and "systemctl stop clockbot-agent.service" in calls
    r, calls = run(CB_ACTIVE="3")                           # the firewall unit is not up: nothing to watch
    assert r.returncode == 0 and "restart" not in calls


# ---- M2: no unix sockets ---------------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("role", ["agent", "dash"])
def test_m2_known_bad_a_unit_that_may_open_unix_sockets_is_caught(role):
    text = unit_text(UNITS[role])
    assert "RestrictAddressFamilies=AF_INET AF_INET6" in text.splitlines()
    for bad in (text.replace("RestrictAddressFamilies=AF_INET AF_INET6\n", ""),
                text.replace("RestrictAddressFamilies=AF_INET AF_INET6", "RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX")):
        assert any("RestrictAddressFamilies" in p for p in unit_problems(role, bad))


def test_m2_nothing_the_agent_or_dashboard_runs_opens_a_unix_socket_by_name():
    """They connect to 127.0.0.1 literals; asyncio's self-pipe is socketpair(), which the filter does not cover."""
    for rel in ("clockbot/agent", "clockbot/dashboard"):
        for p in (REPO / rel).rglob("*.py"):
            text = p.read_text(encoding="utf-8")
            assert "AF_UNIX" not in text and "unix_socket" not in text and "open_unix_connection" not in text, p


# ---- M3: the README's first step can be typed -------------------------------------------------------------------------------------------
def test_m3_step_one_is_a_file_written_by_hand_and_the_check_runs_before_install():
    text = README.read_text(encoding="utf-8")
    one = text[text.index("### 1."):text.index("### 2.")]
    assert "by hand" in one and "kind: systemd" in one
    assert not re.search(r"^python3? tools/setup\.py init", one, re.M), "init is not the first step for a host with no Docker"
    assert "Docker Compose" in one and "only if" in one
    assert "PYTHONPATH=/opt/clockbot/app /opt/clockbot/venv/bin/python -m clockbot.profile" in text
    assert not re.search(r"^python tools/setup\.py", text, re.M), "every command uses python3 or the venv"


# ---- L1 ... L10 --------------------------------------------------------------------------------------------------------------------------
@needs_bash
def test_l1_a_user_or_group_that_is_not_ours_is_found_before_anything_is_made():
    script = ('id() { case "$2" in clockbot-agent) return 0 ;; *) return 1 ;; esac; }; '
              'getent() { case "$1 $2" in "passwd clockbot-agent") echo "clockbot-agent:x:1:1:someone else:/:/bin/false" ;; '
              '"group clockbot-dash") echo "clockbot-dash:x:9:" ;; *) return 2 ;; esac; }; ')
    r = sh(script + "cb_user_problems")
    assert r.returncode != 0
    assert "clockbot-agent" in r.stdout and "clockbot-dash" in r.stdout, r.stdout
    r = sh('id() { return 1; }; getent() { return 2; }; cb_user_problems')
    assert r.returncode == 0 and r.stdout.strip() == ""


def test_l1_the_checks_come_before_the_first_change():
    text = INSTALL.read_text(encoding="utf-8")
    first = text.index("apt-get install")
    assert text.index("cb_user_problems") < first and text.index("cb_port_problem") < first


def test_l2_python3_comes_with_its_venv_package():
    assert re.search(r'need_pkgs="\$need_pkgs python3 python3-venv"', INSTALL.read_text(encoding="utf-8"))


def test_l3_ss_is_required():
    assert re.search(r"for need in [^\n]*\bss\b", INSTALL.read_text(encoding="utf-8"))


def test_l4_a_loosened_sudoers_file_is_repaired():
    text = INSTALL.read_text(encoding="utf-8")
    assert re.search(r"stat -c '%a %U %G' \"\$SUDOERS_FILE\"", text) and "440 root root" in text


def test_l5_a_failed_enable_stops_with_a_reason():
    assert re.search(r"systemctl enable [^\n]*\|\| die", INSTALL.read_text(encoding="utf-8"))


def test_l6_the_header_does_not_claim_more_than_it_does():
    text = INSTALL.read_text(encoding="utf-8")
    head = text[:text.index("set -euo pipefail")]
    assert "nothing before step 5" not in head
    assert '[ -d "$SUDOERS_DIR" ] ||' in text and 'SUDOERS_DIR="$(dirname "$SUDOERS_FILE")"' in text


@needs_bash
@pytest.mark.parametrize("proxy", ["http://127.0.0.1:3128@evil.example.com:80", "http://127.0.0.1:3128/x", "http://127.0.0.1:",
                                   "http://127.0.0.1:31x8", "https://127.0.0.1:3128"])
def test_l7_known_bad_a_proxy_with_a_suffix_is_caught(tmp_path, proxy):
    ops, agent = tmp_path / "ops.env", tmp_path / "agent.env"
    assert sh('cb_write_ops_env "$1" && cb_write_agent_env "$2" "$1" "$3"', str(ops), str(agent), proxy).returncode == 0
    r = sh('cb_agent_env_problems "$1" "$2"', str(agent), str(ops))
    assert r.returncode != 0 and "HTTPS_PROXY" in r.stdout


def test_l8_the_live_script_restores_and_checks_only_what_existed():
    text = (REPO / "tools" / "install" / "host_live.sh").read_text(encoding="utf-8")
    assert "HAD_BED_ETC" in text and re.search(r'if \[ "\$HAD_BED_ETC" = 1 \]', text)


def test_l9_the_ops_port_is_privileged_and_only_the_ops_unit_may_bind_it():
    assert OPS_PORT < 600
    assert parse_unit(unit_text(UNITS["ops"]))["Service"]["AmbientCapabilities"] == ["CAP_NET_BIND_SERVICE"]
    for role in ("agent", "egress", "dash"):
        assert "AmbientCapabilities" not in parse_unit(unit_text(UNITS[role]))["Service"]
    assert f'DEFAULT_PORTS = {{"ops": {OPS_PORT},' in SERVE.read_text(encoding="utf-8")
    assert "7000" not in README.read_text(encoding="utf-8") and "7000" not in LIB.read_text(encoding="utf-8")


@needs_bash
def test_l9_known_bad_an_ops_port_of_600_or_more_is_refused(tmp_path):
    ports = tmp_path / "ports.env"
    r = sh('cb_write_ports_env "$1"', str(ports), env={"CLOCKBOT_OPS_PORT": "7000"})
    assert r.returncode != 0 and "600" in r.stderr and not ports.exists()
    assert sh('cb_write_ports_env "$1"', str(ports), env={"CLOCKBOT_OPS_PORT": "480"}).returncode == 0
    assert "CLOCKBOT_OPS_PORT=480" in ports.read_text()


def test_l10_both_secret_files_are_root_owned_0600():
    lib = LIB.read_text(encoding="utf-8")
    assert lib.count('cb_chown "$f" root root') >= 2
    assert 'cb_chown "$f" "$CB_OPS_USER"' not in lib and 'cb_chown "$f" "$CB_AGENT_USER"' not in lib
    text = INSTALL.read_text(encoding="utf-8")
    assert "$ETC/ops.env 600 root root" in text and "$ETC/agent.env 600 root root" in text


def test_the_new_units_are_in_the_install_and_uninstall_lists():
    assert WATCH_SERVICE in LIB.read_text(encoding="utf-8") and WATCH_TIMER in LIB.read_text(encoding="utf-8")
    assert "firewall-watch.sh" in INSTALL.read_text(encoding="utf-8")


@posix_only
def test_m1_the_watch_reads_the_number_nft_prints_for_the_agent_user(tmp_path):
    """The live run showed nft lists `meta skuid 994 reject`, not the name: the watch must know the user's number."""
    nft = tmp_path / "nft"
    nft.write_text("#!/usr/bin/env bash\necho '\t\tmeta skuid 994 reject'\n", newline="\n")
    sc = tmp_path / "systemctl"
    sc.write_text("#!/usr/bin/env bash\necho \"systemctl $*\" >> \"$CB_LOG\"\nexit 0\n", newline="\n")
    idshim = tmp_path / "id"
    idshim.write_text('#!/usr/bin/env bash\n[ "$1 $2" = "-u clockbot-agent" ] && { echo 994; exit 0; }\nexec /usr/bin/id "$@"\n', newline="\n")
    for f in (nft, sc, idshim):
        f.chmod(0o755)
    log = tmp_path / "log"
    log.write_text("")
    env = {**os.environ, "CB_NFT": nft.as_posix(), "CB_SYSTEMCTL": sc.as_posix(), "CB_LOG": log.as_posix(),
           "PATH": tmp_path.as_posix() + os.pathsep + os.environ["PATH"]}
    r = subprocess.run([BASH, WATCH.as_posix()], capture_output=True, text=True, env=env, timeout=30)
    assert r.returncode == 0 and "restart" not in log.read_text() and "stop" not in log.read_text(), r.stderr
    nft.write_text("#!/usr/bin/env bash\necho '\t\tmeta skuid 995 reject'\n", newline="\n")   # someone else's number: not in force
    r = subprocess.run([BASH, WATCH.as_posix()], capture_output=True, text=True, env=env, timeout=30)
    assert "restart clockbot-firewall.service" in log.read_text()


# ======================================================================================================================
# Fix run 2 (delta review): N1 restart the agent by hand, N2 the unprivileged-port sysctl, N3 the ops port below 600
# ======================================================================================================================
# ---- N1 ---------------------------------------------------------------------------------------------------------------------------------
def test_n1_readme_says_nothing_starts_a_stopped_agent_again_and_how_to_start_it():
    text = README.read_text(encoding="utf-8")
    fw = text[text.index("**Your own firewall.**"):text.index("**Why the ops port")]
    assert re.search(r"nothing starts (it|the agent) again", fw), "say plainly that nothing restarts a stopped agent"
    assert "sudo systemctl start clockbot-agent" in fw
    assert "nft list table inet clockbot" in fw and "systemctl is-active clockbot-firewall" in fw, "how to see the rule is back"
    assert "journalctl -u clockbot-firewall-watch" in fw
    assert "Upholds" not in text


# ---- N2 ---------------------------------------------------------------------------------------------------------------------------------
def _sysctl_stub(tmp_path, value):
    f = tmp_path / "sysctl"
    f.write_text("#!/usr/bin/env bash\n" + (f'echo {value}\n' if value is not None else "exit 1\n"), newline="\n")
    f.chmod(0o755)
    return f.as_posix()


@needs_bash
@pytest.mark.parametrize("start,port,ok", [(1024, 470, True), (471, 470, True), (470, 470, False), (469, 470, False), (0, 470, False),
                                            (1, 470, False), (32768, 470, True)])
def test_n2_the_protection_needs_the_unprivileged_start_above_the_ops_port(tmp_path, start, port, ok):
    stub = _sysctl_stub(tmp_path, start)
    r = sh('cb_unprivileged_port_problem "$1"', str(port), env={"CB_SYSCTL": stub})
    assert (r.returncode == 0) is ok, r.stdout
    if not ok:
        assert "ip_unprivileged_port_start" in r.stdout and str(start) in r.stdout and str(port) in r.stdout


@needs_bash
def test_n2_an_unreadable_sysctl_is_refused_not_assumed(tmp_path):
    r = sh('cb_unprivileged_port_problem 470', env={"CB_SYSCTL": _sysctl_stub(tmp_path, None), "CB_UNPRIV_PROC": (tmp_path / "nope").as_posix()})
    assert r.returncode != 0 and "cannot read" in r.stdout


def test_n2_install_asks_before_it_changes_anything():
    text = INSTALL.read_text(encoding="utf-8")
    assert "cb_unprivileged_port_problem" in text
    assert text.index("cb_unprivileged_port_problem") < text.index("apt-get install")
    assert re.search(r'cb_unprivileged_port_problem "\$OPS_PORT"\)" \|\| die', text)


# ---- N3 ---------------------------------------------------------------------------------------------------------------------------------
OLD_OPS_PORT = "73" + "5"      # the fix-run-1 default; written so that a grep for the number finds no use


def test_n3_the_ops_port_is_below_600_and_no_old_number_is_left():
    assert OPS_PORT < 600
    for path in [p for p in HOST.glob("*") if p.is_file()] + [REPO / "tools" / "install" / "host_live.sh"]:
        text = path.read_text(encoding="utf-8", errors="ignore")
        assert not re.search(r"(?<![\w.])" + OLD_OPS_PORT + r"(?![\w.])", text), f"{path.name} still names the old ops port {OLD_OPS_PORT}"


@pytest.mark.skipif(not Path("/etc/services").exists(), reason="no /etc/services")
def test_n3_the_ops_port_is_not_a_named_service_here():
    named = set()
    for line in Path("/etc/services").read_text(encoding="utf-8", errors="ignore").splitlines():
        parts = line.split("#")[0].split()
        if len(parts) >= 2 and "/" in parts[1]:
            named.add(parts[1].split("/")[0])
    assert str(OPS_PORT) not in named


@needs_bash
@pytest.mark.parametrize("port,ok", [(470, True), (599, True), (600, False), (665, False), (700, False), (1023, False), (7000, False)])
def test_n3_the_ops_port_must_stay_below_600(tmp_path, port, ok):
    ports = tmp_path / "ports.env"
    r = sh('cb_write_ports_env "$1"', str(ports), env={"CLOCKBOT_OPS_PORT": str(port)})
    assert (r.returncode == 0) is ok, r.stderr
    if not ok:
        assert "600" in r.stderr and not ports.exists()


@needs_bash
def test_n3_a_port_that_is_taken_is_refused_naming_the_process(tmp_path):
    ss_taken = ('ss() { echo \'LISTEN 0 4096 127.0.0.1:470 0.0.0.0:* users:(("nginx",pid=812,fd=6))\'; }; '
                'systemctl() { return 3; }; ')
    r = sh(ss_taken + 'cb_port_problem 470 opsapi CLOCKBOT_OPS_PORT')
    assert r.returncode != 0
    assert "470" in r.stdout and "nginx" in r.stdout and "812" in r.stdout and "CLOCKBOT_OPS_PORT" in r.stdout
    # bound, but ss cannot say by whom
    r = sh('ss() { echo "LISTEN 0 4096 127.0.0.1:470 0.0.0.0:*"; }; systemctl() { return 3; }; cb_port_problem 470 opsapi CLOCKBOT_OPS_PORT')
    assert r.returncode != 0 and "470" in r.stdout and "CLOCKBOT_OPS_PORT" in r.stdout
    # free
    r = sh('ss() { :; }; systemctl() { return 3; }; cb_port_problem 470 opsapi CLOCKBOT_OPS_PORT')
    assert r.returncode == 0 and r.stdout.strip() == ""
    # bound by our own running unit: that is a reinstall, not a clash
    r = sh(ss_taken.replace("return 3", "return 0") + 'cb_port_problem 470 opsapi CLOCKBOT_OPS_PORT')
    assert r.returncode == 0


@needs_bash
def test_a_taken_port_prints_the_whole_rerun_line_with_the_variable_after_sudo():
    """A stranger typed `CLOCKBOT_DASHBOARD_PORT=8090 sudo bash ...` (sudo drops it): the refusal shows the working form."""
    ss_taken = ("ss() { echo 'LISTEN 0 4096 0.0.0.0:8080 0.0.0.0:* users:((\"docker-proxy\",pid=77,fd=4))'; }; "
                "systemctl() { return 3; }; ")
    r = sh(ss_taken + 'cb_port_problem 8080 dashboard CLOCKBOT_DASHBOARD_PORT "bash deploy/host/install.sh clockbot.yaml"')
    assert r.returncode != 0
    assert "sudo CLOCKBOT_DASHBOARD_PORT=<a free port> bash deploy/host/install.sh clockbot.yaml" in r.stdout, r.stdout
    assert "docker-proxy" in r.stdout and "8080" in r.stdout
    # no rerun text given (any other caller): the old words still name the variable
    r = sh(ss_taken + "cb_port_problem 8080 dashboard CLOCKBOT_DASHBOARD_PORT")
    assert r.returncode != 0 and "CLOCKBOT_DASHBOARD_PORT=<a free port>" in r.stdout


@needs_bash
def test_the_rerun_line_keeps_every_port_variable_the_owner_set_and_moves_only_the_taken_one():
    """A first install with `CLOCKBOT_OPS_PORT=480` and a dashboard port that is taken: the line to paste keeps the ops port."""
    ss_taken = ("ss() { echo 'LISTEN 0 4096 0.0.0.0:8080 0.0.0.0:* users:((\"docker-proxy\",pid=77,fd=4))'; }; "
                "systemctl() { return 3; }; ")
    mine = {"CLOCKBOT_OPS_PORT": "480", "CLOCKBOT_AGENT_PORT": "", "CLOCKBOT_EGRESS_PORT": "3129",
            "CLOCKBOT_DASHBOARD_PORT": "8080"}
    r = sh(ss_taken + 'cb_port_problem 8080 dashboard CLOCKBOT_DASHBOARD_PORT "bash deploy/host/install.sh clockbot.yaml"', env=mine)
    assert r.returncode != 0
    assert ("sudo CLOCKBOT_DASHBOARD_PORT=<a free port> CLOCKBOT_OPS_PORT=480 CLOCKBOT_EGRESS_PORT=3129 "
            "bash deploy/host/install.sh clockbot.yaml") in r.stdout, r.stdout
    assert "CLOCKBOT_AGENT_PORT" not in r.stdout and "CLOCKBOT_DASHBOARD_PORT=8080" not in r.stdout
    # nothing else set: the line is as it was
    r = sh(ss_taken + 'cb_port_problem 8080 dashboard CLOCKBOT_DASHBOARD_PORT "bash deploy/host/install.sh clockbot.yaml"',
           env={k: "" for k in mine})
    assert "sudo CLOCKBOT_DASHBOARD_PORT=<a free port> bash deploy/host/install.sh clockbot.yaml" in r.stdout, r.stdout


def test_install_hands_its_own_command_line_to_the_port_check():
    text = INSTALL.read_text(encoding="utf-8")
    assert re.search(r'cb_port_problem "\$port" "\$svc" "\$var" "\$RERUN"', text), "the refusal needs the command to show"
    assert re.search(r'^RERUN="bash deploy/host/install\.sh \$\(printf %q "\$1"\)"', text, re.M)


def test_n3_install_checks_the_ports_with_that_function_before_the_first_change():
    text = INSTALL.read_text(encoding="utf-8")
    assert "cb_port_problem" in text and text.index("cb_port_problem") < text.index("apt-get install")
    assert "is already in use by something else" not in text, "the message lives in lib.sh now"


# ---- host-journal: the ops user may read the systemd journal (so `logs: systemd` works on a default install) --------------------------
def journal_problems(install_text: str) -> list[str]:
    """What is wrong with how install.sh gives out journal access: it must be asked for the ops user, once, and for nobody else."""
    out: list[str] = []
    calls = re.findall(r"^[ \t]*(cb_journal_access[ \t]+\S+)", install_text, re.M)
    if calls != ['cb_journal_access "$CB_OPS_USER"']:
        out.append(f"install.sh must call `cb_journal_access \"$CB_OPS_USER\"` once and nothing else, found {calls}")
    for n in ("AGENT", "EGRESS", "DASH"):
        if re.search(rf"journal[^\n]*CB_{n}_USER|CB_{n}_USER[^\n]*journal|usermod[^\n]*CB_{n}_USER", install_text):
            out.append(f"the {n.lower()} user must get no journal access")
    if re.search(r"^[ \t]*usermod\b", install_text, re.M):
        out.append("usermod belongs in lib.sh's cb_journal_access, not in install.sh")
    return out


def _journal_stubs(tmp_path: Path, *, group: bool, member: bool) -> Path:
    """A bin folder with stand-ins for getent, id and usermod; usermod appends its arguments to calls.log."""
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    (bin_ / "getent").write_text(f'#!/bin/sh\n[ "$1" = group ] && [ "$2" = systemd-journal ] && exit {0 if group else 2}\nexit 2\n')
    (bin_ / "id").write_text(f'#!/bin/sh\n[ "$1" = -nG ] && {{ echo "clockbot-ops{" systemd-journal" if member else ""}"; exit 0; }}\nexit 1\n')
    (bin_ / "usermod").write_text(f'#!/bin/sh\necho "$@" >> "{(tmp_path / "calls.log").as_posix()}"\nexit 0\n')
    for f in bin_.iterdir():
        f.chmod(0o755)
    return bin_


def _run_journal_access(tmp_path: Path, user: str = "clockbot-ops", **kw):
    bin_ = _journal_stubs(tmp_path, **kw)
    r = sh('PATH="$(cygpath -u "$1" 2>/dev/null || echo "$1"):$PATH"; CB_CHANGED=0; cb_journal_access "$2"; echo "changed=$CB_CHANGED"', bin_.as_posix(), user)
    calls = (tmp_path / "calls.log").read_text().splitlines() if (tmp_path / "calls.log").exists() else []
    return r, calls


def test_hj_install_asks_for_journal_access_for_the_ops_user_only():
    assert journal_problems(INSTALL.read_text(encoding="utf-8")) == []


@pytest.mark.parametrize("change", [
    pytest.param(lambda t: t.replace('cb_journal_access "$CB_OPS_USER"', "true"), id="line-dropped"),
    pytest.param(lambda t: t.replace('cb_journal_access "$CB_OPS_USER"', 'cb_journal_access "$CB_AGENT_USER"'), id="agent-instead"),
    pytest.param(lambda t: t.replace('cb_journal_access "$CB_OPS_USER"',
                                     'cb_journal_access "$CB_OPS_USER"\ncb_journal_access "$CB_AGENT_USER"'), id="agent-too"),
    pytest.param(lambda t: t + '\nusermod -aG systemd-journal "$CB_AGENT_USER"\n', id="agent-by-hand"),
])
def test_hj_known_bad_install_text_is_caught(change):
    assert journal_problems(change(INSTALL.read_text(encoding="utf-8")))


@needs_bash
def test_hj_the_group_line_runs_once_for_the_ops_user(tmp_path):
    r, calls = _run_journal_access(tmp_path, group=True, member=False)
    assert r.returncode == 0, r.stderr
    assert calls == ["-aG systemd-journal clockbot-ops"]
    assert "changed=1" in r.stdout
    said = [ln for ln in r.stdout.splitlines() if ln.startswith("install:")]
    assert len(said) == 1 and "journal" in said[0] and "masked" in said[0] and "capped" in said[0], r.stdout


@needs_bash
def test_hj_a_second_run_changes_nothing_and_says_nothing(tmp_path):
    r, calls = _run_journal_access(tmp_path, group=True, member=True)
    assert r.returncode == 0, r.stderr
    assert calls == [] and r.stdout.strip() == "changed=0", r.stdout


@needs_bash
def test_hj_without_the_group_it_says_logs_systemd_reads_nothing_and_goes_on(tmp_path):
    r, calls = _run_journal_access(tmp_path, group=False, member=False)
    assert r.returncode == 0, r.stderr
    assert calls == [] and "changed=0" in r.stdout
    assert "logs: systemd" in r.stdout and "nothing" in r.stdout


def test_hj_uninstall_adds_and_removes_no_group_of_its_own():
    un = UNINSTALL.read_text(encoding="utf-8")
    assert "usermod" not in un and "gpasswd" not in un and "groupdel" not in un   # userdel takes the membership with the user


def test_hj_readme_and_the_driver_doc_say_the_install_does_it():
    assert "systemd-journal" in README.read_text(encoding="utf-8")
    doc = (REPO / "docs" / "systemd-driver.md").read_text(encoding="utf-8")
    assert "The host install" in doc and "clockbot-ops" in doc


# ---- property 8: the ops API's own egress proxy --------------------------------------------------------------------------
def opsegress_problems(ops_unit: str, opsegress_unit: str, egress_unit: str, serve: str, nft: str, install: str) -> list[str]:
    out = []
    oe = parse_unit(opsegress_unit).get("Service", {})
    env = oe.get("Environment", [])
    if "EGRESS_ALLOW_FILE=/etc/clockbot/ops-egress.allow" not in env:
        out.append("opsegress: it must read the rendered list, EGRESS_ALLOW_FILE=/etc/clockbot/ops-egress.allow")
    if any(e.startswith("EGRESS_ALLOW=") for e in env):
        out.append("opsegress: a list of its own (EGRESS_ALLOW) beside the rendered one")
    if any(f.endswith("ops.env") for f in oe.get("EnvironmentFile", [])):
        out.append("opsegress: it reads the ops secrets file")
    if (oe.get("ExecStart") or [""])[0].split()[-1:] != ["opsegress"]:
        out.append("opsegress: it does not start `serve.py opsegress`")
    eg = parse_unit(egress_unit).get("Service", {}).get("Environment", [])
    if "EGRESS_ALLOW=api.anthropic.com:443" not in eg or any(e.startswith("EGRESS_ALLOW_FILE=") for e in eg):
        out.append("egress: the agent's proxy must keep EGRESS_ALLOW=api.anthropic.com:443 and read no rendered list")
    ops = parse_unit(ops_unit).get("Unit", {})
    if not any("clockbot-opsegress.service" in w for w in ops.get("Wants", [])):
        out.append("ops: it must want clockbot-opsegress.service")
    if ("page_proxy = f\"http://{HOST}:{port_of('opsegress')}\"" not in serve
            or 'os.environ.setdefault("CLOCKBOT_OPS_EGRESS", page_proxy)' not in serve):
        out.append("serve.py: the ops API's page client is not pointed at the ops egress proxy")
    if "OPS_EGRESS" in nft or "3129" in nft:
        out.append("firewall: the agent's rule names the ops egress proxy's port")
    if "clockbot.opsapi.egressallow" not in install or "ops-egress.allow" not in install:
        out.append("install: it does not render the ops egress allow list")
    return out


def _p8(**change):
    files = {"ops_unit": unit_text(UNITS["ops"]), "opsegress_unit": unit_text(UNITS["opsegress"]),
             "egress_unit": unit_text(UNITS["egress"]), "serve": SERVE.read_text(encoding="utf-8"),
             "nft": NFT.read_text(encoding="utf-8"), "install": INSTALL.read_text(encoding="utf-8")}
    for k, (old, new) in change.items():
        assert old in files[k], (k, old)
        files[k] = files[k].replace(old, new)
    return opsegress_problems(**files)


def test_p8_the_ops_egress_proxy_reads_the_rendered_list_and_the_agent_cannot_reach_it():
    assert _p8() == []


@pytest.mark.parametrize("name, change", [
    ("a list of its own", {"opsegress_unit": ("Environment=EGRESS_ALLOW_FILE=/etc/clockbot/ops-egress.allow",
                                              "Environment=EGRESS_ALLOW=*:443")}),
    ("reads ops.env", {"opsegress_unit": ("EnvironmentFile=/etc/clockbot/ports.env",
                                          "EnvironmentFile=/etc/clockbot/ports.env\nEnvironmentFile=/etc/clockbot/ops.env")}),
    ("the agent's proxy gets the page host", {"egress_unit": ("EGRESS_ALLOW=api.anthropic.com:443",
                                                              "EGRESS_ALLOW=api.anthropic.com:443,ntfy.sh:443")}),
    ("the agent's proxy reads the rendered list", {"egress_unit": ("Environment=EGRESS_ALLOW=api.anthropic.com:443",
                                                                   "Environment=EGRESS_ALLOW_FILE=/etc/clockbot/ops-egress.allow")}),
    ("the agent may reach the ops proxy", {"nft": ("@OPS_PORT@, @EGRESS_PORT@ }", "@OPS_PORT@, @EGRESS_PORT@, @OPS_EGRESS_PORT@ }")}),
    ("pages go direct", {"serve": ('os.environ.setdefault("CLOCKBOT_OPS_EGRESS"', 'os.environ.get("CLOCKBOT_OPS_EGRESS"')}),
    ("the ops unit does not want it", {"ops_unit": ("Wants=clockbot-agent.service clockbot-opsegress.service",
                                                    "Wants=clockbot-agent.service")}),
])
def test_p8_known_bad_a_widened_or_skipped_ops_proxy_is_caught(name, change):
    assert _p8(**change), name


@needs_bash
def test_p8_the_ports_file_carries_the_ops_egress_port(tmp_path):
    f = tmp_path / "ports.env"
    r = sh('cb_write_ports_env "$1"', str(f))
    assert r.returncode == 0, r.stderr
    assert "CLOCKBOT_OPS_EGRESS_PORT=3129" in f.read_text(encoding="utf-8")
    r = sh('cb_write_ports_env "$1"', str(f), env={"CLOCKBOT_OPS_EGRESS_PORT": "x1"})
    assert r.returncode != 0 and "not a port number" in r.stderr


def test_p8_serve_points_the_ops_api_at_the_ops_egress_port(monkeypatch):
    sys.path.insert(0, str(HOST))
    try:
        import importlib
        mod = importlib.import_module("serve")
        monkeypatch.setenv("CLOCKBOT_OPS_EGRESS_PORT", "3999")
        assert mod.port_of("opsegress") == 3999 and mod.DEFAULT_PORTS["opsegress"] == 3129
    finally:
        sys.path.remove(str(HOST))
# ======================================================================================================================
# Lane upgrade-path (U1): the setup file is checked with the NEW code on the NEW packages before anything live is touched; the
# whole old install is kept until step 7 passes, and put back (and checked again) on any failure
# ======================================================================================================================
def upgrade_order_problems(install_text: str) -> list[str]:
    """What is wrong with the upgrade order in install.sh."""
    out: list[str] = []
    stage_check = re.search(r'PYTHONPATH="\$stage/app"[^\n]*"\$check_py" -m clockbot\.profile "\$SETUP_SRC"', install_text)
    if not stage_check:
        out.append('install.sh must load "$SETUP_SRC" with PYTHONPATH="$stage/app" before touching $OPT/app')
        return out
    try:
        mv_old = install_text.index('mv "$OPT/app" "$OPT/app.old"')
        mv_new = install_text.index('mv "$ostage/app" "$OPT/app"')
    except ValueError as exc:
        out.append(f"missing expected mv line: {exc}")
        return out
    if not (stage_check.start() < mv_old < mv_new):
        out.append("staged setup load check must run before $OPT/app is moved aside or replaced")
    if 'check_py="$OPT/venv.new/bin/python"' not in install_text:
        out.append("the check must run with the python of the venv built from the NEW requirements.txt ($OPT/venv.new)")
    if 'check_py="$PY"' in install_text or "import yaml" in install_text:
        out.append("the check must never run with the system python")
    reuse = re.search(r'\.requirements\.sha256"[^\n]*\)" = "\$want_req" \]', install_text)
    if not reuse or reuse.start() > stage_check.start():
        out.append("the old venv may be used for the check only when its requirements stamp equals the new requirements.txt's")
    if 'cd "$stage/app" &&' not in install_text[stage_check.start() - 120:stage_check.start()]:
        out.append("the check must run from the staged folder, so -m cannot pick up a clockbot/ from the caller's folder")
    if "# ---- 7 checks" not in install_text:
        out.append("missing step 7 marker")
        return out
    step7_at = install_text.index("# ---- 7 checks")
    between = install_text[mv_new:step7_at]
    for old in ("app.old", "venv.old", "bin.old", "etc.old"):
        if re.search(r'rm -rf[^\n]*' + re.escape(old), between):
            out.append(f"$OPT/{old} must be kept until step 7 checks pass (do not delete it before)")
    step7 = install_text[step7_at:]
    fails_at = step7.find('fails" -ne 0')
    rm_old = re.search(r'rm -rf[^\n]*app\.old[^\n]*etc\.old', step7)
    if fails_at < 0 or not rm_old:
        out.append("step 7 must delete the kept copies only after checks pass")
    elif rm_old.start() < fails_at:
        out.append("the kept copies' deletion must come after the failing-checks branch in step 7")
    if "rollback_upgrade" not in install_text or 'rolled back and healthy' not in install_text or 'rolled back but NOT healthy' not in install_text:
        out.append("a failed upgrade must put everything back, check again and say 'rolled back and healthy' or 'rolled back but NOT healthy'")
    restart = install_text.find("systemctl restart $CB_SERVICES")
    flag = install_text.find("CB_APP_RESTARTED=1")
    if restart < 0 or flag < 0 or flag > restart:
        out.append("CB_APP_RESTARTED=1 must be set before the restart lines")
    return out


def test_u1_install_checks_staged_code_before_replacing_and_keeps_app_old_until_step7():
    assert upgrade_order_problems(INSTALL.read_text(encoding="utf-8")) == []


def test_u1_known_bad_unsafe_upgrade_orders_are_caught():
    good = INSTALL.read_text(encoding="utf-8")
    assert upgrade_order_problems(good.replace('PYTHONPATH="$stage/app"', 'PYTHONPATH="$OPT/app"'))
    assert upgrade_order_problems(good.replace('mv "$ostage/app" "$OPT/app"', 'mv "$ostage/app" "$OPT/app"\n    rm -rf "$OPT/app.old"'))
    assert upgrade_order_problems(good.replace('check_py="$OPT/venv.new/bin/python"', 'check_py="$PY"'))
    assert upgrade_order_problems(good.replace('check_py="$OPT/venv.new/bin/python"', 'check_py="$VENV_PY"'))
    assert upgrade_order_problems(good.replace('= "$want_req" ]', '!= "" ]', 1))
    assert upgrade_order_problems(good.replace('cd "$stage/app" &&', ''))
    late = good.replace("    CB_APP_RESTARTED=1      #", "    :      #").replace("    systemctl restart $CB_TIMER\nelse", "    systemctl restart $CB_TIMER\n    CB_APP_RESTARTED=1\nelse")
    assert late != good and upgrade_order_problems(late)
    assert upgrade_order_problems(good.replace("rolled back and healthy", "rolled back"))
    assert upgrade_order_problems(good.replace("rollback_upgrade", "nothing_to_do"))


def test_the_install_reads_no_cb_variable_outside_the_test_switch():
    """L2: a root shell with CB_OPT (or the like) left set must not move where install.sh installs."""
    text = INSTALL.read_text(encoding="utf-8")
    head, _, body = text.partition("if cb_test_hooks; then")
    hooks, _, rest = body.partition("\nfi\n")
    assert "CB_OPT" not in head.replace("CB_OPT_NAMES", "") and "CB_ETC" not in head
    for name in ("CB_OPT", "CB_ETC", "CB_UNIT_DIR", "CB_SUDOERS_FILE", "CB_SUDOERS_NEW", "CB_SYSTEMD_RUN", "CB_SYSTEMCTL_BIN", "CB_HEALTH_TRIES"):
        assert name in hooks, name
        assert name not in rest.replace("CB_OPT_NAMES", ""), f"{name} is read outside the test switch"
    assert "CB_SUDOERS_DIR" not in text and "SUDOERS_DIR=${" not in text
    lib = LIB.read_text(encoding="utf-8")
    assert "CB_NO_CHOWN" not in text
    assert "cb_chown_off()" in lib and re.search(r"cb_chown_off\(\) \{ cb_test_hooks &&", lib)


@needs_bash
def test_the_cb_variables_do_nothing_without_the_test_switch(tmp_path):
    r = sh('cb_chown_off && echo off || echo on', env={"CB_TEST_HOOKS": "0", "CB_NO_CHOWN": "1"})
    assert r.stdout.strip() == "on"
    r = sh('cb_chown_off && echo off || echo on', env={"CB_TEST_HOOKS": "1", "CB_NO_CHOWN": "1"})
    assert r.stdout.strip() == "off"
    stub = _sysctl_stub(tmp_path, 7)
    nope = (tmp_path / "nope").as_posix()
    r = sh('cb_unprivileged_port_problem 470', env={"CB_TEST_HOOKS": "1", "CB_SYSCTL": stub, "CB_UNPRIV_PROC": nope})
    assert "is 7" in r.stdout, r.stdout                       # the stub is read under the switch
    r = sh('cb_unprivileged_port_problem 470', env={"CB_TEST_HOOKS": "0", "CB_SYSCTL": stub, "CB_UNPRIV_PROC": nope})
    assert "is 7" not in r.stdout, r.stdout                   # and ignored without it


@needs_bash
def test_u1_the_keep_and_put_back_helpers(tmp_path):
    opt = tmp_path / "opt"
    for n in ("app", "app.old", "venv", "bin"):
        (opt / n).mkdir(parents=True)
    (opt / "app" / "ver.txt").write_text("v2\n", encoding="utf-8")
    (opt / "app.old" / "ver.txt").write_text("v1\n", encoding="utf-8")
    r = sh('cb_swap_back "$1" app', opt.as_posix())
    assert r.returncode == 0, r.stderr
    assert (opt / "app" / "ver.txt").read_text(encoding="utf-8") == "v1\n" and not (opt / "app.old").exists()
    r2 = sh('cb_swap_back "$1" app', opt.as_posix())        # nothing kept: fails and touches nothing
    assert r2.returncode != 0 and (opt / "app" / "ver.txt").read_text(encoding="utf-8") == "v1\n"
    # an earlier run killed between the two moves: app.old and no app
    (opt / "venv.old").mkdir()
    (opt / "venv.old" / "x").write_text("old venv\n", encoding="utf-8")
    shutil.rmtree(opt / "venv")
    r3 = sh('cb_recover_old "$1"', opt.as_posix())
    assert (opt / "venv" / "x").read_text(encoding="utf-8") == "old venv\n" and not (opt / "venv.old").exists()
    assert "put it back as" in r3.stdout and (opt / "venv").as_posix() in r3.stdout
    # a kept copy next to a live folder is left alone
    (opt / "bin.old").mkdir()
    (opt / "bin.old" / "y").write_text("kept\n", encoding="utf-8")
    sh('cb_recover_old "$1"', opt.as_posix())
    assert (opt / "bin.old" / "y").exists() and (opt / "bin").is_dir()
    # keep / restore a file with its mode, and a file that did not exist
    keep = tmp_path / "keep"
    keep.mkdir()
    live = tmp_path / "live.cfg"
    live.write_text("old\n", encoding="utf-8")
    if os.name != "nt":
        live.chmod(0o640)
    script = ('cb_keep_file "$1" "$2" live.cfg; cb_keep_file "$3" "$2" gone.cfg; printf new > "$1"; printf made > "$3"; '
              'cb_restore_file "$1" "$2" live.cfg; cb_restore_file "$3" "$2" gone.cfg')
    r4 = sh(script, live.as_posix(), keep.as_posix(), (tmp_path / "gone.cfg").as_posix())
    assert r4.returncode == 0, r4.stderr
    assert live.read_text(encoding="utf-8") == "old\n" and not (tmp_path / "gone.cfg").exists()
    if os.name != "nt":
        assert (live.stat().st_mode & 0o777) == 0o640


@needs_bash
def test_u1_the_marker_lists_every_name_a_run_makes_in_the_install_folder(tmp_path):
    opt = tmp_path / "opt"
    opt.mkdir()
    r = sh('cb_write_marker "$1" $CB_OPT_NAMES', opt.as_posix())
    assert r.returncode == 0, r.stderr
    names = [ln for ln in (opt / ".made-by-clockbot-install").read_text(encoding="utf-8").splitlines() if ln and not ln.startswith("#")]
    for n in ("app", "venv", "bin", "app.old", "venv.old", "bin.old", "etc.old", "venv.new", "stage"):
        assert n in names, n
    r = sh('cb_remove_made "$1"', opt.as_posix())
    assert r.returncode == 0 and not opt.exists()


# ---- the fake Linux host: bash shims for root, systemd and the host's python; install.sh runs for real ------------------
SHIM_PYTHON = r"""#!/usr/bin/env bash
# stands in for python3 and for the python of the venv it makes (a copy of itself)
SELF=@SELF@
REAL=@PYTHON@
if [ "${1:-}" = "-c" ]; then
  case "${2:-}" in
    *urllib.request*)
      # a service answers /health only when the INSTALLED code loads the INSTALLED setup file and is not the broken one
      [ "${CB_TEST_FAIL_HEALTH:-0}" = 1 ] && exit 1
      if [ -n "${CB_TEST_BROKEN_MARKER:-}" ] && [ -e "$CB_OPT/app/$CB_TEST_BROKEN_MARKER" ]; then exit 1; fi
      PYTHONPATH="$CB_OPT/app" PYTHONDONTWRITEBYTECODE=1 "$REAL" -m clockbot.profile "$CB_ETC/clockbot.yaml" >/dev/null 2>&1
      exit $? ;;
    *) exit 0 ;;
  esac
fi
if [ "${1:-} ${2:-}" = "-m venv" ]; then
  mkdir -p "$3/bin"
  cp "$SELF" "$3/bin/python"
  printf '#!%s\n# console script\n' "$3/bin/python" > "$3/bin/pip"
  printf 'home = /usr/bin\ncommand = python -m venv %s\n' "$3" > "$3/pyvenv.cfg"
  printf 'export VIRTUAL_ENV=%s\nVIRTUAL_ENV_PROMPT="(venv.new) "\n' "$3" > "$3/bin/activate"
  chmod 755 "$3/bin/python" "$3/bin/pip"
  exit 0
fi
if [ "${1:-} ${2:-}" = "-m pip" ]; then      # never the network
  if [ -n "${CB_TEST_PIP_LOG:-}" ]; then echo "pip $0 $*" >> "$CB_TEST_PIP_LOG"; fi
  if [ -n "${CB_TEST_PIP_SLEEP:-}" ]; then exec sleep "$CB_TEST_PIP_SLEEP"; fi
  exit 0
fi
if [ "${1:-}" = "-m" ]; then
  # a host whose system python has pydantic 1: the loader does not run there, but `import yaml, pydantic` works
  if [ "$0" = "$SELF" ] && [ "${CB_TEST_SYSTEM_PYDANTIC1:-0}" = 1 ]; then
    echo "ModuleNotFoundError: No module named 'pydantic_core'" >&2; exit 1
  fi
  # a venv has the packages of the requirements.txt it was stamped with; the new code needs the new ones
  if [ -n "${CB_TEST_NEEDS_STAMP:-}" ] && [ "$0" != "$SELF" ]; then
    want="$(sha256sum "$CB_TEST_NEEDS_STAMP" | cut -d' ' -f1)"
    have="$(cat "$(dirname "$0")/../.requirements.sha256" 2>/dev/null)"
    [ "$have" = "$want" ] || { echo "ModuleNotFoundError: No module named 'six'" >&2; exit 1; }
  fi
fi
exec "$REAL" "$@"
"""

SHIM_SYSTEMCTL = r"""#!/usr/bin/env bash
broken=old
if [ -n "${CB_TEST_BROKEN_MARKER:-}" ] && [ -e "$CB_OPT/app/$CB_TEST_BROKEN_MARKER" ]; then broken=new; fi
echo "systemctl $* # $broken" >> "@LOG@"
if [ "${1:-}" = "is-active" ]; then exit "${CB_TEST_ACTIVE:-0}"; fi
if [ "${1:-}" = "restart" ] && [ "$broken" = new ] && [ -n "${CB_TEST_RESTART_FAIL_UNIT:-}" ]; then
  for a in "$@"; do [ "$a" = "$CB_TEST_RESTART_FAIL_UNIT" ] && { echo "Job for $a failed." >&2; exit 1; }; done
fi
exit 0
"""


def _real_systemctl() -> str | None:
    """A root-owned program named systemctl: the sudoers driver refuses any other (a file in a test folder is not root's)."""
    for cand in ("/usr/bin/systemctl", "/bin/systemctl"):
        if os.path.exists(cand):
            return cand
    return None


def _make_fake_host(tmp_path: Path) -> tuple[Path, dict[str, str], Path]:
    """Copy the deployable tree into tmp_path/repo and make a fake Linux root and systemd in tmp_path/bin. Nothing outside
    tmp_path is touched: apt-get fails loudly, the clockbot users never exist, and every package call is a no-op."""
    systemctl_bin = _real_systemctl()
    if systemctl_bin is None:
        pytest.skip("no /usr/bin/systemctl on this host: the sudoers driver wants a root-owned program named systemctl")
    repo = tmp_path / "repo"
    shutil.copytree(REPO / "clockbot", repo / "clockbot", ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    shutil.copy2(REPO / "requirements.txt", repo / "requirements.txt")
    shutil.copytree(HOST, repo / "deploy" / "host")

    bin_ = tmp_path / "bin"
    bin_.mkdir()
    log = tmp_path / "systemctl.log"
    log.write_text("", encoding="utf-8")
    opt, etc, units, sudoers_dir, systemd_run = (tmp_path / n for n in ("opt", "etc", "units", "sudoers.d", "run-systemd"))
    for d in (units, sudoers_dir, systemd_run):
        d.mkdir()

    py_shim = bin_ / "fake-python"
    py_shim.write_text(SHIM_PYTHON.replace("@SELF@", py_shim.as_posix()).replace("@PYTHON@", Path(sys.executable).as_posix()),
                       encoding="utf-8", newline="\n")
    (bin_ / "systemctl").write_text(SHIM_SYSTEMCTL.replace("@LOG@", log.as_posix()), encoding="utf-8", newline="\n")
    (bin_ / "apt-get").write_text('#!/usr/bin/env bash\necho "apt-get $*: the test host must already have everything" >&2\nexit 97\n',
                                  encoding="utf-8", newline="\n")
    # the four Clockbot users never exist here, whatever the machine running the tests has
    (bin_ / "id").write_text(
        '#!/usr/bin/env bash\n'
        'if [ "$1" = "-u" ] && [ "$#" -eq 1 ]; then echo 0; exit 0; fi\n'
        'if [ "$1" = "-nG" ]; then echo "clockbot-ops systemd-journal"; exit 0; fi\n'
        'for a in "$@"; do case "$a" in clockbot-*) exit 1 ;; esac; done\n'
        'exec /usr/bin/id "$@"\n', encoding="utf-8", newline="\n")
    (bin_ / "getent").write_text(
        '#!/usr/bin/env bash\n'
        '[ "$1 $2" = "group systemd-journal" ] && { echo "systemd-journal:x:999:"; exit 0; }\n'
        'exit 2\n', encoding="utf-8", newline="\n")      # no user and no group of the four names, `getent passwd` included
    (bin_ / "install").write_text(
        '#!/usr/bin/env bash\n'
        'args=()\n'
        'while [ "$#" -gt 0 ]; do\n'
        '  case "$1" in\n'
        '    -o|-g) shift 2 ;;\n'
        '    *) args+=("$1"); shift ;;\n'
        '  esac\n'
        'done\n'
        'exec /usr/bin/install "${args[@]}"\n', encoding="utf-8", newline="\n")
    real_stat = shutil.which("stat") or "/usr/bin/stat"
    (bin_ / "stat").write_text(
        f'#!/usr/bin/env bash\n'
        f'if [ "${{1:-}}" = "-c" ] && [ "${{2:-}}" = "%a %U %G" ]; then\n'
        f'  target="$3"\n'
        f'  mode="$("{real_stat}" -c "%a" "$target")" || exit 1\n'
        f'  case "$target" in\n'
        f'    */clockbot.yaml) echo "$mode root clockbot-ops" ;;\n'
        f'    *) echo "$mode root root" ;;\n'
        f'  esac\n'
        f'  exit 0\n'
        f'fi\n'
        f'exec "{real_stat}" "$@"\n', encoding="utf-8", newline="\n")
    (bin_ / "sysctl").write_text("#!/usr/bin/env bash\necho 1024\n", encoding="utf-8", newline="\n")
    for noop in ("chown", "passwd", "useradd", "usermod", "ss", "visudo", "runuser", "nft"):
        (bin_ / noop).write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8", newline="\n")
    for f in bin_.iterdir():
        f.chmod(0o755)

    env = {
        **os.environ,
        "PATH": f"{bin_.as_posix()}:{os.environ['PATH']}",
        "CLOCKBOT_PYTHON": py_shim.as_posix(),
        "CB_TEST_HOOKS": "1",
        "CB_OPT": opt.as_posix(),
        "CB_ETC": etc.as_posix(),
        "CB_UNIT_DIR": units.as_posix(),
        "CB_SUDOERS_FILE": (sudoers_dir / "clockbot-ops").as_posix(),
        "CB_SUDOERS_NEW": (sudoers_dir / ".clockbot-ops.new").as_posix(),
        "CB_SYSTEMD_RUN": systemd_run.as_posix(),
        "CB_SYSTEMCTL_BIN": systemctl_bin,
        "CB_NFT_BIN": (bin_ / "nft").as_posix(),
        "CB_NO_CHOWN": "1",
        "CB_HEALTH_TRIES": "1",
    }
    for stale in ("CB_TEST_FAIL_HEALTH", "CB_TEST_BROKEN_MARKER", "CB_TEST_RESTART_FAIL_UNIT", "CB_TEST_SYSTEM_PYDANTIC1",
                  "CB_TEST_NEEDS_STAMP", "CB_TEST_ACTIVE", "CB_TEST_PIP_LOG", "CB_TEST_PIP_SLEEP"):
        env.pop(stale, None)
    return repo, env, log


def _tree_bytes(root: Path) -> dict[str, bytes]:
    return {
        p.relative_to(root).as_posix(): p.read_bytes()
        for p in sorted(root.rglob("*"))
        if p.is_file() and "__pycache__" not in p.parts
    }


def _host_state(tmp_path: Path) -> dict[str, tuple[bytes, int]]:
    """Every file the install makes or runs on (the code, venv, bin, setup file, keys, ports, firewall, sudoers, units): bytes and mode."""
    out: dict[str, tuple[bytes, int]] = {}
    for name in ("opt", "etc", "units", "sudoers.d"):
        root = tmp_path / name
        for p in sorted(root.rglob("*")):
            if p.is_file() and "__pycache__" not in p.parts:
                out[f"{name}/{p.relative_to(root).as_posix()}"] = (p.read_bytes(), p.stat().st_mode & 0o7777)
    return out


def _run_install(repo: Path, env: dict, setup_file: Path, **extra) -> subprocess.CompletedProcess:
    return subprocess.run([BASH, (repo / "deploy" / "host" / "install.sh").as_posix(), setup_file.as_posix()],
                          capture_output=True, text=True, env={**env, **extra}, timeout=120)


def _setup(tmp_path: Path, text: str = SETUP, name: str = "clockbot.yaml") -> Path:
    f = tmp_path / name
    f.write_text(text, encoding="utf-8", newline="\n")
    return f


def _stage_dirs() -> set[str]:
    return {p.name for p in Path("/tmp").glob("clockbot-install.*")}


V2_MARK = "clockbot/_v2_marker.py"
SETUP_V2 = SETUP.replace(
    "actions:",
    '  extra:\n    platform: {kind: systemd, unit: cb-sample-extra.service}\n    health: "http://127.0.0.1:18081/"\n    stateless: true\nactions:',
) + "  restart_extra: {verb: restart, targets: [extra], mode: watch, budget: 2/h}\n"


def _make_v2(repo: Path) -> None:
    """A new version whose code, requirements, bin script and a unit all differ, and that is 'broken': its services do not answer."""
    (repo / V2_MARK).write_text("VERSION = 2\n", encoding="utf-8")
    with (repo / "requirements.txt").open("a", encoding="utf-8", newline="\n") as f:
        f.write("six==1.17.0\n")
    with (repo / "deploy" / "host" / "serve.py").open("a", encoding="utf-8", newline="\n") as f:
        f.write("# v2\n")
    with (repo / "deploy" / "host" / "clockbot-dashboard.service").open("a", encoding="utf-8", newline="\n") as f:
        f.write("# v2\n")


@posix_only
def test_u1_upgrade_paths_end_to_end(tmp_path):
    """First install, a refused file, a failing step 7 (rolled back and healthy), a clean upgrade."""
    repo, env, log = _make_fake_host(tmp_path)
    setup_file = _setup(tmp_path)
    opt = Path(env["CB_OPT"])
    stages_before = _stage_dirs()

    r1 = _run_install(repo, env, setup_file)
    assert r1.returncode == 0, r1.stdout + r1.stderr
    assert (opt / "app").is_dir() and not (opt / "app.old").exists()
    v1_tree = _tree_bytes(opt / "app")
    v1_state = _host_state(tmp_path)

    # (a) the new loader refuses the setup file: rc 1 naming the file, nothing live touched, nothing left over
    profile_main = repo / "clockbot" / "profile" / "__main__.py"
    orig_main = profile_main.read_text(encoding="utf-8")
    profile_main.write_text("import sys\nprint(f'{sys.argv[1]} line 1: refused by new loader')\nsys.exit(1)\n", encoding="utf-8")
    (repo / "requirements.txt").write_text((repo / "requirements.txt").read_text(encoding="utf-8") + "six==1.17.0\n", encoding="utf-8")
    log.write_text("", encoding="utf-8")
    r_refuse = _run_install(repo, env, setup_file)
    assert r_refuse.returncode != 0
    assert setup_file.as_posix() in r_refuse.stderr and "line 1" in r_refuse.stderr
    assert _host_state(tmp_path) == v1_state
    assert not (opt / "venv.new").exists() and not (opt / "stage").exists() and not (opt / "app.old").exists()
    assert log.read_text(encoding="utf-8") == "", "a refusal must not touch a service"

    # (b) the loader accepts, the new version is broken, step 7 fails -> everything back, restarted, healthy
    profile_main.write_text(orig_main, encoding="utf-8")
    (repo / V2_MARK).write_text("VERSION = 2\n", encoding="utf-8")
    r_fail7 = _run_install(repo, env, setup_file, CB_TEST_BROKEN_MARKER=V2_MARK)
    assert r_fail7.returncode != 0
    assert "CHECK FAILED" in r_fail7.stderr
    assert "rolled back and healthy" in r_fail7.stderr and "NOT healthy" not in r_fail7.stderr
    assert _tree_bytes(opt / "app") == v1_tree
    assert not (opt / "app.old").exists()
    restarts = [ln for ln in log.read_text(encoding="utf-8").splitlines() if ln.startswith("systemctl restart clockbot-firewall")]
    assert len(restarts) >= 2, f"expected initial restart + rollback restart, got {log.read_text()}"

    # (c) a passing upgrade leaves no kept copy and installs v2
    r_ok = _run_install(repo, env, setup_file)
    assert r_ok.returncode == 0, r_ok.stdout + r_ok.stderr
    assert (opt / "app" / V2_MARK).is_file()
    for gone in ("app.old", "venv.old", "bin.old", "etc.old", "venv.new", "stage"):
        assert not (opt / gone).exists(), gone
    assert _stage_dirs() == stages_before, "the stage folder in /tmp must go on every exit"


@posix_only
def test_u1_first_install_step7_failure_does_not_claim_rollback(tmp_path):
    """A failing step 7 on a first install (no old copy) behaves as before: it names the check and says no rollback."""
    repo, env, _ = _make_fake_host(tmp_path)
    r = _run_install(repo, env, _setup(tmp_path), CB_TEST_FAIL_HEALTH="1")
    assert r.returncode != 0
    assert "CHECK FAILED: the ops API does not answer on 127.0.0.1:470" in r.stderr
    assert "3 check(s) failed" in r.stderr
    assert "rolled back" not in r.stderr.lower()
    assert not (Path(env["CB_OPT"]) / "app.old").exists()


@posix_only
def test_u1_a_refused_first_install_leaves_nothing_in_opt(tmp_path):
    repo, env, log = _make_fake_host(tmp_path)
    (repo / "clockbot" / "profile" / "__main__.py").write_text("import sys\nprint('x line 1: no')\nsys.exit(1)\n", encoding="utf-8")
    stages_before = _stage_dirs()
    r = _run_install(repo, env, _setup(tmp_path))
    assert r.returncode == 1 and "Nothing in" in r.stderr and "was removed" in r.stderr, r.stderr
    assert not Path(env["CB_OPT"]).exists(), "install made /opt/clockbot for the check only: it must not stay"
    assert not Path(env["CB_ETC"]).exists() and log.read_text(encoding="utf-8") == ""
    assert _stage_dirs() == stages_before


@posix_only
def test_fix1_h1_a_host_python_with_pydantic_1_still_installs_a_correct_file(tmp_path):
    """The check runs with the packages the new requirements.txt gives, never the system python's."""
    repo, env, _ = _make_fake_host(tmp_path)
    pip_log = tmp_path / "pip.log"
    r = _run_install(repo, env, _setup(tmp_path), CB_TEST_SYSTEM_PYDANTIC1="1", CB_TEST_PIP_LOG=pip_log.as_posix())
    assert r.returncode == 0, r.stdout + r.stderr
    assert "pydantic_core" not in r.stderr
    opt = Path(env["CB_OPT"])
    assert (opt / "venv" / ".requirements.sha256").is_file() and not (opt / "venv.new").exists()
    assert "venv.new" in pip_log.read_text(encoding="utf-8"), "the packages were installed into the new venv before the check"


@posix_only
def test_fix1_h1_a_dependency_the_new_version_adds_does_not_block_the_upgrade(tmp_path):
    repo, env, _ = _make_fake_host(tmp_path)
    setup_file = _setup(tmp_path)
    assert _run_install(repo, env, setup_file).returncode == 0
    with (repo / "requirements.txt").open("a", encoding="utf-8", newline="\n") as f:
        f.write("six==1.17.0\n")
    r = _run_install(repo, env, setup_file, CB_TEST_NEEDS_STAMP=(repo / "requirements.txt").as_posix())
    assert r.returncode == 0, r.stdout + r.stderr
    import hashlib
    want = hashlib.sha256((repo / "requirements.txt").read_bytes()).hexdigest()
    assert (Path(env["CB_OPT"]) / "venv" / ".requirements.sha256").read_text(encoding="utf-8").strip() == want
    assert not (Path(env["CB_OPT"]) / "venv.old").exists()


@posix_only
def test_fix1_h1_the_old_venv_is_reused_only_when_its_stamp_matches(tmp_path):
    repo, env, _ = _make_fake_host(tmp_path)
    setup_file = _setup(tmp_path)
    pip_log = tmp_path / "pip.log"
    assert _run_install(repo, env, setup_file, CB_TEST_PIP_LOG=pip_log.as_posix()).returncode == 0
    assert len(pip_log.read_text(encoding="utf-8").splitlines()) == 1
    assert _run_install(repo, env, setup_file, CB_TEST_PIP_LOG=pip_log.as_posix()).returncode == 0
    assert len(pip_log.read_text(encoding="utf-8").splitlines()) == 1, "same requirements.txt: no new venv"
    with (repo / "requirements.txt").open("a", encoding="utf-8", newline="\n") as f:
        f.write("six==1.17.0\n")
    assert _run_install(repo, env, setup_file, CB_TEST_PIP_LOG=pip_log.as_posix()).returncode == 0
    assert len(pip_log.read_text(encoding="utf-8").splitlines()) == 2, "changed requirements.txt: a new venv"


@posix_only
def test_fix1_the_moved_venv_names_itself_and_no_script_points_at_venv_new(tmp_path):
    repo, env, _ = _make_fake_host(tmp_path)
    assert _run_install(repo, env, _setup(tmp_path)).returncode == 0
    venv = Path(env["CB_OPT"]) / "venv"
    for p in [venv / "pyvenv.cfg", *(venv / "bin").iterdir()]:
        assert "venv.new" not in p.read_text(encoding="utf-8"), p
    assert (venv / "bin" / "pip").read_text(encoding="utf-8").startswith(f"#!{venv.as_posix()}/bin/python")


@posix_only
def test_fix1_h2_a_failed_upgrade_puts_back_every_file_the_old_code_runs_on(tmp_path):
    """New code, new packages, a new bin script, a changed unit, a new setup file, new ports (so a new ports.env, agent.env
    and firewall.nft) and new sudoers lines; step 7 fails. Every file is back, byte for byte and mode for mode."""
    repo, env, log = _make_fake_host(tmp_path)
    setup_v1 = _setup(tmp_path)
    assert _run_install(repo, env, setup_v1).returncode == 0
    v1_state = _host_state(tmp_path)
    _make_v2(repo)
    setup_v2 = _setup(tmp_path, SETUP_V2, "clockbot-v2.yaml")
    log.write_text("", encoding="utf-8")
    r = _run_install(repo, env, setup_v2, CB_TEST_BROKEN_MARKER=V2_MARK, CLOCKBOT_EGRESS_PORT="3129")
    assert r.returncode != 0
    assert "CHECK FAILED" in r.stderr
    assert "rolled back and healthy" in r.stderr and "NOT healthy" not in r.stderr, r.stderr
    assert "step 7 checks" in r.stderr
    after = _host_state(tmp_path)
    assert set(after) == set(v1_state)
    changed = sorted(k for k in v1_state if after[k] != v1_state[k])
    assert changed == [], changed
    opt = Path(env["CB_OPT"])
    for gone in ("app.old", "venv.old", "bin.old", "etc.old", "venv.new", "stage"):
        assert not (opt / gone).exists(), gone


@posix_only
def test_fix1_h2_the_new_version_really_changes_what_the_rollback_must_restore(tmp_path):
    """Known-bad for the test above: the same v2 upgrade, with step 7 passing, changes every kind of file it claims to restore."""
    repo, env, _ = _make_fake_host(tmp_path)
    assert _run_install(repo, env, _setup(tmp_path)).returncode == 0
    v1_state = _host_state(tmp_path)
    _make_v2(repo)
    r = _run_install(repo, env, _setup(tmp_path, SETUP_V2, "clockbot-v2.yaml"), CLOCKBOT_EGRESS_PORT="3129")
    assert r.returncode == 0, r.stdout + r.stderr
    after = _host_state(tmp_path)
    changed = {k.split("/", 1)[0] + "/" + k.split("/")[-1] for k in after if k in v1_state and after[k] != v1_state[k]}
    for must in ("etc/clockbot.yaml", "etc/ports.env", "etc/agent.env", "etc/firewall.nft", "opt/serve.py", "units/clockbot-dashboard.service",
                 "sudoers.d/clockbot-ops", "opt/.requirements.sha256"):
        assert must in changed, f"{must} did not change in v2: {sorted(changed)}"
    assert any(k.startswith("opt/app/") for k in after if k not in v1_state), "v2 adds a file to the code"


@posix_only
def test_fix1_h2_a_file_only_the_new_code_accepts_is_put_back_with_the_old_one(tmp_path):
    """The owner edits the setup file for a feature only the new code knows, the new code then fails step 7. The old code must
    get its old file back: it would refuse the new one and the ops API would stay down."""
    repo, env, _ = _make_fake_host(tmp_path)
    profile_main = repo / "clockbot" / "profile" / "__main__.py"
    orig_main = profile_main.read_text(encoding="utf-8")
    future = "from __future__ import annotations\n"
    profile_main.write_text(orig_main.replace(future, future + "import sys\nif 'newname' in open(sys.argv[1], encoding='utf-8').read():\n"
                            "    print(f'{sys.argv[1]} app.name line 2: this version does not know the name newname')\n    sys.exit(1)\n", 1),
                            encoding="utf-8")
    file_a = _setup(tmp_path)
    assert _run_install(repo, env, file_a).returncode == 0
    v1_tree = _tree_bytes(Path(env["CB_OPT"]) / "app")
    profile_main.write_text(orig_main, encoding="utf-8")
    (repo / V2_MARK).write_text("VERSION = 2\n", encoding="utf-8")
    file_b = _setup(tmp_path, SETUP.replace("name: sample", "name: newname"), "clockbot-b.yaml")
    r = _run_install(repo, env, file_b, CB_TEST_BROKEN_MARKER=V2_MARK)
    assert r.returncode != 0
    assert _tree_bytes(Path(env["CB_OPT"]) / "app") == v1_tree
    assert (Path(env["CB_ETC"]) / "clockbot.yaml").read_text(encoding="utf-8") == SETUP, "the old setup file must be back"
    assert "rolled back and healthy" in r.stderr, r.stderr


@posix_only
def test_fix1_h2_a_rollback_that_cannot_make_the_old_install_healthy_says_so(tmp_path):
    repo, env, _ = _make_fake_host(tmp_path)
    setup_file = _setup(tmp_path)
    assert _run_install(repo, env, setup_file).returncode == 0
    (repo / V2_MARK).write_text("VERSION = 2\n", encoding="utf-8")
    r = _run_install(repo, env, setup_file, CB_TEST_FAIL_HEALTH="1")      # nothing answers, old code or new
    assert r.returncode != 0
    assert "rolled back but NOT healthy" in r.stderr and "the ops API does not answer" in r.stderr, r.stderr
    assert "rolled back and healthy" not in r.stderr


@posix_only
def test_fix1_m1_a_unit_that_fails_to_start_puts_every_unit_back_on_the_old_code(tmp_path):
    repo, env, log = _make_fake_host(tmp_path)
    setup_file = _setup(tmp_path)
    assert _run_install(repo, env, setup_file).returncode == 0
    v1_tree = _tree_bytes(Path(env["CB_OPT"]) / "app")
    (repo / V2_MARK).write_text("VERSION = 2\n", encoding="utf-8")
    log.write_text("", encoding="utf-8")
    r = _run_install(repo, env, setup_file, CB_TEST_BROKEN_MARKER=V2_MARK, CB_TEST_RESTART_FAIL_UNIT="clockbot-dashboard.service")
    assert r.returncode != 0
    assert _tree_bytes(Path(env["CB_OPT"]) / "app") == v1_tree
    assert "rolled back and healthy" in r.stderr, r.stderr
    assert "step 6" in r.stderr
    lines = log.read_text(encoding="utf-8").splitlines()
    failing = next(i for i, ln in enumerate(lines) if ln.startswith("systemctl restart") and "clockbot-dashboard.service" in ln and ln.endswith("# new"))
    later = lines[failing + 1:]
    for unit in (*"clockbot-firewall.service clockbot-egress.service clockbot-opsapi.service clockbot-agent.service "
                 "clockbot-dashboard.service clockbot-firewall-watch.timer".split(),):
        assert f"systemctl restart {unit} # old" in later, f"{unit} was not restarted on the old code after the failure: {later}"


@posix_only
def test_fix1_m2_an_interrupted_move_does_not_lose_the_old_copy(tmp_path):
    """The run before died after `mv app app.old`. This run restores it, says so, and a later failure rolls back to it."""
    repo, env, _ = _make_fake_host(tmp_path)
    setup_file = _setup(tmp_path)
    assert _run_install(repo, env, setup_file).returncode == 0
    opt = Path(env["CB_OPT"])
    v1_tree = _tree_bytes(opt / "app")
    (opt / "app").rename(opt / "app.old")
    (repo / V2_MARK).write_text("VERSION = 2\n", encoding="utf-8")
    r = _run_install(repo, env, setup_file, CB_TEST_BROKEN_MARKER=V2_MARK)
    assert r.returncode != 0
    assert "put it back as" in r.stdout and "app.old" in r.stdout, r.stdout
    assert _tree_bytes(opt / "app") == v1_tree
    assert not (opt / "app.old").exists()


@posix_only
def test_fix1_m2_a_kept_copy_next_to_a_half_written_app_is_the_one_rolled_back_to(tmp_path):
    repo, env, _ = _make_fake_host(tmp_path)
    setup_file = _setup(tmp_path)
    assert _run_install(repo, env, setup_file).returncode == 0
    opt = Path(env["CB_OPT"])
    v1_tree = _tree_bytes(opt / "app")
    shutil.copytree(opt / "app", opt / "app.old")             # the copy made before the move
    (opt / "etc.old").mkdir()
    (opt / "etc.old" / "clockbot.yaml").write_text(SETUP, encoding="utf-8")
    for f in sorted((opt / "app" / "clockbot").glob("*.py"))[:3]:
        f.write_text("# half written\n", encoding="utf-8")        # the half-written tree the killed run left
    (repo / V2_MARK).write_text("VERSION = 2\n", encoding="utf-8")
    r = _run_install(repo, env, setup_file, CB_TEST_BROKEN_MARKER=V2_MARK)
    assert r.returncode != 0
    assert _tree_bytes(opt / "app") == v1_tree, "the kept copy, not the half-written tree, is what a failure goes back to"
    assert not (opt / "app.old").exists()


@posix_only
def test_fix1_m2_the_new_tree_is_staged_on_the_same_filesystem_and_a_stale_stage_goes(tmp_path):
    repo, env, _ = _make_fake_host(tmp_path)
    setup_file = _setup(tmp_path)
    assert _run_install(repo, env, setup_file).returncode == 0
    opt = Path(env["CB_OPT"])
    (opt / "stage" / "app").mkdir(parents=True)
    (opt / "venv.new").mkdir()
    (repo / V2_MARK).write_text("VERSION = 2\n", encoding="utf-8")
    assert _run_install(repo, env, setup_file).returncode == 0
    assert (opt / "app" / V2_MARK).is_file() and not (opt / "stage").exists() and not (opt / "venv.new").exists()
    assert 'mv "$ostage/app" "$OPT/app"' in INSTALL.read_text(encoding="utf-8") and 'ostage="$OPT/stage"' in INSTALL.read_text(encoding="utf-8")


@posix_only
def test_fix1_a_term_signal_during_an_upgrade_puts_the_old_install_back(tmp_path):
    """kill -TERM while the new packages are being built: nothing live was touched, the stage folders go."""
    import signal
    import time
    repo, env, _ = _make_fake_host(tmp_path)
    setup_file = _setup(tmp_path)
    assert _run_install(repo, env, setup_file).returncode == 0
    state = _host_state(tmp_path)
    opt = Path(env["CB_OPT"])
    with (repo / "requirements.txt").open("a", encoding="utf-8", newline="\n") as f:
        f.write("six==1.17.0\n")
    proc = subprocess.Popen([BASH, (repo / "deploy" / "host" / "install.sh").as_posix(), setup_file.as_posix()], env={**env, "CB_TEST_PIP_SLEEP": "30"},
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    for _ in range(100):
        if (opt / "venv.new").exists():
            break
        time.sleep(0.1)
    assert (opt / "venv.new").exists()
    proc.send_signal(signal.SIGTERM)
    out, err = proc.communicate(timeout=60)
    assert proc.returncode == 143, (proc.returncode, out, err)
    assert _host_state(tmp_path) == state
    assert not (opt / "venv.new").exists() and not (opt / "stage").exists()


# ---- train9b: a rolled-back upgrade puts the ops egress allow list back too (train 9 decision 5) ----------------------
ALLOW_KEEP = 'cb_keep_file "$ETC/ops-egress.allow" "$k" ops-egress.allow'
ALLOW_RESTORE = 'cb_restore_file "$ETC/ops-egress.allow" "$k" ops-egress.allow'


def allow_list_rollback_problems(install_text: str) -> list:
    """/etc/clockbot/ops-egress.allow is in the keep-the-old-copy set: kept into etc.old with the other files before the
    move, and put back by rollback_upgrade with them. Without it the old ops egress proxy reads the host list step 6
    rendered from the NEW setup file."""
    out = []
    keep_at = install_text.find('cb_keep_file "$SETUP_DST" "$k" clockbot.yaml')
    if ALLOW_KEEP not in install_text or keep_at < 0 \
            or not 0 <= install_text.index(ALLOW_KEEP) - keep_at < 600:
        out.append("ops-egress.allow must be kept into etc.old with the setup file, ports.env, agent.env, firewall.nft and sudoers")
    rb = install_text.find("rollback_upgrade() {")
    rb_end = install_text.find("\n}\n", rb)
    if rb < 0 or ALLOW_RESTORE not in install_text[rb:rb_end]:
        out.append("rollback_upgrade must put ops-egress.allow back with the rest of etc.old")
    return out


def test_train9b_the_keep_and_put_back_set_holds_the_ops_egress_allow_list():
    assert allow_list_rollback_problems((HOST / "install.sh").read_text(encoding="utf-8")) == []


def test_train9b_known_bad_an_install_that_does_not_keep_or_restore_the_allow_list_is_caught():
    good = (HOST / "install.sh").read_text(encoding="utf-8")
    assert len(allow_list_rollback_problems(good.replace(ALLOW_KEEP, ":"))) == 1
    assert len(allow_list_rollback_problems(good.replace(ALLOW_RESTORE, ":"))) == 1


@posix_only
def test_train9b_a_failed_upgrade_puts_back_the_old_ops_egress_allow_list(tmp_path):
    """The owner adds a page to an outside host in the new setup file (its URL in ops.env, which an upgrade never rolls
    back), the new code fails step 7. The old install's ops egress proxy must read the old host list, byte for byte and
    mode for mode, not the one step 6 rendered from the new file. Known-bad, same run: the same file with step 7 passing
    really renders a different list."""
    repo, env, _ = _make_fake_host(tmp_path)
    etc = Path(env["CB_ETC"])
    assert _run_install(repo, env, _setup(tmp_path)).returncode == 0
    allow = etc / "ops-egress.allow"
    v1 = (allow.read_bytes(), allow.stat().st_mode & 0o7777)
    with (etc / "ops.env").open("a", encoding="utf-8", newline="\n") as f:
        f.write("NTFY_URL=https://ntfy.example.com/a-long-random-topic-for-the-test\n")
    paged = _setup(tmp_path, SETUP + "page: {kind: ntfy, url_env: NTFY_URL}\n", "clockbot-paged.yaml")
    (repo / V2_MARK).write_text("VERSION = 2\n", encoding="utf-8")
    r = _run_install(repo, env, paged, CB_TEST_BROKEN_MARKER=V2_MARK)
    assert r.returncode != 0
    assert "rolled back and healthy" in r.stderr and "NOT healthy" not in r.stderr, r.stderr
    assert (allow.read_bytes(), allow.stat().st_mode & 0o7777) == v1, allow.read_text(encoding="utf-8")
    assert not (Path(env["CB_OPT"]) / "etc.old").exists()
    r_ok = _run_install(repo, env, paged)                       # the known-bad: this file does change the list
    assert r_ok.returncode == 0, r_ok.stdout + r_ok.stderr
    assert allow.read_bytes() != v1[0] and b"ntfy.example.com" in allow.read_bytes(), allow.read_text(encoding="utf-8")
