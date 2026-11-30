"""Checks for compose.public.yml, Caddyfile, install.sh, and README.md."""
from __future__ import annotations

import copy
import os
import shutil
import socket
import subprocess
import sys
import time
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

    chaos_env = (services.get("chaos") or {}).get("environment") or {}
    if str(chaos_env.get("FAULT_TTL_S")) != "240":
        problems.append(f"chaos FAULT_TTL_S={chaos_env.get('FAULT_TTL_S')!r}, expected '240'")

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


def _raw_http(port: int, method: str, target: str, body: bytes = b"") -> tuple[int, str]:
    """Send a raw HTTP/1.1 request without client-side URL normalization."""
    req = (
        f"{method} {target} HTTP/1.1\r\n"
        f"Host: localhost:{port}\r\n"
        f"Content-Length: {len(body)}\r\n"
        f"Connection: close\r\n\r\n"
    ).encode("ascii") + body
    with socket.create_connection(("127.0.0.1", port), timeout=10.0) as s:
        s.sendall(req)
        chunks = []
        while True:
            data = s.recv(65536)
            if not data:
                break
            chunks.append(data)
    raw = b"".join(chunks).decode("utf-8", "replace")
    head, _, resp_body = raw.partition("\r\n\r\n")
    status = int(head.split(" ", 2)[1])
    return status, resp_body


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _run_caddy_matrix(caddyfile: Path, tmp_path: Path) -> list[str]:
    echo_cfg = tmp_path / "echo.Caddyfile"
    echo_cfg.write_text(
        "http://:8080 {\n\trespond \"echo:dashboard:{method}:{uri}\" 200\n}\n"
        "http://:8091 {\n\trespond \"echo:gate:{method}:{uri}\" 200\n}\n",
        encoding="utf-8",
        newline="\n",
    )
    port = _free_port()
    cid = subprocess.check_output(
        [
            "docker", "run", "-d", "--rm",
            "--add-host=dashboard:127.0.0.1",
            "--add-host=gate:127.0.0.1",
            "-p", f"127.0.0.1:{port}:8088",
            "-e", "DEMO_HOST=http://:8088",
            "-v", f"{caddyfile}:/etc/caddy/Caddyfile:ro",
            "-v", f"{echo_cfg}:/etc/caddy/echo.Caddyfile:ro",
            "caddy:2", "sh", "-c",
            "caddy run --adapter caddyfile --config /etc/caddy/echo.Caddyfile >/dev/null 2>&1 & "
            "exec caddy run --adapter caddyfile --config /etc/caddy/Caddyfile",
        ],
        text=True, timeout=60,
    ).strip()
    problems: list[str] = []
    try:
        deadline = time.monotonic() + 20.0
        while time.monotonic() < deadline:
            try:
                st, _ = _raw_http(port, "GET", "/health")
                if st == 200:
                    break
            except OSError:
                time.sleep(0.1)
        else:
            raise AssertionError("caddy test container did not become ready on /health")

        for path in (
            "/api/kill",
            "/api/%6Bill",
            "/API/KILL",
            "//api/kill",
            "/api//kill",
            "/x/../api/kill",
            "/%61pi/kill",
            "/api/approvals/ap-0123abcd/decide",
            "/api/unlock",
        ):
            st, _ = _raw_http(port, "POST", path, b"{}")
            if st != 403:
                problems.append(f"POST {path} returned {st}, expected 403")

        for method in ("PUT", "DELETE", "PATCH", "OPTIONS"):
            for path in ("/api/kill", "/api/status"):
                st, _ = _raw_http(port, method, path)
                if st != 404:
                    problems.append(f"{method} {path} returned {st}, expected 404")

        st, _ = _raw_http(port, "GET", "/static/../app.py")
        if st != 404:
            problems.append(f"GET /static/../app.py returned {st}, expected 404")

        for method, path, want_uri in (
            ("GET", "/chaos/scenarios", "/scenarios"),
            ("GET", "/chaos/status", "/status"),
            ("POST", "/chaos/break/bad-deploy", "/break/bad-deploy"),
        ):
            st, body = _raw_http(port, method, path)
            if st != 200 or not body.startswith(f"echo:gate:{method}:{want_uri}"):
                problems.append(f"{method} {path} -> {st} {body!r}, expected 200 echo:gate:{method}:{want_uri}")

        for path in ("/", "/health", "/api/config", "/api/status", "/api/incidents", "/api/stream", "/static/app.js"):
            st, body = _raw_http(port, "GET", path)
            if st != 200 or not body.startswith("echo:dashboard:GET:"):
                problems.append(f"GET {path} -> {st} {body!r}, expected 200 echo:dashboard")

        st_big, _ = _raw_http(port, "POST", "/chaos/break/bad-deploy", b"x" * 20000)
        if st_big != 413:
            problems.append(f"POST 20000-byte body returned {st_big}, expected 413")
    finally:
        subprocess.run(["docker", "rm", "-f", cid], capture_output=True, timeout=30)
    return problems


@needs_docker
def test_m4_caddy_route_matrix_with_echo_backends(tmp_path):
    assert _run_caddy_matrix(CADDYFILE, tmp_path) == []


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


def _make_install_harness(tmp_path: Path):
    fake_val = "sk-" + "demo-test-never-in-argv-987654321"
    key_file = tmp_path / "anthropic.key"
    key_file.write_text(fake_val + "\n", encoding="utf-8", newline="\n")

    fake_bin = tmp_path / "bin"
    fake_bin.mkdir(exist_ok=True)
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
    return fake_val, key_file, fake_bin, argv_log


def _run_install(install_script: Path, fake_bin: Path, env: dict, *args: str, cwd: Path | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        [
            BASH, "-c",
            f'export PATH={_bash_path(fake_bin)!r}:"$PATH"; exec bash {_bash_path(install_script)!r} "$@"',
            "bash", *args,
        ],
        env=env,
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=180,
    )


@needs_bash
def test_install_sh_key_never_appears_in_any_command_line_and_is_idempotent(tmp_path):
    fake_val, key_file, fake_bin, argv_log = _make_install_harness(tmp_path)

    dest = tmp_path / "opt" / "clockbot-demo"
    env = {
        **os.environ,
        "PATH": f"{fake_bin}{os.pathsep}{os.environ.get('PATH', '')}",
        "CLOCKBOT_DEMO_DIR": _bash_path(dest),
    }

    agent_keys = []
    for run_no in (1, 2):
        r = _run_install(INSTALL, fake_bin, env, "demo.example.com", _bash_path(key_file))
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


@needs_bash
@pytest.mark.parametrize("form", [
    "ANTHROPIC_API_KEY={v}\n",
    "export ANTHROPIC_API_KEY=\"{v}\"\n",
    "ANTHROPIC_API_KEY='{v}'\r\n",
    "'{v}'\n",
])
def test_install_sh_takes_a_key_file_written_as_an_env_line(tmp_path, form):
    # A key file copied from a .env ("ANTHROPIC_API_KEY=sk-...") once went into .env as
    # "ANTHROPIC_API_KEY=ANTHROPIC_API_KEY=sk-...": the API refused it and the demo ran on the rules table.
    fake_val, key_file, fake_bin, argv_log = _make_install_harness(tmp_path)
    key_file.write_bytes(form.format(v=fake_val).encode("utf-8"))
    dest = tmp_path / "opt" / "clockbot-demo"
    env = {**os.environ, "PATH": f"{fake_bin}{os.pathsep}{os.environ.get('PATH', '')}", "CLOCKBOT_DEMO_DIR": _bash_path(dest)}
    r = _run_install(INSTALL, fake_bin, env, "demo.example.com", _bash_path(key_file))
    assert r.returncode == 0, f"STDOUT:\n{r.stdout}\nSTDERR:\n{r.stderr}"
    keys = [ln for ln in (dest / ".env").read_text(encoding="utf-8").splitlines() if ln.startswith("ANTHROPIC_API_KEY=")]
    assert keys == [f"ANTHROPIC_API_KEY={fake_val}"]
    assert fake_val not in r.stdout + r.stderr and fake_val not in argv_log.read_text(encoding="utf-8")


@needs_bash
@pytest.mark.parametrize("content", ["ANTHROPIC_API_KEY=\n", "OTHER_KEY=sk-abc\n", "sk-abc def\n", "\"\"\n"])
def test_install_sh_refuses_a_key_file_that_is_not_one_key(tmp_path, content):
    _, key_file, fake_bin, _ = _make_install_harness(tmp_path)
    key_file.write_text(content, encoding="utf-8", newline="\n")
    dest = tmp_path / "opt" / "clockbot-demo"
    env = {**os.environ, "PATH": f"{fake_bin}{os.pathsep}{os.environ.get('PATH', '')}", "CLOCKBOT_DEMO_DIR": _bash_path(dest)}
    r = _run_install(INSTALL, fake_bin, env, "demo.example.com", _bash_path(key_file))
    assert r.returncode != 0
    assert "key file must contain" in r.stderr
    assert not (dest / ".env").exists() or "ANTHROPIC_API_KEY=" not in (dest / ".env").read_text(encoding="utf-8")


@needs_bash
def test_l2_install_sh_refuses_bad_dest_and_non_empty_clone_target(tmp_path):
    _, key_file, fake_bin, _ = _make_install_harness(tmp_path)
    for bad_dir in ("relative/dir", "/", "/etc", "/usr", "/var", "/opt", "/tmp"):
        env = {**os.environ, "CLOCKBOT_DEMO_DIR": bad_dir}
        r = _run_install(INSTALL, fake_bin, env, "demo.example.com", _bash_path(key_file), cwd=tmp_path)
        assert r.returncode != 0, f"accepted bad CLOCKBOT_DEMO_DIR={bad_dir!r}"

    non_empty = tmp_path / "existing-data"
    non_empty.mkdir()
    keep = non_empty / "keep.txt"
    keep.write_text("do not delete", encoding="utf-8")
    env = {
        **os.environ,
        "CLOCKBOT_DEMO_DIR": _bash_path(non_empty),
        "CLOCKBOT_REPO_URL": "https://example.invalid/repo.git",
    }
    r = _run_install(INSTALL, fake_bin, env, "demo.example.com", _bash_path(key_file))
    assert r.returncode != 0
    assert keep.read_text(encoding="utf-8") == "do not delete"


def _init_mini_repo(repo_dir: Path) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    (repo_dir / "docker-compose.yml").write_text("services: {}\n", encoding="utf-8", newline="\n")
    (repo_dir / "tools").mkdir()
    shutil.copy2(REPO / "tools" / "setup.py", repo_dir / "tools" / "setup.py")
    # tools/setup.py imports clockbot.setup.shellword (train 8): the mini repo carries that module too
    (repo_dir / "clockbot" / "setup").mkdir(parents=True)
    for rel in ("clockbot/__init__.py", "clockbot/setup/__init__.py", "clockbot/setup/shellword.py"):
        shutil.copy2(REPO / rel, repo_dir / rel)
    (repo_dir / "deploy" / "public-demo").mkdir(parents=True)
    (repo_dir / "deploy" / "public-demo" / "compose.public.yml").write_text("services: {}\n", encoding="utf-8", newline="\n")
    shutil.copy2(INSTALL, repo_dir / "deploy" / "public-demo" / "install.sh")
    subprocess.run(["git", "init", "-b", "main"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "add", "."], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "v1"], cwd=repo_dir, check=True, capture_output=True)


@needs_bash
def test_l3_l4_install_sh_copy_refuses_git_ref_skips_untracked_and_clone_updates(tmp_path):
    _, key_file, fake_bin, _ = _make_install_harness(tmp_path)
    src_repo = tmp_path / "src_repo"
    _init_mini_repo(src_repo)
    (src_repo / "untracked-secret.txt").write_text("secret", encoding="utf-8")

    # L3 copy mode: passing a git-ref must fail explicitly.
    copy_dest = tmp_path / "copy-dest"
    env_copy = {**os.environ, "CLOCKBOT_DEMO_DIR": _bash_path(copy_dest)}
    r_ref = _run_install(
        src_repo / "deploy" / "public-demo" / "install.sh",
        fake_bin, env_copy, "demo.example.com", _bash_path(key_file), "main",
    )
    assert r_ref.returncode != 0

    # L4 copy mode: copies tracked files, never untracked files.
    r_copy = _run_install(
        src_repo / "deploy" / "public-demo" / "install.sh",
        fake_bin, env_copy, "demo.example.com", _bash_path(key_file),
    )
    assert r_copy.returncode == 0, r_copy.stderr
    assert (copy_dest / "docker-compose.yml").is_file()
    assert not (copy_dest / "untracked-secret.txt").exists()

    # L3 clone mode: re-run updates to new commits on origin and checks out explicit git-ref.
    clone_dest = tmp_path / "clone-dest"
    env_clone = {
        **os.environ,
        "CLOCKBOT_DEMO_DIR": _bash_path(clone_dest),
        "CLOCKBOT_REPO_URL": _bash_path(src_repo),
    }
    r1 = _run_install(INSTALL, fake_bin, env_clone, "demo.example.com", _bash_path(key_file))
    assert r1.returncode == 0, r1.stderr

    (src_repo / "VERSION").write_text("v2\n", encoding="utf-8", newline="\n")
    subprocess.run(["git", "add", "VERSION"], cwd=src_repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "v2"], cwd=src_repo, check=True, capture_output=True)
    subprocess.run(["git", "tag", "rel-v2"], cwd=src_repo, check=True, capture_output=True)

    r2 = _run_install(INSTALL, fake_bin, env_clone, "demo.example.com", _bash_path(key_file))
    assert r2.returncode == 0, r2.stderr
    assert (clone_dest / "VERSION").read_text(encoding="utf-8") == "v2\n"

    (src_repo / "VERSION").write_text("v3\n", encoding="utf-8", newline="\n")
    subprocess.run(["git", "add", "VERSION"], cwd=src_repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "v3"], cwd=src_repo, check=True, capture_output=True)

    r3 = _run_install(INSTALL, fake_bin, env_clone, "demo.example.com", _bash_path(key_file), "rel-v2")
    assert r3.returncode == 0, r3.stderr
    assert (clone_dest / "VERSION").read_text(encoding="utf-8") == "v2\n"


def test_public_demo_readme_mentions_cost_and_stops():
    text = README.read_text(encoding="utf-8")
    assert "README.md" in text
    assert "150" in text
    assert "$0.004" in text or "$0.003" in text
    assert "compose.public.yml down" in text
    # L1: $0.60/day is the median rate; $2.00/day code cap is the ceiling.
    assert "clockbot/agent/model.py:99" in text
    assert "Worst-case daily cost" not in text
    assert "median" in text.lower() and "$0.60" in text and "$2.00" in text
    # L10: IPv4-only hostname guidance for Docker userland proxy IPv6 rate-limit sharing.
    assert "IPv4-only" in text and "IPv6" in text and "userland proxy" in text
