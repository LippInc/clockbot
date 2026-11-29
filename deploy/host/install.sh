#!/usr/bin/env bash
# Install Clockbot beside an app that runs as plain processes under systemd. Run as root, from anywhere:
#
#   sudo bash deploy/host/install.sh /path/to/clockbot.yaml
#
# What it does, in this order. It stops at the first thing that is wrong.
#   0  checks          nothing is changed until all of these pass: Clockbot's folder and your setup file are not inside
#                      /opt/clockbot or /etc/clockbot (uninstall deletes what install made there); neither folder exists
#                      without install.sh's marker (it never adopts a folder that is not its own); none of the four
#                      user names is taken by something else; none of the five ports is in use by something else (the ops port
#                      also needs net.ipv4.ip_unprivileged_port_start above it)
#   1  packages        python3 (3.12 or newer) with venv, sudo (visudo), nftables: installed with apt when missing
#   2  /opt/clockbot   stages clockbot/, builds the NEW packages (a venv from the new requirements.txt, in
#                      /opt/clockbot/venv.new; the old venv is reused only when its requirements stamp matches), and checks
#                      the setup file with the new code and the new packages. A file that does not load stops the install
#                      here: the running install is not touched. Then, on an upgrade, it keeps everything the old install
#                      runs on (app.old, venv.old, bin.old and etc.old: the old setup file, ports.env, agent.env,
#                      firewall.nft, ops-egress.allow, sudoers file and units) and moves the new code in by renames
#   3  (the setup file is checked in step 2, with the new packages)
#   4  sudoers         rendered by `python -m clockbot.drivers.sudoers`, shape-checked, `visudo -cf` checked, all on a file
#                      sudo ignores; a failure stops the install before any user, key or unit is made
#   5  users           clockbot-ops, clockbot-agent, clockbot-egress, clockbot-dash: system users, no shell, no password;
#                      clockbot-ops (only) joins the group systemd-journal when the host has it, to read the journal for `logs: systemd`
#   6  /etc/clockbot   ops.env and agent.env (root:root 0600), ports.env, firewall.nft, clockbot.yaml (0640 root:clockbot-ops),
#                      ops-egress.allow (the ops egress proxy's list, rendered from the setup file and the page URL in ops.env;
#                      a list that does not render stops the install here, naming the setting), the sudoers file, the units;
#                      then start
#   7  checks          the files' modes, the agent's file, `sudo -n -l` as the agent, each service's /health. On an upgrade
#                      the kept old copy is removed when they pass. On ANY failure after step 2 began (a refused file, a unit
#                      that does not start, step 7, a signal) all of it is put back, the services are restarted, step 7's
#                      checks run again, and the last lines say "rolled back and healthy" or "rolled back but NOT healthy"
# Before step 4 the only things changed on the system are apt packages (step 1), /opt/clockbot/venv.new (removed again when the
# install stops) and, after the setup check passes, the rest of /opt/clockbot (step 2).
#
# Running it again changes nothing that is already right: keys, ports and the owner's own lines in ops.env are kept, a file
# whose content is unchanged is not rewritten, and a service is restarted only when something it reads changed.
# Variables: CLOCKBOT_PYTHON (default python3), CLOCKBOT_OPS_PORT / _AGENT_PORT / _EGRESS_PORT / _OPS_EGRESS_PORT /
# _DASHBOARD_PORT (defaults 470 7100 3128 3129 8080; kept from the last run when not given; the ops port must be below 600).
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
SYSTEMD_RUN=/run/systemd/system
SYSTEMCTL_BIN=/usr/bin/systemctl
NFT_BIN=/usr/sbin/nft
HEALTH_TRIES=120
# The tests run this script on a fake host. Only under their own switch (CB_TEST_HOOKS=1, see lib.sh) may a variable move a path.
if cb_test_hooks; then
    OPT=${CB_OPT:-$OPT}
    ETC=${CB_ETC:-$ETC}
    UNIT_DIR=${CB_UNIT_DIR:-$UNIT_DIR}
    SUDOERS_FILE=${CB_SUDOERS_FILE:-$SUDOERS_FILE}
    SUDOERS_NEW=${CB_SUDOERS_NEW:-$SUDOERS_NEW}
    SYSTEMD_RUN=${CB_SYSTEMD_RUN:-$SYSTEMD_RUN}
    SYSTEMCTL_BIN=${CB_SYSTEMCTL_BIN:-$SYSTEMCTL_BIN}
    NFT_BIN=${CB_NFT_BIN:-$NFT_BIN}
    HEALTH_TRIES=${CB_HEALTH_TRIES:-$HEALTH_TRIES}
fi
SETUP_DST=$ETC/clockbot.yaml
SUDOERS_DIR="$(dirname "$SUDOERS_FILE")"
PY=${CLOCKBOT_PYTHON:-python3}
VENV_PY=$OPT/venv/bin/python
CB_APP_RESTARTED=0      # set just before the first restart: from then on a rollback restarts every unit too
CB_KEPT=0               # 1 once the old install is kept (an upgrade): a failure after a change puts it all back
KEPT_FRESH=0            # 1 when this run made the kept copies (not an earlier run that was killed)
CB_STEP="0 checks"      # the step a failure happened in, for the rollback line
OPT_STAGING=0           # 1 once this run may have made $OPT/venv.new or $OPT/stage
OPT_MADE_HERE=0         # 1 when $OPT did not exist before this run
OPS_PORT="" AGENT_PORT="" EGRESS_PORT="" DASH_PORT=""
fails=0
fail_reasons=""

say() { echo "install: $*"; }
die() { echo "install: $*" >&2; exit 1; }

[ "$(id -u)" -eq 0 ] || die "run as root: sudo bash deploy/host/install.sh <setup file>"
[ "$#" -eq 1 ] || die "usage: sudo bash deploy/host/install.sh <path to your setup file (clockbot.yaml)>"
RERUN="bash deploy/host/install.sh $(printf %q "$1")"     # shown by a port refusal, so the owner can paste it
SETUP_SRC="$(cd "$(dirname "$1")" 2>/dev/null && pwd)/$(basename "$1")"
[ -f "$SETUP_SRC" ] || die "$1 is not a file (write one by hand: see deploy/host/README.md step 1)"
[ -d "$SYSTEMD_RUN" ] || die "this host is not running systemd (no /run/systemd/system)"
for need in cp tar sha256sum useradd usermod getent stat ss realpath runuser mktemp; do
    command -v "$need" >/dev/null 2>&1 || die "$need is missing"
done
[ -f "$REPO/clockbot/__init__.py" ] && [ -f "$REPO/requirements.txt" ] || die "$REPO is not a Clockbot checkout"

# ---- 0 checks (nothing is changed yet) ---------------------------------------------------------------------------------------------
for home in "$OPT" "$ETC"; do
    if cb_is_inside "$REPO" "$home"; then
        die "$REPO is inside $home, which uninstall.sh empties. Clone Clockbot somewhere else (for example /srv/clockbot)."
    fi
    if cb_is_inside "$SETUP_SRC" "$home"; then
        die "$SETUP_SRC is inside $home, which uninstall.sh empties. Keep your setup file outside /opt/clockbot and /etc/clockbot."
    fi
done
out="$(cb_check_made_dir "$ETC")" || die "$out"
out="$(cb_check_made_dir "$OPT")" || die "$out"
out="$(cb_user_problems)" || die "$out"
stage="$(mktemp -d /tmp/clockbot-install.XXXXXX)"

bad() {
    echo "install: CHECK FAILED: $*" >&2
    fails=$((fails + 1))
    if [ -z "$fail_reasons" ]; then fail_reasons="$*"; else fail_reasons="$fail_reasons; $*"; fi
}
waits_for_health() {   # waits_for_health PORT: GET /health answers 200 within 60 s
    local i
    for i in $(seq 1 "$HEALTH_TRIES"); do
        if "$VENV_PY" -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:$1/health', timeout=2).status == 200 else 1)" 2>/dev/null; then
            return 0
        fi
        sleep 0.5
    done
    return 1
}
run_checks() {   # step 7's checks, on whatever is installed now; sets fails and fail_reasons
    local spec out listing u
    fails=0
    fail_reasons=""
    for spec in "$ETC/ops.env 600 root root" "$ETC/agent.env 600 root root" \
                "$SETUP_DST 640 root $CB_OPS_USER" "$SUDOERS_FILE 440 root root"; do
        # shellcheck disable=SC2086
        out="$(cb_mode_problems $spec)" || bad "$out"
    done
    out="$(cb_agent_env_problems "$ETC/agent.env" "$ETC/ops.env")" || bad "$out"
    if listing="$(runuser -u "$CB_AGENT_USER" -- sudo -n -l 2>&1 </dev/null)" && echo "$listing" | grep -Eqi 'may run the following|NOPASSWD|\(root\)|\(ALL'; then
        bad "sudo -n -l as $CB_AGENT_USER lists a command"
    fi
    waits_for_health "$OPS_PORT" || bad "the ops API does not answer on 127.0.0.1:$OPS_PORT (journalctl -u clockbot-opsapi -n 30)"
    waits_for_health "$AGENT_PORT" || bad "the agent does not answer on 127.0.0.1:$AGENT_PORT (journalctl -u clockbot-agent -n 30)"
    waits_for_health "$DASH_PORT" || bad "the dashboard does not answer on 127.0.0.1:$DASH_PORT (journalctl -u clockbot-dashboard -n 30)"
    for u in $CB_SERVICES $CB_TIMER; do
        systemctl is-active --quiet "$u" || bad "$u is not active (journalctl -u ${u%.*} -n 30)"
    done
    return 0
}

rollback_upgrade() {   # put back everything the old install ran on, restart it, check it, and say which it is
    local n u k="$OPT/etc.old" failed_at="$CB_STEP" port
    echo "install: the upgrade failed in step $failed_at; putting the old install back" >&2
    for n in app venv bin; do cb_swap_back "$OPT" "$n" || true; done
    if [ -d "$k" ]; then
        for u in $CB_UNITS; do
            # a unit the new version added: the old install has none, so stop and forget it before its file goes
            if [ -e "$k/$u.absent" ]; then systemctl disable --now "$u" >/dev/null 2>&1 || true; fi
            cb_restore_file "$UNIT_DIR/$u" "$k" "$u" || true
        done
        cb_restore_file "$SETUP_DST" "$k" clockbot.yaml || true
        cb_restore_file "$ETC/ports.env" "$k" ports.env || true
        cb_restore_file "$ETC/agent.env" "$k" agent.env || true
        cb_restore_file "$ETC/firewall.nft" "$k" firewall.nft || true
        cb_restore_file "$ETC/ops-egress.allow" "$k" ops-egress.allow || true
        cb_restore_file "$SUDOERS_FILE" "$k" sudoers || true
        rm -rf -- "$k"
    fi
    systemctl daemon-reload || true
    if [ "$CB_APP_RESTARTED" = 1 ]; then
        for u in $CB_SERVICES $CB_TIMER; do systemctl restart "$u" || true; done
    fi
    for port in OPS:470 AGENT:7100 EGRESS:3128 DASHBOARD:8080; do      # the old ports.env is back: check on its ports
        n="$(cb_getval "$ETC/ports.env" "CLOCKBOT_${port%%:*}_PORT" 2>/dev/null || true)"
        case "${port%%:*}" in
            OPS) OPS_PORT=${n:-${port##*:}} ;;
            AGENT) AGENT_PORT=${n:-${port##*:}} ;;
            EGRESS) EGRESS_PORT=${n:-${port##*:}} ;;
            DASHBOARD) DASH_PORT=${n:-${port##*:}} ;;
        esac
    done
    run_checks || true
    if [ "$fails" -eq 0 ]; then
        echo "install: rolled back and healthy: the old code, packages, setup file, units and sudoers file are back and every check passes (the upgrade failed in step $failed_at)" >&2
    else
        echo "install: rolled back but NOT healthy: $fail_reasons (the upgrade failed in step $failed_at)" >&2
    fi
}

cleanup() {
    local rc=$?
    set +e
    trap '' INT TERM HUP
    if command -v pkill >/dev/null 2>&1; then pkill -TERM -P $$ 2>/dev/null; fi      # a pip still running must not write on
    if [ "$rc" -ne 0 ] && [ "$CB_KEPT" = 1 ] && [ "$CB_CHANGED" = 1 ]; then
        rollback_upgrade
    elif [ "$rc" -ne 0 ] && [ "$KEPT_FRESH" = 1 ] && [ "$CB_CHANGED" = 0 ]; then
        rm -rf -- "${OPT:?}/app.old" "${OPT:?}/venv.old" "${OPT:?}/bin.old" "${OPT:?}/etc.old"      # kept, but nothing was changed
    fi
    if [ "$OPT_STAGING" = 1 ]; then rm -rf -- "${OPT:?}/venv.new" "${OPT:?}/stage"; fi
    if [ "$OPT_MADE_HERE" = 1 ] && [ -d "$OPT" ] && [ -z "$(ls -A "$OPT" 2>/dev/null | grep -vxF "$CB_MARKER")" ]; then
        rm -f -- "$OPT/$CB_MARKER"
        rmdir -- "$OPT"
    fi
    rm -rf -- "$stage" "$SUDOERS_NEW"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
trap 'exit 129' HUP

# the ports as they will be, worked out on a copy, and checked before anything is made
if [ -f "$ETC/ports.env" ]; then cp "$ETC/ports.env" "$stage/ports.env"; fi
saved_changed=$CB_CHANGED
cb_write_ports_env "$stage/ports.env" || die "the ports are not usable (above)"
CB_CHANGED=$saved_changed
OPS_PORT="$(cb_getval "$stage/ports.env" CLOCKBOT_OPS_PORT)"
AGENT_PORT="$(cb_getval "$stage/ports.env" CLOCKBOT_AGENT_PORT)"
EGRESS_PORT="$(cb_getval "$stage/ports.env" CLOCKBOT_EGRESS_PORT)"
OPS_EGRESS_PORT="$(cb_getval "$stage/ports.env" CLOCKBOT_OPS_EGRESS_PORT)"
DASH_PORT="$(cb_getval "$stage/ports.env" CLOCKBOT_DASHBOARD_PORT)"
out="$(cb_unprivileged_port_problem "$OPS_PORT")" || die "$out"
for spec in "opsapi:$OPS_PORT:CLOCKBOT_OPS_PORT" "agent:$AGENT_PORT:CLOCKBOT_AGENT_PORT"             "egress:$EGRESS_PORT:CLOCKBOT_EGRESS_PORT" "opsegress:$OPS_EGRESS_PORT:CLOCKBOT_OPS_EGRESS_PORT" "dashboard:$DASH_PORT:CLOCKBOT_DASHBOARD_PORT"; do
    IFS=: read -r svc port var <<< "$spec"
    out="$(cb_port_problem "$port" "$svc" "$var" "$RERUN")" || die "$out"
done

# ---- 1 packages ------------------------------------------------------------------------------------------------------------------
CB_STEP="1 packages"
need_pkgs=""
command -v visudo >/dev/null 2>&1 || need_pkgs="$need_pkgs sudo"
[ -x "$NFT_BIN" ] || need_pkgs="$need_pkgs nftables"
if ! command -v "$PY" >/dev/null 2>&1; then
    need_pkgs="$need_pkgs python3 python3-venv"
elif ! "$PY" -c 'import ensurepip, venv' >/dev/null 2>&1; then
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
[ -x "$SYSTEMCTL_BIN" ] || die "/usr/bin/systemctl is missing (the sudoers line and the driver name that path)"

# ---- 2 stage the new code and packages, check the setup file with them, keep the old install, move the new one in --------------------
CB_STEP="2 /opt/clockbot (staging and the setup file check)"
tree_hash() {   # tree_hash DIR: a hash of the names and contents of the files under DIR (not modes, not bytecode)
    (cd "$1" && find . -type f -not -name '*.pyc' -print0 | LC_ALL=C sort -z | xargs -0 sha256sum | sha256sum | cut -d' ' -f1)
}
mkdir -p "$stage/app"
(cd "$REPO" && tar --exclude='__pycache__' --exclude='*.pyc' -cf - clockbot requirements.txt) | tar --no-same-owner -xf - -C "$stage/app"
mkdir -p "$stage/app/deploy/host"
cp "$HERE/README.md" "$stage/app/deploy/host/README.md" 2>/dev/null || true

[ -e "$OPT" ] || OPT_MADE_HERE=1
install -d -m 0755 -o root -g root "$OPT"
cb_write_marker "$OPT" $CB_OPT_NAMES
OPT_STAGING=1
cb_recover_old "$OPT"
rm -rf -- "${OPT:?}/venv.new" "${OPT:?}/stage"          # what an earlier run that was killed left behind

# The packages the new code runs on: the old venv when its stamp is the new requirements.txt, else a new venv built from it.
# The setup file is checked with THEM (never with the system python), so a package the new code needs is there, and one the
# host's python happens to have does not count.
want_req="$(sha256sum "$stage/app/requirements.txt" | cut -d' ' -f1)"
new_venv=0
if [ -x "$VENV_PY" ] && "$VENV_PY" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 12) else 1)' 2>/dev/null \
   && [ "$(cat "$OPT/venv/.requirements.sha256" 2>/dev/null)" = "$want_req" ]; then
    check_py="$VENV_PY"
else
    say "building the new venv in $OPT/venv.new (installing requirements.txt needs the network this once)"
    "$PY" -m venv "$OPT/venv.new" || die "could not make a venv in $OPT/venv.new (is python3-venv installed?)"
    # in the background and waited for, so a signal (ssh dropped, kill) is handled at once instead of after pip has finished
    PIP_DISABLE_PIP_VERSION_CHECK=1 PIP_NO_CACHE_DIR=1 "$OPT/venv.new/bin/python" -m pip install --quiet -r "$stage/app/requirements.txt" &
    wait $! \
        || die "pip could not install requirements.txt into $OPT/venv.new (reasons above; it needs the network). Nothing in $OPT/app, $OPT/venv or $OPT/bin was changed."
    echo "$want_req" > "$OPT/venv.new/.requirements.sha256"
    chmod -R go+rX "$OPT/venv.new"
    new_venv=1
    check_py="$OPT/venv.new/bin/python"
fi
say "loading $SETUP_SRC with the new loader"
if ! out="$(cd "$stage/app" && PYTHONPATH="$stage/app" PYTHONDONTWRITEBYTECODE=1 "$check_py" -m clockbot.profile "$SETUP_SRC" 2>&1)"; then
    echo "$out" >&2
    gone=""
    if [ "$new_venv" = 1 ]; then gone=" The venv built for this check ($OPT/venv.new) was removed."; fi
    die "the setup file $SETUP_SRC does not load with the new code (reasons above); fix it and run this again. Nothing in $OPT/app, $OPT/venv, $OPT/bin or $ETC was changed.$gone"
fi

CB_STEP="2 /opt/clockbot (moving the new code in)"
UPGRADE=0
[ -d "$OPT/app" ] && UPGRADE=1
# the new tree is built where it will live (same filesystem), with its final owner and modes, so moving it in is a rename
ostage="$OPT/stage"
mkdir -p "$ostage"
cp -a "$stage/app" "$ostage/app"
if ! cb_chown_off; then chown -R root:root "$ostage/app"; fi
chmod -R u=rwX,go=rX "$ostage/app"

if [ "$UPGRADE" = 1 ]; then
    # Keep everything the old install runs on. A copy left by a run that was killed is the older, proven one: it stays.
    if [ ! -e "$OPT/app.old" ] && [ ! -e "$OPT/venv.old" ] && [ ! -e "$OPT/bin.old" ] && [ ! -e "$OPT/etc.old" ]; then
        k="$ostage/etc.old"
        mkdir "$k"
        cb_keep_file "$SETUP_DST" "$k" clockbot.yaml
        cb_keep_file "$ETC/ports.env" "$k" ports.env
        cb_keep_file "$ETC/agent.env" "$k" agent.env
        cb_keep_file "$ETC/firewall.nft" "$k" firewall.nft
        cb_keep_file "$ETC/ops-egress.allow" "$k" ops-egress.allow     # step 6 renders it from the NEW setup file
        cb_keep_file "$SUDOERS_FILE" "$k" sudoers
        for u in $CB_UNITS; do cb_keep_file "$UNIT_DIR/$u" "$k" "$u"; done
        mv "$k" "$OPT/etc.old"
        KEPT_FRESH=1
    fi
    if [ ! -e "$OPT/bin.old" ] && [ -d "$OPT/bin" ]; then cp -a "$OPT/bin" "$OPT/bin.old"; fi
    CB_KEPT=1
fi

if [ ! -d "$OPT/app" ] || [ "$(tree_hash "$ostage/app")" != "$(tree_hash "$OPT/app")" ]; then
    say "copying Clockbot to $OPT/app"
    CB_CHANGED=1
    if [ -d "$OPT/app" ]; then
        if [ "$UPGRADE" = 1 ] && [ ! -e "$OPT/app.old" ]; then mv "$OPT/app" "$OPT/app.old"; else rm -rf -- "${OPT:?}/app"; fi
    fi
    mv "$ostage/app" "$OPT/app"
fi
if [ "$new_venv" = 1 ]; then
    say "moving the new venv in"
    CB_CHANGED=1
    if [ -d "$OPT/venv" ]; then
        if [ "$UPGRADE" = 1 ] && [ ! -e "$OPT/venv.old" ]; then mv "$OPT/venv" "$OPT/venv.old"; else rm -rf -- "${OPT:?}/venv"; fi
    fi
    mv "$OPT/venv.new" "$OPT/venv"
    # a venv names the folder it was built in: point its scripts (pip, activate) and pyvenv.cfg at the new name
    { grep -Ils -- 'venv\.new' "$OPT"/venv/bin/* "$OPT/venv/pyvenv.cfg" || true; } | while IFS= read -r f; do
        sed -i -e "s#$OPT/venv\.new#$OPT/venv#g" -e 's#(venv\.new) #(venv) #g' "$f"
    done
fi
chmod -R go+rX "$OPT/venv"
install -d -m 0755 -o root -g root "$OPT/bin"
cb_put "$HERE/serve.py" "$OPT/bin/serve.py" 644 root root
cb_put "$HERE/firewall-watch.sh" "$OPT/bin/firewall-watch.sh" 755 root root

run_clockbot() {   # python module of the installed copy, as root, writing no bytecode
    PYTHONPATH="$OPT/app" PYTHONDONTWRITEBYTECODE=1 "$VENV_PY" "$@"
}

# ---- 4 sudoers: render, gate, check; no user, key or unit exists yet -----------------------------------------------------------------
CB_STEP="4 sudoers"
[ -d "$SUDOERS_DIR" ] || install -d -m 0750 -o root -g root "$SUDOERS_DIR"
run_clockbot -m clockbot.drivers.sudoers "$SETUP_SRC" --user "$CB_OPS_USER" --systemctl "$SYSTEMCTL_BIN" > "$SUDOERS_NEW" \
    || die "the sudoers lines could not be rendered from $SETUP_SRC (reasons above)"
cb_chown "$SUDOERS_NEW" root root
chmod 0440 "$SUDOERS_NEW"
cb_sudoers_check "$SUDOERS_NEW" "$CB_OPS_USER" || die "the sudoers file failed its check; not installed, nothing else changed"

# ---- 5 users -----------------------------------------------------------------------------------------------------------------------------
CB_STEP="5 users"
for u in "$CB_OPS_USER" "$CB_AGENT_USER" "$CB_EGRESS_USER" "$CB_DASH_USER"; do
    if ! id -u "$u" >/dev/null 2>&1; then
        say "making user $u"
        useradd --system --no-create-home --user-group --shell /usr/sbin/nologin --comment "$CB_USER_COMMENT" "$u"
        CB_CHANGED=1
    fi
    passwd -l "$u" >/dev/null 2>&1 || true
done
# the ops user reads the journal for the services the setup file lists (`logs: systemd`); the agent user does not
cb_journal_access "$CB_OPS_USER" || die "could not give $CB_OPS_USER read access to the journal"

# ---- 6 /etc/clockbot, sudoers, units, start --------------------------------------------------------------------------------------------
CB_STEP="6 /etc/clockbot, units and start"
install -d -m 0755 -o root -g root "$ETC"
cb_write_marker "$ETC" ops.env agent.env ports.env firewall.nft clockbot.yaml ops-egress.allow
cb_put "$stage/ports.env" "$ETC/ports.env" 644 root root
cb_write_ops_env "$ETC/ops.env"
cb_write_agent_env "$ETC/agent.env" "$ETC/ops.env" "http://127.0.0.1:$EGRESS_PORT"
# the ops egress proxy's allow list: the page sink's host:port (from the URL in ops.env) and any managed platform's API
# host. Not secret (host and port only); it needs ops.env, so it is rendered here, after ops.env exists.
if ! run_clockbot -m clockbot.opsapi.egressallow "$SETUP_SRC" --env-file "$ETC/ops.env" > "$stage/ops-egress.allow"; then
    die "the ops egress proxy's allow list could not be rendered (the reason above): set the page's env var in $ETC/ops.env (as root), or change the page: line, then run this again"
fi
cb_put "$stage/ops-egress.allow" "$ETC/ops-egress.allow" 644 root root
cb_put "$SETUP_SRC" "$SETUP_DST" 640 root "$CB_OPS_USER"
cb_render_firewall "$HERE/firewall.nft.in" "$stage/firewall.nft" "$OPS_PORT" "$EGRESS_PORT"
cb_put "$stage/firewall.nft" "$ETC/firewall.nft" 644 root root

# the sudoers file: the checked file is the one that is moved; a file whose mode drifted is replaced too
if [ ! -f "$SUDOERS_FILE" ] || ! cmp -s "$SUDOERS_NEW" "$SUDOERS_FILE" \
   || [ "$(stat -c '%a %U %G' "$SUDOERS_FILE" 2>/dev/null)" != "440 root root" ]; then
    say "installing $SUDOERS_FILE"
    CB_CHANGED=1
    mv "$SUDOERS_NEW" "$SUDOERS_FILE"
fi
rm -f "$SUDOERS_NEW"

for u in $CB_UNITS; do
    cb_put "$HERE/$u" "$UNIT_DIR/$u" 644 root root
done
systemctl daemon-reload
# the watch service is started by its timer and has no [Install] section
systemctl enable $CB_SERVICES $CB_TIMER >/dev/null || die "systemctl enable failed (the message above says which unit)"
if [ "$CB_CHANGED" = 1 ]; then
    say "starting (restarting what changed)"
    CB_APP_RESTARTED=1      # before the restarts: a restart that fails half way has still started some units on the new code
    systemctl restart $CB_SERVICES
    systemctl restart $CB_TIMER
else
    systemctl start $CB_SERVICES $CB_TIMER      # a no-op for what already runs
fi

# ---- 7 checks ------------------------------------------------------------------------------------------------------------------------
CB_STEP="7 checks"
run_checks
if [ "$fails" -ne 0 ]; then
    die "$fails check(s) failed ($fail_reasons)"      # on an upgrade the exit puts the old install back (rollback_upgrade)
fi
CB_KEPT=0
rm -rf -- "${OPT:?}/app.old" "${OPT:?}/venv.old" "${OPT:?}/bin.old" "${OPT:?}/etc.old"
say "done. ops API http://127.0.0.1:$OPS_PORT, dashboard http://127.0.0.1:$DASH_PORT (this machine only)."
