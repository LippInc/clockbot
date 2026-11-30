#!/usr/bin/env bash
# The functions install.sh and uninstall.sh share, and that tests/install/test_host_units.py runs on their own (no root,
# no systemd). Sourced, never run. Nothing here changes anything until a function is called.
#
# A secret value is never printed by anything in this file: a problem names the file, the key's name and the rule.

CB_OPS_USER=clockbot-ops
CB_AGENT_USER=clockbot-agent
CB_EGRESS_USER=clockbot-egress
CB_DASH_USER=clockbot-dash
CB_USER_COMMENT="Clockbot (made by install.sh)"
CB_SERVICES="clockbot-firewall.service clockbot-egress.service clockbot-opsegress.service clockbot-opsapi.service clockbot-agent.service clockbot-dashboard.service"
CB_TIMER=clockbot-firewall-watch.timer
# every unit file install.sh puts in /etc/systemd/system
CB_UNITS="$CB_SERVICES clockbot-firewall-watch.service $CB_TIMER"
CB_MARKER=.made-by-clockbot-install
CB_JOURNAL_GROUP=systemd-journal
# what install.sh keeps in /opt/clockbot (cb_write_marker lists these, so uninstall.sh removes them): the live copies, the
# copies of the old install kept until the new one is proven, and the folders a run builds in
CB_OPT_NAMES="app venv bin app.old venv.old bin.old etc.old venv.new stage"
CB_CHANGED=0                      # set to 1 by cb_put and the writers below when they change something

# cb_test_hooks: the tests' own switch. Only when CB_TEST_HOOKS=1 is set do install.sh and this file read the CB_* variables
# that move a path or skip a step (CB_OPT, CB_ETC, CB_NO_CHOWN, CB_SYSCTL, ...): a root shell with one of them left set
# installs exactly where the units run.
cb_test_hooks() { [ "${CB_TEST_HOOKS:-0}" = 1 ]; }

# cb_chown_off: the tests run as root on a machine where the Clockbot users do not exist; with CB_TEST_HOOKS=1 and
# CB_NO_CHOWN=1 nothing is chowned.
cb_chown_off() { cb_test_hooks && [ "${CB_NO_CHOWN:-0}" = 1 ]; }

# cb_chown FILE OWNER GROUP: only when running as root (and not under cb_chown_off).
cb_chown() {
    if [ "$(id -u)" -eq 0 ] && ! cb_chown_off; then chown "$2:$3" "$1"; fi
    return 0
}

cb_token() {                      # a random URL-safe token of 32 characters
    head -c 24 /dev/urandom | base64 | tr '+/' '-_' | tr -d '=\n'
}

# cb_getval FILE NAME: the value of NAME= in FILE (the first line that has it); nothing when absent. For use inside
# other functions only: callers must not echo it.
cb_getval() {
    { sed -n "s/^$2=//p" "$1" 2>/dev/null || true; } | head -n 1
}

cb_hasname() {                    # cb_hasname FILE NAME: the file has a non-comment NAME= line
    grep -q "^$2=" "$1" 2>/dev/null
}

# cb_put SRC DST MODE OWNER GROUP: make DST a copy of SRC with that mode and owner, touching it only when its content,
# mode or owner differs. Sets CB_CHANGED=1 when it wrote. Owner and group are applied only when running as root.
cb_put() {
    local src=$1 dst=$2 mode=$3 owner=$4 group=$5 cur=""
    if [ -f "$dst" ]; then
        cur="$(stat -c '%a %U %G' "$dst" 2>/dev/null)"
        if cmp -s "$src" "$dst"; then
            if [ "$(id -u)" -eq 0 ]; then
                [ "$cur" = "$mode $owner $group" ] && return 0
            else
                [ "${cur%% *}" = "$mode" ] && return 0
            fi
        fi
    fi
    local tmp="$dst.new.$$"
    ( umask 077; cat "$src" > "$tmp" ) || return 1
    chmod "$mode" "$tmp"
    cb_chown "$tmp" "$owner" "$group"
    CB_CHANGED=1                    # before the move: a signal between the two lines must still count as a change
    mv -f "$tmp" "$dst"
}

# ---- what install.sh made, and what uninstall.sh may remove ----------------------------------------------------------------------
# /etc/clockbot and /opt/clockbot each hold a marker file that lists, one plain name per line, exactly what install.sh made
# in that folder. uninstall.sh removes those names and nothing else: a clone of Clockbot, a setup file or a note the owner
# put there is left alone, and the folder with it.

# cb_is_inside CHILD PARENT: CHILD is PARENT or below it, decided on real paths (links and `..` resolved).
cb_is_inside() {
    local c p
    c="$(realpath -m -- "$1")" || return 1
    p="$(realpath -m -- "$2")" || return 1
    [ "$c" = "$p" ] && return 0
    case "$c" in "$p"/*) return 0 ;; *) return 1 ;; esac
}

# cb_write_marker DIR NAME...: DIR (which exists) lists NAME... as made by install.sh. Rewritten only when it changes.
cb_write_marker() {
    local dir=$1 tmp name; shift
    tmp="$dir/$CB_MARKER.new.$$"
    { echo "# Written by Clockbot's deploy/host/install.sh: the names it made in this folder, one per line."
      echo "# uninstall.sh removes these and nothing else."
      for name in "$@"; do echo "$name"; done; } > "$tmp"
    if [ -f "$dir/$CB_MARKER" ] && cmp -s "$tmp" "$dir/$CB_MARKER"; then
        rm -f "$tmp"
    else
        chmod 644 "$tmp"
        mv -f "$tmp" "$dir/$CB_MARKER"
    fi
}

# cb_check_made_dir DIR: absent, or marked as made by install.sh. Anything else is somebody else's folder: say so, exit 1.
cb_check_made_dir() {
    local dir=$1
    [ -e "$dir" ] || return 0
    [ -f "$dir/$CB_MARKER" ] && return 0
    echo "$dir already exists and install.sh did not make it (no $CB_MARKER marker in it). It would adopt, re-own and later delete files that are not its own. Move it away or use another host, then run this again."
    return 1
}

# cb_remove_made DIR: remove the names the marker lists, then the marker, then DIR itself if nothing else is in it.
# Exit 0 when DIR is gone (or never was); exit 1, with a line saying what was left alone, otherwise.
cb_remove_made() {
    local dir=$1 line bad=0 rest
    [ -e "$dir" ] || return 0
    if [ ! -f "$dir/$CB_MARKER" ]; then
        echo "$dir: no install marker, so install.sh did not make it: left alone"
        return 1
    fi
    while IFS= read -r line || [ -n "$line" ]; do
        case "$line" in ''|'#'*) continue ;; esac
        if printf '%s\n' "$line" | grep -Eq '^[A-Za-z0-9][A-Za-z0-9._-]*$'; then
            rm -rf -- "$dir/$line"
        else
            echo "$dir/$CB_MARKER names '$line': refused (not a plain file name); nothing outside $dir is touched"
            bad=1
        fi
    done < "$dir/$CB_MARKER"
    [ "$bad" = 0 ] || return 1
    rest="$(ls -A "$dir" 2>/dev/null | grep -vxF -- "$CB_MARKER" | tr '\n' ' ' || true)"
    if [ -n "$rest" ]; then
        echo "$dir: left alone (install.sh did not make these): $rest"      # the marker stays: run uninstall again once they are gone
        return 1
    fi
    rm -f -- "$dir/$CB_MARKER"
    rmdir "$dir"
}

# cb_journal_access USER: put USER in the group that may read the system journal, when the host has that group and USER is not
# in it yet (a second run changes nothing and says nothing). Install asks for the ops user only: it is the one that runs
# `journalctl` for the services the setup file lists. Sets CB_CHANGED=1 when it adds, so the ops API restarts and picks up the
# group. A host without the group is not an error: `logs: systemd` then reads nothing, and the line says so.
cb_journal_access() {
    local u=$1
    if ! getent group "$CB_JOURNAL_GROUP" >/dev/null 2>&1; then
        echo "install: this host has no group $CB_JOURNAL_GROUP, so \`logs: systemd\` will read nothing (the setup check journal_readable says not_checked); everything else goes on"
        return 0
    fi
    if id -nG "$u" 2>/dev/null | tr ' ' '\n' | grep -qx "$CB_JOURNAL_GROUP"; then
        return 0
    fi
    echo "install: adding $u to the group $CB_JOURNAL_GROUP: it reads the journal for the services your setup file lists (lines are masked and capped before the agent sees them); the agent user gets no journal access"
    usermod -aG "$CB_JOURNAL_GROUP" "$u" || { echo "install: could not add $u to $CB_JOURNAL_GROUP" >&2; return 1; }
    CB_CHANGED=1
}

# cb_user_problems: one line per Clockbot user name that is already taken by something install.sh did not make (a user with
# another account comment, or a group of that name with no such user); exit 1 when there is any.
cb_user_problems() {
    local u n=0 comment
    for u in $CB_OPS_USER $CB_AGENT_USER $CB_EGRESS_USER $CB_DASH_USER; do
        if id -u "$u" >/dev/null 2>&1; then
            comment="$(getent passwd "$u" 2>/dev/null | cut -d: -f5 || true)"
            case "$comment" in
                "$CB_USER_COMMENT"*) ;;
                *) echo "user $u exists and install.sh did not make it; remove or rename it, then run this again"; n=$((n + 1)) ;;
            esac
        elif getent group "$u" >/dev/null 2>&1; then
            echo "a group named $u exists without a user of that name; remove or rename it, then run this again"; n=$((n + 1))
        fi
    done
    [ "$n" -eq 0 ]
}

# ---- the key files ---------------------------------------------------------------------------------------------------------------
# Both are root:root 0600: systemd reads an EnvironmentFile= as root and hands the values to the unit, so no service user
# needs to read, or could rewrite, its own file.

# cb_write_ops_env FILE: the ops API's secrets file. Keeps every line it has (the owner's VERCEL_TOKEN, RENDER_API_KEY and the like) and
# adds only the keys that are missing. 0600 root:root.
cb_write_ops_env() {
    local f=$1 name made=0
    [ -f "$f" ] || { : > "$f"; made=1; }
    chmod 600 "$f"
    for name in AGENT_KEY APPROVAL_TOKEN ALERT_WEBHOOK_TOKEN; do
        if ! cb_hasname "$f" "$name"; then
            printf '%s=%s\n' "$name" "$(cb_token)" >> "$f"
            made=1
        fi
    done
    cb_chown "$f" root root
    [ "$made" = 0 ] || CB_CHANGED=1
}

# cb_write_agent_env AGENT_FILE OPS_FILE PROXY_URL: the agent's file: AGENT_KEY (the same value the ops API holds),
# the model key (kept if the owner put one there, else empty: Clockbot then runs on rules) and the proxy address.
# Nothing else, ever. Rewritten only when its content would change. 0600 root:root.
cb_write_agent_env() {
    local f=$1 ops=$2 proxy=$3 key model="" tmp
    key="$(cb_getval "$ops" AGENT_KEY)"
    [ -n "$key" ] || { echo "cb_write_agent_env: $ops has no AGENT_KEY" >&2; return 1; }
    if [ -f "$f" ]; then model="$(cb_getval "$f" ANTHROPIC_API_KEY)"; fi
    tmp="$f.new.$$"
    ( umask 077
      printf 'AGENT_KEY=%s\nANTHROPIC_API_KEY=%s\nHTTPS_PROXY=%s\n' "$key" "$model" "$proxy" > "$tmp" )
    if [ -f "$f" ] && cmp -s "$tmp" "$f"; then
        rm -f "$tmp"
    else
        CB_CHANGED=1
        mv -f "$tmp" "$f"
    fi
    chmod 600 "$f"
    cb_chown "$f" root root
}

# cb_agent_env_problems AGENT_FILE [OPS_FILE]: one line per problem; exit 1 when there is any. The agent's file holds
# AGENT_KEY, ANTHROPIC_API_KEY and HTTPS_PROXY (exactly http://127.0.0.1:<digits>) and nothing else, and no value in it is
# a value the ops file holds under another name (APPROVAL_TOKEN, ALERT_WEBHOOK_TOKEN, PLATFORM_KEY, a platform token, ...).
cb_agent_env_problems() {
    local f=$1 ops=${2:-} n=0 line name value opsvals=""
    [ -f "$f" ] || { echo "$f: missing"; return 1; }
    if [ -n "$ops" ] && [ -f "$ops" ]; then
        while IFS= read -r line; do
            case "$line" in ''|'#'*) continue ;; esac
            name=${line%%=*}; value=${line#*=}
            [ "$name" = AGENT_KEY ] && continue
            [ -n "$value" ] && opsvals="$opsvals"$'\n'"$value"
        done < "$ops"
    fi
    while IFS= read -r line; do
        case "$line" in ''|'#'*) continue ;; esac
        name=${line%%=*}; value=${line#*=}
        case "$name" in
            AGENT_KEY|ANTHROPIC_API_KEY) ;;
            HTTPS_PROXY)
                if ! printf '%s\n' "$value" | grep -Eq '^http://127\.0\.0\.1:[0-9]+$'; then
                    echo "$f: HTTPS_PROXY must be exactly http://127.0.0.1:<port> (the egress proxy on this host)"; n=$((n + 1))
                fi ;;
            *) echo "$f: $name does not belong in the agent's file (only AGENT_KEY, ANTHROPIC_API_KEY, HTTPS_PROXY)"; n=$((n + 1)) ;;
        esac
        if [ "$name" != AGENT_KEY ] && [ "$name" != HTTPS_PROXY ] && [ -n "$value" ] \
           && printf '%s\n' "$opsvals" | grep -qxF -- "$value"; then
            echo "$f: $name holds a value of the ops secrets file"; n=$((n + 1))
        fi
        if [ "$name" = AGENT_KEY ] && [ -n "$ops" ] && [ -f "$ops" ] && [ "$value" != "$(cb_getval "$ops" AGENT_KEY)" ]; then
            echo "$f: AGENT_KEY is not the key the ops API holds"; n=$((n + 1))
        fi
    done < "$f"
    [ "$n" -eq 0 ]
}

# cb_write_ports_env FILE: the addresses of the five services. Non-secret, 0644. A value already in the file is kept; an
# environment variable (CLOCKBOT_OPS_PORT, CLOCKBOT_AGENT_PORT, CLOCKBOT_EGRESS_PORT, CLOCKBOT_OPS_EGRESS_PORT,
# CLOCKBOT_DASHBOARD_PORT) replaces it.
# The ops API's port must be below 600, and below the kernel's net.ipv4.ip_unprivileged_port_start (install checks that too):
# only its unit holds CAP_NET_BIND_SERVICE, so while that service is down no other local user can bind the port and answer the
# agent in its place. Below 600 because Linux RPC/NFS daemons take reserved ports from 600 (libtirpc's bindresvport) and
# 665 (the kernel sunrpc client's min_resvport) up to 1023, and one of them may hold the port at boot before the ops API starts.
cb_write_ports_env() {
    local f=$1 tmp ops agent egress opsegress dash
    ops=${CLOCKBOT_OPS_PORT:-$(cb_getval "$f" CLOCKBOT_OPS_PORT)};             ops=${ops:-470}
    agent=${CLOCKBOT_AGENT_PORT:-$(cb_getval "$f" CLOCKBOT_AGENT_PORT)};       agent=${agent:-7100}
    egress=${CLOCKBOT_EGRESS_PORT:-$(cb_getval "$f" CLOCKBOT_EGRESS_PORT)};    egress=${egress:-3128}
    opsegress=${CLOCKBOT_OPS_EGRESS_PORT:-$(cb_getval "$f" CLOCKBOT_OPS_EGRESS_PORT)}; opsegress=${opsegress:-3129}
    dash=${CLOCKBOT_DASHBOARD_PORT:-$(cb_getval "$f" CLOCKBOT_DASHBOARD_PORT)}; dash=${dash:-8080}
    local p
    for p in "$ops" "$agent" "$egress" "$opsegress" "$dash"; do
        case "$p" in ''|*[!0-9]*) echo "cb_write_ports_env: '$p' is not a port number" >&2; return 1 ;; esac
        if [ "$p" -lt 1 ] || [ "$p" -gt 65535 ]; then echo "cb_write_ports_env: $p is not a port number" >&2; return 1; fi
    done
    if [ "$ops" -ge 600 ]; then
        echo "cb_write_ports_env: the ops API port must be below 600 (got $ops): a port that needs CAP_NET_BIND_SERVICE keeps another local user from binding it while the service is down, and the range from 600 up is where RPC/NFS daemons take reserved ports at boot" >&2
        return 1
    fi
    tmp="$f.new.$$"
    cat > "$tmp" <<EOF
# Written by install.sh. Not secret. Change a port by running install.sh again with the variable set, for example
#   sudo CLOCKBOT_DASHBOARD_PORT=8081 bash deploy/host/install.sh /path/to/clockbot.yaml
CLOCKBOT_OPS_PORT=$ops
CLOCKBOT_AGENT_PORT=$agent
CLOCKBOT_EGRESS_PORT=$egress
CLOCKBOT_OPS_EGRESS_PORT=$opsegress
CLOCKBOT_DASHBOARD_PORT=$dash
OPS_URL=http://127.0.0.1:$ops
AGENT_URL=http://127.0.0.1:$agent
EOF
    if [ -f "$f" ] && cmp -s "$tmp" "$f"; then
        rm -f "$tmp"
    else
        chmod 644 "$tmp"
        mv -f "$tmp" "$f"
        CB_CHANGED=1
    fi
}

# cb_render_firewall TEMPLATE OUT OPS_PORT EGRESS_PORT: the nftables file, from deploy/host/firewall.nft.in.
cb_render_firewall() {
    local tpl=$1 out=$2 ops=$3 egress=$4
    case "$ops$egress" in ''|*[!0-9]*) echo "cb_render_firewall: ports must be numbers" >&2; return 1 ;; esac
    sed -e "s/@OPS_PORT@/$ops/g" -e "s/@EGRESS_PORT@/$egress/g" "$tpl" > "$out"
}

# cb_sudoers_problems FILE USER: one line per problem; exit 1 when there is any. `visudo -cf` accepts `restart *`, so the
# shape gate is here: a comment, a blank line, or exactly
#   <USER> ALL=(root) NOPASSWD: <absolute path>/systemctl restart <one literal unit>.service
#   <USER> ALL=(root) NOPASSWD: <absolute path>/systemctl start <one literal unit>.service
# (the two shapes clockbot/drivers/sudoers.py writes and checks; a `start` line exists only for a unit a start action
# targets; no stop or other verb, no wildcard, no list, no ALL as a command, no other user, no alias, no trailing text).
cb_sudoers_problems() {
    local f=$1 user=$2 n=0 line i=0
    local shape="^${user//-/\\-} ALL=\\(root\\) NOPASSWD: (/[A-Za-z0-9._+-]+)+/systemctl (restart|start) [A-Za-z0-9@._][A-Za-z0-9@._-]*\\.service\$"
    [ -f "$f" ] || { echo "$f: missing"; return 1; }
    while IFS= read -r line || [ -n "$line" ]; do
        i=$((i + 1))
        case "$line" in ''|'#'*) continue ;; esac
        if ! printf '%s\n' "$line" | grep -Eq -- "$shape" || printf '%s\n' "$line" | grep -q '\.\.'; then
            echo "$f line $i: not a single literal restart or start grant for $user: $line"
            n=$((n + 1))
        fi
    done < "$f"
    [ "$n" -eq 0 ]
}

# cb_sudoers_check FILE USER: the shape gate, then sudo's own syntax check. Prints the reasons; exit 1 on any.
cb_sudoers_check() {
    local f=$1 user=$2
    cb_sudoers_problems "$f" "$user" || return 1
    if ! command -v visudo >/dev/null 2>&1; then
        echo "$f: visudo is not installed, so the file cannot be checked; install sudo" >&2
        return 1
    fi
    visudo -cf "$f" >/dev/null || { echo "$f: visudo -cf refused it" >&2; return 1; }
}

# cb_mode_problems PATH MODE OWNER GROUP: one line when the file is not exactly that (mode as stat -c %a prints it).
cb_mode_problems() {
    local path=$1 mode=$2 owner=$3 group=$4 got
    [ -e "$path" ] || { echo "$path: missing"; return 1; }
    got="$(stat -c '%a %U %G' "$path" 2>/dev/null)" || { echo "$path: stat -c is not available here"; return 1; }
    if [ "$got" != "$mode $owner $group" ]; then
        echo "$path: is $got, must be $mode $owner $group"
        return 1
    fi
}

# cb_leftovers ETC OPT UNITDIR SUDOERS_FILE: every piece of the install that is still there, one per line; exit 1 when
# any is. Unless CB_LEFTOVERS_FILES_ONLY=1 it also looks for the users, the nftables table and loaded units. A user or group
# that install.sh did not make is not a leftover (it is named on stderr and left alone).
cb_leftovers() {
    local etc=$1 opt=$2 units=$3 sudoers=$4 n=0 u comment
    [ ! -e "$etc" ] || { echo "$etc"; n=$((n + 1)); }
    [ ! -e "$opt" ] || { echo "$opt"; n=$((n + 1)); }
    [ ! -e "$sudoers" ] || { echo "$sudoers"; n=$((n + 1)); }
    for u in $CB_UNITS; do
        [ ! -e "$units/$u" ] || { echo "$units/$u"; n=$((n + 1)); }
    done
    if [ "${CB_LEFTOVERS_FILES_ONLY:-0}" != 1 ]; then
        for u in $CB_OPS_USER $CB_AGENT_USER $CB_EGRESS_USER $CB_DASH_USER; do
            if id -u "$u" >/dev/null 2>&1; then
                comment="$(getent passwd "$u" 2>/dev/null | cut -d: -f5 || true)"
                case "$comment" in
                    "$CB_USER_COMMENT"*) echo "user $u"; n=$((n + 1)) ;;
                    *) echo "note: user $u exists but install.sh did not make it: left alone" >&2 ;;
                esac
            fi
            if getent group "$u" >/dev/null 2>&1 && ! id -u "$u" >/dev/null 2>&1; then
                echo "note: group $u exists without a user and install.sh did not make it: left alone" >&2
            fi
        done
        if command -v nft >/dev/null 2>&1 && nft list table inet clockbot >/dev/null 2>&1; then
            echo "nftables table inet clockbot"; n=$((n + 1))
        fi
        for u in $CB_UNITS; do
            if [ "$(systemctl show -p LoadState --value "$u" 2>/dev/null)" = loaded ]; then
                echo "systemd still has $u loaded"; n=$((n + 1))
            fi
        done
    fi
    [ "$n" -eq 0 ]
}

# cb_unprivileged_port_problem PORT: the ops port is protected only while the kernel does not let ordinary users bind it, that
# is while net.ipv4.ip_unprivileged_port_start is above PORT. Prints a reason and exits 1 when it is at or below PORT, or
# cannot be read. Under CB_TEST_HOOKS=1, CB_SYSCTL (default sysctl) and CB_UNPRIV_PROC (default the /proc file) let the tests
# stub the read.
cb_unprivileged_port_problem() {
    local port=$1 start="" proc=/proc/sys/net/ipv4/ip_unprivileged_port_start sysctl_bin=sysctl
    if cb_test_hooks; then proc=${CB_UNPRIV_PROC:-$proc}; sysctl_bin=${CB_SYSCTL:-$sysctl_bin}; fi
    start="$("$sysctl_bin" -n net.ipv4.ip_unprivileged_port_start 2>/dev/null)" || start=""
    [ -n "$start" ] || start="$(cat "$proc" 2>/dev/null)" || start=""
    case "$start" in ''|*[!0-9]*)
        echo "cannot read net.ipv4.ip_unprivileged_port_start, so I cannot tell whether an ordinary user may bind the ops API port $port; the port's protection depends on it"
        return 1 ;;
    esac
    if [ "$start" -le "$port" ]; then
        echo "net.ipv4.ip_unprivileged_port_start is $start, at or below the ops API port $port: any local user could bind $port while the ops API is down and receive the agent's key. Raise it (sysctl -w net.ipv4.ip_unprivileged_port_start=1024, and in /etc/sysctl.d) or leave it at the kernel default of 1024, then run this again"
        return 1
    fi
}

# cb_port_problem PORT SERVICE VAR [RERUN]: PORT is already bound by something that is not this install's own running unit
# clockbot-SERVICE.service. Prints a reason that names the process when ss can say which (needs root), and the variable that
# moves the port; exit 1 when it is taken. With RERUN (the install command as the owner typed it, without sudo) the
# message is the whole line to run again, the variable placed after `sudo` (before `sudo`, sudo drops it), and every
# other CLOCKBOT_*_PORT variable the owner set kept beside it (the line must not undo a port they chose).
cb_port_problem() {
    local port=$1 svc=$2 var=$3 rerun=${4:-} line who="" keep="" other
    line="$(ss -ltnpH "sport = :$port" 2>/dev/null | head -n 1)"
    [ -n "$line" ] || return 0
    if systemctl is-active --quiet "clockbot-$svc.service" 2>/dev/null; then return 0; fi
    who="$(printf '%s\n' "$line" | sed -n 's/.*users:(("\([^"]*\)",pid=\([0-9]*\).*/\1 (pid \2)/p')"
    if [ -n "$who" ]; then who=" by $who"; else who=" by something ss could not name"; fi
    if [ -n "$rerun" ]; then
        for other in CLOCKBOT_OPS_PORT CLOCKBOT_AGENT_PORT CLOCKBOT_EGRESS_PORT CLOCKBOT_DASHBOARD_PORT; do
            if [ "$other" != "$var" ] && [ -n "${!other:-}" ]; then keep="$keep $other=$(printf %q "${!other}")"; fi
        done
        echo "port $port ($svc) is already in use$who; stop it, or run this again with a free port (the variable goes after sudo): sudo $var=<a free port>$keep $rerun"
    else
        echo "port $port ($svc) is already in use$who; stop it, or run this again with $var=<a free port>"
    fi
    return 1
}

# ---- the old install, kept until the new one is proven (install.sh step 2 on) ------------------------------------------------------
# An upgrade keeps everything the old install runs on: $OPT/app.old, venv.old and bin.old (the old folders), and $OPT/etc.old
# (copies of the old setup file, ports.env, agent.env, firewall.nft, the sudoers file and the unit files, each with its mode
# and owner). They are removed only after step 7 passes; on any failure install.sh puts all of them back.

# cb_keep_file SRC DIR NAME: DIR/NAME is a copy of SRC (mode and owner kept), or the empty DIR/NAME.absent when SRC does not exist.
cb_keep_file() {
    local src=$1 dir=$2 name=$3
    if [ -e "$src" ]; then cp -p -- "$src" "$dir/$name"; else : > "$dir/$name.absent"; fi
}

# cb_restore_file DST DIR NAME: put back what cb_keep_file kept: the copy replaces DST (written beside it, then renamed), or DST is
# removed when it did not exist then. Nothing kept under NAME: DST is left alone.
cb_restore_file() {
    local dst=$1 dir=$2 name=$3 tmp
    if [ -e "$dir/$name" ]; then
        tmp="$dst.rb.$$"
        cp -p -- "$dir/$name" "$tmp" && mv -f -- "$tmp" "$dst"
    elif [ -e "$dir/$name.absent" ]; then
        rm -f -- "$dst"
    fi
}

# cb_recover_old OPT: a run that was killed between moving a folder aside and moving the new one in leaves OPT/NAME.old and
# no OPT/NAME. Put that folder back, and say so. An OPT/NAME.old next to an OPT/NAME is left as it is: it is the copy to go back to.
cb_recover_old() {
    local opt=$1 n
    for n in app venv bin; do
        if [ -d "$opt/$n.old" ] && [ ! -e "$opt/$n" ]; then
            mv -- "$opt/$n.old" "$opt/$n"
            echo "install: an earlier run stopped half way and left $opt/$n.old and no $opt/$n; put it back as $opt/$n"
        fi
    done
}

# cb_swap_back OPT NAME: OPT/NAME.old replaces OPT/NAME. Exit 1, touching nothing, when there is no OPT/NAME.old.
cb_swap_back() {
    local opt=$1 n=$2
    [ -d "$opt/$n.old" ] || return 1
    rm -rf -- "${opt:?}/$n"
    mv -- "$opt/$n.old" "$opt/$n"
}
