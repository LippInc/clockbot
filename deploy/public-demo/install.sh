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
while [ "${#DEST}" -gt 1 ] && [ "${DEST%/}" != "$DEST" ]; do
    DEST="${DEST%/}"
done
case "$DEST" in
    /*) ;;
    *) die "CLOCKBOT_DEMO_DIR must be an absolute path, got: $DEST" ;;
esac
case "$DEST" in
    */../*|*/..|../*|*/.|*/./*) die "CLOCKBOT_DEMO_DIR cannot contain . or .. segments: $DEST" ;;
esac
case "$DEST" in
    /|/bin|/bin/*|/boot|/boot/*|/dev|/dev/*|/etc|/etc/*|/home|/lib|/lib/*|/lib32|/lib32/*|/lib64|/lib64/*|/libx32|/libx32/*|/media|/mnt|/opt|/proc|/proc/*|/root|/run|/run/*|/sbin|/sbin/*|/srv|/sys|/sys/*|/tmp|/usr|/usr/bin|/usr/bin/*|/usr/lib|/usr/lib/*|/usr/local|/usr/sbin|/usr/sbin/*|/var|/var/lib|/var/log)
        die "CLOCKBOT_DEMO_DIR cannot be / or a system directory: $DEST" ;;
esac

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
        if [ -e "$DEST" ]; then
            [ -d "$DEST" ] || die "$DEST exists and is not a directory"
            if [ -n "$(ls -A "$DEST" 2>/dev/null)" ]; then
                die "$DEST already exists and is not empty (no .git); move or empty it first"
            fi
        fi
        say "cloning repository into $DEST"
        git clone "$CLOCKBOT_REPO_URL" "$DEST"
    else
        say "updating repository in $DEST"
        git -C "$DEST" fetch --all --prune
    fi
    if [ -n "$GIT_REF" ]; then
        if git -C "$DEST" show-ref --verify --quiet "refs/remotes/origin/$GIT_REF"; then
            git -C "$DEST" checkout --force -B "$GIT_REF" "origin/$GIT_REF"
        else
            git -C "$DEST" checkout --force "$GIT_REF"
        fi
    else
        cur_branch="$(git -C "$DEST" symbolic-ref --short HEAD 2>/dev/null || true)"
        if [ -n "$cur_branch" ] && git -C "$DEST" show-ref --verify --quiet "refs/remotes/origin/$cur_branch"; then
            git -C "$DEST" merge --ff-only "origin/$cur_branch"
        fi
    fi
elif [ -f "$REPO_SRC/docker-compose.yml" ] && [ -f "$REPO_SRC/tools/setup.py" ]; then
    [ -z "$GIT_REF" ] || die "git-ref ($GIT_REF) is not supported in copy mode; set CLOCKBOT_REPO_URL to use a git ref"
    dest_real="$DEST"
    if [ -d "$DEST" ]; then
        dest_real="$(cd "$DEST" && pwd)"
    fi
    if [ "$dest_real" != "$REPO_SRC" ]; then
        git -C "$REPO_SRC" rev-parse --is-inside-work-tree >/dev/null 2>&1 \
            || die "copy mode requires a git checkout at $REPO_SRC (or set CLOCKBOT_REPO_URL)"
        say "copying tracked repository files to $DEST"
        mkdir -p "$DEST"
        git -C "$REPO_SRC" archive --format=tar HEAD | tar --no-same-owner -xf - -C "$DEST"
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
# A key file copied from a shell profile or a .env holds "export ANTHROPIC_API_KEY=..." or
# "ANTHROPIC_API_KEY=...", maybe quoted: take the key out of it, so .env never gets the name twice.
if key.startswith("export "):
    key = key[len("export "):].lstrip()
if key.startswith("ANTHROPIC_API_KEY="):
    key = key[len("ANTHROPIC_API_KEY="):].strip()
if len(key) >= 2 and key[0] == key[-1] and key[0] in "\"'":
    key = key[1:-1].strip()
if not key or any(c.isspace() for c in key) or any(c in key for c in "=\"'"):
    print("public-demo-install: key file must contain one API key (sk-ant-...) or one ANTHROPIC_API_KEY=... line",
          file=sys.stderr)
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
