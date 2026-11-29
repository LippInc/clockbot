#!/usr/bin/env bash
# Live check of deploy/host/ on a Linux host that runs systemd and has the test bed's sample unit (tools/hostbed/provision.sh:
# cb-sample-web.service on 127.0.0.1:18080). Run as root, on the test bed only (it installs Clockbot and removes it again):
#
#   MSYS_NO_PATHCONV=1 wsl.exe -d clockbot-bed -u root -- bash /mnt/c/<repo>/tools/install/host_live.sh
#
# Prints PASS or FAIL per line, and RED for each known-bad it plants and sees caught; the last line is `ALL PASS` or
# `<n> FAIL`; the exit code is non-zero on any FAIL (2 when it could not start; nothing was installed then). It prints no
# secret value: keys are read by small helpers that print a status, never the key.
#
# What it does: writes a setup file for cb-sample-web by hand (systemd platform, its health URL, a restart action in `auto`),
# runs deploy/host/install.sh, and checks: the users and files (property 1), the sudoers file (2), the agent's network limit
# both ways (3: refused with the rule, connects with the rule dropped), the setup file's mode (4), hardening and loopback
# listeners (5), a second install that changes nothing and an uninstall that leaves nothing (6); the ops API is healthy, its
# probe reads the unit up, a restart through the ops API runs and the unit comes back, the same action in `watch` answers
# would_run false, a restart of an undeclared unit is refused.
#
# It touches only what it makes: the bed's own /etc/clockbot is moved aside for the run and put back at the end; the bed's
# /etc/sudoers.d/clockbot, users and sample unit are never edited (the sample unit is restarted through the ops API, which is
# the point). LIVE_DASH_PORT (default 28087) moves the dashboard off 8080; LIVE_WIDE_PORT (28190) is the stand-in app's port.

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
HOSTDIR="$REPO/deploy/host"
export CLOCKBOT_DASHBOARD_PORT="${LIVE_DASH_PORT:-28087}"
UNIT=cb-sample-web.service
APP_URL=http://127.0.0.1:18080/
APP_PORT=18080
WIDE_PORT="${LIVE_WIDE_PORT:-28190}"           # a stand-in for an app that listens on every address
ETC=/etc/clockbot
OPT=/opt/clockbot
SUDOERS=/etc/sudoers.d/clockbot-ops
UNIT_DIR=/etc/systemd/system
ASIDE="/etc/clockbot.bed-save.$$"
SYS_PY=python3
export COLUMNS=200

# shellcheck source=../../deploy/host/lib.sh
. "$HOSTDIR/lib.sh"

fails=0
pass() { echo "PASS  $1"; }
fail() { echo "FAIL  $1${2:+  ($2)}"; fails=$((fails + 1)); }
say() { echo "---- $*"; }
red_caught() { echo "RED   known-bad caught: $1${2:+  ($2)}"; }
red_missed() { fail "known-bad was NOT caught: $1" "${2:-}"; }

if [ "$(id -u)" -ne 0 ]; then echo "host_live.sh must run as root" >&2; exit 2; fi
[ -d /run/systemd/system ] || { echo "this host is not running systemd" >&2; exit 2; }
systemctl is-active --quiet "$UNIT" || { echo "$UNIT is not active: run tools/hostbed/provision.sh first" >&2; exit 2; }
for u in $CB_OPS_USER $CB_AGENT_USER $CB_EGRESS_USER $CB_DASH_USER; do
    ! id -u "$u" >/dev/null 2>&1 || { echo "user $u exists already: another install is here; touching nothing" >&2; exit 2; }
done
for p in "$OPT" "$SUDOERS" "$ASIDE" $(for u in $CB_UNITS; do echo "$UNIT_DIR/$u"; done); do
    [ ! -e "$p" ] || { echo "$p exists already: another install is here; touching nothing" >&2; exit 2; }
done
if command -v nft >/dev/null 2>&1 && nft list table inet clockbot >/dev/null 2>&1; then
    echo "nftables table inet clockbot exists already; touching nothing" >&2; exit 2
fi

WORK="$(mktemp -d /tmp/clockbot-hostlive.XXXXXX)" || exit 2
chmod 755 "$WORK"
INSTALLED=0
LISTENER=""
cleanup() {
    [ -z "$LISTENER" ] || kill "$LISTENER" 2>/dev/null
    local pid
    pid="$(systemctl show -p MainPID --value "$UNIT" 2>/dev/null)"
    { [ -z "$pid" ] || [ "$pid" = 0 ]; } || kill -CONT "$pid" 2>/dev/null
    if [ "$INSTALLED" = 1 ]; then bash "$HOSTDIR/uninstall.sh" --purge-data >/dev/null 2>&1; fi
    if [ -e "$ASIDE" ] && [ ! -e "$ETC" ]; then mv "$ASIDE" "$ETC"; fi
    rm -rf "$WORK"
}
trap cleanup EXIT

# the bed's own /etc/clockbot (its two env files) is moved aside, whole, and put back at the end
if [ -e "$ETC" ]; then mv "$ETC" "$ASIDE"; fi

# ---- helpers (none prints a secret) ----------------------------------------------------------------------------------------------
cat >"$WORK/call.py" <<'PY'
# call.py ENVFILE ENVNAME HEADER PREFIX METHOD URL [BODY]: one HTTP call; the key is read from ENVFILE here, never printed.
import sys, urllib.request, urllib.error
envfile, envname, header, prefix, method, url = sys.argv[1:7]
body = sys.argv[7] if len(sys.argv) > 7 else ""
hdr = {"Content-Type": "application/json"}
if envfile != "-":
    val = ""
    for line in open(envfile, encoding="utf-8"):
        if line.startswith(envname + "="):
            val = line.rstrip("\n").split("=", 1)[1]
    hdr[header] = prefix + val
req = urllib.request.Request(url, method=method, data=body.encode() if body else (b"" if method == "POST" else None), headers=hdr)
try:
    r = urllib.request.urlopen(req, timeout=90)
    print(r.status, r.read().decode()[:4000].replace("\n", " "))
except urllib.error.HTTPError as e:
    print(e.code, e.read().decode()[:4000].replace("\n", " "))
except Exception as e:
    print("ERR", type(e).__name__)
PY
cat >"$WORK/conn.py" <<'PY'
import socket, sys
s = socket.socket(); s.settimeout(3)
try:
    s.connect((sys.argv[1], int(sys.argv[2]))); print("connected")
except ConnectionRefusedError:
    print("refused")
except socket.timeout:
    print("timeout")
except OSError as e:
    print(type(e).__name__)
PY
cat >"$WORK/connect_proxy.py" <<'PY'
import socket, sys
s = socket.create_connection(("127.0.0.1", int(sys.argv[1])), timeout=15)
s.sendall(("CONNECT %s HTTP/1.1\r\nHost: %s\r\n\r\n" % (sys.argv[2], sys.argv[2])).encode())
print(s.recv(100).split(b"\r\n")[0].decode())
PY
cat >"$WORK/reading.py" <<'PY'
import asyncio, os, sys, httpx
from clockbot.opsapi.launch import drivers_for
from clockbot.profile import load
from clockbot.readings import ReadingsSource
name = sys.argv[1]
profile = load(os.environ["CLOCKBOT_PROFILE"])
async def main():
    async with httpx.AsyncClient() as http:
        src = ReadingsSource(profile, drivers_for(profile, os.environ, http=http), http)
        await src.poll_once()
        v = src.read(name)
        print(name, v.value, v.state, v.why or "")
asyncio.run(main())
PY
chmod 644 "$WORK"/*.py

OPS_PORT=7000
# apicall USER ENVFILE ENVNAME HEADER PREFIX METHOD PATH [BODY]: as USER, on the ops API; prints "<status> <body>"
apicall() {
    local user=$1 envfile=$2 envname=$3 header=$4 prefix=$5 method=$6 path=$7 body=${8:-}
    runuser -u "$user" -- "$SYS_PY" "$WORK/call.py" "$envfile" "$envname" "$header" "$prefix" "$method" "http://127.0.0.1:$OPS_PORT$path" "$body" 2>&1
}
as_agent() { apicall "$CB_AGENT_USER" "$ETC/agent.env" AGENT_KEY X-Agent-Key "" "$@"; }
as_ops_alert() { apicall "$CB_OPS_USER" "$ETC/ops.env" ALERT_WEBHOOK_TOKEN Authorization "Bearer " "$@"; }
open_get() { runuser -u nobody -- "$SYS_PY" "$WORK/call.py" - X X X GET "$1" 2>&1; }
conn() { runuser -u "$1" -- "$SYS_PY" "$WORK/conn.py" "$2" "$3" 2>&1; }       # conn USER HOST PORT
app_code() { "$SYS_PY" -c 'import sys,urllib.request
try: print(urllib.request.urlopen(sys.argv[1], timeout=2).status)
except Exception: print(0)' "$APP_URL"; }
wait_app() { local i; for i in $(seq 1 30); do [ "$(app_code)" = 200 ] && return 0; sleep 0.5; done; return 1; }
main_pid() { systemctl show -p MainPID --value "$1"; }
tree_sum() { find "$ETC" "$OPT" "$SUDOERS" "$UNIT_DIR"/clockbot-*.service -type f -not -name '*.pyc' 2>/dev/null | LC_ALL=C sort | xargs sha256sum | sha256sum | cut -d' ' -f1; }
pids() { local u; for u in $CB_UNITS; do echo "$u $(main_pid "$u") $(systemctl show -p ActiveEnterTimestampMonotonic --value "$u")"; done; }
wedge() { kill -STOP "$(main_pid "$UNIT")"; }

write_setup() {   # write_setup MODE
    cat >"$WORK/clockbot.yaml" <<EOF
version: 1
app: {name: sample, description: "The test bed's sample web unit; Clockbot may restart it."}
services:
  web:
    platform: {kind: systemd, unit: $UNIT}
    health: "$APP_URL"
    stateless: true
alerts:
  sources:
    - {id: builtin, kind: builtin, rules: "on"}
    - {id: am, kind: alertmanager, secret_env: ALERT_WEBHOOK_TOKEN, service_label: service}
actions:
  restart_web: {verb: restart, targets: [web], mode: $1, budget: 3/h}
EOF
    chmod 644 "$WORK/clockbot.yaml"
}
alert_firing() {  # alert_firing FINGERPRINT
    as_ops_alert POST /v1/alerts/in/am "{\"version\":\"4\",\"status\":\"firing\",\"alerts\":[{\"status\":\"firing\",\"fingerprint\":\"$1\",\"labels\":{\"alertname\":\"ServiceDown\",\"service\":\"web\",\"severity\":\"page\"},\"annotations\":{},\"startsAt\":\"2026-01-01T00:00:00Z\",\"endsAt\":\"0001-01-01T00:00:00Z\"}]}"
}

# ================================================================================================ install
say "install: deploy/host/install.sh on a hand-written setup file for $UNIT (restart_web in auto)"
write_setup auto
INSTALLED=1
if bash "$HOSTDIR/install.sh" "$WORK/clockbot.yaml" >"$WORK/install.out" 2>&1; then
    pass "install.sh ran to the end"
else
    fail "install.sh ran to the end" "$(tail -5 "$WORK/install.out" | tr '\n' '|')"
    tail -20 "$WORK/install.out"
    echo "$fails FAIL"; exit 1
fi
sed 's/^/     /' "$WORK/install.out" | tail -12
OPS_PORT="$(cb_getval "$ETC/ports.env" CLOCKBOT_OPS_PORT)"; AGENT_PORT="$(cb_getval "$ETC/ports.env" CLOCKBOT_AGENT_PORT)"
EGRESS_PORT="$(cb_getval "$ETC/ports.env" CLOCKBOT_EGRESS_PORT)"; DASH_PORT="$(cb_getval "$ETC/ports.env" CLOCKBOT_DASHBOARD_PORT)"

say "units, users, listeners (property 1 and 5)"
for u in $CB_UNITS; do
    if systemctl is-active --quiet "$u"; then pass "$u is active"; else fail "$u is active" "$(systemctl is-active "$u")"; fi
done
want_user() {   # want_user UNIT USER
    local pid owner
    pid="$(main_pid "$1")"
    owner="$(ps -o user= -p "$pid" 2>/dev/null | tr -d ' ')"
    if [ "$owner" = "$2" ]; then pass "$1 runs as $2 (pid $pid)"; else fail "$1 runs as $2" "pid $pid is run by '${owner:-nobody}'"; fi
}
want_user clockbot-opsapi.service "$CB_OPS_USER"
want_user clockbot-agent.service "$CB_AGENT_USER"
want_user clockbot-egress.service "$CB_EGRESS_USER"
want_user clockbot-dashboard.service "$CB_DASH_USER"
owner="$(ps -o user= -p 1 | tr -d ' ')"
if [ "$owner" = "$CB_OPS_USER" ]; then red_missed "pid 1 passed as $CB_OPS_USER"; else red_caught "a process run by $owner does not pass as $CB_OPS_USER"; fi
for pair in "ops:$OPS_PORT" "agent:$AGENT_PORT" "egress:$EGRESS_PORT" "dashboard:$DASH_PORT"; do
    svc=${pair%%:*}; port=${pair##*:}
    listing="$(ss -ltnH "sport = :$port" | awk '{print $4}' | sort -u | tr '\n' ' ')"
    if [ "$listing" = "127.0.0.1:$port " ]; then pass "the $svc port listens on 127.0.0.1 only ($listing)"; else fail "the $svc port listens on 127.0.0.1 only" "$listing"; fi
done
"$SYS_PY" -m http.server "$WIDE_PORT" --bind 0.0.0.0 --directory "$WORK" >/dev/null 2>&1 &
LISTENER=$!
sleep 1
listing="$(ss -ltnH "sport = :$WIDE_PORT" | awk '{print $4}' | sort -u | tr '\n' ' ')"
if [ "$listing" = "127.0.0.1:$WIDE_PORT " ]; then red_missed "a listener on every address read as loopback only" "$listing"
else red_caught "a listener on every address does not read as loopback only" "$listing"; fi

# ---- property 1: users and secrets -------------------------------------------------------------------------------------------------
say "property 1: secrets stay with their user"
for spec in "$ETC/ops.env 600 $CB_OPS_USER $CB_OPS_USER" "$ETC/agent.env 600 $CB_AGENT_USER $CB_AGENT_USER"; do
    # shellcheck disable=SC2086
    if out="$(cb_mode_problems $spec)"; then pass "${spec%% *} is ${spec#* }"; else fail "${spec%% *} is ${spec#* }" "$out"; fi
done
if out="$(cb_agent_env_problems "$ETC/agent.env" "$ETC/ops.env")"; then pass "the agent's file holds AGENT_KEY, ANTHROPIC_API_KEY, HTTPS_PROXY only, and none of the ops values"
else fail "the agent's file is clean" "$out"; fi
names="$(sed 's/=.*//' "$ETC/agent.env" | tr '\n' ' ')"
if [ "$names" = "AGENT_KEY ANTHROPIC_API_KEY HTTPS_PROXY " ]; then pass "agent.env names: $names"; else fail "agent.env names" "$names"; fi
cp "$ETC/agent.env" "$WORK/agent.bad"; grep '^APPROVAL_TOKEN=' "$ETC/ops.env" >>"$WORK/agent.bad"
if out="$(cb_agent_env_problems "$WORK/agent.bad" "$ETC/ops.env")"; then red_missed "the approval token in the agent's file"
else red_caught "the approval token in the agent's file" "$(echo "$out" | head -1 | sed 's/^[^:]*: //; s/ does not.*//')"; fi
if runuser -u "$CB_AGENT_USER" -- test -r "$ETC/ops.env"; then fail "the agent user cannot read ops.env"; else pass "the agent user cannot read ops.env"; fi
if runuser -u "$CB_OPS_USER" -- test -r "$ETC/agent.env"; then fail "the ops user cannot read agent.env"; else pass "the ops user cannot read agent.env"; fi
leak=0
for u in clockbot-agent.service clockbot-egress.service clockbot-dashboard.service; do
    if tr '\0' '\n' <"/proc/$(main_pid "$u")/environ" | grep -Eq '^(APPROVAL_TOKEN|ALERT_WEBHOOK_TOKEN|PLATFORM_KEY|VERCEL_TOKEN)='; then leak=1; fail "$u holds no ops secret in its environment"; fi
done
[ "$leak" = 0 ] && pass "the agent, egress and dashboard processes hold no ops secret in their environment (names checked)"
listing="$(runuser -u "$CB_AGENT_USER" -- sudo -n -l 2>&1 </dev/null)"
if echo "$listing" | grep -Eqi 'may run the following|NOPASSWD|\(root\)|\(ALL'; then fail "sudo -n -l as $CB_AGENT_USER lists nothing" "it lists a command"; else pass "sudo -n -l as $CB_AGENT_USER lists nothing"; fi

# ---- property 2: sudoers ----------------------------------------------------------------------------------------------------------
say "property 2: the sudoers file"
PYTHONPATH="$OPT/app" PYTHONDONTWRITEBYTECODE=1 "$OPT/venv/bin/python" -m clockbot.drivers.sudoers "$WORK/clockbot.yaml" --user "$CB_OPS_USER" --systemctl /usr/bin/systemctl >"$WORK/sudoers.render" 2>/dev/null
if cmp -s "$WORK/sudoers.render" "$SUDOERS"; then pass "$SUDOERS is exactly what clockbot.drivers.sudoers renders from the file"
else fail "$SUDOERS is what the renderer gives" "$(diff "$WORK/sudoers.render" "$SUDOERS" | head -3 | tr '\n' '|')"; fi
grants="$(grep -v '^#' "$SUDOERS" | grep -c .)"
if [ "$grants" = 1 ] && grep -q "^$CB_OPS_USER ALL=(root) NOPASSWD: /usr/bin/systemctl restart $UNIT\$" "$SUDOERS"; then pass "one grant line: $CB_OPS_USER may restart $UNIT, nothing else"
else fail "one grant line for $UNIT" "$grants line(s)"; fi
if visudo -cf "$SUDOERS" >/dev/null; then pass "visudo -cf accepts it"; else fail "visudo -cf accepts it"; fi
if out="$(cb_mode_problems "$SUDOERS" 440 root root)"; then pass "$SUDOERS is 0440 root:root"; else fail "$SUDOERS is 0440 root:root" "$out"; fi
extra=""
for f in /etc/sudoers /etc/sudoers.d/*; do
    { [ -f "$f" ] && [ "$f" != "$SUDOERS" ]; } || continue
    if grep -Ev '^[[:space:]]*#' "$f" | grep -Eq "(^|[[:space:],=!])($CB_OPS_USER|$CB_AGENT_USER|$CB_EGRESS_USER|$CB_DASH_USER)([[:space:],]|\$)"; then extra="$extra $f"; fi
done
if [ -z "$extra" ]; then pass "no other sudoers file names a Clockbot user"; else fail "no other sudoers file names a Clockbot user" "$extra"; fi
printf '%s ALL=(root) NOPASSWD: /usr/bin/systemctl restart *\n' "$CB_OPS_USER" >"$WORK/wide.sudoers"
visudo_says="$(visudo -cf "$WORK/wide.sudoers" >/dev/null 2>&1 && echo accepts || echo refuses)"
if cb_sudoers_check "$WORK/wide.sudoers" "$CB_OPS_USER" >/dev/null 2>&1; then red_missed "a wildcard 'restart *' line"
else red_caught "a wildcard 'restart *' line" "visudo -cf alone $visudo_says it; the shape gate refuses it"; fi
if runuser -u "$CB_OPS_USER" -- sudo -n -l /usr/bin/systemctl restart "$UNIT" >/dev/null 2>&1 </dev/null; then pass "sudo policy allows $CB_OPS_USER: systemctl restart $UNIT"; else fail "sudo policy allows $CB_OPS_USER: systemctl restart $UNIT"; fi
for cmd in "restart ssh.service" "restart sshd.service" "stop $UNIT" "restart clockbot-undeclared.service" "restart $UNIT ssh.service"; do
    # shellcheck disable=SC2086
    if runuser -u "$CB_OPS_USER" -- sudo -n -l /usr/bin/systemctl $cmd >/dev/null 2>&1 </dev/null; then fail "sudo refuses $CB_OPS_USER: systemctl $cmd" "it allows it"; else pass "sudo refuses $CB_OPS_USER: systemctl $cmd"; fi
done
if runuser -u "$CB_OPS_USER" -- sudo -n /usr/bin/systemctl restart clockbot-undeclared-probe.service >/dev/null 2>&1 </dev/null; then
    fail "a restart of an undeclared unit by $CB_OPS_USER is refused by sudo" "it ran"
else pass "a restart of an undeclared unit by $CB_OPS_USER is refused by sudo (the real command, not the policy question)"; fi
if runuser -u "$CB_AGENT_USER" -- sudo -n /usr/bin/systemctl restart "$UNIT" >/dev/null 2>&1 </dev/null; then fail "the agent user cannot restart $UNIT itself"; else pass "the agent user cannot restart $UNIT itself"; fi

# ---- property 4: the setup file ---------------------------------------------------------------------------------------------------
say "property 4: the setup file"
if out="$(cb_mode_problems "$ETC/clockbot.yaml" 640 root "$CB_OPS_USER")"; then pass "$ETC/clockbot.yaml is 0640 root:$CB_OPS_USER"; else fail "$ETC/clockbot.yaml is 0640 root:$CB_OPS_USER" "$out"; fi
if runuser -u "$CB_OPS_USER" -- test -r "$ETC/clockbot.yaml"; then pass "the ops user reads it"; else fail "the ops user reads it"; fi
for u in "$CB_AGENT_USER" "$CB_EGRESS_USER" "$CB_DASH_USER" nobody; do
    if runuser -u "$u" -- test -r "$ETC/clockbot.yaml" 2>/dev/null; then fail "$u cannot read the setup file"; else pass "$u cannot read the setup file"; fi
done
chmod 644 "$ETC/clockbot.yaml"
if runuser -u nobody -- test -r "$ETC/clockbot.yaml"; then red_caught "a world-readable setup file" "nobody reads it; $(cb_mode_problems "$ETC/clockbot.yaml" 640 root "$CB_OPS_USER")"
else red_missed "a world-readable setup file was not readable by nobody"; fi
chmod 640 "$ETC/clockbot.yaml"
v="$(as_agent GET /v1/profile)"
case "$v" in
    "200 "*) pass "the agent reads GET /v1/profile (200)" ;;
    "404 "*|"405 "*) echo "NOTE  GET /v1/profile is not in this build (lane p7-R, not merged here): it answers ${v%% *}; the agent cannot read the file from disk either" ;;
    *) fail "the agent reads GET /v1/profile" "$(echo "$v" | cut -c1-120)" ;;
esac
v="$(as_agent GET /v1/flags)"
case "$v" in "200 "*|"503 "*) pass "control: the ops API accepts the agent's key (${v%% *})" ;; *) fail "control: the ops API accepts the agent's key" "$(echo "$v" | cut -c1-120)" ;; esac
v="$(runuser -u "$CB_AGENT_USER" -- "$SYS_PY" "$WORK/call.py" - X X X GET "http://127.0.0.1:$OPS_PORT/v1/flags")"
case "$v" in "401 "*) pass "control: without the key the same route answers 401" ;; *) fail "control: without the key the route answers 401" "$(echo "$v" | cut -c1-120)" ;; esac

# ---- property 5: hardening ----------------------------------------------------------------------------------------------------------
say "property 5: hardening"
for u in clockbot-agent.service clockbot-egress.service clockbot-dashboard.service; do
    got="$(systemctl show "$u" -p NoNewPrivileges -p ProtectSystem -p ProtectHome -p PrivateTmp | sort | tr '\n' ' ')"
    if [ "$got" = "NoNewPrivileges=yes PrivateTmp=yes ProtectHome=yes ProtectSystem=strict " ]; then pass "$u: NoNewPrivileges, ProtectSystem=strict, ProtectHome, PrivateTmp are in force"
    else fail "$u: hardening in force" "$got"; fi
done
got="$(systemctl show clockbot-opsapi.service -p NoNewPrivileges --value)"
if [ "$got" = no ]; then pass "clockbot-opsapi.service: NoNewPrivileges is off (sudo is setuid), by design"; else fail "ops unit NoNewPrivileges" "$got"; fi
got="$(systemctl show clockbot-agent.service -p IPAddressDeny --value | tr '\n' ' ')"
case "$got" in *"0.0.0.0/0"*) pass "clockbot-agent.service: IPAddressDeny=any is in force" ;; *) fail "agent IPAddressDeny" "$got" ;; esac

# ---- the ops API ---------------------------------------------------------------------------------------------------------------------
say "the ops API, the probe, the restart"
v="$(open_get "http://127.0.0.1:$OPS_PORT/health")"
case "$v" in "200 "*) pass "the ops API is healthy (GET /health 200)" ;; *) fail "the ops API is healthy" "$v" ;; esac
out="$(runuser -u "$CB_OPS_USER" -- env PYTHONPATH="$OPT/app" PYTHONDONTWRITEBYTECODE=1 CLOCKBOT_HOST_DRIVERS=1 CLOCKBOT_PROFILE="$ETC/clockbot.yaml" "$OPT/venv/bin/python" "$WORK/reading.py" web.up 2>&1)"
echo "     $out"
case "$out" in "web.up 1"*) pass "the built-in probe reads $UNIT up (web.up 1)" ;; *) fail "the built-in probe reads $UNIT up" "$out" ;; esac
v="$(open_get "http://127.0.0.1:$OPS_PORT/v1/state")"
case "$v" in "200 "*restart_web*auto*|"200 "*auto*restart_web*) pass "the ops API runs the file: restart_web is auto" ;; *) fail "the ops API runs the file (restart_web auto)" "$(echo "$v" | cut -c1-200)" ;; esac
v="$(open_get "http://127.0.0.1:$DASH_PORT/health")"
case "$v" in "200 "*) pass "the dashboard answers on 127.0.0.1:$DASH_PORT" ;; *) fail "the dashboard answers on 127.0.0.1:$DASH_PORT" "$v" ;; esac

# ---- property 6: a second install -------------------------------------------------------------------------------------------------
say "property 6: a second install changes nothing"
before_sum="$(tree_sum)"; before_pids="$(pids)"
if bash "$HOSTDIR/install.sh" "$WORK/clockbot.yaml" >"$WORK/install2.out" 2>&1; then pass "the second install.sh run ended 0"; else fail "the second install.sh run ended 0" "$(tail -3 "$WORK/install2.out" | tr '\n' '|')"; fi
after_sum="$(tree_sum)"; after_pids="$(pids)"
if [ "$before_sum" = "$after_sum" ]; then pass "the second run changed no file under $ETC, $OPT, the sudoers file or the units"; else fail "the second run changed no file" "$before_sum != $after_sum"; fi
if [ "$before_pids" = "$after_pids" ]; then pass "the second run restarted no service (same main pids and start times)"
else fail "the second run restarted no service" "$(diff <(echo "$before_pids") <(echo "$after_pids") | head -4 | tr '\n' '|')"; fi
if grep -Eq "making|copying|installing|starting" "$WORK/install2.out"; then fail "the second run says it changed nothing" "$(grep -E 'making|copying|installing|starting' "$WORK/install2.out" | head -2 | tr '\n' '|')"
else pass "the second run printed no making, copying, installing or starting line"; fi
cp "$ETC/agent.env" "$WORK/agent.keep"
printf 'version: 1\napp: {name: x}\nservices: [broken\n' >"$WORK/broken.yaml"
before_sum="$(tree_sum)"
if bash "$HOSTDIR/install.sh" "$WORK/broken.yaml" >"$WORK/install3.out" 2>&1; then fail "install.sh refuses a setup file that does not load" "it ended 0"; else pass "install.sh refuses a setup file that does not load (exit non-zero)"; fi
if [ "$before_sum" = "$(tree_sum)" ]; then pass "and the refused install changed nothing"; else fail "the refused install changed something"; fi
chmod 644 "$ETC/clockbot.yaml"
bash "$HOSTDIR/install.sh" "$WORK/clockbot.yaml" >"$WORK/install3b.out" 2>&1
if out="$(cb_mode_problems "$ETC/clockbot.yaml" 640 root "$CB_OPS_USER")"; then pass "install.sh puts a loosened setup file back to 0640 root:$CB_OPS_USER"; else fail "install.sh repairs the setup file's mode" "$out"; fi
cmp -s "$ETC/agent.env" "$WORK/agent.keep" && pass "the keys were kept across the runs" || fail "the keys were kept across the runs"
wait_app

# ---- restart in auto -------------------------------------------------------------------------------------------------------------------
say "a restart through the ops API (agent key, restart_web in auto, web stateless)"
wait_app || fail "$UNIT answers 200 before the test"
before="$(main_pid "$UNIT")"
wedge
for _ in 1 2 3; do alert_firing live0001 >/dev/null; sleep 1; done
ready=0; out=""
for _ in $(seq 1 40); do
    out="$(as_agent POST /v1/check/restart_web '{}')"
    case "$out" in *'"would_run":true'*) ready=1; break ;; esac
    sleep 2
done
echo "     check: $(echo "$out" | cut -c1-240)"
if [ "$ready" = 1 ]; then pass "with $UNIT wedged and the alert firing, the check says would_run true"; else fail "the check says would_run true" "$out"; fi
if [ "$(app_code)" != 200 ]; then pass "$UNIT is wedged before the restart (no 200)"; else fail "$UNIT is wedged before the restart" "it answers"; fi
out="$(as_agent POST /v1/ops/restart_web '{"incident_id":"inc-live-1","idempotency_key":"live-restart-0001","reason":"live check","wait_s":60}')"
echo "     run: $(echo "$out" | cut -c1-240)"
case "$out" in "200 "*'"status":"done"'*) pass "the restart through the ops API ran (status done)" ;; *) fail "the restart through the ops API ran" "$(echo "$out" | cut -c1-300)" ;; esac
if wait_app; then
    after="$(main_pid "$UNIT")"
    if [ -n "$after" ] && [ "$after" != "$before" ]; then pass "$UNIT is back: answers 200, new main pid ($before -> $after)"; else fail "$UNIT is back with a new main pid" "$before -> $after"; fi
else fail "$UNIT is back" "no 200"; fi

say "the same action in watch"
write_setup watch
if bash "$HOSTDIR/install.sh" "$WORK/clockbot.yaml" >"$WORK/install4.out" 2>&1; then pass "install.sh took the changed file (restart_web watch)"; else fail "install.sh took the changed file" "$(tail -3 "$WORK/install4.out" | tr '\n' '|')"; fi
wait_app
before="$(main_pid "$UNIT")"
wedge
for _ in 1 2 3; do alert_firing live0002 >/dev/null; sleep 1; done
out=""
for _ in $(seq 1 40); do
    out="$(as_agent POST /v1/check/restart_web '{}')"
    case "$out" in *'"name":"trigger","state":"met"'*) break ;; esac
    sleep 2
done
echo "     check: $(echo "$out" | cut -c1-240)"
case "$out" in *'"name":"trigger","state":"met"'*) pass "$UNIT is wedged again and the check sees the trigger met" ;; *) fail "the check sees the trigger met" "$(echo "$out" | cut -c1-300)" ;; esac
case "$out" in *'"would_run":false'*'"mode":"watch"'*) pass "in watch the check answers would_run false (mode watch)" ;; *) fail "in watch the check answers would_run false" "$(echo "$out" | cut -c1-300)" ;; esac
out="$(as_agent POST /v1/ops/restart_web '{"incident_id":"inc-live-2","idempotency_key":"live-restart-0002","reason":"live check"}')"
case "$out" in "409 "*mode_watch*) pass "in watch the run is refused (mode_watch)" ;; *) fail "in watch the run is refused" "$(echo "$out" | cut -c1-300)" ;; esac
if [ "$(main_pid "$UNIT")" = "$before" ] && [ "$(app_code)" != 200 ]; then pass "$UNIT was not touched in watch (same pid, still wedged)"; else fail "$UNIT was not touched in watch"; fi
kill -CONT "$before" 2>/dev/null
out="$(as_agent POST /v1/ops/restart_other '{"incident_id":"inc-live-3","idempotency_key":"live-restart-0003"}')"
case "$out" in "404 "*unknown_op*) pass "the ops API refuses an action nobody declared (404 unknown_op)" ;; *) fail "the ops API refuses an undeclared action" "$(echo "$out" | cut -c1-200)" ;; esac
write_setup auto
bash "$HOSTDIR/install.sh" "$WORK/clockbot.yaml" >/dev/null 2>&1
wait_app

# ---- property 3: the network ----------------------------------------------------------------------------------------------------------
say "property 3: the agent reaches the ops API and the egress proxy, nothing else"
HOST_IP="$(hostname -I 2>/dev/null | awk '{print $1}')"
TARGETS="127.0.0.1 $APP_PORT the sample app's port (listens on 127.0.0.1)
127.0.0.1 $WIDE_PORT an app that listens on every address, via 127.0.0.1
127.0.0.2 $WIDE_PORT the same app via 127.0.0.2"
[ -z "$HOST_IP" ] || TARGETS="$TARGETS
$HOST_IP $WIDE_PORT the same app via the host's address $HOST_IP"
TARGETS="$TARGETS
1.1.1.1 443 the internet (1.1.1.1:443)"
check_agent_net() {   # check_agent_net blocked|open
    local want=$1 host port label r
    while read -r host port label; do
        r="$(conn "$CB_AGENT_USER" "$host" "$port")"
        if [ "$want" = blocked ]; then
            if [ "$r" = refused ]; then pass "as $CB_AGENT_USER: $label: $r"; else fail "as $CB_AGENT_USER: $label is refused" "$r"; fi
        else
            case "$host" in 1.1.1.1) continue ;; esac     # the internet may or may not be there from this bed
            if [ "$r" = connected ]; then echo "RED   known-bad shown: rule dropped, as $CB_AGENT_USER: $label: it connects"; else fail "rule dropped: $label connects" "$r"; fi
        fi
    done <<<"$TARGETS"
}
for pair in "the ops API:$OPS_PORT" "the egress proxy:$EGRESS_PORT"; do
    r="$(conn "$CB_AGENT_USER" 127.0.0.1 "${pair##*:}")"
    if [ "$r" = connected ]; then pass "as $CB_AGENT_USER: ${pair%%:*} (127.0.0.1:${pair##*:}) connects"; else fail "as $CB_AGENT_USER: ${pair%%:*} connects" "$r"; fi
done
check_agent_net blocked
r="$(conn "$CB_OPS_USER" 127.0.0.1 "$APP_PORT")"; if [ "$r" = connected ]; then pass "control: as $CB_OPS_USER the sample app's port connects"; else fail "control: the ops user reaches the app's port" "$r"; fi
r="$(conn nobody 127.0.0.1 "$WIDE_PORT")"; if [ "$r" = connected ]; then pass "control: as nobody the all-address app connects (the rule is per user)"; else fail "control: nobody reaches the all-address app" "$r"; fi
v="$(runuser -u "$CB_AGENT_USER" -- "$SYS_PY" "$WORK/connect_proxy.py" "$EGRESS_PORT" example.com:443 2>&1)"
case "$v" in *" 403 "*) pass "through the egress proxy a CONNECT to example.com:443 is refused ($v)" ;; *) fail "the egress proxy refuses example.com:443" "$v" ;; esac
v="$(runuser -u "$CB_AGENT_USER" -- "$SYS_PY" "$WORK/connect_proxy.py" "$EGRESS_PORT" api.anthropic.com:443 2>&1)"
case "$v" in
    *" 200 "*) pass "through the egress proxy a CONNECT to api.anthropic.com:443 is allowed and connected ($v)" ;;
    *" 502 "*) pass "through the egress proxy a CONNECT to api.anthropic.com:443 is allowed (the proxy found no route out from this bed: $v)" ;;
    *) fail "the egress proxy allows api.anthropic.com:443" "$v" ;;
esac
nft delete table inet clockbot
check_agent_net open
nft -f "$ETC/firewall.nft"
check_agent_net blocked
if nft list table inet clockbot >/dev/null 2>&1; then pass "the rule is back (nft -f $ETC/firewall.nft)"; else fail "the rule is back"; fi
kill "$LISTENER" 2>/dev/null; LISTENER=""

# ================================================================================================ uninstall
say "uninstall"
if bash "$HOSTDIR/uninstall.sh" --purge-data >"$WORK/uninstall.out" 2>&1; then pass "uninstall.sh ran to the end"; else fail "uninstall.sh ran to the end" "$(tail -4 "$WORK/uninstall.out" | tr '\n' '|')"; fi
INSTALLED=0
sed 's/^/     /' "$WORK/uninstall.out"
left=""
for p in "$OPT" "$ETC" "$SUDOERS" /var/lib/clockbot-ops /var/lib/clockbot-agent $(for u in $CB_UNITS; do echo "$UNIT_DIR/$u"; done); do
    [ ! -e "$p" ] || left="$left $p"
done
for u in $CB_OPS_USER $CB_AGENT_USER $CB_EGRESS_USER $CB_DASH_USER; do
    ! id -u "$u" >/dev/null 2>&1 || left="$left user:$u"
    ! getent group "$u" >/dev/null || left="$left group:$u"
done
! nft list table inet clockbot >/dev/null 2>&1 || left="$left nft-table"
for u in $CB_UNITS; do [ "$(systemctl show -p LoadState --value "$u")" != loaded ] || left="$left loaded:$u"; done
for port in "$OPS_PORT" "$AGENT_PORT" "$EGRESS_PORT" "$DASH_PORT"; do ss -ltnH "sport = :$port" | grep -q . && left="$left listening:$port"; done
if [ -z "$left" ]; then pass "a check after uninstall finds no unit, user, group, sudoers file, firewall table, /opt/clockbot, /etc/clockbot or listener"
else fail "uninstall left nothing" "$left"; fi
mkdir -p "$OPT"
if cb_leftovers "$ETC" "$OPT" "$UNIT_DIR" "$SUDOERS" >/dev/null; then red_missed "a leftover /opt/clockbot"; else red_caught "a leftover /opt/clockbot is found by the same check"; fi
rmdir "$OPT"
if [ -e "$ASIDE" ]; then mv "$ASIDE" "$ETC"; fi
if [ -f "$ETC/ops.env" ] && [ -f "$ETC/agent.env" ]; then pass "the bed's own $ETC (ops.env, agent.env) is back"; else fail "the bed's own $ETC is back"; fi
if wait_app; then pass "the bed's $UNIT answers 200"; else fail "the bed's $UNIT answers 200"; fi
if [ -f /etc/sudoers.d/clockbot ] && id cbops >/dev/null 2>&1 && id cbagent >/dev/null 2>&1; then pass "the bed's own sudoers file and users are untouched"; else fail "the bed's own sudoers file and users are untouched"; fi

echo
if [ "$fails" = 0 ]; then echo "ALL PASS"; else echo "$fails FAIL"; fi
exit "$fails"
