#!/usr/bin/env bash
# Install and start the Clockbot public demo on a fresh Ubuntu 26.04 host (run as root).
#
#   sudo bash deploy/public-demo/install.sh <DEMO_HOST> <path-to-key-file> [git-ref]
#
# Idempotent: re-running keeps existing stack keys in .env, updates ANTHROPIC_API_KEY / DEMO_HOST
# from the key file (never echoed, never passed in argv/ps, file mode 0600), and restarts changed services.
set -euo pipefail

say() { echo "public-demo-install: $*"; }
die() { echo "public-demo-install: $*" >&2; exit 1; }

[ "$(id -u)" -eq 0 ] || die "run as root: sudo bash deploy/public-demo/install.sh <DEMO_HOST> <path-to-key-file> [git-ref]"
[ "$#" -ge 2 ] && [ "$#" -le 3 ] || die "usage: sudo bash deploy/public-demo/install.sh <DEMO_HOST> <path-to-key-file> [git-ref]"

DEMO_HOST="$1"
KEY_FILE="$2"
GIT_REF="${3:-}"
DEST="${CLOCKBOT_DEMO_DIR:-/opt/clockbot-demo}"

[ -n "$DEMO_HOST" ] || die "DEMO_HOST cannot be empty"
case "$DEMO_HOST" in
    *[[:space:]/\\]*) die "DEMO_HOST must be a hostname (e.g. 203-0-113-10.sslip.io), got: $DEMO_HOST" ;;
esac
[ -f "$KEY_FILE" ] && [ -r "$KEY_FILE" ] || die "key file not readable: $KEY_FILE"

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_SRC="$(cd "$HERE/../.." 2>/dev/null && pwd || true)"

# ---- 1. Install Docker (Docker's official Ubuntu apt repository) and basics if missing ----
if ! command -v docker >/dev/null 2>&1 || ! docker compose version >/dev/null 2>&1; then
    command -v apt-get >/dev/null 2>&1 || die "docker + docker compose plugin missing and apt-get is unavailable"
    say "installing Docker from Docker's apt repository"
    export DEBIAN_FRONTEND=noninteractive
    apt-get update -qq
    apt-get install -y -qq ca-certificates curl gnupg >/dev/null
    install -m 0755 -d /etc/apt/keyrings
    curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc
    chmod a+r /etc/apt/keyrings/docker.asc
    suite=""
    if [ -r /etc/os-release ]; then
        # shellcheck disable=SC1091
        suite="$(. /etc/os-release && printf '%s' "${UBUNTU_CODENAME:-${VERSION_CODENAME:-}}")"
    fi
    [ -n "$suite" ] || suite="noble"
    cat > /etc/apt/sources.list.d/docker.sources <<EOF
Types: deb
URIs: https://download.docker.com/linux/ubuntu
Suites: ${suite}
Components: stable
Signed-By: /etc/apt/keyrings/docker.asc
EOF
    apt-get update -qq
    apt-get install -y -qq docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin >/dev/null
    systemctl enable --now docker
fi

need_pkgs=""
command -v python3 >/dev/null 2>&1 || need_pkgs="$need_pkgs python3"
command -v ufw >/dev/null 2>&1 || need_pkgs="$need_pkgs ufw"
if [ -n "$need_pkgs" ]; then
    command -v apt-get >/dev/null 2>&1 || die "missing:$need_pkgs"
    export DEBIAN_FRONTEND=noninteractive
    apt-get update -qq
    # shellcheck disable=SC2086
    apt-get install -y -qq $need_pkgs >/dev/null
fi

# ---- 2. Put the repository at /opt/clockbot-demo ----
if [ -n "${CLOCKBOT_REPO_URL:-}" ]; then
    if [ ! -d "$DEST/.git" ]; then
        say "cloning repository into $DEST"
        rm -rf "$DEST"
        git clone "$CLOCKBOT_REPO_URL" "$DEST"
    else
        say "updating repository in $DEST"
        git -C "$DEST" fetch --all --prune
    fi
    if [ -n "$GIT_REF" ]; then
        git -C "$DEST" checkout --force "$GIT_REF"
    fi
elif [ -f "$REPO_SRC/docker-compose.yml" ] && [ -f "$REPO_SRC/tools/setup.py" ]; then
    dest_real="$DEST"
    if [ -d "$DEST" ]; then
        dest_real="$(cd "$DEST" && pwd)"
    fi
    if [ "$dest_real" != "$REPO_SRC" ]; then
        say "copying repository to $DEST"
        mkdir -p "$DEST"
        (cd "$REPO_SRC" && tar --exclude='.git' --exclude='.venv' --exclude='.pytest_cache' --exclude='__pycache__' --exclude='*.pyc' \
            --exclude='.env' --exclude='runs' --exclude='eval-results' -cf - .) \
            | tar --no-same-owner -xf - -C "$DEST"
    fi
    if [ -n "$GIT_REF" ] && [ -d "$DEST/.git" ]; then
        git -C "$DEST" checkout --force "$GIT_REF"
    fi
else
    die "not running inside a Clockbot checkout and CLOCKBOT_REPO_URL is unset"
fi

[ -f "$DEST/docker-compose.yml" ] && [ -f "$DEST/deploy/public-demo/compose.public.yml" ] \
    || die "$DEST is missing docker-compose.yml or deploy/public-demo/compose.public.yml"

# ---- 3. Write .env safely from KEY_FILE (key never in argv/ps or stdout) and run setup.py ----
say "configuring $DEST/.env (mode 0600)"
python3 - "$DEST/.env" "$KEY_FILE" "$DEMO_HOST" <<'PY'
import os
import sys
from pathlib import Path

env_path = Path(sys.argv[1])
key_path = Path(sys.argv[2])
demo_host = sys.argv[3]

key = key_path.read_text(encoding="utf-8").strip()
if not key or "\n" in key or "\r" in key:
    print("public-demo-install: key file must contain a single non-empty key line", file=sys.stderr)
    sys.exit(1)

updates = {
    "ANTHROPIC_API_KEY": key,
    "CLOCKBOT_MODE": "LIVE",
    "DEMO_HOST": demo_host,
}

lines = env_path.read_text(encoding="utf-8").splitlines() if env_path.exists() else []
out = []
seen = set()
for line in lines:
    if "=" in line and not line.lstrip().startswith("#"):
        k = line.partition("=")[0].strip()
        if k in updates:
            if k not in seen:
                out.append(f"{k}={updates[k]}")
                seen.add(k)
            continue
    out.append(line)
for k, v in updates.items():
    if k not in seen:
        out.append(f"{k}={v}")

tmp = env_path.with_name(".env.tmp")
fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
    f.write("\n".join(out) + "\n")
os.chmod(tmp, 0o600)
os.replace(tmp, env_path)
PY

python3 "$DEST/tools/setup.py" "$DEST/.env"
chmod 600 "$DEST/.env"

# ---- 4. Firewall: allow 22, 80, 443 only ----
say "configuring ufw firewall (22, 80, 443 only)"
ufw --force default deny incoming >/dev/null
ufw --force default allow outgoing >/dev/null
ufw allow 22/tcp >/dev/null
ufw allow 80/tcp >/dev/null
ufw allow 443/tcp >/dev/null
ufw --force enable >/dev/null

# ---- 5. Start stack with public-demo override ----
say "starting public demo stack"
(cd "$DEST" && docker compose -f docker-compose.yml -f deploy/public-demo/compose.public.yml up -d --build)

say "ready: https://${DEMO_HOST}/"
