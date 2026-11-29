#!/usr/bin/env bash
# Install Clockbot beside an app that runs as plain processes under systemd. Run as root, from anywhere:
#
#   sudo bash deploy/host/install.sh /path/to/clockbot.yaml
#
# What it does, in this order (it stops at the first thing that is wrong; nothing before step 5 changes the system
# beyond /opt/clockbot):
#   1  packages        python3 (3.12 or newer) with venv, sudo (visudo), nftables: installed with apt when missing
#   2  /opt/clockbot   a copy of clockbot/ and runbooks/ (app/), a venv with requirements.txt (venv/), serve.py (bin/)
#   3  the setup file  loaded with the real loader; a file that does not load stops the install here
#   4  sudoers         rendered by `python -m clockbot.drivers.sudoers`, shape-checked, `visudo -cf` checked: a failure stops
#                      the install before any user, key or unit is made
#   5  users           clockbot-ops, clockbot-agent, clockbot-egress, clockbot-dash: system users, no shell, no password
#   6  /etc/clockbot   ops.env (0600 ops user), agent.env (0600 agent user), ports.env, firewall.nft, clockbot.yaml (0640
#                      root:clockbot-ops), the sudoers file, the units; then start
#   7  checks          the files' modes, the agent's file, `sudo -n -l` as the agent, the ops API's /health
#
# Running it again changes nothing that is already right: keys, ports and the owner's own lines in ops.env are kept, a file
# whose content is unchanged is not rewritten, and a service is restarted only when something it reads changed.
# Variables: CLOCKBOT_PYTHON (default python3), CLOCKBOT_OPS_PORT / _AGENT_PORT / _EGRESS_PORT / _DASHBOARD_PORT
# (defaults 7000 7100 3128 8080; kept from the last run when not given).
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/../.." && pwd)"
# shellcheck source=lib.sh
. "$HERE/lib.sh"

OPT=/opt/clockbot
ETC=/etc/clockbot
UNIT_DIR=/etc/systemd/system
SUDOERS_FILE=/etc/sudoers.d/clockbot-ops
SUDOERS_NEW=/etc/sudoers.d/.clockbot-ops.new     # a name sudo ignores (it has a dot) until the check has passed
SETUP_DST=$ETC/clockbot.yaml
PY=${CLOCKBOT_PYTHON:-python3}
VENV_PY=$OPT/venv/bin/python

say() { echo "install: $*"; }
die() { echo "install: $*" >&2; exit 1; }

[ "$(id -u)" -eq 0 ] || die "run as root: sudo bash deploy/host/install.sh <setup file>"
[ "$#" -eq 1 ] || die "usage: sudo bash deploy/host/install.sh <path to your setup file (clockbot.yaml)>"
SETUP_SRC="$(cd "$(dirname "$1")" 2>/dev/null && pwd)/$(basename "$1")"
[ -f "$SETUP_SRC" ] || die "$1 is not a file (write one with: python tools/setup.py init)"
[ -d /run/systemd/system ] || die "this host is not running systemd (no /run/systemd/system)"
for need in cp tar sha256sum useradd stat; do
    command -v "$need" >/dev/null 2>&1 || die "$need is missing"
done
[ -f "$REPO/clockbot/__init__.py" ] && [ -f "$REPO/requirements.txt" ] || die "$REPO is not a Clockbot checkout"

# ---- 1 packages ------------------------------------------------------------------------------------------------------------
need_pkgs=""
command -v visudo >/dev/null 2>&1 || need_pkgs="$need_pkgs sudo"
[ -x /usr/sbin/nft ] || need_pkgs="$need_pkgs nftables"
command -v "$PY" >/dev/null 2>&1 || need_pkgs="$need_pkgs python3"
if command -v "$PY" >/dev/null 2>&1 && ! "$PY" -c 'import ensurepip, venv' >/dev/null 2>&1; then
    need_pkgs="$need_pkgs python3-venv"
fi
if [ -n "$need_pkgs" ]; then
    command -v apt-get >/dev/null 2>&1 || die "missing:$need_pkgs (install them, then run this again)"
    say "installing with apt:$need_pkgs"
    export DEBIAN_FRONTEND=noninteractive
    apt-get update -qq
    # shellcheck disable=SC2086
    apt-get install -y -qq $need_pkgs >/dev/null
fi
"$PY" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 12) else 1)' \
    || die "$PY is older than Python 3.12: install 3.12 and set CLOCKBOT_PYTHON to it"
[ -x /usr/bin/systemctl ] || die "/usr/bin/systemctl is missing (the sudoers line and the driver name that path)"

# ---- 2 /opt/clockbot ---------------------------------------------------------------------------------------------------------
tree_hash() {   # tree_hash DIR: a hash of the names and contents of the files under DIR (not modes, not bytecode)
    (cd "$1" && find . -type f -not -name '*.pyc' -print0 | LC_ALL=C sort -z | xargs -0 sha256sum | sha256sum | cut -d' ' -f1)
}
stage="$(mktemp -d /tmp/clockbot-install.XXXXXX)"
trap 'rm -rf "$stage" "$SUDOERS_NEW"' EXIT
mkdir -p "$stage/app"
(cd "$REPO" && tar --exclude='__pycache__' --exclude='*.pyc' -cf - clockbot runbooks requirements.txt) | tar --no-same-owner -xf - -C "$stage/app"
mkdir -p "$stage/app/deploy/host"
cp "$HERE/README.md" "$stage/app/deploy/host/README.md" 2>/dev/null || true
install -d -m 0755 -o root -g root "$OPT" "$OPT/bin"
if [ ! -d "$OPT/app" ] || [ "$(tree_hash "$stage/app")" != "$(tree_hash "$OPT/app")" ]; then
    say "copying Clockbot to $OPT/app"
    rm -rf "$OPT/app.old"
    [ ! -d "$OPT/app" ] || mv "$OPT/app" "$OPT/app.old"
    mv "$stage/app" "$OPT/app"
    chown -R root:root "$OPT/app"
    chmod -R u=rwX,go=rX "$OPT/app"
    rm -rf "$OPT/app.old"
    CB_CHANGED=1
fi
cb_put "$HERE/serve.py" "$OPT/bin/serve.py" 644 root root

if [ ! -x "$VENV_PY" ] || ! "$VENV_PY" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 12) else 1)' 2>/dev/null; then
    say "making the venv in $OPT/venv"
    rm -rf "$OPT/venv"
    "$PY" -m venv "$OPT/venv"
    rm -f "$OPT/venv/.requirements.sha256"
fi
want_req="$(sha256sum "$OPT/app/requirements.txt" | cut -d' ' -f1)"
if [ "$(cat "$OPT/venv/.requirements.sha256" 2>/dev/null)" != "$want_req" ]; then
    say "installing requirements.txt into the venv (needs the network this once)"
    PIP_DISABLE_PIP_VERSION_CHECK=1 PIP_NO_CACHE_DIR=1 "$OPT/venv/bin/pip" install --quiet -r "$OPT/app/requirements.txt"
    echo "$want_req" > "$OPT/venv/.requirements.sha256"
    CB_CHANGED=1
fi
chmod -R go+rX "$OPT/venv"

run_clockbot() {   # python module of the installed copy, as root, writing no bytecode
    PYTHONPATH="$OPT/app" PYTHONDONTWRITEBYTECODE=1 "$VENV_PY" "$@"
}

# ---- 3 the setup file -------------------------------------------------------------------------------------------------------
say "loading $SETUP_SRC with the real loader"
if ! out="$(run_clockbot -m clockbot.profile "$SETUP_SRC" 2>&1)"; then
    echo "$out" >&2
    die "the setup file does not load (reasons above); fix it (python tools/setup.py check <file>) and run this again. Nothing was installed except $OPT."
fi

# ---- 4 sudoers: render, gate, check; nothing else has changed yet --------------------------------------------------------------
install -d -m 0750 -o root -g root /etc/sudoers.d 2>/dev/null || true
run_clockbot -m clockbot.drivers.sudoers "$SETUP_SRC" --user "$CB_OPS_USER" --systemctl /usr/bin/systemctl > "$SUDOERS_NEW" \
    || die "the sudoers lines could not be rendered from $SETUP_SRC (reasons above)"
chown root:root "$SUDOERS_NEW"
chmod 0440 "$SUDOERS_NEW"
cb_sudoers_check "$SUDOERS_NEW" "$CB_OPS_USER" || die "the sudoers file failed its check; not installed, nothing else changed"

# ---- 5 users ------------------------------------------------------------------------------------------------------------------
for u in "$CB_OPS_USER" "$CB_AGENT_USER" "$CB_EGRESS_USER" "$CB_DASH_USER"; do
    if id -u "$u" >/dev/null 2>&1; then
        case "$(getent passwd "$u" | cut -d: -f5)" in
            "$CB_USER_COMMENT"*) ;;
            *) die "user $u exists and install.sh did not make it; remove or rename it, then run this again" ;;
        esac
    else
        say "making user $u"
        useradd --system --no-create-home --user-group --shell /usr/sbin/nologin --comment "$CB_USER_COMMENT" "$u"
        CB_CHANGED=1
    fi
    passwd -l "$u" >/dev/null 2>&1 || true
done

# ---- 6 /etc/clockbot, sudoers, units, start ------------------------------------------------------------------------------------
install -d -m 0755 -o root -g root "$ETC"
cb_write_ports_env "$ETC/ports.env"
OPS_PORT="$(cb_getval "$ETC/ports.env" CLOCKBOT_OPS_PORT)"
AGENT_PORT="$(cb_getval "$ETC/ports.env" CLOCKBOT_AGENT_PORT)"
EGRESS_PORT="$(cb_getval "$ETC/ports.env" CLOCKBOT_EGRESS_PORT)"
DASH_PORT="$(cb_getval "$ETC/ports.env" CLOCKBOT_DASHBOARD_PORT)"
# a port taken by something that is not our own running unit stops the install, naming the variable that moves it
for spec in "opsapi:$OPS_PORT:CLOCKBOT_OPS_PORT" "agent:$AGENT_PORT:CLOCKBOT_AGENT_PORT"             "egress:$EGRESS_PORT:CLOCKBOT_EGRESS_PORT" "dashboard:$DASH_PORT:CLOCKBOT_DASHBOARD_PORT"; do
    IFS=: read -r svc port var <<< "$spec"
    if ss -ltnH "sport = :$port" 2>/dev/null | grep -q . && ! systemctl is-active --quiet "clockbot-$svc.service"; then
        die "port $port ($svc) is already in use by something else; run this again with $var=<a free port>"
    fi
done

cb_write_ops_env "$ETC/ops.env"
cb_write_agent_env "$ETC/agent.env" "$ETC/ops.env" "http://127.0.0.1:$EGRESS_PORT"
cb_put "$SETUP_SRC" "$SETUP_DST" 640 root "$CB_OPS_USER"
cb_render_firewall "$HERE/firewall.nft.in" "$stage/firewall.nft" "$OPS_PORT" "$EGRESS_PORT"
cb_put "$stage/firewall.nft" "$ETC/firewall.nft" 644 root root

# the sudoers file: the checked file is the one that is moved
if [ ! -f "$SUDOERS_FILE" ] || ! cmp -s "$SUDOERS_NEW" "$SUDOERS_FILE"; then
    say "installing $SUDOERS_FILE"
    mv "$SUDOERS_NEW" "$SUDOERS_FILE"
    CB_CHANGED=1
fi
rm -f "$SUDOERS_NEW"

for u in $CB_UNITS; do
    cb_put "$HERE/$u" "$UNIT_DIR/$u" 644 root root
done
systemctl daemon-reload
systemctl enable $CB_UNITS >/dev/null 2>&1
if [ "$CB_CHANGED" = 1 ]; then
    say "starting (restarting what changed)"
    systemctl restart clockbot-firewall.service clockbot-egress.service clockbot-opsapi.service \
        clockbot-agent.service clockbot-dashboard.service
else
    systemctl start $CB_UNITS      # a no-op for what already runs
fi

# ---- 7 checks ----------------------------------------------------------------------------------------------------------------------
fails=0
bad() { echo "install: CHECK FAILED: $*" >&2; fails=$((fails + 1)); }
for spec in "$ETC/ops.env 600 $CB_OPS_USER $CB_OPS_USER" "$ETC/agent.env 600 $CB_AGENT_USER $CB_AGENT_USER" \
            "$SETUP_DST 640 root $CB_OPS_USER" "$SUDOERS_FILE 440 root root"; do
    # shellcheck disable=SC2086
    out="$(cb_mode_problems $spec)" || bad "$out"
done
out="$(cb_agent_env_problems "$ETC/agent.env" "$ETC/ops.env")" || bad "$out"
if listing="$(runuser -u "$CB_AGENT_USER" -- sudo -n -l 2>&1 </dev/null)" && echo "$listing" | grep -Eqi 'may run the following|NOPASSWD|\(root\)|\(ALL'; then
    bad "sudo -n -l as $CB_AGENT_USER lists a command"
fi
waits_for_health() {   # waits_for_health PORT: GET /health answers 200 within 60 s
    local i
    for i in $(seq 1 120); do
        if "$VENV_PY" -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:$1/health', timeout=2).status == 200 else 1)" 2>/dev/null; then
            return 0
        fi
        sleep 0.5
    done
    return 1
}
waits_for_health "$OPS_PORT" || bad "the ops API does not answer on 127.0.0.1:$OPS_PORT (journalctl -u clockbot-opsapi -n 30)"
waits_for_health "$AGENT_PORT" || bad "the agent does not answer on 127.0.0.1:$AGENT_PORT (journalctl -u clockbot-agent -n 30)"
waits_for_health "$DASH_PORT" || bad "the dashboard does not answer on 127.0.0.1:$DASH_PORT (journalctl -u clockbot-dashboard -n 30)"
for u in $CB_UNITS; do
    systemctl is-active --quiet "$u" || bad "$u is not active (journalctl -u ${u%.service} -n 30)"
done
[ "$fails" -eq 0 ] || die "$fails check(s) failed"
say "done. ops API http://127.0.0.1:$OPS_PORT, dashboard http://127.0.0.1:$DASH_PORT (this machine only)."
