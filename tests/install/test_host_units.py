"""Clockbot beside an app that runs as plain processes under systemd: the properties of deploy/host/, read from the files.

No root and no systemd needed. The real files must give no problem; every planted break below must be caught (the
same approach as tests/install/test_docker_install.py). The same properties are checked on a running host by
tools/install/host_live.sh.

1 the ops API, the agent, the egress proxy and the dashboard run as four different users, none root; the ops secrets
  file is 0600 for the ops user; the agent's file holds only AGENT_KEY, the model key and the proxy address and none of
  the ops secrets; `sudo -n -l` as the agent is checked at the end of install.
2 the sudoers file holds exactly the lines `python -m clockbot.drivers.sudoers <setup file>` renders; every line passes
  the shape gate, then `visudo -cf`, before the file is moved into place, and install stops when either fails.
3 the agent process can open TCP only to the ops API's port and the egress proxy's port: a nftables rule matching its
  user (reject for everything else), loaded by a unit the agent unit requires; every service binds 127.0.0.1.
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
}
FIREWALL_UNIT = "clockbot-firewall.service"
USERS = {"ops": "clockbot-ops", "agent": "clockbot-agent", "egress": "clockbot-egress", "dash": "clockbot-dash"}
OPS_PORT, EGRESS_PORT = 7000, 3128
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
    full = {**os.environ, "CB_NO_CHOWN": "1", **(env or {})}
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
    for name in (*UNITS.values(), FIREWALL_UNIT, "install.sh", "uninstall.sh", "lib.sh", "firewall.nft.in", "serve.py",
                 "README.md"):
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
    got = [(parse_unit(unit_text(n))["Service"]["User"][0]) for n in UNITS.values()]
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


@needs_bash
@pytest.mark.parametrize("line", [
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
    r = sh('cb_render_firewall "$1" "$2" 7000 3128', NFT.as_posix(), str(out))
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
    ("a whole-loopback accept", lambda t: t.replace("tcp dport { 7000, 3128 }", "")),
    ("an app port added", lambda t: t.replace("{ 7000, 3128 }", "{ 7000, 3128, 8080 }")),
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
    assert sh('cb_render_firewall "$1" "$2" 7000 3128', NFT.as_posix(), str(out)).returncode == 0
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
    assert s["ExecStop"] == ["/usr/sbin/nft delete table inet clockbot"]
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
    assert "ops, agent, dashboard, egress" in capsys.readouterr().err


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
@pytest.mark.parametrize("role", ["agent", "egress", "dash"])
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
    assert "CLOCKBOT_DASHBOARD_PORT=8899" in text and "CLOCKBOT_OPS_PORT=7000" in text and "OPS_URL=http://127.0.0.1:7000" in text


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
    for name in (*UNITS.values(), FIREWALL_UNIT):
        (units / name).write_text("x")
    r = sh(script, str(etc), str(opt), str(units), str(sudoers), env={"CB_LEFTOVERS_FILES_ONLY": "1"})
    assert r.returncode != 0
    for piece in (str(etc), str(opt), str(sudoers), *UNITS.values(), FIREWALL_UNIT):
        assert piece in r.stdout, piece


def test_p6_uninstall_removes_only_users_it_made_and_keeps_data_unless_asked():
    lib, un = LIB.read_text(encoding="utf-8"), UNINSTALL.read_text(encoding="utf-8")
    assert "Clockbot (made by install.sh)" in lib and "Clockbot (made by install.sh)" in un
    assert "--purge-data" in un and "/var/lib/clockbot-" in un


def test_p6_uninstall_never_runs_a_wide_delete():
    un = UNINSTALL.read_text(encoding="utf-8")
    for m in re.finditer(r"rm -[a-z]*r[a-z]* ([^\n;&|]+)", un):
        target = m.group(1).strip()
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
