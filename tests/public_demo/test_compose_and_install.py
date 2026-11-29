"""Checks for compose.public.yml, Caddyfile, install.sh, and README.md."""
from __future__ import annotations

import copy
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[2]
PUB = REPO / "deploy" / "public-demo"
COMPOSE_BASE = REPO / "docker-compose.yml"
COMPOSE_PUB = PUB / "compose.public.yml"
CADDYFILE = PUB / "Caddyfile"
INSTALL = PUB / "install.sh"
README = PUB / "README.md"


def _bash() -> str | None:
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
needs_docker = pytest.mark.skipif(shutil.which("docker") is None, reason="no docker")


def _dummy_compose_env() -> dict[str, str]:
    return {
        **os.environ,
        "CLOCKBOT_PLATFORM_KEY": "dummy-cb-key",
        "CHAOS_PLATFORM_KEY": "dummy-chaos-key",
        "HARNESS_KEY": "dummy-harness-key",
        "ALERT_WEBHOOK_TOKEN": "dummy-webhook-token",
        "AGENT_KEY": "dummy-agent-key",
        "CLOCKBOT_APPROVAL_TOKEN": "dummy-approval-token",
        "DEMO_HOST": "demo.example.com",
    }


def _render_compose() -> dict:
    r = subprocess.run(
        [
            "docker", "compose",
            "-f", str(COMPOSE_BASE),
            "-f", str(COMPOSE_PUB),
            "config",
        ],
        cwd=REPO,
        env=_dummy_compose_env(),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
    )
    assert r.returncode == 0, f"docker compose config failed:\n{r.stderr}"
    return yaml.safe_load(r.stdout)


def _port_host_ip(port_entry) -> str:
    if isinstance(port_entry, dict):
        return str(port_entry.get("host_ip") or "")
    text = str(port_entry)
    parts = text.split(":")
    return parts[0] if len(parts) == 3 else ""


def compose_problems(doc: dict) -> list[str]:
    problems: list[str] = []
    services = doc.get("services") or {}
    if "caddy" not in services or "gate" not in services or "watchdog" not in services:
        problems.append("missing caddy, gate, or watchdog service")

    for name, svc in sorted(services.items()):
        for p in svc.get("ports") or []:
            ip = _port_host_ip(p)
            if ip in ("", "0.0.0.0", "::"):
                if name != "caddy":
                    problems.append(f"{name} publishes {p} beyond localhost")
            elif ip != "127.0.0.1":
                problems.append(f"{name} publishes {p} on unexpected IP {ip}")

        if svc.get("restart") != "unless-stopped":
            problems.append(f"{name} restart is {svc.get('restart')!r}, expected 'unless-stopped'")

        logging = svc.get("logging") or {}
        opts = logging.get("options") or {}
        if logging.get("driver") != "json-file" or opts.get("max-size") != "10m" or str(opts.get("max-file")) != "3":
            problems.append(f"{name} logging is {logging!r}, expected json-file max-size=10m max-file=3")

    caddy_ports = {str(p.get("published") if isinstance(p, dict) else p) for p in (services.get("caddy") or {}).get("ports") or []}
    if not {"80", "443"} <= caddy_ports:
        problems.append(f"caddy ports {caddy_ports} do not include 80 and 443")

    dash_env = (services.get("dashboard") or {}).get("environment") or {}
    if str(dash_env.get("PUBLIC_DEMO")) != "1":
        problems.append("dashboard missing PUBLIC_DEMO=1")
    if dash_env.get("CHAOS_PUBLIC_URL") != "https://demo.example.com/chaos":
        problems.append(f"dashboard CHAOS_PUBLIC_URL={dash_env.get('CHAOS_PUBLIC_URL')!r}")

    for name in ("caddy", "gate", "watchdog"):
        nets = set((services.get(name) or {}).get("networks") or {})
        if nets != {"front"}:
            problems.append(f"{name} networks {sorted(nets)}, expected ['front']")

    return problems


@needs_docker
def test_compose_public_config_only_caddy_publishes_all_interfaces():
    doc = _render_compose()
    assert compose_problems(doc) == []


@needs_docker
def test_compose_public_planted_breaks_caught():
    doc = _render_compose()

    pub_dash = copy.deepcopy(doc)
    pub_dash["services"]["dashboard"]["ports"] = [{"published": "8080", "target": 8080, "host_ip": "0.0.0.0"}]
    assert any("dashboard publishes" in p for p in compose_problems(pub_dash))

    no_pub = copy.deepcopy(doc)
    no_pub["services"]["dashboard"]["environment"].pop("PUBLIC_DEMO")
    assert any("PUBLIC_DEMO" in p for p in compose_problems(no_pub))

    no_log = copy.deepcopy(doc)
    no_log["services"]["agent"].pop("logging")
    assert any("agent logging" in p for p in compose_problems(no_log))

    bad_restart = copy.deepcopy(doc)
    bad_restart["services"]["chaos"]["restart"] = "no"
    assert any("chaos restart" in p for p in compose_problems(bad_restart))


@needs_docker
def test_caddyfile_validates_and_planted_red_fails(tmp_path):
    assert b"\r" not in CADDYFILE.read_bytes()
    r = subprocess.run(
        [
            "docker", "run", "--rm",
            "-e", "DEMO_HOST=localhost",
            "-v", f"{PUB}:/etc/caddy:ro",
            "caddy:2", "caddy", "validate", "--config", "/etc/caddy/Caddyfile",
        ],
        capture_output=True, text=True, timeout=60,
    )
    assert r.returncode == 0, r.stderr

    bad_dir = tmp_path / "badcaddy"
    bad_dir.mkdir()
    (bad_dir / "Caddyfile").write_text("localhost {\n  unknown_directive_xyz\n}\n", encoding="utf-8", newline="\n")
    r_bad = subprocess.run(
        [
            "docker", "run", "--rm",
            "-v", f"{bad_dir}:/etc/caddy:ro",
            "caddy:2", "caddy", "validate", "--config", "/etc/caddy/Caddyfile",
        ],
        capture_output=True, text=True, timeout=60,
    )
    assert r_bad.returncode != 0


@needs_bash
def test_install_sh_syntax_and_lf():
    assert b"\r" not in INSTALL.read_bytes()
    r = subprocess.run([BASH, "-n", INSTALL.as_posix()], capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    sc = shutil.which("shellcheck")
    if sc:
        rs = subprocess.run([sc, INSTALL.as_posix()], capture_output=True, text=True, timeout=30)
        assert rs.returncode == 0, rs.stdout + rs.stderr


def _bash_path(p: Path) -> str:
    s = p.as_posix()
    if os.name == "nt" and len(s) >= 2 and s[1] == ":":
        return f"/{s[0].lower()}{s[2:]}"
    return s


@needs_bash
def test_install_sh_key_never_appears_in_any_command_line_and_is_idempotent(tmp_path):
    fake_val = "sk-" + "demo-test-never-in-argv-987654321"
    key_file = tmp_path / "anthropic.key"
    key_file.write_text(fake_val + "\n", encoding="utf-8", newline="\n")

    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    argv_log = tmp_path / "argv.log"

    def make_stub(name: str, body: str = "") -> None:
        p = fake_bin / name
        p.write_text(
            f"#!/usr/bin/env bash\nprintf '%s\\n' \"$0 $*\" >> {_bash_path(argv_log)!r}\n{body}\n",
            encoding="utf-8",
            newline="\n",
        )
        p.chmod(0o755)

    make_stub("id", 'if [ "${1:-}" = "-u" ]; then echo 0; fi')
    make_stub("docker", 'exit 0')
    make_stub("ufw", 'exit 0')
    make_stub("systemctl", 'exit 0')
    make_stub("chmod", 'exit 0')
    make_stub("python3", f'exec {_bash_path(Path(sys.executable))!r} "$@"')

    dest = tmp_path / "opt" / "clockbot-demo"
    env = {
        **os.environ,
        "PATH": f"{fake_bin}{os.pathsep}{os.environ.get('PATH', '')}",
        "CLOCKBOT_DEMO_DIR": _bash_path(dest),
    }

    agent_keys = []
    for run_no in (1, 2):
        r = subprocess.run(
            [
                BASH, "-c",
                f'export PATH={_bash_path(fake_bin)!r}:"$PATH"; exec bash {_bash_path(INSTALL)!r} "$@"',
                "bash", "demo.example.com", _bash_path(key_file),
            ],
            env=env,
            capture_output=True,
            text=True,
            timeout=180,
        )
        assert r.returncode == 0, f"run {run_no} failed:\nSTDOUT:\n{r.stdout}\nSTDERR:\n{r.stderr}"
        assert "https://demo.example.com/" in r.stdout
        assert fake_val not in r.stdout and fake_val not in r.stderr
        for line in (dest / ".env").read_text(encoding="utf-8").splitlines():
            if line.startswith("AGENT_KEY="):
                agent_keys.append(line.split("=", 1)[1])

    assert len(agent_keys) == 2 and agent_keys[0] == agent_keys[1] and agent_keys[0]

    logged = argv_log.read_text(encoding="utf-8")
    assert fake_val not in logged
    assert "docker compose -f docker-compose.yml -f deploy/public-demo/compose.public.yml up -d --build" in logged

    env_text = (dest / ".env").read_text(encoding="utf-8")
    assert f"ANTHROPIC_API_KEY={fake_val}" in env_text
    assert "CLOCKBOT_MODE=LIVE" in env_text
    assert "DEMO_HOST=demo.example.com" in env_text
    assert "AGENT_KEY=" in env_text


def test_public_demo_readme_mentions_cost_and_stops():
    text = README.read_text(encoding="utf-8")
    assert "README.md" in text
    assert "150" in text
    assert "$0.004" in text or "$0.003" in text
    assert "compose.public.yml down" in text
