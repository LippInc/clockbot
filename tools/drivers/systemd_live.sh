#!/usr/bin/env bash
# Live check of the systemd driver and its generated sudoers line, on any Linux host that runs systemd and has the
# test bed provisioned (tools/hostbed/provision.sh: users cbops, cbagent, cbsample and cb-sample-web.service).
# Run as root, on a test machine only (it installs a sudoers file for the length of the run and makes five small
# probe units named <prefix>-*):
#   LIVE_PREFIX=mytest CLOCKBOT_LIVE_PY=/path/to/python bash tools/drivers/systemd_live.sh
# Prints PASS or FAIL per line; the last line is `systemd_live: ALL PASS` or `systemd_live: <n> FAIL`; the exit code is
# non-zero on any FAIL (2 when it could not start). It prints no secret value.
#
# What it does: renders the sudoers file for tests/drivers/fixtures/systemd-two.yaml, installs it through
# `visudo -cf` as /etc/sudoers.d/<prefix>-live (removed on exit), then drives the units through the driver as cbops
# (restart works and waits for the page; ssh.service and the read-only unit are refused; state() matches systemctl;
# a crash-looping unit, one that hit its start limit, a masked unit and a oneshot unit read as they must; the folder
# check and compress_logs run for real, and a kill stops a big compress with the original whole), as cbagent (the
# restart is refused) and as root (a glob target is refused before any call). Last it removes its units and its
# sudoers file and runs tools/hostbed/check.sh.
#
# The repo must be readable by cbops (the python runs as cbops): not under /root. Python needs pydantic, PyYAML and
# httpx: set CLOCKBOT_LIVE_PY to a python that has them and that cbops can run, or the script builds a venv in
# /opt/clockbot-live-venv from the pinned lines of requirements.txt (needs network the first time only).
# LIVE_PREFIX (default clockbot-live) names the probe units and the sudoers file; LIVE_BIG_MB (default 128) sizes the
# file of the kill probe.

REPO=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)
FIXTURE=$REPO/tests/drivers/fixtures/systemd-two.yaml
LIVE_PY_FILE=$REPO/tools/drivers/systemd_live.py
PREFIX=${LIVE_PREFIX:-clockbot-live}
LIVE=/etc/sudoers.d/$PREFIX-live
STAGE=/etc/sudoers.d/.$PREFIX-live.new
UNIT_DIR=/etc/systemd/system
VENV=/opt/clockbot-live-venv
CHECK_SH=${HOSTBED_CHECK:-$REPO/tools/hostbed/check.sh}

fails=0
pass() { echo "PASS  $1"; }
fail() { echo "FAIL  $1${2:+  ($2)}"; fails=$((fails + 1)); }

# ---- guards: root, systemd, the bed's users and unit, a repo cbops can read ----------------------------------------------
if [ "$(id -u)" -ne 0 ]; then
    echo "systemd_live.sh must run as root" >&2
    exit 2
fi
if ! echo "$PREFIX" | grep -Eq '^[a-z][a-z0-9-]{1,30}$'; then
    echo "LIVE_PREFIX must be lower-case letters, digits and '-' (2 to 31 characters)" >&2
    exit 2
fi
if [ ! -d /run/systemd/system ]; then
    echo "this host is not running systemd (no /run/systemd/system)" >&2
    exit 2
fi
for u in cbops cbagent; do
    id -u "$u" >/dev/null 2>&1 || { echo "user $u is missing: run tools/hostbed/provision.sh first" >&2; exit 2; }
done
systemctl cat cb-sample-web.service >/dev/null 2>&1 || { echo "cb-sample-web.service is missing: run tools/hostbed/provision.sh first" >&2; exit 2; }
[ -f "$FIXTURE" ] || { echo "missing $FIXTURE" >&2; exit 2; }
if ! runuser -u cbops -- test -r "$LIVE_PY_FILE" || ! runuser -u cbops -- test -r "$REPO/clockbot/__init__.py"; then
    echo "the user cbops cannot read $REPO: copy the repo to a folder it can read (for example /srv/<name>/repo)" >&2
    exit 2
fi
for existing in "$LIVE" "$STAGE" "$UNIT_DIR/$PREFIX-crash.service"; do
    [ -e "$existing" ] && { echo "$existing exists: another run is in progress, or pick another LIVE_PREFIX" >&2; exit 2; }
done

WORK=$(mktemp -d /tmp/clockbot-live.XXXXXX) || exit 2
chmod 755 "$WORK"
UNITS="crash burst oneshot oom oomf oomj oomc oomq1 oomq2 oomq3 glob1 glob2"
JUSER="$PREFIX-j"   # a throwaway user in the systemd-journal group, for the journal run only
cleanup() {
    rm -f "$LIVE" "$STAGE" "/run/$PREFIX-oom.count" "/run/$PREFIX-oomf.count" "/run/$PREFIX-oomj.count"
    userdel "$JUSER" >/dev/null 2>&1
    for n in $UNITS; do
        systemctl stop "$PREFIX-$n.service" >/dev/null 2>&1
        systemctl reset-failed "$PREFIX-$n.service" >/dev/null 2>&1
        rm -f "$UNIT_DIR/$PREFIX-$n.service"
    done
    systemctl unmask "$PREFIX-masked.service" >/dev/null 2>&1
    rm -f "$UNIT_DIR/$PREFIX-masked.service"
    systemctl daemon-reload >/dev/null 2>&1
    rm -rf "$WORK"
}
trap cleanup EXIT

# ---- python with the driver's dependencies ----------------------------------------------------------------------------
PY=${CLOCKBOT_LIVE_PY:-}
if [ -z "$PY" ]; then
    if python3 -c 'import pydantic, yaml, httpx' >/dev/null 2>&1; then
        PY=$(command -v python3)
    else
        if [ ! -x "$VENV/bin/python" ]; then
            python3 -m venv "$VENV" || { echo "could not create $VENV (python3-venv missing?)" >&2; exit 2; }
            # shellcheck disable=SC2046
            "$VENV/bin/pip" install -q $(grep -E '^(httpx|httpcore|pydantic|PyYAML)==' "$REPO/requirements.txt") \
                || { echo "pip install failed (no network?): set CLOCKBOT_LIVE_PY instead" >&2; exit 2; }
        fi
        PY=$VENV/bin/python
    fi
fi
runuser -u cbops -- "$PY" -c 'import pydantic, yaml, httpx' >/dev/null 2>&1 \
    || { echo "cbops cannot run $PY with pydantic, PyYAML and httpx: set CLOCKBOT_LIVE_PY to a python it can run" >&2; exit 2; }
export PYTHONDONTWRITEBYTECODE=1
export PYTHONPATH=$REPO

# ---- the probe units ---------------------------------------------------------------------------------------------------
mkunit() { cat > "$UNIT_DIR/$PREFIX-$1.service"; }
mkunit crash <<EOF
[Unit]
Description=live probe: a crash loop (exits after 1 s, restarts after 1 s)
StartLimitIntervalSec=0
[Service]
ExecStart=/bin/sh -c 'sleep 1; exit 1'
Restart=always
RestartSec=1
EOF
mkunit burst <<EOF
[Unit]
Description=live probe: a crash loop that hits the start limit
[Service]
ExecStart=/bin/false
Restart=always
RestartSec=100ms
EOF
mkunit oneshot <<EOF
[Unit]
Description=live probe: a oneshot unit that stays active
[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/bin/true
EOF
cat > "$WORK/oom_unit.py" <<'PYUNIT'
import os
import sys
import time

go, count = sys.argv[1], sys.argv[2]
while not os.path.exists(go):
    time.sleep(0.1)
with open(count, "a") as f:
    f.write("x")
if len(open(count).read()) == 1:
    hog = [bytearray(1 << 20) for _ in range(400)]   # past MemoryMax: the kernel kills it, systemd restarts it
time.sleep(100000)
PYUNIT
# waits for a go file the ops user makes, then allocates past its limit on the first start only (a count file in /run),
# then sleeps: an OOM kill and an automatic restart, seen by the ops run from the first reading
mkunit oom <<EOF
[Unit]
Description=live probe: killed for memory once, then restarted by systemd
StartLimitIntervalSec=0
[Service]
ExecStart=/usr/bin/python3 $WORK/oom_unit.py $WORK/logs-own/oom.go /run/$PREFIX-oom.count
MemoryMax=30M
MemorySwapMax=0
Restart=on-failure
RestartSec=3
EOF
# the same kill with systemd's DEFAULT RestartSec (100 ms): Result is back to success before any reading (MEASURED, 259).
# oomf is read by the ops user (no journal access), oomj by the throwaway journal user
for n in oomf oomj; do
    mkunit "$n" <<EOF
[Unit]
Description=live probe: killed for memory once, restarted at the default RestartSec
StartLimitIntervalSec=0
[Service]
ExecStart=/usr/bin/python3 $WORK/oom_unit.py $WORK/go/$n.go /run/$PREFIX-$n.count
MemoryMax=30M
MemorySwapMax=0
Restart=on-failure
EOF
done
# OOMPolicy=continue: a CHILD is killed for memory and the unit goes on (no restart, Result stays success): only the
# unit's OOMKills counter shows it (MEASURED, systemd 259)
cat > "$WORK/oomc_unit.py" <<'PYUNIT'
import os
import subprocess
import sys
import time

go = sys.argv[1]


def wait(suffix):
    while not os.path.exists(go + suffix):
        time.sleep(0.1)


def hog():
    subprocess.Popen([sys.executable, "-c", "import time; x = [bytearray(1 << 20) for _ in range(400)]; time.sleep(100)"])


if os.path.exists(go + ".bounced"):      # the second life, after the unit exited and systemd started it again
    wait(".again")
    hog()
    time.sleep(100000)
wait("")
hog()
wait(".bounce")                          # then end the first life: systemd starts the unit again (OOMKills back to 0)
open(go + ".bounced", "w").close()
sys.exit(0)
PYUNIT
mkunit oomc <<EOF
[Unit]
Description=live probe: a child is killed for memory, the unit goes on (OOMPolicy=continue)
[Service]
ExecStart=/usr/bin/python3 $WORK/oomc_unit.py $WORK/go/oomc.go
MemoryMax=30M
MemorySwapMax=0
OOMPolicy=continue
Restart=always
EOF
# N7-L1: two starts inside one wall-clock second. Life 1 waits for a go file and exits; life 2 starts 100 ms later, has a child
# killed for memory, lives 0.4 s and exits; life 3 starts 100 ms after that (the same second, OOMKills 1 again) and stays.
# One unit per attempt (the timing may miss a second boundary), each with its own go file.
cat > "$WORK/oomq_unit.py" <<'PYUNIT'
import os
import subprocess
import sys
import time

go = sys.argv[1]
while not os.path.isdir(os.path.dirname(go)):    # the script makes the go folder after it starts the units
    time.sleep(0.05)
with open(go + ".lives", "a") as f:
    f.write("x")
n = len(open(go + ".lives").read())


def hog():   # the child is the one the kernel picks (a parent killed instead would restart the unit again)
    subprocess.Popen([sys.executable, "-c", "import time; open('/proc/self/oom_score_adj', 'w').write('1000'); x = [bytearray(1 << 20) for _ in range(400)]; time.sleep(100)"])


if n == 1:
    while not os.path.exists(go):
        time.sleep(0.01)
    sys.exit(0)
hog()
if n == 2:
    time.sleep(0.4)
    sys.exit(0)
time.sleep(100000)
PYUNIT
for n in oomq1 oomq2 oomq3; do
    mkunit "$n" <<EOF
[Unit]
Description=live probe: two starts inside one second, a child killed for memory in each (OOMPolicy=continue)
StartLimitIntervalSec=0
[Service]
ExecStart=/usr/bin/python3 $WORK/oomq_unit.py $WORK/go/$n.go
MemoryMax=30M
MemorySwapMax=0
OOMPolicy=continue
Restart=always
EOF
done
for n in glob1 glob2; do
    mkunit "$n" <<EOF
[Unit]
Description=live probe: a unit a glob target would reach
[Service]
ExecStart=/bin/sleep 100000
EOF
done
systemctl daemon-reload
systemctl mask "$PREFIX-masked.service" >/dev/null 2>&1
systemctl start "$PREFIX-crash.service" "$PREFIX-burst.service" "$PREFIX-oneshot.service" "$PREFIX-oom.service" "$PREFIX-oomf.service" "$PREFIX-oomj.service" "$PREFIX-oomc.service" "$PREFIX-oomq1.service" "$PREFIX-oomq2.service" "$PREFIX-oomq3.service" \
    "$PREFIX-glob1.service" "$PREFIX-glob2.service" >/dev/null 2>&1 || true

# ---- folders for the check and the compress runs --------------------------------------------------------------------------
install -d -m 0755 -o cbops -g cbops "$WORK/logs-own" "$WORK/logs-kill"
install -d -m 0300 -o cbops -g cbops "$WORK/logs-noread"   # writable and enterable, but it cannot be listed
install -d -m 1777 "$WORK/go"
if getent group systemd-journal >/dev/null 2>&1; then
    useradd --system --no-create-home --shell /usr/sbin/nologin -G systemd-journal "$JUSER" >/dev/null 2>&1 || JUSER=""
else
    JUSER=""
fi
install -d -m 0700 -o root -g root "$WORK/logs-root"

# ---- render and install the sudoers file -----------------------------------------------------------------------------------
if ! "$PY" -m clockbot.drivers.sudoers "$FIXTURE" --user cbops > "$WORK/sudoers.out" 2> "$WORK/sudoers.err"; then
    fail "the sudoers file renders" "$(head -c 300 "$WORK/sudoers.err")"
    exit 1
fi
want="cbops ALL=(root) NOPASSWD: /usr/bin/systemctl restart cb-sample-web.service"
if [ "$(grep -v '^#' "$WORK/sudoers.out")" = "$want" ]; then
    pass "the rendered file holds exactly one grant line, for the restart-targeted unit only"
else
    fail "the rendered file holds exactly one grant line, for the restart-targeted unit only" \
        "$(grep -v '^#' "$WORK/sudoers.out" | head -c 300)"
fi
if grep -q 'systemd-journald.service' "$WORK/sudoers.out"; then
    fail "the read-only unit never appears in the rendered file"
else
    pass "the read-only unit never appears in the rendered file"
fi

# visudo -cf checks syntax only: it accepts a wildcard grant. The renderer's own check is the content gate.
printf 'cbops ALL=(root) NOPASSWD: /usr/bin/systemctl restart *\n' > "$WORK/wide.out"
if "$PY" -c 'import sys; from clockbot.drivers.sudoers import check_grant_line; check_grant_line(open(sys.argv[1]).read().strip())' \
    "$WORK/wide.out" >/dev/null 2>&1; then
    fail "the renderer's check refuses a wildcard grant"
elif visudo -cf "$WORK/wide.out" >/dev/null 2>&1; then
    pass "a wildcard grant: visudo -cf accepts it (syntax only), the renderer's check refuses it"
else
    pass "a wildcard grant is refused by the renderer's check (this visudo refuses it too)"
fi
rm -f "$WORK/wide.out"
# the generator must not write a grant for any program but systemctl, whatever --systemctl says
if "$PY" -m clockbot.drivers.sudoers "$FIXTURE" --user cbops --systemctl /bin/bash >/dev/null 2>&1; then
    fail "the generator refuses --systemctl /bin/bash"
else
    pass "the generator refuses --systemctl /bin/bash (a grant must name systemctl)"
fi

install -m 0440 -o root -g root "$WORK/sudoers.out" "$STAGE"
if visudo -cf "$STAGE" >/dev/null 2>&1; then
    pass "visudo -cf accepts the rendered file"
    mv "$STAGE" "$LIVE"
else
    fail "visudo -cf accepts the rendered file"
    rm -f "$STAGE"
    exit 1
fi

# ---- the driver, as the ops user, as the agent user and as root ------------------------------------------------------------
ROLES="ops:cbops agent:cbagent root:root"
[ -n "$JUSER" ] && ROLES="ops:cbops journal:$JUSER agent:cbagent root:root"
for role_user in $ROLES; do
    role=${role_user%%:*}
    user=${role_user##*:}
    if [ "$user" = root ]; then
        out=$(cd / && env LIVE_PREFIX="$PREFIX" "$PY" "$LIVE_PY_FILE" "$role" "$FIXTURE" "$WORK" 2>&1)
    else
        out=$(cd / && runuser -u "$user" -- env LIVE_PREFIX="$PREFIX" LIVE_BIG_MB="${LIVE_BIG_MB:-128}" \
            PYTHONPATH="$REPO" PYTHONDONTWRITEBYTECODE=1 "$PY" "$LIVE_PY_FILE" "$role" "$FIXTURE" "$WORK" 2>&1)
    fi
    rc=$?
    echo "$out"
    if [ "$rc" -ne 0 ]; then
        if ! echo "$out" | grep -q '^FAIL'; then
            fail "the $role run (as $user) finished cleanly" "exit $rc and no FAIL line; its output is above"
        else
            fails=$((fails + $(echo "$out" | grep -c '^FAIL')))
        fi
    fi
done

# ---- the bed itself must still pass its own check, without our live sudoers file -----------------------------------------------
rm -f "$LIVE"
if [ -f "$CHECK_SH" ]; then
    if bash "$CHECK_SH"; then
        pass "tools/hostbed/check.sh still passes"
    else
        fail "tools/hostbed/check.sh still passes" "its own FAIL lines are above"
    fi
else
    fail "tools/hostbed/check.sh still passes" "not found at $CHECK_SH (merge the hostbed lane, or set HOSTBED_CHECK)"
fi

echo
if [ "$fails" -eq 0 ]; then
    echo "systemd_live: ALL PASS"
    exit 0
fi
echo "systemd_live: $fails FAIL"
exit 1
