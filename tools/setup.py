"""Write the stack's keys into .env (run once before `docker compose up`), or draft clockbot.yaml.

`python tools/setup.py` writes .env as before. `python tools/setup.py init [--app <project>] [--out <path>] [--force]`
reads the Docker Compose app that is running here and writes a first clockbot.yaml (it only reads).

Existing values are kept, so running it again never rotates a key you already use.
ANTHROPIC_API_KEY is optional: without it Clockbot runs in RULES mode at no cost.
"""
from __future__ import annotations

import secrets
import sys
from pathlib import Path

BIND_DIRS = ["runs", "eval-results", "intake", "tests/trap-pack"]  # bind mounts the containers write to (docker-compose.yml)

GENERATED = [
    "CLOCKBOT_PLATFORM_KEY",   # the ops API's key to the deploy tool
    "CHAOS_PLATFORM_KEY",      # the fault injector's key to the deploy tool
    "AGENT_KEY",               # the agent's key to the ops API
    "CLOCKBOT_APPROVAL_TOKEN", # a human's key for approving held actions and unlocking (empty = refuse all)
    "HARNESS_KEY",             # the test harness's key for resetting the ops API between runs
    "ALERT_WEBHOOK_TOKEN",     # Alertmanager's bearer token to the ops API
]


def read_env(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                key, _, value = line.partition("=")
                values[key.strip()] = value.strip()
    return values


def main(argv: list[str]) -> int:
    if len(argv) > 1 and argv[1] == "init":
        # `init` reads the running containers and drafts clockbot.yaml; it never touches .env.
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
        from clockbot.setup import init_docker
        return init_docker.main(argv[2:])
    path = Path(argv[1]) if len(argv) > 1 else Path(__file__).resolve().parent.parent / ".env"
    values = read_env(path)
    added = []
    lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    for key in GENERATED:
        if key not in values:
            lines.append(f"{key}={secrets.token_urlsafe(24)}")
            added.append(key)
    if "ANTHROPIC_API_KEY" not in values:
        lines.append("ANTHROPIC_API_KEY=")
        added.append("ANTHROPIC_API_KEY (empty: RULES mode)")
    if "CLOCKBOT_MODE" not in values:
        # The agent and the grader read this one value, so a graded run always knows which mode ran.
        mode = "LIVE" if values.get("ANTHROPIC_API_KEY") else "RULES"
        lines.append(f"CLOCKBOT_MODE={mode}")
        added.append(f"CLOCKBOT_MODE={mode}")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
    print(f"{path}: added {', '.join(added) if added else 'nothing, all keys present'}")
    # The containers run as uid 10001 and write into these bind-mounted folders. On a Linux host Docker would
    # create a missing one owned by root, and the agent could not write its audit log, so make them here,
    # writable by any uid (they hold traces and results, never secrets).
    for name in BIND_DIRS:
        d = path.parent / name
        d.mkdir(parents=True, exist_ok=True)
        d.chmod(0o777)
    print(f"{', '.join(BIND_DIRS)}: ready for the containers to write")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
