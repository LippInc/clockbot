#!/usr/bin/env bash
# Live check of the systemd driver and its generated sudoers line. Run as root INSIDE the test bed only
# (WSL distro "clockbot-bed", provisioned by tools/hostbed/provision.sh):
#   wsl.exe -d clockbot-bed -u root -- bash /mnt/c/<repo>/tools/drivers/systemd_live.sh
# Prints PASS or FAIL per line; exits non-zero on any FAIL. It prints no secret value.
#
# What it does: renders the sudoers file for tests/drivers/fixtures/systemd-two.yaml, installs it through
# `visudo -cf` as /etc/sudoers.d/clockbot-live (removed on exit), then drives the unit through the driver
# as cbops (restart works; ssh.service and the read-only unit are refused; state() matches systemctl)
# and as cbagent (the restart is refused). Last it removes the live file and runs tools/hostbed/check.sh.
#
# Python: the driver needs pydantic, PyYAML and httpx. Set CLOCKBOT_LIVE_PY to a python that has them, or
# the script builds a venv in /opt/clockbot-live-venv from the pinned lines of requirements.txt (needs
# network the first time only).

REPO=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)
FIXTURE=$REPO/tests/drivers/fixtures/systemd-two.yaml
LIVE=/etc/sudoers.d/clockbot-live
STAGE=/etc/sudoers.d/.clockbot-live.new
VENV=/opt/clockbot-live-venv
CHECK_SH=${HOSTBED_CHECK:-$REPO/tools/hostbed/check.sh}

fails=0
pass() { echo "PASS  $1"; }
fail() { echo "FAIL  $1${2:+  ($2)}"; fails=$((fails + 1)); }

# ---- guards: the bed only -------------------------------------------------------------------------
if [ "$(id -u)" -ne 0 ]; then
    echo "systemd_live.sh must run as root" >&2
    exit 2
fi
if [ "${WSL_DISTRO_NAME:-}" != "clockbot-bed" ]; then
    echo "systemd_live.sh runs only inside the WSL distro clockbot-bed (WSL_DISTRO_NAME is '${WSL_DISTRO_NAME:-}')" >&2
    exit 2
fi
for u in cbops cbagent; do
    id -u "$u" >/dev/null 2>&1 || { echo "user $u is missing: run tools/hostbed/provision.sh first" >&2; exit 2; }
done
systemctl cat cb-sample-web.service >/dev/null 2>&1 || { echo "cb-sample-web.service is missing: run tools/hostbed/provision.sh first" >&2; exit 2; }
[ -f "$FIXTURE" ] || { echo "missing $FIXTURE" >&2; exit 2; }

WORK=$(mktemp -d /tmp/clockbot-live.XXXXXX) || exit 2
chmod 755 "$WORK"
cleanup() {
    rm -f "$LIVE" "$STAGE" "$WORK/live.py" "$WORK/sudoers.out" "$WORK/sudoers.err"
    rmdir "$WORK" 2>/dev/null
}
trap cleanup EXIT

# ---- python with the driver's dependencies ----------------------------------------------------------
PY=${CLOCKBOT_LIVE_PY:-}
if [ -z "$PY" ]; then
    if python3 -c 'import pydantic, yaml, httpx' >/dev/null 2>&1; then
        PY=$(command -v python3)
    else
        if [ ! -x "$VENV/bin/python" ]; then
            python3 -m venv "$VENV" || { echo "could not create $VENV (python3-venv missing?)" >&2; exit 2; }
            # shellcheck disable=SC2046
            "$VENV/bin/pip" install -q $(grep -E '^(httpx|pydantic|PyYAML)==' "$REPO/requirements.txt") \
                || { echo "pip install failed (no network?): set CLOCKBOT_LIVE_PY instead" >&2; exit 2; }
        fi
        PY=$VENV/bin/python
    fi
fi
export PYTHONDONTWRITEBYTECODE=1
export PYTHONPATH=$REPO

# ---- render and install the sudoers file -------------------------------------------------------------
if ! "$PY" -m clockbot.drivers.sudoers "$FIXTURE" --user cbops > "$WORK/sudoers.out" 2> "$WORK/sudoers.err"; then
    fail "the sudoers file renders" "$(head -c 300 "$WORK/sudoers.err")"
    rm -f "$WORK/sudoers.err"
    exit 1
fi
rm -f "$WORK/sudoers.err"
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

install -m 0440 -o root -g root "$WORK/sudoers.out" "$STAGE"
if visudo -cf "$STAGE" >/dev/null 2>&1; then
    pass "visudo -cf accepts the rendered file"
    mv "$STAGE" "$LIVE"
else
    fail "visudo -cf accepts the rendered file"
    rm -f "$STAGE"
    exit 1
fi

# ---- the driver, as the ops user and as the agent user -----------------------------------------------
cat > "$WORK/live.py" <<'PYEOF'
import asyncio
import subprocess
import sys
import urllib.request

from clockbot.drivers.base import default_run
from clockbot.drivers.systemd import SUDO, SYSTEMCTL, SystemdDriver, UnitTarget
from clockbot.opsapi.jobs import CancelToken, StepFailed
from clockbot.profile import load

role, fixture = sys.argv[1], sys.argv[2]
UNIT, RO = "cb-sample-web.service", "systemd-journald.service"
profile = load(fixture)
driver = SystemdDriver(default_run)
fails = 0


def report(ok, name, detail=""):
    global fails
    print(("PASS  " if ok else "FAIL  ") + f"[{role}] " + name + (f"  ({detail})" if detail and not ok else ""))
    fails += 0 if ok else 1


def prop(unit, name):
    out = subprocess.run([SYSTEMCTL, "show", unit, "-p", name, "--value", "--timestamp=unix"],
                         capture_output=True, text=True)
    return out.stdout.strip()


def restart(unit):
    """None when the driver's restart steps all passed, else the failure text."""
    async def go():
        token = CancelToken()
        for step in driver.steps("restart", UnitTarget(unit), {}):
            await step.fn(token)
    try:
        asyncio.run(go())
    except StepFailed as exc:
        return str(exc)
    return None


def policy_refuses(*args):
    rc, _, _ = default_run([SUDO, "-n", "-l", SYSTEMCTL, *args], 20)
    return rc != 0


def web_status():
    try:
        return urllib.request.urlopen("http://127.0.0.1:18080/", timeout=3).status
    except Exception:
        return 0


if role == "ops":
    for sid in ("web", "journal"):
        try:
            t = driver.resolve(profile.services[sid])
            report(True, f"resolve {sid} -> {t.unit}")
        except Exception as exc:
            report(False, f"resolve {sid}", str(exc))
    for sid, unit in (("web", UNIT), ("journal", RO)):
        got = driver.state(profile.services[sid])
        is_active = subprocess.run([SYSTEMCTL, "is-active", unit], capture_output=True, text=True).stdout.strip()
        stamp = prop(unit, "ActiveEnterTimestamp").lstrip("@")
        want_run = 1 if is_active == "active" and prop(unit, "SubState") == "running" else 0
        ok = (got.get("running") == want_run and got.get("oom") == (1 if prop(unit, "Result") == "oom-kill" else 0)
              and (not stamp or got.get("last_change_at") == float(stamp))
              and ("memory_ratio" in got) == (prop(unit, "MemoryMax") not in ("infinity", "")
                                              and prop(unit, "MemoryCurrent") not in ("[not set]", "")))
        report(ok, f"state({sid}) matches systemctl show", f"driver said {got}")
    for c in driver.check(profile.actions["restart_web"], profile.services):
        report(c.ok, f"check: {c.name}", c.detail)
    report(policy_refuses("restart", "ssh.service"), "sudo policy refuses restart of ssh.service")
    report(policy_refuses("restart", RO), f"sudo policy refuses restart of the read-only unit {RO}")
    report(policy_refuses("stop", UNIT), f"sudo policy refuses stop of {UNIT}")
    before = prop(UNIT, "ActiveEnterTimestamp")
    err = restart(UNIT)
    report(err is None, "restart of the declared unit through the driver works", err or "")
    report(prop(UNIT, "ActiveEnterTimestamp") != before, "the unit really has a new start time")
    report(web_status() == 200, "the sample page answers 200 after the restart")
    ro_before = prop(RO, "ActiveEnterTimestamp")
    err = restart(RO)
    report(err is not None and "sudo" in err, f"restart of {RO} through the driver is refused by sudo", err or "it ran")
    report(prop(RO, "ActiveEnterTimestamp") == ro_before, f"{RO} was not restarted")
else:
    before = prop(UNIT, "ActiveEnterTimestamp")
    report(policy_refuses("restart", UNIT), f"sudo policy refuses restart of {UNIT} for the agent user")
    err = restart(UNIT)
    report(err is not None and "sudo" in err, "restart through the driver is refused for the agent user", err or "it ran")
    report(prop(UNIT, "ActiveEnterTimestamp") == before, f"{UNIT} was not restarted by the agent user")
sys.exit(1 if fails else 0)
PYEOF
chmod 644 "$WORK/live.py"

for role_user in "ops:cbops" "agent:cbagent"; do
    role=${role_user%%:*}
    user=${role_user##*:}
    out=$(cd / && runuser -u "$user" -- env PYTHONPATH="$REPO" PYTHONDONTWRITEBYTECODE=1 "$PY" "$WORK/live.py" "$role" "$FIXTURE" 2>&1)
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

# ---- the bed itself must still pass its own check, without our live sudoers file ---------------------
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
    echo "systemd_live: all PASS"
    exit 0
fi
echo "systemd_live: $fails FAIL"
exit 1
