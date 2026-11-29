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
CB_UNITS="clockbot-opsapi.service clockbot-agent.service clockbot-egress.service clockbot-dashboard.service clockbot-firewall.service"
CB_CHANGED=0                      # set to 1 by cb_put and the writers below when they change something

# cb_chown FILE OWNER GROUP: only when running as root. CB_NO_CHOWN=1 skips it (the tests run as root on a machine
# where the Clockbot users do not exist; install.sh never sets it).
cb_chown() {
    if [ "$(id -u)" -eq 0 ] && [ "${CB_NO_CHOWN:-0}" != 1 ]; then chown "$2:$3" "$1"; fi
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
    mv -f "$tmp" "$dst"
    CB_CHANGED=1
}

# cb_write_ops_env FILE: the ops API's secrets file. Keeps every line it has (the owner's VERCEL_TOKEN and the like) and
# adds only the keys that are missing. 0600; owned by the ops user when run as root.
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
    cb_chown "$f" "$CB_OPS_USER" "$CB_OPS_USER"
    [ "$made" = 0 ] || CB_CHANGED=1
}

# cb_write_agent_env AGENT_FILE OPS_FILE PROXY_URL: the agent's file: AGENT_KEY (the same value the ops API holds),
# the model key (kept if the owner put one there, else empty: Clockbot then runs on rules) and the proxy address.
# Nothing else, ever. Rewritten only when its content would change. 0600; owned by the agent user when run as root.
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
        mv -f "$tmp" "$f"
        CB_CHANGED=1
    fi
    chmod 600 "$f"
    cb_chown "$f" "$CB_AGENT_USER" "$CB_AGENT_USER"
}

# cb_agent_env_problems AGENT_FILE [OPS_FILE]: one line per problem; exit 1 when there is any. The agent's file holds
# AGENT_KEY, ANTHROPIC_API_KEY and HTTPS_PROXY (a loopback address) and nothing else, and no value in it is a value the
# ops file holds under another name (APPROVAL_TOKEN, ALERT_WEBHOOK_TOKEN, PLATFORM_KEY, a platform token, ...).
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
                case "$value" in
                    http://127.0.0.1:[0-9]*) ;;
                    *) echo "$f: HTTPS_PROXY must be http://127.0.0.1:<port> (the egress proxy on this host)"; n=$((n + 1)) ;;
                esac ;;
            *) echo "$f: $name does not belong in the agent's file (only AGENT_KEY, ANTHROPIC_API_KEY, HTTPS_PROXY)"; n=$((n + 1)) ;;
        esac
        if [ "$name" != AGENT_KEY ] && [ "$name" != HTTPS_PROXY ] && [ -n "$value" ]            && printf '%s
' "$opsvals" | grep -qxF -- "$value"; then
            echo "$f: $name holds a value of the ops secrets file"; n=$((n + 1))
        fi
        if [ "$name" = AGENT_KEY ] && [ -n "$ops" ] && [ -f "$ops" ] && [ "$value" != "$(cb_getval "$ops" AGENT_KEY)" ]; then
            echo "$f: AGENT_KEY is not the key the ops API holds"; n=$((n + 1))
        fi
    done < "$f"
    [ "$n" -eq 0 ]
}

# cb_write_ports_env FILE: the addresses of the four services. Non-secret, 0644. A value already in the file is kept; an
# environment variable (CLOCKBOT_OPS_PORT, CLOCKBOT_AGENT_PORT, CLOCKBOT_EGRESS_PORT, CLOCKBOT_DASHBOARD_PORT) replaces it.
cb_write_ports_env() {
    local f=$1 tmp ops agent egress dash
    ops=${CLOCKBOT_OPS_PORT:-$(cb_getval "$f" CLOCKBOT_OPS_PORT)};             ops=${ops:-7000}
    agent=${CLOCKBOT_AGENT_PORT:-$(cb_getval "$f" CLOCKBOT_AGENT_PORT)};       agent=${agent:-7100}
    egress=${CLOCKBOT_EGRESS_PORT:-$(cb_getval "$f" CLOCKBOT_EGRESS_PORT)};    egress=${egress:-3128}
    dash=${CLOCKBOT_DASHBOARD_PORT:-$(cb_getval "$f" CLOCKBOT_DASHBOARD_PORT)}; dash=${dash:-8080}
    local p
    for p in "$ops" "$agent" "$egress" "$dash"; do
        case "$p" in ''|*[!0-9]*) echo "cb_write_ports_env: '$p' is not a port number" >&2; return 1 ;; esac
        if [ "$p" -lt 1 ] || [ "$p" -gt 65535 ]; then echo "cb_write_ports_env: $p is not a port number" >&2; return 1; fi
    done
    tmp="$f.new.$$"
    cat > "$tmp" <<EOF
# Written by install.sh. Not secret. Change a port by running install.sh again with the variable set, for example
#   sudo CLOCKBOT_DASHBOARD_PORT=8081 bash deploy/host/install.sh /path/to/clockbot.yaml
CLOCKBOT_OPS_PORT=$ops
CLOCKBOT_AGENT_PORT=$agent
CLOCKBOT_EGRESS_PORT=$egress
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
# (no wildcard, no list, no ALL as a command, no other user, no alias, no trailing text).
cb_sudoers_problems() {
    local f=$1 user=$2 n=0 line i=0
    local shape="^${user//-/\\-} ALL=\\(root\\) NOPASSWD: (/[A-Za-z0-9._+-]+)+/systemctl restart [A-Za-z0-9@._][A-Za-z0-9@._-]*\\.service\$"
    [ -f "$f" ] || { echo "$f: missing"; return 1; }
    while IFS= read -r line || [ -n "$line" ]; do
        i=$((i + 1))
        case "$line" in ''|'#'*) continue ;; esac
        if ! printf '%s\n' "$line" | grep -Eq -- "$shape" || printf '%s\n' "$line" | grep -q '\.\.'; then
            echo "$f line $i: not a single literal restart grant for $user: $line"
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
# On a host that is not Linux (no stat -c) nothing is checked and it says so.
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
# any is. Unless CB_LEFTOVERS_FILES_ONLY=1 it also looks for the users, the nftables table and loaded units.
cb_leftovers() {
    local etc=$1 opt=$2 units=$3 sudoers=$4 n=0 u
    [ ! -e "$etc" ] || { echo "$etc"; n=$((n + 1)); }
    [ ! -e "$opt" ] || { echo "$opt"; n=$((n + 1)); }
    [ ! -e "$sudoers" ] || { echo "$sudoers"; n=$((n + 1)); }
    for u in $CB_UNITS; do
        [ ! -e "$units/$u" ] || { echo "$units/$u"; n=$((n + 1)); }
    done
    if [ "${CB_LEFTOVERS_FILES_ONLY:-0}" != 1 ]; then
        for u in $CB_OPS_USER $CB_AGENT_USER $CB_EGRESS_USER $CB_DASH_USER; do
            if id -u "$u" >/dev/null 2>&1; then echo "user $u"; n=$((n + 1)); fi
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
