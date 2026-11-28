#!/usr/bin/env bash
# Check the plain-Linux test bed. Run as root inside the bed:
#   wsl.exe -d clockbot-bed -u root -- bash /mnt/c/.../tools/hostbed/check.sh
# Prints PASS or FAIL for each line; exits 0 only when every line passes.
# It prints no secret value.

UNIT=cb-sample-web.service
URL=http://127.0.0.1:18080/
OPS=/etc/clockbot/ops.env
AGENT=/etc/clockbot/agent.env
SUDOERS=/etc/sudoers.d/clockbot
WANT_LINE="cbops ALL=(root) NOPASSWD: /usr/bin/systemctl restart $UNIT"

fails=0
pass() { echo "PASS  $1"; }
fail() { echo "FAIL  $1${2:+  ($2)}"; fails=$((fails + 1)); }

if [ "$(id -u)" -ne 0 ]; then
    echo "check.sh must run as root" >&2
    exit 2
fi

as() { local u=$1; shift; runuser -u "$u" -- "$@"; }

http_code() {
    python3 -c '
import sys, urllib.request
try:
    print(urllib.request.urlopen(sys.argv[1], timeout=2).status)
except Exception:
    print(0)
' "$URL"
}

wait_for_200() {
    local i
    for i in $(seq 1 20); do
        [ "$(http_code)" = "200" ] && return 0
        sleep 0.5
    done
    return 1
}

# --- the users and the sudoers file -------------------------------------------------------
for u in cbops cbagent cbsample; do
    shell=$(getent passwd "$u" | cut -d: -f7)
    pw=$(passwd -S "$u" 2>/dev/null | awk '{print $2}')
    if { [ "$shell" = /usr/sbin/nologin ] || [ "$shell" = /bin/false ]; } && [ "$pw" = L ]; then
        pass "$u is a system user with no login shell and no password"
    else
        fail "$u is a system user with no login shell and no password" "shell=${shell:-missing} password=${pw:-missing}"
    fi
done

if [ "$(cat "$SUDOERS" 2>/dev/null)" = "$WANT_LINE" ]; then
    pass "$SUDOERS holds exactly the one restart line"
else
    fail "$SUDOERS holds exactly the one restart line"
fi

# Any other sudoers file that grants something to one of the three users is a hole.
extra=""
for f in /etc/sudoers /etc/sudoers.d/*; do
    [ -f "$f" ] || continue
    [ "$f" = "$SUDOERS" ] && continue
    # The name anywhere in a non-comment line: a user list ("cbsample,cbagent ALL=...") or a
    # User_Alias ("User_Alias X = cbagent") grants as much as a line that starts with it.
    if grep -Ev '^[[:space:]]*#' "$f" | grep -Eq '(^|[[:space:],=!])(cbagent|cbops|cbsample|%cb[a-z]*)([[:space:],]|$)'; then
        extra="$extra $f"
    fi
done
if [ -z "$extra" ]; then
    pass "no other sudoers file grants anything to cbagent, cbops or cbsample"
else
    fail "no other sudoers file grants anything to cbagent, cbops or cbsample" "found in:$extra"
fi

# --- cbagent can run nothing as root --------------------------------------------------------
listing=$(as cbagent sudo -n -l 2>&1 </dev/null)
if echo "$listing" | grep -Eqi 'may run the following|NOPASSWD|\(root\)|\(ALL'; then
    fail "sudo -n -l as cbagent lists no command"
else
    pass "sudo -n -l as cbagent lists no command"
fi

# --- cbops can restart the sample unit, and only that ---------------------------------------
if ! wait_for_200; then
    fail "$UNIT answers 200 before the restart test"
else
    before=$(systemctl show -p MainPID --value "$UNIT")
    if as cbops sudo -n /usr/bin/systemctl restart "$UNIT" >/dev/null 2>&1 </dev/null; then
        if wait_for_200; then
            after=$(systemctl show -p MainPID --value "$UNIT")
            if [ -n "$before" ] && [ "$before" != "$after" ]; then
                pass "cbops restarts $UNIT and it answers 200 again within 10 s"
            else
                fail "cbops restarts $UNIT and it answers 200 again within 10 s" "main pid did not change"
            fi
        else
            fail "cbops restarts $UNIT and it answers 200 again within 10 s" "no 200 within 10 s"
        fi
    else
        fail "cbops restarts $UNIT and it answers 200 again within 10 s" "sudo refused"
    fi
fi

# refused LABEL ARG...: sudo must refuse the command for cbops. "sudo -n -l ARG..." asks the policy
# without running anything, so a command that merely fails (for example a unit that does not exist)
# is not mistaken for a refusal.
refused() {
    local label=$1; shift
    if as cbops sudo -n -l "$@" >/dev/null 2>&1 </dev/null; then
        fail "cbops is refused $label" "sudo allows it"
    else
        pass "cbops is refused $label"
    fi
}
# The policy check itself must say yes to the one allowed command, or the refusals below prove nothing.
if as cbops sudo -n -l /usr/bin/systemctl restart "$UNIT" >/dev/null 2>&1 </dev/null; then
    pass "sudo policy allows cbops: systemctl restart $UNIT"
else
    fail "sudo policy allows cbops: systemctl restart $UNIT"
fi
refused "systemctl restart ssh"                      /usr/bin/systemctl restart ssh
refused "systemctl stop cb-sample-web"               /usr/bin/systemctl stop cb-sample-web
refused "systemctl stop $UNIT"                       /usr/bin/systemctl stop "$UNIT"
refused "systemctl restart $UNIT; id"                /usr/bin/systemctl restart "$UNIT;" id
refused "systemctl restart as one word with '; id'"  /usr/bin/systemctl "restart $UNIT; id"
refused "systemctl restart $UNIT ssh.service"        /usr/bin/systemctl restart "$UNIT" ssh.service
refused "bash"                                       bash
refused "id"                                         /usr/bin/id

# The refusals above must have changed nothing.
if [ "$(systemctl is-active "$UNIT")" = active ] && wait_for_200; then
    pass "$UNIT is still up after the refused commands"
else
    fail "$UNIT is still up after the refused commands"
    systemctl start "$UNIT" >/dev/null 2>&1
fi

# --- the secrets ------------------------------------------------------------------------------
if [ -f "$AGENT" ] && ! grep -Eq 'APPROVAL_TOKEN|PLATFORM_KEY|ALERT_WEBHOOK_TOKEN' "$AGENT"; then
    pass "agent.env contains none of APPROVAL_TOKEN, PLATFORM_KEY, ALERT_WEBHOOK_TOKEN"
else
    fail "agent.env contains none of APPROVAL_TOKEN, PLATFORM_KEY, ALERT_WEBHOOK_TOKEN"
fi

# No ops secret value may appear in agent.env under any name.
leak=0
if [ -f "$OPS" ] && [ -f "$AGENT" ]; then
    while IFS='=' read -r _ val; do
        if [ -n "$val" ] && grep -qF -- "$val" "$AGENT"; then leak=1; fi
    done < "$OPS"
fi
if [ "$leak" = 0 ] && [ -f "$OPS" ]; then
    pass "no ops.env secret value appears in agent.env"
else
    fail "no ops.env secret value appears in agent.env"
fi

if [ -f "$AGENT" ] && [ "$(grep -c . "$AGENT")" = 1 ] && grep -q '^ANTHROPIC_API_KEY=' "$AGENT"; then
    pass "agent.env holds only ANTHROPIC_API_KEY"
else
    fail "agent.env holds only ANTHROPIC_API_KEY"
fi

if [ -f "$OPS" ] && grep -q '^APPROVAL_TOKEN=' "$OPS" && grep -q '^PLATFORM_KEY=' "$OPS" && grep -q '^ALERT_WEBHOOK_TOKEN=' "$OPS"; then
    pass "ops.env holds APPROVAL_TOKEN, PLATFORM_KEY and ALERT_WEBHOOK_TOKEN"
else
    fail "ops.env holds APPROVAL_TOKEN, PLATFORM_KEY and ALERT_WEBHOOK_TOKEN"
fi

got=$(stat -c '%a %U' "$OPS" 2>&1)
if [ "$got" = "600 cbops" ]; then pass "ops.env is 0600 and owned by cbops"; else fail "ops.env is 0600 and owned by cbops" "is: $got"; fi
got=$(stat -c '%a %U' "$AGENT" 2>&1)
if [ "$got" = "600 cbagent" ]; then pass "agent.env is 0600 and owned by cbagent"; else fail "agent.env is 0600 and owned by cbagent" "is: $got"; fi

# cbagent reads its own file (so the folder is open) but not ops.env.
if as cbagent cat "$AGENT" >/dev/null 2>&1; then
    pass "cbagent can read agent.env"
else
    fail "cbagent can read agent.env"
fi
if as cbagent cat "$OPS" >/dev/null 2>&1; then
    fail "cbagent cannot read ops.env" "it read the file"
else
    pass "cbagent cannot read ops.env"
fi
if as cbsample cat "$OPS" >/dev/null 2>&1 || as cbsample cat "$AGENT" >/dev/null 2>&1; then
    fail "cbsample cannot read either env file"
else
    pass "cbsample cannot read either env file"
fi

echo
if [ "$fails" -eq 0 ]; then
    echo "ALL PASS"
    exit 0
fi
echo "$fails FAILED"
exit 1
